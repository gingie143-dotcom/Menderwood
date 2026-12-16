#!/usr/bin/env python3
"""
Menderwood Cartoon Storybook Video Renderer (4-Voice Hero Cast + 3D Clips + AI Scenes).
========================================================================================

Builds lively 9:16 Shorts and 16:9 cartoon episodes from:
1. Real 3D Menderwood animated clips (`assets/clips/*.mp4`), used in opening hooks & action beats.
2. Free AI-generated 3D Pixar-style story beat illustrations (Hugging Face `FLUX.1-schnell`
   with optional Pollinations `gen.pollinations.ai`), falling back cleanly to alternating 3D clips
   and beat-matched canonical hero portraits (`assets/heroes/*.jpg`).
3. Strictly 4 English hero voices (`Spark`, `Bruno`, `Bonnie`, `Ollie`, with Ollie as the default
   story host) synthesized via Kokoro-82M Neural TTS -> 4-voice Edge-TTS -> 4-voice shaped gTTS,
   with speaker-colored `.ass` cartoon subtitles and Ken Burns `ffmpeg` motion.
"""

from __future__ import annotations

import array
import asyncio
import hashlib
import importlib
import io
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import uuid
import wave
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

import requests

ROOT = Path(__file__).resolve().parent
ASSETS_DIR = ROOT / "assets"
CLIPS_DIR = ASSETS_DIR / "clips"
HEROES_DIR = ASSETS_DIR / "heroes"

STYLE_ANCHOR = (
    "Pixar DreamWorks 3D animated cartoon still, 5200K golden sunlit Menderwood "
    "woodland workshop village, expressive cute animal characters, rich cinematic "
    "lighting, vibrant colors, crisp 3D fur and wood textures, no text, no watermark"
)

HERO_DESCRIPTORS: dict[str, str] = {
    "bruno": (
        "tall friendly brown beaver builder wearing a yellow gear hard hat and "
        "royal-blue denim overalls with a leather tool belt, flat tail, barefoot"
    ),
    "bonnie": (
        "cheerful cute giant panda explorer wearing a bright red neck bandana, "
        "round gold chest compass, and terracotta paw-print backpack, clean white panda forehead"
    ),
    "spark": (
        "energetic cute hedgehog inventor with brass aviator goggles resting on her "
        "forehead, caramel quills, olive utility vest, cream shirt, and brown boots"
    ),
    "ollie": (
        "small cute walnut-brown owl wearing large round dark-bronze eyeglasses over his "
        "eyes, bright grass-green knitted scarf, and clean brown leather vest"
    ),
}

DEFAULT_HOST_SPEAKER = "ollie"

HERO_VOICES: dict[str, dict[str, Any]] = {
    "spark": {
        "label": "Spark",
        "kokoro_voice": "af_bella",
        "kokoro_lang": "en-us",
        "kokoro_speed": 1.12,
        "edge_voice": "en-US-AnaNeural",
        "gtts_tld": "com",
        "pitch_factor": 1.12,
        "subtitle_color": "#FFEB3C",
    },
    "bruno": {
        "label": "Bruno",
        "kokoro_voice": "am_adam",
        "kokoro_lang": "en-us",
        "kokoro_speed": 0.96,
        "edge_voice": "en-US-ChristopherNeural",
        "gtts_tld": "ca",
        "pitch_factor": 0.88,
        "subtitle_color": "#7AD2FF",
    },
    "bonnie": {
        "label": "Bonnie",
        "kokoro_voice": "af_sarah",
        "kokoro_lang": "en-us",
        "kokoro_speed": 1.08,
        "edge_voice": "en-US-AriaNeural",
        "gtts_tld": "com.au",
        "pitch_factor": 1.07,
        "subtitle_color": "#FF9080",
    },
    "ollie": {
        "label": "Ollie",
        "kokoro_voice": "bm_george",
        "kokoro_lang": "en-gb",
        "kokoro_speed": 1.02,
        "edge_voice": "en-GB-RyanNeural",
        "gtts_tld": "co.uk",
        "pitch_factor": 1.04,
        "subtitle_color": "#88F078",
    },
}

HERO_ASSETS: dict[str, str] = {
    "group": "group_canon.jpg",
    "spark": "spark.jpg",
    "bruno": "bruno.jpg",
    "bonnie": "bonnie.jpg",
    "ollie": "ollie.jpg",
}

CLIP_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("clip_01.mp4", ("gear", "catapult", "spring", "machine", "invent", "bell", "swing", "windmill")),
    ("clip_02.mp4", ("blueprint", "plan", "saw", "bridge", "house", "squirrel", "hammer", "door")),
    ("clip_03.mp4", ("boom", "firework", "seed", "launch", "chaos", "button", "feeder", "slap")),
    ("clip_04.mp4", ("map", "step", "glasses", "track", "stump", "lecture", "apple", "wheel")),
    ("clip_05.mp4", ("clubhouse", "team", "crew", "party", "picnic", "home", "together")),
)


def list_bundled_clips() -> list[Path]:
    if not CLIPS_DIR.is_dir():
        return []
    return sorted(p for p in CLIPS_DIR.glob("*.mp4") if p.is_file() and p.stat().st_size > 0)


def _match_hero_key(text: str) -> list[str]:
    low = text.lower()
    found: list[tuple[int, str]] = []
    for name in ("spark", "bruno", "bonnie", "ollie"):
        match = re.search(rf"\b{name}\b", low)
        if match:
            found.append((match.start(), name))
    if found:
        found.sort(key=lambda pair: pair[0])
        return [name for _pos, name in found]
    ru_map = (
        ("spark", ("спарк", "ёжик", "ежик")),
        ("bruno", ("бруно", "бобр")),
        ("bonnie", ("бонни", "панд")),
        ("ollie", ("оли", "сов")),
    )
    matched: list[str] = []
    for key, roots in ru_map:
        if any(root in low for root in roots):
            matched.append(key)
    return matched


def choose_hero_fallback(beat_text: str, seed: int = 0, title: str = "") -> Path:
    """Matches a story beat to the featured hero portrait (checking beat text before episode title)."""
    heroes = _match_hero_key(beat_text)
    if not heroes and title:
        heroes = _match_hero_key(title)
    if heroes:
        chosen = heroes[seed % len(heroes)]
        candidate = HEROES_DIR / HERO_ASSETS[chosen]
        if candidate.is_file():
            return candidate
    group_card = HEROES_DIR / HERO_ASSETS["group"]
    if group_card.is_file():
        return group_card
    options = sorted(HEROES_DIR.glob("*.jpg"))
    if options:
        return options[seed % len(options)]
    return group_card


def choose_clip_for_text(text: str, clips: list[Path], index: int = 0) -> Optional[Path]:
    if not clips:
        return None
    low = text.lower()
    for fname, keywords in CLIP_KEYWORDS:
        if any(kw in low for kw in keywords):
            for clip in clips:
                if clip.name == fname:
                    return clip
    return clips[index % len(clips)]


EXPLICIT_CUED_RE = re.compile(
    r"(?:^|(?<=[\s.!?;]))\b(Spark|Bruno|Bonnie|Ollie|Спарк|Бруно|Бонни|Оли)\s*:\s*",
    re.IGNORECASE,
)

SPEAKER_ALIASES: dict[str, str] = {
    "spark": "spark",
    "спарк": "spark",
    "bruno": "bruno",
    "бруно": "bruno",
    "bonnie": "bonnie",
    "бонни": "bonnie",
    "ollie": "ollie",
    "оли": "ollie",
}


def _strip_outer_quotes(text: str) -> str:
    clean = str(text or "").strip()
    m_quoted = re.match(r'^["\u201c\u00ab](.+?)["\u201d\u00bb][\s.]*$', clean)
    if m_quoted:
        return m_quoted.group(1).strip()
    return clean.strip('"\u201c\u201d\u00ab\u00bb').strip()


