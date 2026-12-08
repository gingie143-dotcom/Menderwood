#!/usr/bin/env python3
"""
Menderwood Cartoon Storybook Video Renderer (3D Animated Clips + AI Story Scenes).
===================================================================================

Builds lively 9:16 Shorts and 16:9 cartoon episodes from:
1. Real 3D Menderwood animated clips (`assets/clips/*.mp4`), used in opening hooks & breaks.
2. Free AI-generated 3D Pixar-style story beat illustrations (Hugging Face `FLUX.1-schnell`
   with optional Pollinations `gen.pollinations.ai`), falling back gracefully to locked
   3D canonical hero art (`assets/heroes/*.jpg`) when image APIs are busy.
3. Smooth `ffmpeg` Ken Burns motion, Edge-TTS / gTTS voiceover, and crisp `.ass` subtitles.
"""

from __future__ import annotations

import asyncio
import importlib
import io
import math
import os
import re
import shutil
import subprocess
import time
import uuid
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
    matched = [name for name in ("spark", "bruno", "bonnie", "ollie") if re.search(rf"\b{name}\b", low)]
    if matched:
        return matched
    ru_map = (
        ("spark", ("спарк", "ёжик", "ежик")),
        ("bruno", ("бруно", "бобр")),
        ("bonnie", ("бонни", "панд")),
        ("ollie", ("оли", "сов")),
    )
    for key, roots in ru_map:
        if any(root in low for root in roots):
            matched.append(key)
    return matched


def choose_hero_fallback(text: str, seed: int = 0) -> Path:
    heroes = _match_hero_key(text)
    if len(heroes) == 1:
        candidate = HEROES_DIR / HERO_ASSETS[heroes[0]]
        if candidate.is_file():
            return candidate
    group_card = HEROES_DIR / HERO_ASSETS["group"]
    if group_card.is_file():
        return group_card
    options = sorted(HEROES_DIR.glob("*.jpg"))
    if options:
        return options[seed % len(options)]
    return HEROES_DIR / HERO_ASSETS["group"]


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
    heroes = _match_hero_key(f"{beat_text} {title}")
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
        fallback_asset = choose_hero_fallback(f"{title} {text}", seed=idx)
        clip_path: Optional[Path] = None
        if role == "hook" and clips:
            scene_kind = "clip"
            clip_path = choose_clip_for_text(f"{title} {text}", clips, index=clip_turn)
            clip_turn += 1
        elif role == "cta":
            scene_kind = "hero_card"
            fallback_asset = HEROES_DIR / HERO_ASSETS["group"] if (HEROES_DIR / HERO_ASSETS["group"]).is_file() else fallback_asset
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
        result = future.result(timeout=55)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    img_file = result[0] if isinstance(result, (tuple, list)) and result else result
    if isinstance(img_file, dict):
        img_file = img_file.get("path") or img_file.get("url")
    if isinstance(img_file, str) and Path(img_file).is_file():
        return _save_normalized_image(Path(img_file), out_path)
    return False


def _generate_via_pollinations(prompt: str, out_path: Path, width: int, height: int, api_key: str) -> bool:
    if not api_key:
        return False
    url = f"https://gen.pollinations.ai/image/{quote(prompt, safe='')}"
    headers = {"Authorization": f"Bearer {api_key}"}
    params = {
        "model": "flux",
        "width": 768 if width < height else 1344,
        "height": 1344 if width < height else 768,
        "nologo": "true",
        "seed": str(abs(hash(prompt)) % 100000),
    }
    resp = requests.get(url, headers=headers, params=params, timeout=60)
    resp.raise_for_status()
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
) -> bool:
    """Generates a 3D cartoon story scene using free AI backends, returning False on fallback."""
    try:
        if _generate_via_hf_flux(prompt, out_path, width, height, hf_token=hf_token):
            return True
    except (FutureTimeout, Exception) as exc:
        print(f"    warning: HF FLUX scene fallback ({type(exc).__name__})")

    if pollinations_key:
        try:
            if _generate_via_pollinations(prompt, out_path, width, height, pollinations_key):
                return True
        except Exception as exc:
            print(f"    warning: Pollinations scene fallback ({type(exc).__name__})")

    return False


