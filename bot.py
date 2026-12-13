"""Light AI — Discord bot for AI video generation with animated corner-switching watermark."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from watermark import apply_watermark
from yesand_client import UploadedMedia, YesAndClient, YesAndError

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("light-ai")

# Configuration from .env
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()
YESAND_AUTH_COOKIE = os.getenv("YESAND_AUTH_COOKIE", "").strip()
YESAND_PROJECT_ID = os.getenv("YESAND_PROJECT_ID", "").strip()
YESAND_SCENE_BASE = os.getenv("YESAND_SCENE_BASE", "https://agent-staging.inspova.ai").strip()
YESAND_CORE_BASE = os.getenv("YESAND_CORE_BASE", "https://core-staging.yesand.ai").strip()
SUPABASE_URL = os.getenv("SUPABASE_URL", "https://evnzrtcnsakcegzccctf.supabase.co").strip()
SUPABASE_ANON_KEY = os.getenv(
    "SUPABASE_ANON_KEY",
    "sb_publishable_lqKPWm-ssuwO8sfP-cL6Lg_KESjbczf",
).strip()
SUPABASE_STORAGE_BUCKET = os.getenv("SUPABASE_STORAGE_BUCKET", "inspova-images").strip()

WATERMARK_PATH = (BASE_DIR / os.getenv("WATERMARK_PATH", "assets/Light_AI_watermark_v4.webm")).resolve()
WATERMARK_SCALE = float(os.getenv("WATERMARK_SCALE", "0.16"))
WATERMARK_INTERVAL = float(os.getenv("WATERMARK_INTERVAL_SECONDS", "3.0"))
WATERMARK_FADE = float(os.getenv("WATERMARK_FADE_SECONDS", "0.45"))
WATERMARK_MARGIN = int(os.getenv("WATERMARK_MARGIN", "24"))

BRAND_COLOR = discord.Color.from_rgb(255, 196, 92)  # Warm lightbulb gold
ERROR_COLOR = discord.Color.from_rgb(235, 87, 87)
SUCCESS_COLOR = discord.Color.from_rgb(102, 217, 142)

MODEL_CHOICES = [
    app_commands.Choice(name="Seedance 2.0 Fast (быстрая, все референсы)", value="seedance-2-0-fast"),
    app_commands.Choice(name="Seedance 2.0 (топ качество)", value="seedance-2-0"),
    app_commands.Choice(name="Wan 3.0 Prime", value="wan-3-0-prime"),
    app_commands.Choice(name="Gemini Omni Flash", value="gemini-omni-flash"),
]

ALLOWED_MODEL_IDS = {c.value for c in MODEL_CHOICES}
DEFAULT_MODEL = "seedance-2-0-fast"

RATIO_CHOICES = [
    app_commands.Choice(name="16:9 (Горизонтальное)", value="16:9"),
    app_commands.Choice(name="9:16 (Вертикальное / Shorts)", value="9:16"),
    app_commands.Choice(name="1:1 (Квадрат)", value="1:1"),
    app_commands.Choice(name="4:3", value="4:3"),
    app_commands.Choice(name="3:4", value="3:4"),
    app_commands.Choice(name="21:9 (Кино)", value="21:9"),
    app_commands.Choice(name="Adaptive (Авто)", value="adaptive"),
]

RESOLUTION_CHOICES = [
    app_commands.Choice(name="720p (Рекомендуется)", value="720p"),
    app_commands.Choice(name="480p (Быстрее)", value="480p"),
    app_commands.Choice(name="1080p (Full HD)", value="1080p"),
]

MODE_CHOICES = [
    app_commands.Choice(name="Референсы (фото / видео / аудио)", value="refs"),
    app_commands.Choice(name="Первый / последний кадр", value="frames"),
]

# Models whose resolution parameter is uppercase or omitted
UPPERCASE_RES_MODELS = {"minimax-h3-max", "wan-3-0-prime"}
NO_RES_MODELS = {"kling-o3-pro", "gemini-omni-1-2-flash", "gemini-omni-flash"}

IMAGE_EXTS = {"png", "jpg", "jpeg", "webp", "gif", "bmp"}
VIDEO_EXTS = {"mp4", "mov", "webm", "mkv", "avi"}
AUDIO_EXTS = {"mp3", "wav", "ogg", "m4a", "flac"}


def detect_media_kind(attachment: discord.Attachment) -> Optional[str]:
    ctype = (attachment.content_type or "").lower()
    if ctype.startswith("image/"):
        return "image"
    if ctype.startswith("video/"):
        return "video"
    if ctype.startswith("audio/"):
        return "audio"

    ext = attachment.filename.rsplit(".", 1)[-1].lower() if "." in attachment.filename else ""
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    return None


def normalize_resolution(model: str, resolution: str) -> Optional[str]:
    if model in NO_RES_MODELS:
        return None
    if model == "minimax-h3-max":
        return "480P" if resolution.lower().startswith("480") else "768P"
    if model in UPPERCASE_RES_MODELS:
        return resolution.upper()
    if model == "kling-4-0" and resolution.lower() == "480p":
        return "720p"
    if model in ("seedance-2-5-flash", "seedance-2-0-fast") and resolution.lower() == "1080p":
        return "720p"
    return resolution.lower()


def _compress_to_fit_sync(src: Path, dst: Path, max_bytes: int) -> Path:
    """Re-encode video with higher CRF if it exceeds Discord's upload limit."""
    if src.stat().st_size <= max_bytes:
        return src
    for crf in (26, 30, 34):
        cmd = [
            "ffmpeg", "-y",
            "-i", str(src),
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", str(crf),
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart",
            str(dst),
        ]
        subprocess.run(cmd, check=True, capture_output=True)
        if dst.stat().st_size <= max_bytes:
            return dst
    return dst