def parse_dialogue_segments(text: str) -> list[dict[str, Any]]:
    """Splits narration into spoken segments attributed to strictly 4 hero voices (Ollie hosts narration)."""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if not cleaned:
        return []

    explicit_matches = list(EXPLICIT_CUED_RE.finditer(cleaned))
    if len(explicit_matches) >= 2:
        segments: list[dict[str, Any]] = []
        prefix = cleaned[:explicit_matches[0].start()].strip()
        if re.search(r"[A-Za-zА-Яа-я0-9]", prefix):
            segments.append(
                {
                    "speaker": DEFAULT_HOST_SPEAKER,
                    "text": _strip_outer_quotes(prefix),
                    "is_quote": False,
                }
            )
        for idx, match in enumerate(explicit_matches):
            raw_name = match.group(1).lower()
            speaker = SPEAKER_ALIASES.get(raw_name, DEFAULT_HOST_SPEAKER)
            end_pos = explicit_matches[idx + 1].start() if idx + 1 < len(explicit_matches) else len(cleaned)
            spoken = _strip_outer_quotes(cleaned[match.end():end_pos])
            if re.search(r"[A-Za-zА-Яа-я0-9]", spoken):
                segments.append({"speaker": speaker, "text": spoken, "is_quote": True})
        return segments

    segments = []
    cursor = 0
    for match in re.finditer(r'"([^"]+)"', cleaned):
        before = cleaned[cursor:match.start()].strip()
        quote_body = match.group(1).strip()
        cursor = match.end()

        if re.search(r"[A-Za-zА-Яа-я0-9]", before):
            segments.append({"speaker": DEFAULT_HOST_SPEAKER, "text": before, "is_quote": False})

        if not re.search(r"[A-Za-zА-Яа-я0-9]", quote_body):
            continue

        # 1) Immediate clause before opening quote (take last mentioned hero)
        pre_window = cleaned[max(0, match.start() - 140):match.start()]
        pre_clause = re.split(r"[.!?;]\s*", pre_window)[-1]
        pre_heroes = _match_hero_key(pre_clause)
        speaker = pre_heroes[-1] if pre_heroes else ""

        # 2) Immediate clause after closing quote (take first mentioned hero)
        if not speaker:
            post_window = cleaned[match.end():min(len(cleaned), match.end() + 140)]
            post_clause = re.split(r"[.!?;]\s*", post_window)[0]
            post_heroes = _match_hero_key(post_clause)
            if post_heroes:
                speaker = post_heroes[0]

        # 3) Wider preceding context for pronoun attribution ("Ollie blinked. \"Wait!\" he said.")
        if not speaker:
            wide_heroes = _match_hero_key(cleaned[max(0, match.start() - 180):match.start()])
            speaker = wide_heroes[-1] if wide_heroes else DEFAULT_HOST_SPEAKER

        segments.append({"speaker": speaker, "text": quote_body, "is_quote": True})

    tail = cleaned[cursor:].strip()
    if re.search(r"[A-Za-zА-Яа-я0-9]", tail):
        segments.append({"speaker": DEFAULT_HOST_SPEAKER, "text": tail, "is_quote": False})

    # Merge consecutive segments only when both speaker and quote mode match
    merged: list[dict[str, Any]] = []
    for seg in segments:
        if (
            merged
            and merged[-1]["speaker"] == seg["speaker"]
            and merged[-1]["is_quote"] == seg["is_quote"]
        ):
            merged[-1]["text"] = f"{merged[-1]['text']} {seg['text']}".strip()
        else:
            merged.append(seg)
    return merged


def _split_story_beats(text: str, target_min: int, target_max: int) -> list[str]:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if not cleaned:
        return []
    beats = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if s.strip()]
    if len(beats) < target_min:
        expanded: list[str] = []
        for seg in beats:
            words = seg.split()
            if len(words) > 16 and len(expanded) + len(beats) <= target_max:
                parts = [p.strip() for p in re.split(r"(?<=,|;)\s+", seg) if p.strip()]
                if len(parts) >= 2:
                    mid = max(1, len(parts) // 2)
                    expanded.append(" ".join(parts[:mid]))
                    expanded.append(" ".join(parts[mid:]))
                    continue
            expanded.append(seg)
        beats = expanded
    while len(beats) > target_max:
        shortest_idx = min(range(len(beats) - 1), key=lambda i: len(beats[i]) + len(beats[i + 1]))
        merged = f"{beats[shortest_idx]} {beats[shortest_idx + 1]}".strip()
        beats = beats[:shortest_idx] + [merged] + beats[shortest_idx + 2:]
    return beats


def build_scene_prompt(beat_text: str, title: str = "") -> str:
    heroes = _match_hero_key(beat_text) or _match_hero_key(title)
    if heroes:
        cast_desc = "; ".join(HERO_DESCRIPTORS[h] for h in heroes[:3])
    else:
        cast_desc = (
            f"{HERO_DESCRIPTORS['spark']}; {HERO_DESCRIPTORS['bruno']}; "
            f"{HERO_DESCRIPTORS['bonnie']}; {HERO_DESCRIPTORS['ollie']}"
        )
    safe_action = re.sub(r"[@#<>\"{}]+", "", beat_text).strip()
    if len(safe_action) > 150:
        safe_action = safe_action[:147].rsplit(" ", 1)[0]
    return f"{STYLE_ANCHOR}. Characters: {cast_desc}. Scene moment: {safe_action}"


def build_storyboard_scenes(kind: str, script: dict[str, Any]) -> list[dict[str, Any]]:
    """Builds a sequence of visual beats mixing 3D animated clips, AI 3D scenes, and hero canon art."""
    clips = list_bundled_clips()
    title = str(script.get("title") or "Menderwood Adventure").strip()
    hook = str(script.get("hook") or "").strip()
    cta = str(script.get("cta") or "").strip()

    raw_segments: list[tuple[str, str]] = []
    if hook:
        raw_segments.append(("hook", hook))

    if kind == "short":
        body_beats = _split_story_beats(str(script.get("body") or ""), target_min=4, target_max=6)
        for beat in body_beats:
            raw_segments.append(("story", beat))
    else:
        chapters = list(script.get("chapters") or [])
        per_ch_max = max(2, 12 // max(1, len(chapters)))
        for ch_idx, ch in enumerate(chapters):
            ch_beats = _split_story_beats(str(ch.get("narration") or ""), target_min=2, target_max=per_ch_max)
            for b_idx, beat in enumerate(ch_beats):
                tag = "chapter_open" if b_idx == 0 and ch_idx > 0 else "story"
                raw_segments.append((tag, beat))

    if cta:
        raw_segments.append(("cta", cta))

    scenes: list[dict[str, Any]] = []
    ai_count = 0
    max_ai = 6 if kind == "short" else 10
    clip_turn = 0

    for idx, (role, text) in enumerate(raw_segments):
        fallback_asset = choose_hero_fallback(text, seed=idx, title=title)
        clip_path: Optional[Path] = None
        if role == "hook" and clips:
            scene_kind = "clip"
            clip_path = choose_clip_for_text(f"{title} {text}", clips, index=clip_turn)
            clip_turn += 1
        elif role == "cta":
            scene_kind = "hero_card"
            group_card = HEROES_DIR / HERO_ASSETS["group"]
            if group_card.is_file():
                fallback_asset = group_card
        elif role == "chapter_open" and clips and kind == "long":
            scene_kind = "clip"
            clip_path = clips[clip_turn % len(clips)]
            clip_turn += 1
        elif ai_count < max_ai:
            scene_kind = "ai_scene"
            ai_count += 1
        else:
            scene_kind = "hero_card"

        words = max(2, len(text.split()))
        scenes.append(
            {
                "index": idx,
                "role": role,
                "kind": scene_kind,
                "text": text,
                "words": words,
                "prompt": build_scene_prompt(text, title=title),
                "clip_path": clip_path,
                "fallback_asset": fallback_asset,
            }
        )
    return scenes


def _save_normalized_image(src_image: Any, out_path: Path) -> bool:
    Image = importlib.import_module("PIL.Image")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src_image) as img:
        rgb = img.convert("RGB")
        rgb.save(out_path, format="JPEG", quality=92, optimize=True)
    return out_path.is_file() and out_path.stat().st_size > 10_000


def _generate_via_hf_flux(prompt: str, out_path: Path, width: int, height: int, hf_token: str = "") -> bool:
    try:
        gradio_client = importlib.import_module("gradio_client")
    except ImportError:
        return False

    flux_w = 768 if width < height else 1344
    flux_h = 1344 if width < height else 768

    def _call() -> Any:
        kwargs: dict[str, Any] = {}
        if hf_token:
            kwargs["token"] = hf_token
        try:
            client = gradio_client.Client("black-forest-labs/FLUX.1-schnell", **kwargs)
        except TypeError:
            kwargs.pop("token", None)
            if hf_token:
                kwargs["hf_token"] = hf_token
            client = gradio_client.Client("black-forest-labs/FLUX.1-schnell", **kwargs)
        return client.predict(
            prompt=prompt,
            seed=abs(hash(prompt)) % 100000,
            randomize_seed=True,
            width=flux_w,
            height=flux_h,
            num_inference_steps=4,
            api_name="/infer",
        )

    executor = ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(_call)
        result = future.result(timeout=45)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    img_file = result[0] if isinstance(result, (tuple, list)) and result else result
    if isinstance(img_file, dict):
        img_file = img_file.get("path") or img_file.get("url")
    if isinstance(img_file, str) and Path(img_file).is_file():
        return _save_normalized_image(Path(img_file), out_path)
    return False


def _generate_via_pollinations(
    prompt: str, out_path: Path, width: int, height: int, api_key: str = ""
) -> bool:
    if api_key:
        url = f"https://gen.pollinations.ai/image/{quote(prompt, safe='')}"
        headers = {"Authorization": f"Bearer {api_key}"}
    else:
        url = f"https://image.pollinations.ai/prompt/{quote(prompt, safe='')}"
        headers = {"User-Agent": "MenderwoodStorybook/1.0"}
    params = {
        "model": "flux",
        "width": 768 if width < height else 1344,
        "height": 1344 if width < height else 768,
        "nologo": "true",
        "seed": str(abs(hash(prompt)) % 100000),
    }
    resp = requests.get(url, headers=headers, params=params, timeout=60)
    resp.raise_for_status()
    if "image" not in str(resp.headers.get("content-type") or "").lower():
        return False
    if len(resp.content) < 10_000:
        return False
    return _save_normalized_image(io.BytesIO(resp.content), out_path)


def generate_scene_image(
    prompt: str,
    out_path: Path,
    width: int,
    height: int,
    hf_token: str = "",
    pollinations_key: str = "",
    backend_state: Optional[dict[str, bool]] = None,
) -> bool:
    """Generates a 3D cartoon story scene using free AI backends, returning False on fallback."""

    def _try_hf() -> bool:
        if backend_state is not None and backend_state.get("hf_disabled"):
            return False
        try:
            return _generate_via_hf_flux(prompt, out_path, width, height, hf_token=hf_token)
        except (FutureTimeout, Exception) as exc:
            full_err = str(exc)
            print(f"    warning: HF FLUX scene fallback ({type(exc).__name__}: {full_err.strip()[:100]})")
            if backend_state is not None and (
                type(exc).__name__ == "AppError" or "quota" in full_err.lower()
            ):
                backend_state["hf_disabled"] = True
            return False

    def _try_pollinations() -> bool:
        if backend_state is not None and backend_state.get("pollinations_disabled"):
            return False
        try:
            return _generate_via_pollinations(
                prompt, out_path, width, height, api_key=pollinations_key
            )
        except Exception as exc:
            err_msg = str(exc)
            low_err = err_msg.lower()
            print(f"    warning: Pollinations scene fallback ({type(exc).__name__}: {err_msg.strip()[:100]})")
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if backend_state is not None and (
                status in {401, 402, 403, 429, 503}
                or any(tok in low_err for tok in ("401", "402", "403", "429", "503", "payment required", "quota"))
            ):
                backend_state["pollinations_disabled"] = True
            return False

    if hf_token:
        return _try_hf() or _try_pollinations()
    return _try_pollinations() or _try_hf()


SCENE_LIBRARY_MAX_PER_ORIENTATION = 400


def scene_library_dir() -> Optional[Path]:
    """Persistent AI-scene library (enabled only when SCENE_LIBRARY_DIR is set, e.g. in GitHub Actions cache)."""
    raw = os.getenv("SCENE_LIBRARY_DIR", "").strip()
    return Path(raw).expanduser() if raw else None


def _scene_orientation(width: int, height: int) -> str:
    return "portrait" if width < height else "landscape"


def store_scene_in_library(img_path: Path, speaker: str, width: int, height: int) -> Optional[Path]:
    """Copies a freshly generated AI scene into the library so future runs can reuse it for free."""
    lib = scene_library_dir()
    if lib is None or not Path(img_path).is_file():
        return None
    try:
        data = Path(img_path).read_bytes()
        digest = hashlib.sha1(data).hexdigest()[:16]
        orient_dir = lib / _scene_orientation(width, height)
        dest_dir = orient_dir / (speaker or DEFAULT_HOST_SPEAKER)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{digest}.jpg"
        if not dest.is_file():
            dest.write_bytes(data)
        all_imgs = sorted(orient_dir.glob("*/*.jpg"), key=lambda p: p.stat().st_mtime)
        for old in all_imgs[:-SCENE_LIBRARY_MAX_PER_ORIENTATION]:
            old.unlink(missing_ok=True)
        return dest
    except OSError as exc:
        print(f"    warning: scene library store failed ({type(exc).__name__})")
        return None


def pick_library_scene(
    speaker: str,
    width: int,
    height: int,
    used: set[str],
    seed: int = 0,
) -> Optional[Path]:
    """Picks an unused library scene for the speaker (falls back to any hero in the same orientation)."""
    lib = scene_library_dir()
    if lib is None:
        return None
    orient_dir = lib / _scene_orientation(width, height)
    if not orient_dir.is_dir():
        return None
    own = sorted(p for p in (orient_dir / (speaker or DEFAULT_HOST_SPEAKER)).glob("*.jpg") if p.name not in used)
    pool = own or sorted(p for p in orient_dir.glob("*/*.jpg") if p.name not in used)
    if not pool:
        return None
    choice = pool[seed % len(pool)]
    used.add(choice.name)
    return choice


def _probe_audio_info(path: Path) -> tuple[float, int]:
    if path.suffix.lower() == ".wav" and path.is_file():
        try:
            with wave.open(str(path), "rb") as wf:
                frames = wf.getnframes()
                rate = wf.getframerate() or 24000
                return max(0.0, frames / float(rate)), int(rate)
        except Exception:
            pass
    if not shutil.which("ffprobe"):
        return 0.0, 24000
    res = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=sample_rate:format=duration",
            "-of",
            "default=noprint_wrappers=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
    )
    dur = 0.0
    sr = 24000
    for line in (res.stdout or "").splitlines():
        if line.startswith("duration="):
            try:
                dur = max(0.0, float(line.split("=", 1)[1].strip()))
            except ValueError:
                pass
        elif line.startswith("sample_rate="):
            try:
                sr = max(8000, int(line.split("=", 1)[1].strip()))
            except ValueError:
                pass
    return dur, sr