def _probe_audio_duration(path: Path) -> float:
    if not shutil.which("ffprobe"):
        return 0.0
    res = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
    )
    try:
        return max(0.0, float((res.stdout or "0").strip()))
    except ValueError:
        return 0.0


def _group_word_cues(word_events: list[dict[str, Any]], max_words: int = 3) -> list[dict[str, Any]]:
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
                }
            )
            buf = []
    if buf:
        cues.append(
            {
                "start": float(buf[0]["start"]),
                "end": max(float(buf[-1]["end"]), float(buf[0]["start"]) + 0.25),
                "text": " ".join(str(x["text"]).strip() for x in buf if str(x["text"]).strip()),
            }
        )
    return cues


def build_proportional_cues(text: str, duration: float, words_per_cue: int = 3) -> list[dict[str, Any]]:
    """Splits text evenly across total audio duration into readable caption chunks."""
    words = [w for w in re.split(r"\s+", str(text or "").strip()) if w]
    if not words or duration <= 0.2:
        return []
    usable_start = 0.08
    usable_dur = max(0.5, duration - 0.18)
    total_chars = sum(max(2, len(w)) for w in words)

    word_events: list[dict[str, Any]] = []
    cursor = usable_start
    for word in words:
        piece_dur = usable_dur * (max(2, len(word)) / total_chars)
        word_events.append({"start": cursor, "end": cursor + piece_dur, "text": word})
        cursor += piece_dur
    return _group_word_cues(word_events, max_words=words_per_cue)


async def _edge_tts_stream(text: str, voice_name: str, rate_pct: str, out_mp3: Path) -> list[dict[str, Any]]:
    edge_tts = importlib.import_module("edge_tts")
    try:
        communicate = edge_tts.Communicate(text, voice_name, rate=rate_pct, boundary="WordBoundary")
    except TypeError:
        communicate = edge_tts.Communicate(text, voice_name, rate=rate_pct)

    word_events: list[dict[str, Any]] = []
    with open(out_mp3, "wb") as handle:
        async for chunk in communicate.stream():
            ctype = chunk.get("type")
            if ctype == "audio" and chunk.get("data"):
                handle.write(chunk["data"])
            elif ctype in {"WordBoundary", "SentenceBoundary"}:
                offset_s = float(chunk.get("offset") or 0) / 10_000_000.0
                dur_s = max(0.12, float(chunk.get("duration") or 0) / 10_000_000.0)
                piece = str(chunk.get("text") or "").strip()
                if piece:
                    word_events.append({"start": offset_s, "end": offset_s + dur_s, "text": piece})
    return word_events