async def ensure_discord_size(src: Path, max_bytes: int) -> Path:
    if src.stat().st_size <= max_bytes:
        return src
    dst = src.with_name(f"{src.stem}_compressed.mp4")
    return await asyncio.to_thread(_compress_to_fit_sync, src, dst, max_bytes)


class LightAIBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        if os.getenv("ENABLE_MESSAGE_CONTENT_INTENT", "false").lower() in ("1", "true", "yes"):
            intents.message_content = True
        super().__init__(command_prefix=commands.when_mentioned_or("!"), intents=intents)

        self.yesand = YesAndClient(
            auth_cookie=YESAND_AUTH_COOKIE,
            project_id=YESAND_PROJECT_ID,
            scene_base=YESAND_SCENE_BASE,
            core_base=YESAND_CORE_BASE,
            supabase_url=SUPABASE_URL,
            supabase_anon_key=SUPABASE_ANON_KEY,
            storage_bucket=SUPABASE_STORAGE_BUCKET,
            session_cache_path=BASE_DIR / ".yesand_session.json",
        )
        # Prevent overloading a single account with too many concurrent renders
        self.gen_semaphore = asyncio.Semaphore(3)

    async def setup_hook(self) -> None:
        synced = await self.tree.sync()
        log.info("Synced %d slash command(s).", len(synced))

    async def on_ready(self) -> None:
        log.info("Light AI connected as %s (ID: %s)", self.user, self.user.id if self.user else "?")
        await self.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.watching,
                name="Light AI • /video",
            )
        )

    async def close(self) -> None:
        await self.yesand.close()
        await super().close()


bot = LightAIBot()