def _group_word_cues(
    word_events: list[dict[str, Any]],
    max_words: int = 3,
    speaker: str = DEFAULT_HOST_SPEAKER,
    is_quote: bool = False,
) -> list[dict[str, Any]]:
    if not word_events:
        return []
    cues: list[dict[str, Any]] = []
    buf: list[dict[str, Any]] = []
    for item in word_events:
        buf.append(item)
        if len(buf) >= max_words or str(item.get("text", "")).endswith((".", "!", "?", ",")):
            cues.append(
                {
                    "start": float(buf[0]["start"]),
                    "end": max(float(buf[-1]["end"]), float(buf[0]["start"]) + 0.25),
                    "text": " ".join(str(x["text"]).strip() for x in buf if str(x["text"]).strip()),
                    "speaker": str(item.get("speaker") or speaker),
                    "is_quote": bool(item.get("is_quote", is_quote)),
                }
            )
            buf = []
    if buf:
        cues.append(
            {
                "start": float(buf[0]["start"]),
                "end": max(float(buf[-1]["end"]), float(buf[0]["start"]) + 0.25),
                "text": " ".join(str(x["text"]).strip() for x in buf if str(x["text"]).strip()),
                "speaker": str(buf[0].get("speaker") or speaker),
                "is_quote": bool(buf[0].get("is_quote", is_quote)),
            }
        )
    return cues


def build_proportional_cues(
    text: str,
    duration: float,
    words_per_cue: int = 3,
    *,
    start_offset: float = 0.0,
    speaker: str = DEFAULT_HOST_SPEAKER,
    is_quote: bool = False,
) -> list[dict[str, Any]]:
    """Splits text evenly across a duration window into readable speaker-tagged caption chunks."""
    words = [w for w in re.split(r"\s+", str(text or "").strip()) if w]
    if not words or duration <= 0.15:
        return []
    pad_head = min(0.05, duration * 0.08)
    usable_dur = max(0.25, duration - pad_head - 0.04)
    total_chars = sum(max(2, len(w)) for w in words)

    word_events: list[dict[str, Any]] = []
    cursor = start_offset + pad_head
    for word in words:
        piece_dur = usable_dur * (max(2, len(word)) / total_chars)
        word_events.append(
            {
                "start": cursor,
                "end": cursor + piece_dur,
                "text": word,
                "speaker": speaker,
                "is_quote": is_quote,
            }
        )
        cursor += piece_dur
    return _group_word_cues(word_events, max_words=words_per_cue, speaker=speaker, is_quote=is_quote)