def synthesize_narration_and_captions(
    text: str,
    voice_name: str,
    voice_rate: float,
    language: str,
    out_mp3: Path,
    words_per_cue: int = 3,
) -> tuple[float, list[dict[str, Any]], str]:
    """Synthesizes speech via Edge-TTS (with automatic gTTS fallback) + timed caption cues."""
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    pct = round((float(voice_rate or 1.0) - 1.0) * 100)
    rate_str = f"{pct:+d}%"
    fallback_voice = "en-US-AriaNeural" if voice_name == "en-US-AndrewNeural" else "en-US-AndrewNeural"
    if language == "ru":
        fallback_voice = "ru-RU-DmitryNeural" if voice_name != "ru-RU-DmitryNeural" else "ru-RU-SvetlanaNeural"

    for candidate_voice in (voice_name, fallback_voice):
        try:
            events = asyncio.run(_edge_tts_stream(text, candidate_voice, rate_str, out_mp3))
            if out_mp3.is_file() and out_mp3.stat().st_size >= 1024:
                duration = _probe_audio_duration(out_mp3)
                if duration > 0.5:
                    cues = _group_word_cues(events, max_words=words_per_cue)
                    if not cues:
                        cues = build_proportional_cues(text, duration, words_per_cue=words_per_cue)
                    return duration, cues, f"edge-tts ({candidate_voice})"
        except Exception as exc:
            print(f"    warning: Edge-TTS ({candidate_voice}) failed ({type(exc).__name__})")

    gtts_mod = importlib.import_module("gtts")
    tts_lang = "en" if str(language).lower().startswith("en") else "ru"
    gtts_mod.gTTS(text=text, lang=tts_lang, slow=False).save(str(out_mp3))
    if not out_mp3.is_file() or out_mp3.stat().st_size < 1024:
        raise RuntimeError("gTTS failed to write narration audio")
    duration = _probe_audio_duration(out_mp3)
    if duration <= 0.5:
        raise RuntimeError("synthesized narration audio has zero duration")
    cues = build_proportional_cues(text, duration, words_per_cue=words_per_cue)
    return duration, cues, f"gTTS (lang={tts_lang})"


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
    """Writes styled `.ass` subtitles safe for Shorts (9:16) and Long (16:9)."""
    ass_path.parent.mkdir(parents=True, exist_ok=True)
    play_w, play_h = (1080, 1920) if kind == "short" else (1920, 1080)
    fontsize = 70 if kind == "short" else 56
    outline = 5 if kind == "short" else 4
    margin_v = 470 if kind == "short" else 88
    margin_lr = 95 if kind == "short" else 110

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
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for idx, cue in enumerate(cues):
        start_s = float(cue.get("start") or 0.0)
        end_s = max(start_s + 0.15, float(cue.get("end") or start_s + 0.5))
        raw_text = re.sub(r"\s+", " ", str(cue.get("text") or "")).strip()
        if not raw_text:
            continue
        safe = raw_text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
        if kind == "short":
            safe = safe.upper()
            # Alternate bright white and warm gold on short bursts for visual pop
            if idx % 2 == 1:
                safe = "{\\c&H003CEBFF&}" + safe
        lines.append(f"Dialogue: 0,{_format_ass_time(start_s)},{_format_ass_time(end_s)},Default,,0,0,0,,{safe}")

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
        # 9:16 Short: full 1080px-wide 3D clip layered cleanly on living blurred 9:16 fill so no hero is cropped off
        vf = (
            f"split[bg][fg];"
            f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},gblur=sigma=28,eq=brightness=-0.06[b];"
            f"[fg]scale={width}:-2:flags=lanczos[f];"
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
    frames = max(30, int(round(duration * 30)))
    up_w, up_h = width * 2, height * 2

    # Four gentle Ken Burns paths on pre-upscaled 2x frame for zero integer-rounding jitter
    mode = motion_idx % 4
    if mode == 0:
        z_expr = "min(zoom+0.0011,1.14)"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    elif mode == 1:
        z_expr = "max(1.14-0.0011*on,1.0)"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    elif mode == 2:
        z_expr = "1.12"
        x_expr = f"(iw-iw/zoom)*(on/{max(1, frames - 1)})"
        y_expr = "ih/2-(ih/zoom/2)"
    else:
        z_expr = "1.12"
        x_expr = f"(iw-iw/zoom)*(1-on/{max(1, frames - 1)})"
        y_expr = "ih/2-(ih/zoom/2)"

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