async def run_video_pipeline(
    *,
    prompt: str,
    model: str,
    ratio: str,
    duration: int,
    resolution: str,
    sound: bool,
    mode: str,
    attachments: list[discord.Attachment],
    requester: discord.abc.User,
    guild: Optional[discord.Guild],
    update_status,
) -> tuple[Path, Optional[int], float, str]:
    """Upload references -> generate video -> apply Light AI animated watermark -> fit size."""
    t0 = time.monotonic()
    norm_res = normalize_resolution(model, resolution)

    ref_images: list[UploadedMedia] = []
    ref_videos: list[UploadedMedia] = []
    ref_audios: list[UploadedMedia] = []

    if attachments:
        await update_status(f"📤 Загружаю референсы ({len(attachments)} шт.)...", 5)
        for idx, att in enumerate(attachments, start=1):
            kind = detect_media_kind(att)
            if not kind:
                continue
            raw_bytes = await att.read()
            uploaded = await bot.yesand.upload_media(
                data=raw_bytes,
                filename=att.filename,
                content_type=att.content_type or "application/octet-stream",
                kind=kind,
            )
            if kind == "image":
                ref_images.append(uploaded)
            elif kind == "video":
                ref_videos.append(uploaded)
            elif kind == "audio":
                ref_audios.append(uploaded)
            pct = 5 + int((idx / len(attachments)) * 7)
            await update_status(f"📤 Загружено референсов: {idx}/{len(attachments)}...", pct)

    status_labels = {
        "queued": "⏳ В очереди на генерацию...",
        "running": "🎬 Light AI генерирует видео...",
        "processing": "🎬 Light AI обрабатывает видео...",
        "succeeded": "📥 Видео сгенерировано, скачиваю...",
    }

    async def on_progress(status: str, info: dict) -> None:
        label = status_labels.get(status, f"🎬 Статус: {status}...")
        credits = info.get("credits")
        elapsed_gen = float(info.get("elapsed") or 0.0)
        prog = info.get("progress") or {}

        # Estimate percentage smoothly from server progress or elapsed/ETA
        pct: int
        raw_pct = prog.get("pct") or prog.get("percent") or prog.get("progress")
        if isinstance(raw_pct, (int, float)):
            val = float(raw_pct)
            pct = int(val * 100) if 0.0 < val <= 1.0 else int(val)
            pct = max(15, min(85, pct))
        elif status == "queued":
            pct = 15
        elif status == "succeeded":
            pct = 86
        else:
            eta = float(prog.get("eta_s") or (65 + duration * 4))
            ratio_done = min(1.0, elapsed_gen / max(eta, 20.0))
            pct = 18 + int(ratio_done * 67)  # 18% -> 85%

        mins, secs = divmod(int(elapsed_gen), 60)
        time_str = f"{mins}:{secs:02d}"
        extra_parts = [f"⏱ {time_str}"]
        if credits:
            extra_parts.append(f"~{credits} кред.")
        await update_status(f"{label} ({' • '.join(extra_parts)})", pct)

    async with bot.gen_semaphore:
        await update_status("🚀 Отправляю задачу в Light AI...", 12)
        gen = await bot.yesand.generate_video(
            prompt=prompt,
            model=model,
            ratio=ratio,
            duration=duration,
            resolution=norm_res,
            sound=sound,
            mode=mode,
            ref_images=ref_images or None,
            ref_videos=ref_videos or None,
            ref_audios=ref_audios or None,
            on_progress=on_progress,
        )

    work_dir = Path(tempfile.mkdtemp(prefix="lightai_"))
    raw_video = work_dir / f"{uuid.uuid4().hex}_raw.mp4"
    wm_video = work_dir / f"light_ai_{uuid.uuid4().hex[:8]}.mp4"

    await update_status("📥 Скачиваю готовое видео...", 88)
    await bot.yesand.download_file(gen.video_url, raw_video)

    await update_status("💡 Накладываю анимированный ватермарк Light AI...", 93)
    await apply_watermark(
        raw_video,
        wm_video,
        WATERMARK_PATH,
        scale=WATERMARK_SCALE,
        interval_seconds=WATERMARK_INTERVAL,
        fade_seconds=WATERMARK_FADE,
        margin=WATERMARK_MARGIN,
    )

    await update_status("📦 Подготавливаю файл для отправки...", 98)
    max_bytes = (guild.filesize_limit if guild else 10 * 1024 * 1024) - 256 * 1024
    max_bytes = max(max_bytes, 7 * 1024 * 1024)
    final_video = await ensure_discord_size(wm_video, max_bytes)

    elapsed = time.monotonic() - t0
    ref_summary = []
    if ref_images:
        ref_summary.append(f"🖼 {len(ref_images)}")
    if ref_videos:
        ref_summary.append(f"🎞 {len(ref_videos)}")
    if ref_audios:
        ref_summary.append(f"🎵 {len(ref_audios)}")
    refs_str = " ".join(ref_summary) if ref_summary else "нет"

    return final_video, gen.credits, elapsed, refs_str