def _find_kokoro_files() -> Optional[tuple[Path, Path]]:
    candidates: list[Path] = []
    env_dir = os.getenv("KOKORO_CACHE_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.append(Path.home() / ".cache" / "kokoro")
    candidates.append(ASSETS_DIR / "kokoro")
    for folder in candidates:
        if not folder.is_dir():
            continue
        voices_path = folder / "voices-v1.0.bin"
        if not (voices_path.is_file() and voices_path.stat().st_size > 100_000):
            continue
        for model_name in ("kokoro-v1.0.int8.onnx", "kokoro-v1.0.fp16.onnx", "kokoro-v1.0.onnx"):
            model_path = folder / model_name
            if model_path.is_file() and model_path.stat().st_size > 1_000_000:
                return model_path, voices_path
    return None


def _load_kokoro_engine() -> Any:
    files = _find_kokoro_files()
    if not files:
        return None
    try:
        kokoro_mod = importlib.import_module("kokoro_onnx")
        return kokoro_mod.Kokoro(str(files[0]), str(files[1]))
    except Exception as exc:
        print(f"    warning: Kokoro-82M init failed ({type(exc).__name__}); using fallback TTS")
        return None


def _write_pcm_wav(wav_path: Path, samples: Any, sample_rate: int) -> None:
    try:
        sf = importlib.import_module("soundfile")
        sf.write(str(wav_path), samples, int(sample_rate))
        return
    except Exception:
        pass
    pcm = bytearray()
    for sample in list(samples):
        clamped = max(-1.0, min(1.0, float(sample)))
        pcm.extend(struct.pack("<h", int(round(clamped * 32767.0))))
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(bytes(pcm))


async def _edge_tts_stream(text: str, voice_name: str, rate_pct: str, out_mp3: Path) -> None:
    edge_tts = importlib.import_module("edge_tts")
    communicate = edge_tts.Communicate(text, voice_name, rate=rate_pct)
    with open(out_mp3, "wb") as handle:
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                handle.write(chunk["data"])


def _synthesize_segment_audio(
    seg_text: str,
    speaker: str,
    voice_rate: float,
    language: str,
    out_base: Path,
    *,
    kokoro_engine: Any = None,
    state: Optional[dict[str, bool]] = None,
) -> tuple[Path, float, str]:
    vspec = HERO_VOICES.get(speaker, HERO_VOICES[DEFAULT_HOST_SPEAKER])
    is_english = str(language).lower().startswith("en")
    rate_scale = max(0.85, min(1.25, float(voice_rate or 1.0) / 1.05))

    # Tier 1: Local neural Kokoro-82M (4 true distinct English hero voices)
    if is_english and kokoro_engine is not None:
        try:
            wav_path = out_base.with_suffix(".wav")
            speed = max(0.8, min(1.35, float(vspec["kokoro_speed"]) * rate_scale))
            samples, sample_rate = kokoro_engine.create(
                seg_text,
                voice=vspec["kokoro_voice"],
                speed=speed,
                lang=vspec["kokoro_lang"],
            )
            _write_pcm_wav(wav_path, samples, int(sample_rate))
            dur, _sr = _probe_audio_info(wav_path)
            if dur > 0.15:
                return wav_path, dur, "kokoro-82m"
        except Exception as exc:
            print(f"    warning: Kokoro TTS ({speaker}) failed ({type(exc).__name__})")

    # Tier 2: Edge-TTS (4 distinct Microsoft neural voices)
    if not (state and state.get("edge_blocked")):
        voice_name = vspec["edge_voice"] if is_english else (
            "ru-RU-DmitryNeural" if speaker in {"bruno", "ollie"} else "ru-RU-SvetlanaNeural"
        )
        pct = round((float(voice_rate or 1.0) - 1.0) * 100)
        rate_str = f"{pct:+d}%"
        try:
            mp3_path = out_base.with_suffix(".mp3")
            asyncio.run(_edge_tts_stream(seg_text, voice_name, rate_str, mp3_path))
            if mp3_path.is_file() and mp3_path.stat().st_size >= 512:
                dur, _sr = _probe_audio_info(mp3_path)
                if dur > 0.15:
                    return mp3_path, dur, "edge-tts"
        except Exception as exc:
            print(f"    warning: Edge-TTS ({speaker}/{voice_name}) failed ({type(exc).__name__})")
            if state is not None:
                state["edge_blocked"] = True

    # Tier 3: gTTS + accent/pitch shaping so every character remains distinctly recognizable
    gtts_mod = importlib.import_module("gtts")
    raw_mp3 = out_base.with_name(out_base.name + "_raw.mp3")
    tts_lang = "en" if is_english else "ru"
    tts_tld = vspec["gtts_tld"] if is_english else "ru"
    gtts_mod.gTTS(text=seg_text, lang=tts_lang, tld=tts_tld, slow=False).save(str(raw_mp3))
    if not raw_mp3.is_file() or raw_mp3.stat().st_size < 512:
        raise RuntimeError(f"gTTS failed to write audio for {speaker}")

    raw_dur, raw_sr = _probe_audio_info(raw_mp3)
    pitch = float(vspec.get("pitch_factor") or 1.0)
    if is_english and abs(pitch - 1.0) > 0.02 and shutil.which("ffmpeg"):
        shaped_wav = out_base.with_suffix(".wav")
        tempo = 1.0 / pitch
        af = f"asetrate={raw_sr * pitch:.1f},aresample={raw_sr},atempo={tempo:.4f}"
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-v", "error",
            "-i", str(raw_mp3), "-af", af, str(shaped_wav),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        if res.returncode == 0 and shaped_wav.is_file():
            dur, _sr = _probe_audio_info(shaped_wav)
            if dur > 0.15:
                return shaped_wav, dur, "gTTS+pitch"

    if raw_dur <= 0.15:
        raise RuntimeError(f"synthesized segment audio for {speaker} has zero duration")
    return raw_mp3, raw_dur, "gTTS"


def _concat_audio_segments(
    piece_paths: list[Path],
    out_mp3: Path,
    pause_gap: float = 0.04,
) -> float:
    if not piece_paths:
        raise RuntimeError("no narration audio segments to concatenate")
    if len(piece_paths) == 1:
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-v", "error",
            "-i", str(piece_paths[0]),
            "-af", "aresample=24000,aformat=channel_layouts=mono",
            "-c:a", "libmp3lame", "-q:a", "2",
            str(out_mp3),
        ]
    else:
        inputs: list[str] = []
        filter_parts: list[str] = []
        concat_labels: list[str] = []
        last_idx = len(piece_paths) - 1
        for i, p in enumerate(piece_paths):
            inputs.extend(["-i", str(p)])
            tail = f",apad=pad_dur={pause_gap:.3f}" if i < last_idx and pause_gap > 0 else ""
            filter_parts.append(f"[{i}:a]aresample=24000,aformat=channel_layouts=mono{tail}[a{i}]")
            concat_labels.append(f"[a{i}]")
        filter_graph = ";".join(filter_parts) + f";{''.join(concat_labels)}concat=n={len(piece_paths)}:v=0:a=1[out]"
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-v", "error",
            *inputs,
            "-filter_complex", filter_graph,
            "-map", "[out]",
            "-c:a", "libmp3lame", "-q:a", "2",
            str(out_mp3),
        ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
    if res.returncode != 0 or not out_mp3.is_file() or out_mp3.stat().st_size < 1024:
        raise RuntimeError(f"audio segment concat failed: {(res.stderr or '')[:240]}")
    dur, _sr = _probe_audio_info(out_mp3)
    return dur


def synthesize_narration_and_captions(
    text: str,
    voice_name: str,
    voice_rate: float,
    language: str,
    out_mp3: Path,
    words_per_cue: int = 3,
    segments_out: Optional[list[dict[str, Any]]] = None,
) -> tuple[float, list[dict[str, Any]], str]:
    """Synthesizes multi-voice character dialogue + timed speaker-tagged caption cues."""
    del voice_name  # Speaker cast comes from HERO_VOICES
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    work_audio = out_mp3.parent / "voice_parts"
    work_audio.mkdir(parents=True, exist_ok=True)

    segments = parse_dialogue_segments(text)
    if not segments:
        raise RuntimeError("no speakable segments found in script")

    kokoro_engine = _load_kokoro_engine() if str(language).lower().startswith("en") else None
    state = {"edge_blocked": False}
    pause_gap = 0.04

    piece_paths: list[Path] = []
    piece_durations: list[float] = []
    backends_used: list[str] = []
    speakers_used: list[str] = []

    for idx, seg in enumerate(segments):
        seg_path, seg_dur, backend = _synthesize_segment_audio(
            seg["text"],
            seg["speaker"],
            voice_rate,
            language,
            work_audio / f"part_{idx:03d}_{seg['speaker']}",
            kokoro_engine=kokoro_engine,
            state=state,
        )
        piece_paths.append(seg_path)
        piece_durations.append(seg_dur)
        if backend not in backends_used:
            backends_used.append(backend)
        if seg["speaker"] not in speakers_used:
            speakers_used.append(seg["speaker"])

    total_dur = _concat_audio_segments(piece_paths, out_mp3, pause_gap=pause_gap)
    if total_dur <= 0.5:
        raise RuntimeError("concatenated narration audio has zero duration")

    raw_sum = sum(piece_durations) + max(0, len(piece_durations) - 1) * pause_gap
    drift_scale = (total_dur / raw_sum) if raw_sum > 0 else 1.0

    cues: list[dict[str, Any]] = []
    cursor = 0.0
    for seg, seg_dur in zip(segments, piece_durations, strict=True):
        scaled_dur = seg_dur * drift_scale
        step_pause = pause_gap * drift_scale
        turn_start = cursor
        turn_end = cursor + scaled_dur
        if segments_out is not None:
            segments_out.append(
                {
                    "speaker": seg["speaker"],
                    "text": seg["text"],
                    "is_quote": bool(seg.get("is_quote")),
                    "start": turn_start,
                    "end": turn_end,
                    "duration": scaled_dur,
                }
            )
        cues.extend(
            build_proportional_cues(
                seg["text"],
                scaled_dur,
                words_per_cue=words_per_cue,
                start_offset=turn_start,
                speaker=seg["speaker"],
                is_quote=bool(seg.get("is_quote")),
            )
        )
        cursor += scaled_dur + step_pause

    summary = f"{'/'.join(backends_used)} ({len(speakers_used)} voices: {', '.join(speakers_used)})"
    return total_dur, cues, summary


