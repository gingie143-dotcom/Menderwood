# Подробная настройка TubeFlow Studio (YouTube Data API v3 + GitHub Actions)

## 1. Подготовка Google Cloud Console и YouTube Data API v3

Чтобы скрипт мог проверять расписание канала и загружать как Shorts, так и длинные видео напрямую без сторонних сервисов:

1. Откройте [Google Cloud Console](https://console.cloud.google.com/) и создайте новый проект (например, `tubeflow-youtube`).
2. Перейдите в **APIs & Services → Library**, найдите **YouTube Data API v3** и нажмите **Enable**.
3. Перейдите в **APIs & Services → OAuth consent screen**:
   - Выберите тип **External**.
   - Укажите название приложения, email поддержки и разработчика.
   - На шаге **Test users** обязательно добавьте Google-аккаунт, на котором находится ваш YouTube-канал.
4. Перейдите в **APIs & Services → Credentials → Create Credentials → OAuth client ID**:
   - Application type: **Desktop app** (для локальной авторизации через `127.0.0.1` без настройки домена).
   - Скопируйте **Client ID** (`YOUTUBE_CLIENT_ID`) и **Client Secret** (`YOUTUBE_CLIENT_SECRET`).
5. Сохраните их в `.env` (через админ-панель, вкладка 4) и выполните:
   ```bash
   python manage.py auth-youtube
   ```
   (или `python manage.py auth-youtube --manual` на сервере без браузера).
   Команда обменяет одноразовый код на постоянный `YOUTUBE_REFRESH_TOKEN` и запишет его в `.env`.

### Особенность неаудированных проектов Google (важно знать)

По правилам безопасности Google Cloud для непроверенных (unverified) OAuth-приложений все видео, загружаемые через `videos.insert`, принудительно помечаются как `private` до тех пор, пока приложение не пройдёт проверку YouTube API Audit. Если ваш канал работает в таком режиме, вы сможете либо проверять и публиковать готовые видео в YouTube Studio, либо подать заявку на верификацию проекта в Google Cloud Console.

## 2. Квоты YouTube Data API v3

- Загрузка видео (`videos.insert`) использует отдельный суточный лимит загрузок (по умолчанию до 100 вызовов/сутки, но рекомендуется держать `YOUTUBE_DAILY_UPLOAD_CAP=6` для естественного графика и запаса).
- Чтение канала, плейлиста загрузок и списка видео (`channels.list`, `playlistItems.list`, `videos.list`) расходует ~3 единицы из стандартной квоты 10 000 единиц/сутки за весь запуск.

## 3. Прочие ключи

- **Pexels (`PEXELS_API_KEY`):** бесплатный ключ на [pexels.com/api](https://www.pexels.com/api/) для скачивания фоновых видеороликов (вертикальных для Shorts и горизонтальных для длинных видео).
- **Gemini (`GEMINI_API_KEY`, опционально):** бесплатный ключ на [aistudio.google.com](https://aistudio.google.com/) для генерации уникальных сценариев. Без него используется встроенный пул сценариев из `config/content.json`.
- **Telegram (`TELEGRAM_BOT_TOKEN`, `ADMIN_CHAT_ID`, опционально):** для отчётов после боевых запусков.

## 4. Настройка автопостинга 24/7 в GitHub Actions

1. Загрузите проект в ваш репозиторий на GitHub (`git push`).
2. Откройте **Settings → Secrets and variables → Actions → Secrets** и добавьте:
   - `YOUTUBE_CLIENT_ID`
   - `YOUTUBE_CLIENT_SECRET`
   - `YOUTUBE_REFRESH_TOKEN`
   - `PEXELS_API_KEY`
   - `GEMINI_API_KEY` (опционально)
   - `TELEGRAM_BOT_TOKEN` и `ADMIN_CHAT_ID` (опционально)
3. При необходимости переопределите расписание или форматы во вкладке **Variables** (`ENABLE_SHORTS`, `ENABLE_LONG_VIDEOS`, `SHORTS_POST_TIMES`, `LONG_POST_DAYS`, `LONG_POST_TIMES`, `YOUTUBE_PRIVACY`, `TIMEZONE_OFFSET_HOURS` и др.).
4. Перейдите в **Actions → TubeFlow YouTube Autopilot → Run workflow**:
   - Для безопасной проверки облака запустите `mode = dry_run`.
   - Для реального рендера и загрузки выберите `mode = production`, нужный `format` (`all`, `short`, `long`) и введите `PUBLISH` в поле `confirm`.

## 5. Проверка срока активности расписания

GitHub отключает cron-задачи в репозитории после **60 days** без коммитов. В проекте подключён workflow `.github/workflows/keepalive.yml`, который раз в месяц обновляет `.github/keepalive.txt`, поддерживая расписание активным.
