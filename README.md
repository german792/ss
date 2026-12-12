# 💡 Light AI — Discord Video Generation Bot

Discord-бот для генерации AI-видео через YesAnd Studio с поддержкой всех типов референсов (изображения, видео, аудио, первый/последний кадр) и автоматическим наложением анимированного ватермарка **Light AI** с плавным появлением и исчезновением в разных углах кадра.

## Возможности

- **Slash-команда `/video`** — генерация видео с выбором модели (`Seedance 2.5`, `Seedance 2.5 Flash`, `Seedance 2.0`, `Kling 4.0`, `Wan 3.0 Prime`, `MiniMax H3 Max`, `Gemini Omni Flash 1.2`), соотношения сторон, длительности, разрешения, звука и режима референсов.
- **Все референсы** — прикрепляйте до 4 файлов (`ref1`–`ref4`) в `/video` или до 10 файлов сразу через `!video <промт>` — бот сам определяет тип каждого файла (изображение, видео, аудио) и загружает их в генерацию.
- **Анимированный ватермарк Light AI** — `assets/Light_AI_watermark_v2.webm` (VP9 с альфа-каналом) плавно появляется в одном углу, загорается, исчезает и появляется в следующем углу (левый верх → правый низ → правый верх → левый низ).
- **Авто-обновление сессии** — Supabase `refresh_token` обновляется автоматически и сохраняется в `.yesand_session.json`.
- **Команды `/models` и `/credits`** — просмотр доступных моделей и баланса кредитов.

## Быстрый запуск

1. **Установите зависимости** (Python 3.10+ и `ffmpeg` в PATH):
   ```powershell
   pip install -r requirements.txt
   ```

2. **Создайте Discord-бота**:
   - Перейдите на [Discord Developer Portal](https://discord.com/developers/applications) → **New Application** → назовите **Light AI**.
   - В разделе **Bot** скопируйте токен (**Reset Token**) и включите **Message Content Intent** (нужен для команды `!video` с множеством вложений).
   - В разделе **OAuth2 → URL Generator** выберите scopes: `bot`, `applications.commands`, и права: `Send Messages`, `Attach Files`, `Embed Links`, `Read Message History`. Перейдите по ссылке и пригласите бота на сервер.

3. **Укажите токен в `.env`**:
   Откройте `.env` и замените `DISCORD_BOT_TOKEN=YOUR_DISCORD_BOT_TOKEN_HERE` на ваш токен бота.

4. **Запустите бота**:
   ```powershell
   python bot.py
   ```

## Настройка ватермарка (`.env`)

- `WATERMARK_SCALE=0.16` — размер ватермарка относительно меньшей стороны видео.
- `WATERMARK_INTERVAL_SECONDS=3.0` — время показа в одном углу перед сменой угла.
- `WATERMARK_FADE_SECONDS=0.45` — длительность плавного появления и исчезновения.
- `WATERMARK_MARGIN=24` — отступ от краёв видео в пикселях.