def make_progress_bar(percent: int, width: int = 16) -> str:
    pct = max(0, min(100, int(percent)))
    filled = round((pct / 100) * width)
    bar = "█" * filled + "░" * (width - filled)
    return f"`[{bar}]` **{pct}%**"


def build_status_embed(
    *,
    prompt: str,
    model: str,
    ratio: str,
    duration: int,
    status_text: str,
    progress: Optional[int] = None,
    color: discord.Color = BRAND_COLOR,
) -> discord.Embed:
    embed = discord.Embed(
        title="💡 Light AI — Генерация видео",
        description=f"**Промпт:** {prompt[:900]}",
        color=color,
    )
    status_val = status_text
    if progress is not None:
        status_val = f"{status_text}\n{make_progress_bar(progress)}"
    embed.add_field(name="Статус", value=status_val, inline=False)
    embed.add_field(name="Модель", value=f"`{model}`", inline=True)
    embed.add_field(name="Формат", value=f"`{ratio}` • `{duration}с`", inline=True)
    embed.set_footer(text="Light AI • Video Generation")
    return embed


@bot.tree.command(name="video", description="Сгенерировать видео с помощью Light AI (поддержка фото/видео/аудио референсов)")
@app_commands.guild_only()
@app_commands.describe(
    prompt="Описание видео (промт)",
    model="Модель генерации видео",
    ratio="Соотношение сторон",
    duration="Длительность в секундах (от 3 до 15)",
    resolution="Разрешение видео",
    sound="Генерировать звук вместе с видео",
    mode="Режим использования референсов",
    ref1="Референс #1 (фото, видео или аудио)",
    ref2="Референс #2 (фото, видео или аудио)",
    ref3="Референс #3 (фото, видео или аудио)",
    ref4="Референс #4 (фото, видео или аудио)",
)
@app_commands.choices(
    model=MODEL_CHOICES,
    ratio=RATIO_CHOICES,
    resolution=RESOLUTION_CHOICES,
    mode=MODE_CHOICES,
)
async def slash_video(
    interaction: discord.Interaction,
    prompt: str,
    model: str = DEFAULT_MODEL,
    ratio: str = "16:9",
    duration: app_commands.Range[int, 3, 15] = 5,
    resolution: str = "720p",
    sound: bool = True,
    mode: str = "refs",
    ref1: Optional[discord.Attachment] = None,
    ref2: Optional[discord.Attachment] = None,
    ref3: Optional[discord.Attachment] = None,
    ref4: Optional[discord.Attachment] = None,
) -> None:
    if interaction.guild is None:
        await interaction.response.send_message(
            "🚫 Генерация видео в личных сообщениях недоступна. Используйте Light AI на сервере.",
            ephemeral=True,
        )
        return
    await interaction.response.defer(thinking=True)

    attachments = [a for a in (ref1, ref2, ref3, ref4) if a is not None]
    last_edit = 0.0
    last_pct = -1

    async def update_status(text: str, progress: Optional[int] = None) -> None:
        nonlocal last_edit, last_pct
        now = time.monotonic()
        is_major = progress is not None and (progress >= 86 or progress <= 12 or progress - last_pct >= 5)
        if not is_major and (now - last_edit < 3.0):
            return
        last_edit = now
        if progress is not None:
            last_pct = progress
        embed = build_status_embed(
            prompt=prompt,
            model=model,
            ratio=ratio,
            duration=duration,
            status_text=text,
            progress=progress,
        )
        try:
            await interaction.edit_original_response(embed=embed)
        except Exception:
            pass

    final_video: Optional[Path] = None
    try:
        final_video, credits, elapsed, refs_str = await run_video_pipeline(
            prompt=prompt,
            model=model,
            ratio=ratio,
            duration=duration,
            resolution=resolution,
            sound=sound,
            mode=mode,
            attachments=attachments,
            requester=interaction.user,
            guild=interaction.guild,
            update_status=update_status,
        )

        done_embed = discord.Embed(
            title="💡 Light AI — Видео готово!",
            description=f"**Промпт:** {prompt[:900]}",
            color=SUCCESS_COLOR,
        )
        done_embed.add_field(name="Модель", value=f"`{model}`", inline=True)
        done_embed.add_field(name="Формат", value=f"`{ratio}` • `{duration}с`", inline=True)
        done_embed.add_field(name="Референсы", value=refs_str, inline=True)
        footer_parts = [f"Запросил: {interaction.user.display_name}", f"{elapsed:.1f}с"]
        if credits:
            footer_parts.append(f"{credits} кред.")
        done_embed.set_footer(text=" • ".join(footer_parts))

        await interaction.edit_original_response(
            embed=done_embed,
            attachments=[discord.File(str(final_video), filename="Light_AI_video.mp4")],
        )
    except YesAndError as exc:
        log.warning("Generation API error: %s", exc)
        err_embed = build_status_embed(
            prompt=prompt,
            model=model,
            ratio=ratio,
            duration=duration,
            status_text=f"❌ Ошибка генерации: {exc.message}",
            color=ERROR_COLOR,
        )
        await interaction.edit_original_response(embed=err_embed)
    except Exception as exc:
        log.exception("Unexpected error in /video")
        err_embed = build_status_embed(
            prompt=prompt,
            model=model,
            ratio=ratio,
            duration=duration,
            status_text=f"❌ Ошибка: {exc}",
            color=ERROR_COLOR,
        )
        await interaction.edit_original_response(embed=err_embed)
    finally:
        if final_video is not None:
            work_dir = final_video.parent
            for f in work_dir.glob("*"):
                try:
                    f.unlink(missing_ok=True)
                except Exception:
                    pass
            try:
                work_dir.rmdir()
            except Exception:
                pass