STORYBOOK_PROGRESSIONS: tuple[tuple[tuple[tuple[float, float, float, float], ...], tuple[float, ...]], ...] = (
    (
        (
            (261.63, 329.63, 392.00, 523.25),
            (220.00, 261.63, 329.63, 392.00),
            (174.61, 220.00, 261.63, 329.63),
            (196.00, 246.94, 293.66, 329.63),
        ),
        (130.81, 110.00, 87.31, 98.00),
    ),
    (
        (
            (174.61, 220.00, 261.63, 349.23),
            (146.83, 174.61, 220.00, 261.63),
            (233.08, 293.66, 349.23, 440.00),
            (261.63, 329.63, 392.00, 440.00),
        ),
        (87.31, 73.42, 116.54, 130.81),
    ),
    (
        (
            (196.00, 246.94, 293.66, 392.00),
            (164.81, 196.00, 246.94, 293.66),
            (261.63, 329.63, 392.00, 493.88),
            (293.66, 369.99, 440.00, 493.88),
        ),
        (98.00, 82.41, 130.81, 146.83),
    ),
)


def _marimba_samples(freq: float, dur: float = 0.52, sr: int = 24000) -> array.array:
    n = max(1, int(dur * sr))
    w = 2.0 * math.pi * freq
    out = array.array("f", [0.0]) * n
    for i in range(n):
        t = i / sr
        env = (1.0 - math.exp(-t / 0.005)) * math.exp(-4.8 * t)
        out[i] = env * (
            0.68 * math.sin(w * t)
            + 0.22 * math.sin(2.0 * w * t) * math.exp(-7.0 * t)
            + 0.10 * math.sin(4.0 * w * t) * math.exp(-18.0 * t)
        )
    return out


def _bass_samples(freq: float, dur: float = 0.72, sr: int = 24000) -> array.array:
    n = max(1, int(dur * sr))
    w = 2.0 * math.pi * freq
    out = array.array("f", [0.0]) * n
    for i in range(n):
        t = i / sr
        env = (1.0 - math.exp(-t / 0.014)) * math.exp(-2.8 * t)
        out[i] = env * (
            0.80 * math.sin(w * t)
            + 0.20 * math.sin(2.0 * w * t) * math.exp(-4.0 * t)
        )
    return out


def _pop_sfx_samples(sr: int = 24000) -> array.array:
    dur = 0.052
    n = max(1, int(dur * sr))
    out = array.array("f", [0.0]) * n
    for i in range(n):
        t = i / sr
        phase = 2.0 * math.pi * (310.0 * t + 0.5 * 280.0 * t * t / dur)
        out[i] = (math.sin(math.pi * t / dur) ** 2) * math.sin(phase)
    return out


def _wood_tap_samples(sr: int = 24000) -> array.array:
    dur = 0.038
    n = max(1, int(dur * sr))
    out = array.array("f", [0.0]) * n
    for i in range(n):
        t = i / sr
        env = (1.0 - math.exp(-t / 0.002)) * math.exp(-75.0 * t)
        out[i] = env * (
            0.65 * math.sin(2.0 * math.pi * 520.0 * t)
            + 0.35 * math.sin(2.0 * math.pi * 830.0 * t)
        )
    return out


def _stamp_audio(dst: array.array, src: array.array, start_idx: int, gain: float) -> None:
    if start_idx >= len(dst):
        return
    offset = max(0, -start_idx)
    dst_start = max(0, start_idx)
    limit = min(len(dst) - dst_start, len(src) - offset)
    for j in range(limit):
        dst[dst_start + j] += src[offset + j] * gain