def render_storybook_video(
    cfg: Any,
    kind: str,
    script: dict[str, Any],
    theme: Any,
    language: str = "en",
) -> Path:
    """Renders a complete Menderwood cartoon episode / Short from 3D clips, AI scenes & canon art."""
    import pipeline

    started = time.time()
    width, height = (1080, 1920) if kind == "short" else (1920, 1080)
    work_dir = cfg.output_dir / f"storybook_{kind}_{uuid.uuid4().hex[:8]}"
    work_dir.mkdir(parents=True, exist_ok=True)
    fonts_dir = work_dir / "fonts"
    segs_dir = work_dir / "segments"
    segs_dir.mkdir(parents=True, exist_ok=True)

    scenes = build_storyboard_scenes(kind, script)
    if not scenes:
        raise pipeline.RenderError("no story scenes built for script")

    spoken_text = pipeline.full_script_text(kind, script)
    audio_path = work_dir / "narration.mp3"
    words_per_cue = 3 if kind == "short" else 7
    audio_dur, cues, tts_backend = synthesize_narration_and_captions(
        spoken_text,
        theme.voice_name,
        theme.voice_rate,
        language,
        audio_path,
        words_per_cue=words_per_cue,
    )
    print(f"  storybook tts ({kind}): {tts_backend}, audio={audio_dur:.1f}s, scenes={len(scenes)}")

    shared_fonts = cfg.output_dir / "fonts"
    font_family = _ensure_storybook_font(shared_fonts, theme.font_name, cfg.fallback_font_path)
    if shared_fonts.is_dir():
        shutil.copytree(shared_fonts, fonts_dir, dirs_exist_ok=True)
    else:
        fonts_dir.mkdir(parents=True, exist_ok=True)
    ass_path = work_dir / "captions.ass"
    write_ass_subtitles(cues, ass_path, kind, theme, font_family=font_family)

    total_video_dur = audio_dur + 0.25
    durations = _allocate_scene_durations(scenes, total_video_dur)

    hf_token = getattr(cfg, "hf_token", "") or os.getenv("HF_TOKEN", "")
    poll_key = getattr(cfg, "pollinations_api_key", "") or os.getenv("POLLINATIONS_API_KEY", "")

    segment_paths: list[Path] = []
    ai_ok_count = 0
    for idx, (sc, seg_dur) in enumerate(zip(scenes, durations, strict=True)):
        seg_mp4 = segs_dir / f"seg_{idx:02d}.mp4"
        if sc["kind"] == "clip" and sc["clip_path"] and Path(sc["clip_path"]).is_file():
            _render_clip_segment(Path(sc["clip_path"]), seg_mp4, seg_dur, width, height)
            print(f"  scene {idx + 1}/{len(scenes)} [3D CLIP] {Path(sc['clip_path']).name} ({seg_dur:.1f}s)")
        else:
            img_path = work_dir / f"scene_{idx:02d}.jpg"
            used_ai = False
            if sc["kind"] == "ai_scene":
                used_ai = generate_scene_image(
                    sc["prompt"],
                    img_path,
                    width,
                    height,
                    hf_token=hf_token,
                    pollinations_key=poll_key,
                )
            if used_ai:
                ai_ok_count += 1
                print(f"  scene {idx + 1}/{len(scenes)} [AI 3D] ({seg_dur:.1f}s)")
            else:
                fb_asset = Path(sc["fallback_asset"])
                if not fb_asset.is_file():
                    raise pipeline.RenderError(f"missing canonical hero fallback asset: {fb_asset}")
                shutil.copy2(fb_asset, img_path)
                print(f"  scene {idx + 1}/{len(scenes)} [CANON ART] {fb_asset.name} ({seg_dur:.1f}s)")
            _render_image_segment(img_path, seg_mp4, seg_dur, width, height, motion_idx=idx)
        segment_paths.append(seg_mp4)

    concat_list = work_dir / "concat.txt"
    concat_list.write_text(
        "\n".join(f"file 'segments/{p.name}'" for p in segment_paths) + "\n",
        encoding="utf-8",
    )
    out_mp4 = work_dir / f"final_{kind}.mp4"

    sub_filter = "ass=captions.ass:fontsdir=fonts" if getattr(theme, "subtitle_enabled", True) else "null"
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
        f"(ai_scenes={ai_ok_count}, size={out_mp4.stat().st_size / 1_048_576:.1f} MB)"
    )
    return out_mp4