@bot.command(name="video", aliases=["light", "gen"])
async def prefix_video(ctx: commands.Context, *, prompt: str) -> None:
    """Альтернативная команда !video <промт> с поддержкой до 10 прикреплённых референсов сразу."""
    if ctx.guild is None:
        await ctx.reply("🚫 Генерация видео в личных сообщениях недоступна. Используйте Light AI на сервере.")
        return
    msg = await ctx.reply(
        embed=build_status_embed(
            prompt=prompt,
            model=DEFAULT_MODEL,
            ratio="16:9",
            duration=5,
            status_text="🚀 Запускаю генерацию Light AI...",
            progress=5,
        )
    )

    last_edit = 0.0
    last_pct = -1

    async def update_status(text: str, progress: Optional[int] = None) -> None:
        nonlocal last_edit, last_pct
        now = time.monotonic()
        is_major = progress is not None and (progress >= 86 or progress <= 12 or progress - last_pct >= 5)
        if not is_major and (now - last_edit < 3.0):
            return
        last_edit = now
        if progress is not None:
            last_pct = progress
        try:
            await msg.edit(
                embed=build_status_embed(
                    prompt=prompt,
                    model=DEFAULT_MODEL,
                    ratio="16:9",
                    duration=5,
                    status_text=text,
                    progress=progress,
                )
            )
        except Exception:
            pass

    final_video: Optional[Path] = None
    try:
        final_video, credits, elapsed, refs_str = await run_video_pipeline(
            prompt=prompt,
            model=DEFAULT_MODEL,
            ratio="16:9",
            duration=5,
            resolution="720p",
            sound=True,
            mode="refs",
            attachments=list(ctx.message.attachments),
            requester=ctx.author,
            guild=ctx.guild,
            update_status=update_status,
        )
        done_embed = discord.Embed(
            title="💡 Light AI — Видео готово!",
            description=f"**Промпт:** {prompt[:900]}",
            color=SUCCESS_COLOR,
        )
        done_embed.add_field(name="Модель", value=f"`{DEFAULT_MODEL}`", inline=True)
        done_embed.add_field(name="Референсы", value=refs_str, inline=True)
        done_embed.set_footer(text=f"Light AI • {elapsed:.1f}с")
        await msg.edit(
            embed=done_embed,
            attachments=[discord.File(str(final_video), filename="Light_AI_video.mp4")],
        )
    except Exception as exc:
        log.exception("Error in !video")
        await msg.edit(
            embed=build_status_embed(
                prompt=prompt,
                model=DEFAULT_MODEL,
                ratio="16:9",
                duration=5,
                status_text=f"❌ Ошибка: {exc}",
                color=ERROR_COLOR,
            )
        )
    finally:
        if final_video is not None:
            work_dir = final_video.parent
            for f in work_dir.glob("*"):
                try:
                    f.unlink(missing_ok=True)
                except Exception:
                    pass
            try:
                work_dir.rmdir()
            except Exception:
                pass