def _apply_ducking_and_fades(
    buf: array.array,
    turns: list[dict[str, Any]],
    bgm_gain: float,
    sr: int,
) -> None:
    total_n = len(buf)
    hop = 480
    n_bins = (total_n + hop - 1) // hop + 1
    env_bins = [1.0] * n_bins
    for turn in turns:
        ts = max(0.0, float(turn.get("start") or 0.0) - 0.04)
        te = float(turn.get("end") or ts) + 0.04
        b0 = max(0, int(ts * sr // hop))
        b1 = min(n_bins - 1, int(te * sr // hop))
        for b in range(b0, b1 + 1):
            env_bins[b] = 0.55

    for _ in range(2):
        env_bins = [
            0.25 * env_bins[max(0, b - 1)] + 0.50 * env_bins[b] + 0.25 * env_bins[min(n_bins - 1, b + 1)]
            for b in range(n_bins)
        ]

    for b in range(n_bins - 1):
        i0 = b * hop
        if i0 >= total_n:
            break
        i1 = min(total_n, i0 + hop)
        g0 = bgm_gain * env_bins[b]
        dg = (bgm_gain * env_bins[b + 1] - g0) / hop
        for j in range(i1 - i0):
            buf[i0 + j] *= g0 + dg * j

    fade_in_n = min(total_n // 2, int(0.20 * sr))
    for i in range(fade_in_n):
        buf[i] *= i / fade_in_n
    fade_out_n = min(total_n // 2, int(0.55 * sr))
    for j in range(fade_out_n):
        buf[total_n - 1 - j] *= j / fade_out_n


def synthesize_storybook_soundtrack(
    out_wav: Path,
    total_duration: float,
    *,
    kind: str = "short",
    shots: Optional[list[dict[str, Any]]] = None,
    turns: Optional[list[dict[str, Any]]] = None,
    seed_text: str = "Menderwood",
    bgm_volume: float = 0.14,
) -> Path:
    """Synthesizes Content-ID-safe woodland marimba BGM (ducked under speech) and cartoon SFX."""
    out_wav = Path(out_wav)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    sr = 24000
    dur = max(0.25, float(total_duration))
    total_n = max(1, int(round(dur * sr)))
    bgm_buf = array.array("f", [0.0]) * total_n

    note_cache: dict[tuple[str, int, int], array.array] = {}

    def _cached_marimba(freq: float, note_dur: float) -> array.array:
        key = ("m", int(round(freq * 100)), int(round(note_dur * 100)))
        if key not in note_cache:
            note_cache[key] = _marimba_samples(freq, note_dur, sr)
        return note_cache[key]

    def _cached_bass(freq: float, note_dur: float) -> array.array:
        key = ("b", int(round(freq * 100)), int(round(note_dur * 100)))
        if key not in note_cache:
            note_cache[key] = _bass_samples(freq, note_dur, sr)
        return note_cache[key]

    prog_idx = hashlib.sha256(seed_text.encode("utf-8")).digest()[0] % len(STORYBOOK_PROGRESSIONS)
    chords, bass_line = STORYBOOK_PROGRESSIONS[prog_idx]
    bpm = 112.0 if kind == "short" else 96.0
    step_sec = 60.0 / bpm / 2.0
    pattern = (0, 2, 1, 3, 2, -1, 1, 2)

    max_steps = int(dur / step_sec) + 1
    for step_idx in range(max_steps):
        bar_idx = (step_idx // 8) % len(chords)
        in_bar = step_idx % 8
        start_idx = int(round(step_idx * step_sec * sr))
        slot = pattern[in_bar]
        if slot >= 0:
            gain = 0.60 if in_bar % 2 == 0 else 0.48
            _stamp_audio(bgm_buf, _cached_marimba(chords[bar_idx][slot], 0.52), start_idx, gain)
        if in_bar in (0, 4):
            _stamp_audio(bgm_buf, _cached_bass(bass_line[bar_idx], 0.72), start_idx, 0.48)

    bgm_gain = max(0.06, min(0.28, float(bgm_volume)))
    _apply_ducking_and_fades(bgm_buf, list(turns or ()), bgm_gain=bgm_gain, sr=sr)

    # Opening 3-note kalimba sparkle chime
    for idx, t_mark in enumerate((0.03, 0.085, 0.14)):
        if t_mark < dur - 0.15:
            _stamp_audio(bgm_buf, _cached_marimba(chords[0][idx] * 2.0, 0.35), int(round(t_mark * sr)), 0.15)

    # Subtle cartoon pop / wood-tap shot-cut accents
    pop_buf = _pop_sfx_samples(sr)
    wood_buf = _wood_tap_samples(sr)
    shot_list = list(shots or ())
    cut_t = 0.0
    cta_start: Optional[float] = None
    for idx, sh in enumerate(shot_list):
        if cta_start is None and sh.get("role") == "cta":
            cta_start = cut_t
        if idx >= len(shot_list) - 1:
            continue
        cut_t += float(sh.get("duration") or 0.0)
        if cut_t <= 0.15 or cut_t >= dur - 0.35:
            continue
        nxt_speaker = str(shot_list[idx + 1].get("speaker") or "")
        cur_speaker = str(sh.get("speaker") or "")
        if kind == "short" or nxt_speaker != cur_speaker or idx % 2 == 0:
            sfx_buf = pop_buf if idx % 2 == 0 else wood_buf
            sfx_gain = 0.14 if kind == "short" else 0.10
            _stamp_audio(bgm_buf, sfx_buf, int(round(cut_t * sr)), sfx_gain)

    # Closing 2-note resolution chime at CTA start
    end_t = cta_start if cta_start is not None else max(0.20, dur - 0.65)
    if dur - end_t >= 0.25:
        _stamp_audio(bgm_buf, _cached_marimba(chords[0][2] * 2.0, 0.38), int(round(end_t * sr)), 0.13)
        _stamp_audio(bgm_buf, _cached_marimba(chords[0][3] * 2.0, 0.45), int(round((end_t + 0.09) * sr)), 0.13)

    pcm = array.array("h", (int(round(max(-0.92, min(0.92, s)) * 32767.0)) for s in bgm_buf))
    if sys.byteorder != "little":
        pcm.byteswap()
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return out_wav


def _format_srt_time(seconds: float) -> str:
    ms_total = int(round(max(0.0, float(seconds)) * 1000))
    h, rem = divmod(ms_total, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt_captions(segments: list[dict[str, Any]], srt_path: Path) -> Optional[Path]:
    """Writes YouTube-ready SRT captions (hero name prefix on dialogue lines) for search/accessibility."""
    blocks: list[str] = []
    for seg in segments:
        text = re.sub(r"\s+", " ", str(seg.get("text") or "")).strip()
        start = float(seg.get("start") or 0.0)
        end = float(seg.get("end") or 0.0)
        if not text or end <= start:
            continue
        speaker = str(seg.get("speaker") or "")
        if seg.get("is_quote") and speaker in HERO_VOICES:
            text = f"{speaker.capitalize()}: {text}"
        blocks.append(f"{len(blocks) + 1}\n{_format_srt_time(start)} --> {_format_srt_time(end)}\n{text}\n")
    if not blocks:
        return None
    srt_path = Path(srt_path)
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text("\n".join(blocks), encoding="utf-8")
    return srt_path


def _format_ass_time(seconds: float) -> str:
    sec = max(0.0, float(seconds))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    cs = int(round((sec - math.floor(sec)) * 100))
    if cs >= 100:
        s += 1
        cs = 0
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _ass_color(hex_rgb: str, fallback: str = "&H00FFFFFF") -> str:
    clean = str(hex_rgb or "").strip().lstrip("#")
    if len(clean) == 6 and all(ch in "0123456789abcdefABCDEF" for ch in clean):
        rr, gg, bb = clean[0:2], clean[2:4], clean[4:6]
        return f"&H00{bb.upper()}{gg.upper()}{rr.upper()}"
    return fallback


def write_ass_subtitles(
    cues: list[dict[str, Any]],
    ass_path: Path,
    kind: str,
    theme: Any,
    font_family: str = "Anton",
) -> Path:
    """Writes animated speaker-colored `.ass` subtitles + top SpeakerTag badge."""
    ass_path.parent.mkdir(parents=True, exist_ok=True)
    play_w, play_h = (1080, 1920) if kind == "short" else (1920, 1080)
    fontsize = 72 if kind == "short" else 56
    outline = 5 if kind == "short" else 4
    margin_v = 470 if kind == "short" else 88
    margin_lr = 95 if kind == "short" else 110
    tag_size = 50 if kind == "short" else 36
    tag_margin_v = 175 if kind == "short" else 44

    primary_col = _ass_color(getattr(theme, "text_fore_color", "#FFFFFF"), "&H00FFFFFF")
    outline_col = _ass_color(getattr(theme, "stroke_color", "#000000"), "&H00000000")

    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {play_w}",
        f"PlayResY: {play_h}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{font_family},{fontsize},{primary_col},&H0000D7FF,{outline_col},&H90000000,"
        f"-1,0,0,0,100,100,0,0,1,{outline},2,2,{margin_lr},{margin_lr},{margin_v},1",
        f"Style: SpeakerTag,{font_family},{tag_size},&H00FFFFFF,&H00000000,{outline_col},&HB0000000,"
        f"-1,0,0,0,100,100,2,0,1,4,2,8,60,60,{tag_margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    badge_spans: list[dict[str, Any]] = []
    for cue in cues:
        start_s = float(cue.get("start") or 0.0)
        end_s = max(start_s + 0.15, float(cue.get("end") or start_s + 0.5))
        raw_text = re.sub(r"\s+", " ", str(cue.get("text") or "")).strip()
        if not raw_text:
            continue
        safe = raw_text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
        if kind == "short":
            safe = safe.upper()
        speaker = str(cue.get("speaker") or DEFAULT_HOST_SPEAKER)
        is_quote = bool(cue.get("is_quote", speaker != DEFAULT_HOST_SPEAKER))

        overrides = ""
        if kind == "short":
            overrides += "\\fscx86\\fscy86\\t(0,70,\\fscx108\\fscy108)\\t(70,145,\\fscx100\\fscy100)"
        if is_quote and speaker in HERO_VOICES:
            ass_col = _ass_color(str(HERO_VOICES[speaker]["subtitle_color"]))
            overrides = f"\\c{ass_col}" + overrides
            if badge_spans and badge_spans[-1]["speaker"] == speaker and start_s - badge_spans[-1]["end"] <= 0.35:
                badge_spans[-1]["end"] = max(badge_spans[-1]["end"], end_s)
            else:
                badge_spans.append({"speaker": speaker, "start": start_s, "end": end_s})

        if overrides:
            safe = "{" + overrides + "}" + safe
        lines.append(f"Dialogue: 0,{_format_ass_time(start_s)},{_format_ass_time(end_s)},Default,,0,0,0,,{safe}")

    for span in badge_spans:
        hero_spec = HERO_VOICES[span["speaker"]]
        ass_col = _ass_color(str(hero_spec["subtitle_color"]))
        label = str(hero_spec["label"]).upper()
        badge_txt = f"{{\\c{ass_col}\\fscx86\\fscy86\\t(0,75,\\fscx100\\fscy100)}}{label}"
        lines.append(
            f"Dialogue: 1,{_format_ass_time(span['start'])},{_format_ass_time(span['end'])},"
            f"SpeakerTag,,0,0,0,,{badge_txt}"
        )

    ass_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return ass_path


def _ensure_storybook_font(fonts_dir: Path, font_name: str, fallback_font_path: str) -> str:
    fonts_dir.mkdir(parents=True, exist_ok=True)
    font_urls = {
        "Anton-Regular.ttf": "https://github.com/google/fonts/raw/main/ofl/anton/Anton-Regular.ttf",
        "RussoOne-Regular.ttf": "https://github.com/google/fonts/raw/main/ofl/russoone/RussoOne-Regular.ttf",
    }
    target = fonts_dir / font_name
    if not (target.is_file() and target.stat().st_size > 10_000):
        url = font_urls.get(font_name)
        if url:
            try:
                resp = requests.get(url, timeout=30)
                resp.raise_for_status()
                if len(resp.content) > 10_000:
                    target.write_bytes(resp.content)
            except Exception:
                pass
    if target.is_file() and target.stat().st_size > 10_000:
        if "Anton" in font_name:
            return "Anton"
        if "Russo" in font_name:
            return "Russo One"
    fb = Path(fallback_font_path)
    if fb.is_file():
        shutil.copy2(fb, fonts_dir / fb.name)
    return "DejaVu Sans"


def _allocate_scene_durations(scenes: list[dict[str, Any]], total_duration: float) -> list[float]:
    if not scenes:
        return []
    if len(scenes) == 1:
        return [round(max(2.0, total_duration), 3)]

    durations: list[float] = []
    remaining = max(total_duration, 2.5 * len(scenes))
    clip_indices = [i for i, sc in enumerate(scenes) if sc["kind"] == "clip"]
    clip_dur = min(4.8, max(3.0, remaining / max(4, len(scenes))))
    if clip_indices and len(clip_indices) * clip_dur > remaining * 0.55:
        clip_dur = max(2.8, (remaining * 0.50) / len(clip_indices))

    non_clip_words = sum(sc["words"] for sc in scenes if sc["kind"] != "clip")
    non_clip_budget = max(1.0, remaining - clip_dur * len(clip_indices))

    for sc in scenes:
        if sc["kind"] == "clip":
            durations.append(round(clip_dur, 3))
        else:
            share = sc["words"] / max(1, non_clip_words)
            durations.append(round(max(2.2, non_clip_budget * share), 3))

    drift = round(total_duration - sum(durations), 3)
    if abs(drift) > 0.01:
        adjust_idx = max((i for i in range(len(durations)) if scenes[i]["kind"] != "clip"), default=len(durations) - 1)
        durations[adjust_idx] = round(max(2.0, durations[adjust_idx] + drift), 3)
    return durations


def _render_clip_segment(clip_path: Path, out_mp4: Path, duration: float, width: int, height: int) -> None:
    if width < height:
        # 9:16 portrait: crop 8% wider zoom into foreground 3D characters for punchier Shorts framing
        fg_zoom_w = int(width * 1.08)
        vf = (
            f"split[bg][fg];"
            f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},gblur=sigma=28,eq=brightness=-0.06[b];"
            f"[fg]scale={fg_zoom_w}:-2:flags=lanczos,crop={width}:ih:(iw-ow)/2:0[f];"
            f"[b][f]overlay=(W-w)/2:(H-h)*0.36,fps=30,format=yuv420p,setsar=1"
        )
    else:
        vf = (
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},fps=30,format=yuv420p,setsar=1"
        )
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-v", "error",
        "-stream_loop", "-1", "-i", str(clip_path),
        "-t", f"{duration:.3f}",
        "-vf", vf,
        "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
        str(out_mp4),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
    if res.returncode != 0:
        raise RuntimeError(f"clip segment ffmpeg error: {(res.stderr or '')[:240]}")


def _image_is_wide_in_portrait(image_path: Path, target_w: int, target_h: int) -> bool:
    if target_w >= target_h:
        return False
    try:
        Image = importlib.import_module("PIL.Image")
        with Image.open(image_path) as im:
            iw, ih = im.size
        return iw > ih * 1.25
    except Exception:
        return False


def _render_image_segment(
    image_path: Path,
    out_mp4: Path,
    duration: float,
    width: int,
    height: int,
    motion_idx: int,
) -> None:
    frames = max(12, int(round(duration * 30)))
    up_w, up_h = width * 2, height * 2

    mode = motion_idx % 4
    if mode == 0:
        z_expr = "min(1.02+0.0028*on,1.24)"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "(ih-ih/zoom)*0.35"
    elif mode == 1:
        z_expr = "max(1.24-0.0026*on,1.02)"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "(ih-ih/zoom)*0.35"
    elif mode == 2:
        z_expr = "1.18"
        x_expr = f"(iw-iw/zoom)*(on/{max(1, frames - 1)})"
        y_expr = "(ih-ih/zoom)*0.38"
    else:
        z_expr = "1.18"
        x_expr = f"(iw-iw/zoom)*(1-on/{max(1, frames - 1)})"
        y_expr = "(ih-ih/zoom)*0.38"

    if _image_is_wide_in_portrait(image_path, width, height):
        base_prep = (
            f"split[bg][fg];"
            f"[bg]scale={up_w}:{up_h}:force_original_aspect_ratio=increase,"
            f"crop={up_w}:{up_h},gblur=sigma=40,eq=brightness=-0.06[b];"
            f"[fg]scale={up_w}:-2:flags=lanczos[f];"
            f"[b][f]overlay=(W-w)/2:(H-h)*0.36,setsar=1,"
        )
    else:
        base_prep = (
            f"scale={up_w}:{up_h}:force_original_aspect_ratio=increase,"
            f"crop={up_w}:{up_h},setsar=1,"
        )

    vf = (
        f"{base_prep}"
        f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={frames}:s={width}x{height}:fps=30,"
        "format=yuv420p"
    )
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-v", "error",
        "-loop", "1", "-i", str(image_path),
        "-t", f"{duration:.3f}",
        "-vf", vf,
        "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
        str(out_mp4),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
    if res.returncode != 0:
        raise RuntimeError(f"image segment ffmpeg error: {(res.stderr or '')[:240]}")


def _build_dialogue_synced_shots(
    kind: str,
    script: dict[str, Any],
    turns: list[dict[str, Any]],
    total_duration: float,
) -> list[dict[str, Any]]:
    """Builds rapid visual cuts (max 3.8s in Shorts) synced directly to hero voice turns."""
    clips = list_bundled_clips()
    title = str(script.get("title") or "Menderwood Adventure").strip()
    if not turns:
        scenes = build_storyboard_scenes(kind, script)
        durs = _allocate_scene_durations(scenes, total_duration)
        return [
            {**sc, "speaker": DEFAULT_HOST_SPEAKER, "duration": dur}
            for sc, dur in zip(scenes, durs, strict=True)
        ]

    max_shot_dur = 3.8 if kind == "short" else 5.5
    raw_shots: list[dict[str, Any]] = []
    turn_durs = [float(t.get("duration") or max(1.5, total_duration / max(1, len(turns)))) for t in turns]
    scale = total_duration / max(0.5, sum(turn_durs))

    for t_idx, (turn, td) in enumerate(zip(turns, turn_durs, strict=True)):
        budget = max(0.8, td * scale)
        sub_count = max(1, math.ceil(budget / max_shot_dur)) if budget > max_shot_dur else 1
        sub_dur = budget / sub_count
        speaker = str(turn.get("speaker") or DEFAULT_HOST_SPEAKER)
        words = str(turn.get("text") or "").split()
        chunk_sz = max(1, math.ceil(len(words) / sub_count)) if words else 1
        for s_idx in range(sub_count):
            sub_words = words[s_idx * chunk_sz:(s_idx + 1) * chunk_sz]
            sub_text = " ".join(sub_words) if sub_words else str(turn.get("text") or "")
            role = (
                "hook"
                if (t_idx == 0 and s_idx == 0)
                else ("cta" if (t_idx == len(turns) - 1 and s_idx == sub_count - 1) else "story")
            )
            raw_shots.append(
                {
                    "speaker": speaker,
                    "text": sub_text,
                    "role": role,
                    "duration": round(sub_dur, 3),
                }
            )

    drift = round(total_duration - sum(sh["duration"] for sh in raw_shots), 3)
    if raw_shots and abs(drift) >= 0.001:
        raw_shots[-1]["duration"] = round(max(0.8, raw_shots[-1]["duration"] + drift), 3)

    max_ai = 4 if kind == "short" else 8
    ai_slots: set[int] = set()
    if len(raw_shots) > 2:
        step = max(1, (len(raw_shots) - 2) // max(1, min(max_ai, len(raw_shots) - 2)))
        for idx in range(1, len(raw_shots) - 1, step):
            if len(ai_slots) < max_ai:
                ai_slots.add(idx)

    clip_turn = 0
    group_card = HEROES_DIR / HERO_ASSETS["group"]
    for idx, sh in enumerate(raw_shots):
        speaker = sh["speaker"]
        hero_card = HEROES_DIR / HERO_ASSETS.get(speaker, HERO_ASSETS[DEFAULT_HOST_SPEAKER])
        if not hero_card.is_file():
            hero_card = group_card
        clip_path: Optional[Path] = None

        if sh["role"] == "hook" and clips:
            sh_kind = "clip"
            clip_path = choose_clip_for_text(f"{title} {sh['text']}", clips, index=clip_turn)
            clip_turn += 1
        elif sh["role"] == "cta":
            sh_kind = "hero_card"
            hero_card = group_card if group_card.is_file() else hero_card
        elif idx in ai_slots:
            sh_kind = "ai_scene"
        else:
            sh_kind = "hero_card"

        sh["index"] = idx
        sh["kind"] = sh_kind
        sh["prompt"] = build_scene_prompt(f"{speaker}: {sh['text']}", title=title)
        sh["clip_path"] = clip_path
        sh["fallback_asset"] = hero_card
    return raw_shots


def render_storybook_video(
    cfg: Any,
    kind: str,
    script: dict[str, Any],
    theme: Any,
    language: str = "en",
) -> Path:
    """Renders a dynamic Menderwood cartoon Short / episode with 4-voice synced rapid cuts."""
    import pipeline

    started = time.time()
    width, height = (1080, 1920) if kind == "short" else (1920, 1080)
    work_dir = cfg.output_dir / f"storybook_{kind}_{uuid.uuid4().hex[:8]}"
    work_dir.mkdir(parents=True, exist_ok=True)
    fonts_dir = work_dir / "fonts"
    segs_dir = work_dir / "segments"
    segs_dir.mkdir(parents=True, exist_ok=True)

    spoken_text = pipeline.full_script_text(kind, script)
    audio_path = work_dir / "narration.mp3"
    words_per_cue = 2 if kind == "short" else 7
    turns: list[dict[str, Any]] = []
    audio_dur, cues, tts_backend = synthesize_narration_and_captions(
        spoken_text,
        theme.voice_name,
        theme.voice_rate,
        language,
        audio_path,
        words_per_cue=words_per_cue,
        segments_out=turns,
    )

    total_video_dur = audio_dur + 0.20
    shots = _build_dialogue_synced_shots(kind, script, turns, total_video_dur)
    if not shots:
        raise pipeline.RenderError("no story shots built for script")
    print(f"  storybook tts ({kind}): {tts_backend}, audio={audio_dur:.1f}s, shots={len(shots)}")

    shared_fonts = cfg.output_dir / "fonts"
    font_family = _ensure_storybook_font(shared_fonts, theme.font_name, cfg.fallback_font_path)
    if shared_fonts.is_dir():
        shutil.copytree(shared_fonts, fonts_dir, dirs_exist_ok=True)
    else:
        fonts_dir.mkdir(parents=True, exist_ok=True)
    ass_path = work_dir / "captions.ass"
    write_ass_subtitles(cues, ass_path, kind, theme, font_family=font_family)
    write_srt_captions(turns or cues, work_dir / "captions.srt")

    hf_token = getattr(cfg, "hf_token", "") or os.getenv("HF_TOKEN", "")
    poll_key = getattr(cfg, "pollinations_api_key", "") or os.getenv("POLLINATIONS_API_KEY", "")

    all_clips = list_bundled_clips()
    used_clips: set[str] = {
        Path(sh["clip_path"]).name
        for sh in shots
        if sh["kind"] == "clip" and sh["clip_path"]
    }

    ai_backend_state: dict[str, bool] = {}
    last_clip_name = ""
    segment_paths: list[Path] = []
    ai_ok_count = 0
    library_count = 0
    used_library: set[str] = set()
    thumb_source: Optional[Path] = None
    allow_ai_scenes = os.getenv("ENABLE_AI_SCENES", "0").strip().lower() in {"1", "true", "yes", "on"}
    for idx, sh in enumerate(shots):
        seg_dur = float(sh["duration"])
        seg_mp4 = segs_dir / f"seg_{idx:02d}.mp4"
        if sh["kind"] == "clip" and sh["clip_path"] and Path(sh["clip_path"]).is_file():
            clip_file = Path(sh["clip_path"])
            _render_clip_segment(clip_file, seg_mp4, seg_dur, width, height)
            last_clip_name = clip_file.name
            print(f"  shot {idx + 1}/{len(shots)} [3D CLIP] {clip_file.name} ({seg_dur:.1f}s)")
        else:
            img_path = work_dir / f"scene_{idx:02d}.jpg"
            used_ai = False
            if allow_ai_scenes and sh["kind"] == "ai_scene":
                used_ai = generate_scene_image(
                    sh["prompt"],
                    img_path,
                    width,
                    height,
                    hf_token=hf_token,
                    pollinations_key=poll_key,
                    backend_state=ai_backend_state,
                )
            if used_ai:
                ai_ok_count += 1
                store_scene_in_library(img_path, str(sh["speaker"]), width, height)
                if thumb_source is None:
                    thumb_source = img_path
                print(f"  shot {idx + 1}/{len(shots)} [AI 3D:{sh['speaker']}] ({seg_dur:.1f}s)")
                _render_image_segment(img_path, seg_mp4, seg_dur, width, height, motion_idx=idx)
            else:
                unused = [c for c in all_clips if c.name not in used_clips]
                lib_scene: Optional[Path] = None
                if allow_ai_scenes and sh["role"] != "cta" and not (unused and idx % 2 == 0 and seg_dur <= 5.5):
                    lib_scene = pick_library_scene(str(sh["speaker"]), width, height, used_library, seed=idx)
                if lib_scene is not None:
                    shutil.copy2(lib_scene, img_path)
                    library_count += 1
                    if thumb_source is None:
                        thumb_source = img_path
                    print(f"  shot {idx + 1}/{len(shots)} [AI LIBRARY:{sh['speaker']}] {lib_scene.name} ({seg_dur:.1f}s)")
                    _render_image_segment(img_path, seg_mp4, seg_dur, width, height, motion_idx=idx)
                elif sh["role"] != "cta" and unused and idx % 2 == 0 and seg_dur <= 5.5:
                    alt_clip = choose_clip_for_text(sh["text"], unused, index=idx) or unused[0]
                    used_clips.add(alt_clip.name)
                    _render_clip_segment(alt_clip, seg_mp4, seg_dur, width, height)
                    last_clip_name = alt_clip.name
                    print(f"  shot {idx + 1}/{len(shots)} [3D CLIP] {alt_clip.name} ({seg_dur:.1f}s)")
                elif (
                    kind == "long"
                    and sh["role"] != "cta"
                    and all_clips
                    and idx % 6 == 0
                    and seg_dur <= 5.5
                ):
                    recycle_pool = [c for c in all_clips if c.name != last_clip_name] or all_clips
                    alt_clip = choose_clip_for_text(sh["text"], recycle_pool, index=idx) or recycle_pool[0]
                    _render_clip_segment(alt_clip, seg_mp4, seg_dur, width, height)
                    last_clip_name = alt_clip.name
                    print(f"  shot {idx + 1}/{len(shots)} [3D CLIP] {alt_clip.name} ({seg_dur:.1f}s)")
                elif sh["role"] == "cta" and (CLIPS_DIR / "clip_05.mp4").is_file() and "clip_05.mp4" not in used_clips:
                    end_clip = CLIPS_DIR / "clip_05.mp4"
                    used_clips.add(end_clip.name)
                    _render_clip_segment(end_clip, seg_mp4, seg_dur, width, height)
                    last_clip_name = end_clip.name
                    print(f"  shot {idx + 1}/{len(shots)} [3D CLIP] {end_clip.name} ({seg_dur:.1f}s)")
                else:
                    fb_asset = Path(sh["fallback_asset"])
                    if not fb_asset.is_file():
                        raise pipeline.RenderError(f"missing canonical hero fallback asset: {fb_asset}")
                    shutil.copy2(fb_asset, img_path)
                    print(f"  shot {idx + 1}/{len(shots)} [HERO ART:{sh['speaker']}] {fb_asset.name} ({seg_dur:.1f}s)")
                    _render_image_segment(img_path, seg_mp4, seg_dur, width, height, motion_idx=idx)
        segment_paths.append(seg_mp4)

    # Cover source for the YouTube thumbnail: first AI/library scene, else canonical group art.
    group_art = HEROES_DIR / HERO_ASSETS["group"]
    cover_src = thumb_source if thumb_source is not None and thumb_source.is_file() else group_art
    if cover_src.is_file():
        shutil.copy2(cover_src, work_dir / "thumb_source.jpg")

    concat_list = work_dir / "concat.txt"
    concat_list.write_text(
        "\n".join(f"file 'segments/{p.name}'" for p in segment_paths) + "\n",
        encoding="utf-8",
    )
    out_mp4 = work_dir / f"final_{kind}.mp4"

    raw_bgm_vol = getattr(theme, "bgm_volume", 0.14)
    bgm_vol = 0.14 if raw_bgm_vol is None else float(raw_bgm_vol)
    bgm_enabled = str(getattr(theme, "bgm_type", "storybook") or "").lower() != "off" and bgm_vol > 0.0
    soundtrack_path: Optional[Path] = None
    if bgm_enabled:
        soundtrack_path = synthesize_storybook_soundtrack(
            work_dir / "soundtrack.wav",
            total_video_dur,
            kind=kind,
            shots=shots,
            turns=turns,
            seed_text=str(script.get("title") or "Menderwood"),
            bgm_volume=bgm_vol,
        )

    sub_filter = "ass=captions.ass:fontsdir=fonts" if getattr(theme, "subtitle_enabled", True) else "null"
    if soundtrack_path and soundtrack_path.is_file() and soundtrack_path.stat().st_size > 0:
        v_chain = "[0:v]ass=captions.ass:fontsdir=fonts[vout]" if getattr(theme, "subtitle_enabled", True) else "[0:v]null[vout]"
        a_chain = (
            "[1:a]aresample=24000,volume=0.96[voice];"
            "[2:a]aresample=24000[bgm];"
            "[voice][bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            "alimiter=limit=0.97[aout]"
        )
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-v", "error",
            "-f", "concat", "-safe", "0", "-i", "concat.txt",
            "-i", "narration.mp3",
            "-i", soundtrack_path.name,
            "-filter_complex", f"{v_chain};{a_chain}",
            "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-t", f"{total_video_dur:.3f}",
            "-movflags", "+faststart",
            f"final_{kind}.mp4",
        ]
    else:
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-v", "error",
            "-f", "concat", "-safe", "0", "-i", "concat.txt",
            "-i", "narration.mp3",
            "-vf", sub_filter,
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-t", f"{total_video_dur:.3f}",
            "-movflags", "+faststart",
            f"final_{kind}.mp4",
        ]
    res = subprocess.run(cmd, cwd=str(work_dir), capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
    if res.returncode != 0 or not out_mp4.is_file():
        raise pipeline.RenderError(f"storybook final assembly failed: {(res.stderr or '')[:350]}")

    info = pipeline.verify_video(out_mp4, kind, cfg)
    pipeline.qa_render(out_mp4, float(info.get("duration") or total_video_dur) if info else total_video_dur, kind)
    print(
        f"  storybook render complete in {time.time() - started:.0f}s "
        f"(ai_scenes={ai_ok_count}, library_scenes={library_count}, shots={len(shots)}, "
        f"size={out_mp4.stat().st_size / 1_048_576:.1f} MB)"
    )
    return out_mp4