@bot.tree.command(name="models", description="Список доступных видео-моделей Light AI")
async def slash_models(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True)
    try:
        models = [m for m in await bot.yesand.get_models() if m.get("model_id") in ALLOWED_MODEL_IDS]
        lines = []
        for m in models:
            dur = m.get("durations") or []
            dur_str = f"{dur[0]}–{dur[1]}с" if len(dur) == 2 else "5с"
            res_str = "/".join(m.get("resolutions") or ["auto"])
            max_i = m.get("max_ref_images") or 0
            max_v = m.get("max_ref_videos") or 0
            lines.append(
                f"**{m['label']}** (`{m['model_id']}`)\n"
                f"└ Длительность: `{dur_str}` • Разрешение: `{res_str}` • Рефы: 🖼{max_i} / 🎞{max_v}"
            )
        embed = discord.Embed(
            title="💡 Light AI — Доступные модели",
            description="\n\n".join(lines)[:4000],
            color=BRAND_COLOR,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"❌ Не удалось загрузить список моделей: {exc}", ephemeral=True)


@bot.tree.command(name="token", description="Обновить токен Light AI (только для админов и владельцев)")
@app_commands.describe(token="Куки sb-...-auth-token.0=...; sb-...-auth-token.1=...")
@app_commands.default_permissions(administrator=True)
async def slash_token(interaction: discord.Interaction, token: str) -> None:
    user = interaction.user
    allowed = await bot.is_owner(user)
    if not allowed and interaction.guild is not None and isinstance(user, discord.Member):
        allowed = user.guild_permissions.administrator or interaction.guild.owner_id == user.id
    if not allowed:
        await interaction.response.send_message(
            "🚫 Эта команда доступна только администраторам и владельцам.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    try:
        email = await bot.yesand.set_session_from_cookie(token.strip())
        bal = await bot.yesand.get_credits()
        log.info("Token updated via /token by %s (%s)", user, user.id)
        await interaction.followup.send(
            f"✅ Токен обновлён. Аккаунт: `{email}`\nКредитов: **{bal['total']:,}**",
            ephemeral=True,
        )
    except YesAndError as exc:
        await interaction.followup.send(f"❌ {exc.message}", ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"❌ Ошибка: {exc}", ephemeral=True)


@bot.tree.command(name="credits", description="Показать текущий баланс кредитов Light AI")
async def slash_credits(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True)
    try:
        bal = await bot.yesand.get_credits()
        embed = discord.Embed(
            title="💡 Light AI — Баланс кредитов",
            color=BRAND_COLOR,
        )
        embed.add_field(name="Всего", value=f"**{bal['total']:,}**", inline=True)
        embed.add_field(name="Подписка", value=f"{bal['subscription']:,}", inline=True)
        embed.add_field(name="Купленные", value=f"{bal['purchased']:,}", inline=True)
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"❌ Ошибка получения баланса: {exc}", ephemeral=True)


def main() -> None:
    if not DISCORD_BOT_TOKEN or DISCORD_BOT_TOKEN == "YOUR_DISCORD_BOT_TOKEN_HERE":
        raise SystemExit(
            "Укажите DISCORD_BOT_TOKEN в файле .env!\n"
            "Получить токен: https://discord.com/developers/applications -> Bot -> Reset Token"
        )
    if not YESAND_AUTH_COOKIE:
        raise SystemExit("Укажите YESAND_AUTH_COOKIE в файле .env!")
    if not WATERMARK_PATH.exists():
        raise SystemExit(f"Файл ватермарка не найден: {WATERMARK_PATH}")

    bot.run(DISCORD_BOT_TOKEN)


if __name__ == "__main__":
    main()
