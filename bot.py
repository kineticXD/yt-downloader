"""Ultra-lightweight visual YouTube Telegram Bot built for Render 512MB free tier.

Just paste any YouTube video, Short, or playlist link — a sleek interactive menu pops up.
- Single kurigram bot client (workers=2, max_concurrent_transmissions=2, in_memory=True)
- Tiny stdlib HTTP /health endpoint supporting BOTH GET and HEAD (for cron-job.org)
- Instant cookie-free oEmbed preview cards + progress bars (~55MB idle RAM)
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from pyrogram import Client, filters, idle
from pyrogram.enums import ParseMode
from pyrogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import yt_engine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stdout,
)
logging.getLogger("pyrogram").setLevel(logging.WARNING)
logger = logging.getLogger("ytbot")

API_ID = int(os.environ.get("API_ID", "0") or 0)
API_HASH = os.environ.get("API_HASH", "").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_ID = int(os.environ.get("OWNER_ID", "0") or 0)
ALLOWED_IDS: set[int] = {OWNER_ID} if OWNER_ID else set()
for _raw in os.environ.get("ALLOWED_USER_IDS", "").split(","):
    if _raw.strip().isdigit():
        ALLOWED_IDS.add(int(_raw.strip()))

DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
TARGET_FILE = DATA_DIR / "target.json"

BOT_STATE = "starting"
STARTED_AT = time.monotonic()
_DOWNLOAD_LOCK = asyncio.Lock()
_CANCEL_EVENTS: dict[int, asyncio.Event] = {}
_PENDING_VIDEOS: dict[str, tuple[int, str, dict]] = {}
_PENDING_PLAYLISTS: dict[str, dict] = {}
_WAITING_RANGE: dict[int, str] = {}  # uid -> playlist token
_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)%")


def _remember_video(uid: int, url: str, meta: dict) -> str:
    token = secrets.token_hex(4)
    _PENDING_VIDEOS[token] = (uid, url, meta)
    if len(_PENDING_VIDEOS) > 120:
        _PENDING_VIDEOS.pop(next(iter(_PENDING_VIDEOS)))
    return token


def _remember_playlist(uid: int, url: str, meta: dict) -> str:
    token = secrets.token_hex(4)
    _PENDING_PLAYLISTS[token] = {"uid": uid, "url": url, "meta": meta, "quality": "720p"}
    if len(_PENDING_PLAYLISTS) > 80:
        _PENDING_PLAYLISTS.pop(next(iter(_PENDING_PLAYLISTS)))
    return token


def _load_targets() -> dict[str, dict]:
    try:
        return json.loads(TARGET_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_targets(data: dict[str, dict]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    TARGET_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _get_dest(message: Message, uid: int) -> tuple[int, int | None]:
    t = _load_targets().get(str(uid))
    if t and t.get("chat_id"):
        return int(t["chat_id"]), t.get("thread_id")
    return message.chat.id, getattr(message, "message_thread_id", None)


def _dest_label(uid: int) -> str:
    t = _load_targets().get(str(uid))
    if not t:
        return "This chat (DM)"
    label = str(t.get("title") or t.get("chat_id"))
    if t.get("thread_id"):
        label += f" • Topic {t['thread_id']}"
    return label


def _auth_filter():
    async def _check(_, __, obj) -> bool:
        user = getattr(obj, "from_user", None)
        if not user:
            return False
        if not ALLOWED_IDS:
            return True
        return int(user.id) in ALLOWED_IDS

    return filters.create(_check)


class _HealthHandler(BaseHTTPRequestHandler):
    def _send(self, head_only: bool = False) -> None:
        if self.path.split("?", 1)[0] in {"/", "/health", "/ping", "/ready"}:
            body = json.dumps({
                "ok": True,
                "service": "yt-studio-bot",
                "state": BOT_STATE,
                "uptime_s": int(time.monotonic() - STARTED_AT),
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head_only:
                self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_GET(self) -> None:
        self._send(head_only=False)

    def do_HEAD(self) -> None:
        self._send(head_only=True)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


def _start_health_server() -> None:
    port = int(os.environ.get("PORT", "10000") or 10000)
    server = HTTPServer(("0.0.0.0", port), _HealthHandler)
    logger.info("Health server listening on port %s (GET/HEAD /health)", port)
    server.serve_forever()


async def _safe_edit(msg: Message, text: str, markup=None, parse_mode=ParseMode.HTML) -> None:
    try:
        kwargs = {"parse_mode": parse_mode}
        if markup is not None:
            kwargs["reply_markup"] = markup
        await msg.edit_text(text, **kwargs)
    except Exception:
        pass


def _cancel_kb(uid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Stop / Cancel", callback_data=f"cancel:{uid}")]])


def _dashboard_text(uid: int) -> str:
    try:
        ck = "Loaded ✅" if yt_engine.load_cookie_file() else "Not set ⚠️"
    except Exception:
        ck = "Invalid ❌"
    return (
        "✨ <b>YOUTUBE STUDIO BOT</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<b>No commands needed!</b> Just paste any YouTube video, Short, or playlist link here "
        "and an interactive download menu will pop up instantly.\n\n"
        f"🎯 <b>Destination:</b> <code>{html.escape(_dest_label(uid))}</code>\n"
        f"🍪 <b>Cookies:</b> {ck}\n"
        f"⚙️ <b>Engine:</b> Low-RAM Render Mode (2 GB max upload)"
    )


def _dashboard_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📊 Live Status", callback_data="dash:status"),
            InlineKeyboardButton("🎯 Destination", callback_data="dash:target"),
        ],
        [
            InlineKeyboardButton("🍪 Cookie Setup", callback_data="dash:cookies"),
            InlineKeyboardButton("📖 Tips & Commands", callback_data="dash:tips"),
        ],
    ])


def _video_menu_text(url: str, meta: dict, uid: int) -> str:
    title = meta.get("title") or "YouTube Video"
    author = meta.get("author") or ""
    lines = [
        f"🎬 <b>{html.escape(title[:120])}</b>",
    ]
    if author:
        lines.append(f"👤 <i>{html.escape(author[:80])}</i>")
    lines.extend([
        "━━━━━━━━━━━━━━━━━━━━",
        f"🎯 Target: <code>{html.escape(_dest_label(uid))}</code>",
        "Choose a quality or action below:",
    ])
    return "\n".join(lines)


def _video_menu_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🎬 Best", callback_data=f"vid:{token}:best"),
            InlineKeyboardButton("📺 1080p", callback_data=f"vid:{token}:1080p"),
            InlineKeyboardButton("🎞 720p", callback_data=f"vid:{token}:720p"),
        ],
        [
            InlineKeyboardButton("📱 480p", callback_data=f"vid:{token}:480p"),
            InlineKeyboardButton("💾 360p", callback_data=f"vid:{token}:360p"),
            InlineKeyboardButton("🎵 MP3", callback_data=f"vid:{token}:audio"),
        ],
        [
            InlineKeyboardButton("📝 Subs (.srt + .txt)", callback_data=f"vid:{token}:subs"),
            InlineKeyboardButton("📄 Caption Only", callback_data=f"vid:{token}:cap"),
        ],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"vid:{token}:cancel")],
    ])


def _playlist_quality_text(url: str, meta: dict, uid: int) -> str:
    title = meta.get("title") or "YouTube Playlist"
    author = meta.get("author") or ""
    lines = [
        f"📃 <b>{html.escape(title[:120])}</b>",
    ]
    if author:
        lines.append(f"👤 <i>{html.escape(author[:80])}</i>")
    lines.extend([
        "━━━━━━━━━━━━━━━━━━━━",
        f"🎯 Target: <code>{html.escape(_dest_label(uid))}</code>",
        "Downloads <b>one by one in order</b> with YouTube's own captions.\n",
        "<b>Step 1 of 2:</b> Pick playlist quality:",
    ])
    return "\n".join(lines)


def _playlist_quality_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📺 1080p", callback_data=f"plq:{token}:1080p"),
            InlineKeyboardButton("🎞 720p", callback_data=f"plq:{token}:720p"),
        ],
        [
            InlineKeyboardButton("📱 480p", callback_data=f"plq:{token}:480p"),
            InlineKeyboardButton("🎵 MP3 Audio", callback_data=f"plq:{token}:audio"),
        ],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"plq:{token}:cancel")],
    ])


def _playlist_range_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⬇️ Download ALL Videos", callback_data=f"plr:{token}:all")],
        [
            InlineKeyboardButton("1 – 10", callback_data=f"plr:{token}:1-10"),
            InlineKeyboardButton("11 – 20", callback_data=f"plr:{token}:11-20"),
            InlineKeyboardButton("21 – 30", callback_data=f"plr:{token}:21-30"),
        ],
        [
            InlineKeyboardButton("1 – 5 (Test)", callback_data=f"plr:{token}:1-5"),
            InlineKeyboardButton("31 – 50", callback_data=f"plr:{token}:31-50"),
        ],
        [
            InlineKeyboardButton("⬅️ Back", callback_data=f"plr:{token}:back"),
            InlineKeyboardButton("❌ Cancel", callback_data=f"plr:{token}:cancel"),
        ],
    ])


async def _show_link_menu(message: Message, uid: int, url: str) -> None:
    meta = await asyncio.to_thread(yt_engine.fetch_oembed_preview, url)
    if yt_engine.is_playlist_url(url):
        token = _remember_playlist(uid, url, meta)
        await message.reply_text(
            _playlist_quality_text(url, meta, uid),
            reply_markup=_playlist_quality_kb(token),
            parse_mode=ParseMode.HTML,
        )
    else:
        token = _remember_video(uid, url, meta)
        await message.reply_text(
            _video_menu_text(url, meta, uid),
            reply_markup=_video_menu_kb(token),
            parse_mode=ParseMode.HTML,
        )


def _format_dl_status(label: str, raw_state: str, elapsed: int) -> str:
    m = _PERCENT_RE.search(raw_state or "")
    bar = f"\n<code>{yt_engine.render_progress_bar(float(m.group(1)))}</code>" if m else ""
    return (
        f"⏬ <b>{html.escape(label)}</b>{bar}\n"
        f"<i>{html.escape(raw_state[:90])} • {elapsed}s</i>"
    )


async def _upload_one(
    client: Client,
    chat_id: int,
    thread_id: int | None,
    file_path: Path,
    info: dict,
    quality: str,
    caption: str,
    thumb_path: str | None,
    status_msg: Message,
    prefix: str = "",
) -> None:
    last_edit = [0.0]

    async def _progress(current: int, total: int) -> None:
        now = time.monotonic()
        if total <= 0 or (now - last_edit[0] < 3.5 and current < total):
            return
        last_edit[0] = now
        pct = (current / total) * 100.0
        bar = yt_engine.render_progress_bar(pct)
        await _safe_edit(
            status_msg,
            f"⬆️ <b>{html.escape(prefix)}Uploading to Telegram</b>\n"
            f"<code>{bar}</code>\n"
            f"<i>{current / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB</i>",
        )

    title = str(info.get("title") or file_path.stem)
    duration = int(info.get("duration") or 0)
    common = {
        "chat_id": chat_id,
        "caption": caption[:1024],
        "parse_mode": ParseMode.DISABLED,
        "message_thread_id": thread_id,
        "progress": _progress,
    }
    if thumb_path:
        common["thumb"] = thumb_path

    suffix = file_path.suffix.lower()
    try:
        if quality == "audio" or suffix in {".mp3", ".m4a", ".opus"}:
            await client.send_audio(audio=str(file_path), title=title[:64], duration=duration, **common)
        elif suffix == ".mp4":
            w = int(info.get("width") or 0)
            h = int(info.get("height") or 0)
            dims = {"width": w, "height": h} if (w > 0 and h > 0) else {}
            await client.send_video(
                video=str(file_path), duration=duration, supports_streaming=True, **dims, **common
            )
        else:
            await client.send_document(document=str(file_path), **common)
    except TypeError:
        common.pop("thumb", None)
        if quality == "audio" or suffix in {".mp3", ".m4a", ".opus"}:
            await client.send_audio(audio=str(file_path), title=title[:64], duration=duration, **common)
        elif suffix == ".mp4":
            await client.send_video(video=str(file_path), duration=duration, supports_streaming=True, **common)
        else:
            await client.send_document(document=str(file_path), **common)


async def _run_subs(client: Client, message: Message, uid: int, url: str, lang: str = "en", status_msg: Message | None = None) -> None:
    status = status_msg or await message.reply_text(f"⏳ Fetching <b>{html.escape(lang)}</b> subtitles...", parse_mode=ParseMode.HTML)
    tmp = Path(tempfile.mkdtemp(prefix="ytsubs-", dir="/tmp"))
    try:
        cookie_path = yt_engine.load_cookie_file()
        title, srt_path, txt_path = await asyncio.to_thread(
            yt_engine.download_subtitles_sync, url, lang, tmp, cookie_path
        )
        dest_chat, thread_id = _get_dest(message, uid)
        await client.send_document(
            chat_id=dest_chat, message_thread_id=thread_id,
            document=str(srt_path), caption=f"📝 Subtitles (.srt): {title[:180]}",
        )
        await client.send_document(
            chat_id=dest_chat, message_thread_id=thread_id,
            document=str(txt_path), caption=f"📄 Clean Transcript (.txt): {title[:180]}",
        )
        await _safe_edit(status, f"✅ <b>Subtitles ready!</b>\nSent <code>.srt</code> and <code>.txt</code> for <i>{html.escape(title[:120])}</i>")
    except Exception as exc:
        await _safe_edit(status, f"❌ <b>Could not fetch subtitles:</b>\n<code>{html.escape(str(exc)[:450])}</code>")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def _run_single(
    client: Client,
    message: Message,
    uid: int,
    url: str,
    quality: str,
    status_msg: Message | None = None,
) -> None:
    if _DOWNLOAD_LOCK.locked():
        txt = "⏳ Another download is already running. Try again when it finishes."
        if status_msg:
            await _safe_edit(status_msg, txt)
        else:
            await message.reply_text(txt)
        return

    dest_chat, thread_id = _get_dest(message, uid)
    cancel_ev = asyncio.Event()
    _CANCEL_EVENTS[uid] = cancel_ev
    status = status_msg or await message.reply_text("🔎 <b>Preparing download...</b>", reply_markup=_cancel_kb(uid), parse_mode=ParseMode.HTML)
    temp_root = Path(tempfile.mkdtemp(prefix="ytbot-", dir="/tmp"))
    state = {"text": "Starting yt-dlp..."}
    started = time.monotonic()

    try:
        cookie_path = yt_engine.load_cookie_file()
        async with _DOWNLOAD_LOCK:
            task = asyncio.create_task(
                asyncio.to_thread(yt_engine.download_media_sync, url, quality, temp_root, cookie_path, state, cancel_ev)
            )
            last = ""
            while not task.done():
                await asyncio.sleep(3)
                elapsed = int(time.monotonic() - started)
                card = _format_dl_status(f"Downloading ({quality})", state.get("text", ""), elapsed)
                if card != last:
                    last = card
                    await _safe_edit(status, card, markup=_cancel_kb(uid))
            downloaded, info = await task

        caption = yt_engine.build_youtube_caption(info)
        thumb = yt_engine.prepare_thumbnail(downloaded.parent)
        await _upload_one(client, dest_chat, thread_id, downloaded, info, quality, caption, thumb, status)
        size_mb = downloaded.stat().st_size / (1024 * 1024)
        title = str(info.get("title") or downloaded.stem)
        await _safe_edit(
            status,
            f"✅ <b>Upload complete!</b>\n"
            f"🎬 {html.escape(title[:140])}\n"
            f"📦 <code>{size_mb:.1f} MB</code> • Quality: <code>{quality}</code>",
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Single download failed")
        await _safe_edit(status, f"❌ <b>Download failed</b>\n<code>{html.escape(str(exc)[:550])}</code>")
    finally:
        _CANCEL_EVENTS.pop(uid, None)
        shutil.rmtree(temp_root, ignore_errors=True)


async def _run_playlist(
    client: Client,
    message: Message,
    uid: int,
    url: str,
    quality: str,
    range_spec: str,
    status_msg: Message | None = None,
) -> None:
    if _DOWNLOAD_LOCK.locked():
        txt = "⏳ Another download is already running. Try again when it finishes."
        if status_msg:
            await _safe_edit(status_msg, txt)
        else:
            await message.reply_text(txt)
        return

    dest_chat, thread_id = _get_dest(message, uid)
    cancel_ev = asyncio.Event()
    _CANCEL_EVENTS[uid] = cancel_ev
    status = status_msg or await message.reply_text("🔎 <b>Scanning playlist...</b>", reply_markup=_cancel_kb(uid), parse_mode=ParseMode.HTML)

    uploaded = 0
    failed: list[str] = []
    bot_blocks = 0
    try:
        cookie_path = yt_engine.load_cookie_file()
        async with _DOWNLOAD_LOCK:
            pl_title, entries = await asyncio.to_thread(
                yt_engine.extract_playlist_sync, url, cookie_path, cancel_ev
            )
            total = len(entries)
            start_i, end_i = yt_engine.parse_playlist_range(range_spec, total)
            selected = entries[start_i - 1 : end_i]
            if len(selected) > yt_engine.MAX_PLAYLIST_ITEMS:
                raise ValueError(
                    f"Range has {len(selected)} videos (max {yt_engine.MAX_PLAYLIST_ITEMS} per run). "
                    f"Pick a smaller range like 1-{yt_engine.MAX_PLAYLIST_ITEMS}."
                )

            await _safe_edit(
                status,
                f"📃 <b>{html.escape(pl_title[:80])}</b>\n"
                f"Queue: <code>#{start_i}–#{end_i}</code> of <code>{total}</code> • Quality: <code>{quality}</code>",
                markup=_cancel_kb(uid),
            )

            for pos, entry in enumerate(selected, start=start_i):
                if cancel_ev.is_set():
                    await _safe_edit(
                        status,
                        f"🛑 <b>Playlist stopped</b>\nUploaded: <code>{uploaded}</code> • Failed: <code>{len(failed)}</code>",
                    )
                    return

                item_root = Path(tempfile.mkdtemp(prefix="ytbot-pl-", dir="/tmp"))
                state = {"text": f"Starting {entry['title'][:40]}..."}
                item_started = time.monotonic()
                try:
                    task = asyncio.create_task(
                        asyncio.to_thread(
                            yt_engine.download_media_sync,
                            entry["url"], quality, item_root, cookie_path, state, cancel_ev,
                        )
                    )
                    last = ""
                    while not task.done():
                        await asyncio.sleep(3)
                        elapsed = int(time.monotonic() - item_started)
                        card = _format_dl_status(
                            f"[{pos}/{end_i}] {entry['title'][:38]}", state.get("text", ""), elapsed
                        )
                        if card != last or (elapsed % 12 == 0):
                            last = card
                            await _safe_edit(status, card, markup=_cancel_kb(uid))
                    downloaded, info = await task
                    info.setdefault("webpage_url", entry["url"])
                    caption = yt_engine.build_youtube_caption(info, index=pos, total=total)
                    thumb = yt_engine.prepare_thumbnail(downloaded.parent)
                    await _upload_one(
                        client, dest_chat, thread_id, downloaded, info, quality, caption, thumb, status,
                        prefix=f"[{pos}/{end_i}] ",
                    )
                    uploaded += 1
                    bot_blocks = 0
                except Exception as item_exc:  # noqa: BLE001
                    if cancel_ev.is_set():
                        await _safe_edit(
                            status,
                            f"🛑 <b>Playlist stopped</b>\nUploaded: <code>{uploaded}</code> • Failed: <code>{len(failed)}</code>",
                        )
                        return
                    msg_err = str(item_exc)
                    logger.warning("Playlist #%s failed: %s", pos, msg_err)
                    failed.append(f"#{pos} {entry['title'][:34]}")
                    low_err = msg_err.lower()
                    if any(k in low_err for k in ("bot-verification", "rotated", "private or unavailable")):
                        bot_blocks += 1
                        if bot_blocks >= 3:
                            await _safe_edit(
                                status,
                                "⚠️ <b>Stopped early after 3 consecutive blocked/unavailable videos.</b>\n"
                                "YouTube is returning unavailable/bot errors for this cookie or server IP. "
                                "Try a fresh cookie in <code>YT_COOKIES_B64</code> (or test a single public video).",
                            )
                            return
                    else:
                        bot_blocks = 0
                finally:
                    shutil.rmtree(item_root, ignore_errors=True)

        summary = (
            f"✅ <b>Playlist complete!</b>\n"
            f"📃 {html.escape(pl_title[:80])}\n"
            f"Uploaded: <code>{uploaded}/{len(selected)}</code> • Failed: <code>{len(failed)}</code>"
        )
        if failed:
            summary += "\nSkipped: " + html.escape(", ".join(failed[:10]))
        await _safe_edit(status, summary)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Playlist job failed")
        await _safe_edit(status, f"❌ <b>Playlist failed:</b>\n<code>{html.escape(str(exc)[:550])}</code>")
    finally:
        _CANCEL_EVENTS.pop(uid, None)


def _create_bot() -> Client:
    missing = [k for k, v in {"API_ID": API_ID, "API_HASH": API_HASH, "BOT_TOKEN": BOT_TOKEN}.items() if not v]
    if missing:
        logger.error("Missing required env vars: %s", ", ".join(missing))
        sys.exit(1)
    return Client(
        "yt_render_bot",
        api_id=API_ID,
        api_hash=API_HASH,
        bot_token=BOT_TOKEN,
        in_memory=True,
        workers=2,
        max_concurrent_transmissions=2,
        sleep_threshold=30,
    )


def _register_handlers(bot: Client) -> None:
    @bot.on_message(filters.command(["start", "help", "menu"]) & _auth_filter())
    async def _start(client: Client, message: Message):
        await message.reply_text(
            _dashboard_text(message.from_user.id),
            reply_markup=_dashboard_kb(),
            parse_mode=ParseMode.HTML,
        )

    @bot.on_message(filters.command("status") & _auth_filter())
    async def _status(client: Client, message: Message):
        try:
            import yt_dlp
            ytdlp_v = getattr(getattr(yt_dlp, "version", None), "__version__", "unknown")
        except Exception:
            ytdlp_v = "missing"
        try:
            ck = "loaded ✅" if yt_engine.load_cookie_file() else "not set ⚠️"
        except Exception as exc:
            ck = f"invalid ({type(exc).__name__})"
        uptime_m = int((time.monotonic() - STARTED_AT) // 60)
        await message.reply_text(
            f"📊 <b>LIVE ENGINE STATUS</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"yt-dlp: <code>{ytdlp_v}</code>\n"
            f"Node.js: <code>{'ok' if shutil.which('node') else 'missing'}</code>\n"
            f"FFmpeg: <code>{'ok' if shutil.which('ffmpeg') else 'missing'}</code>\n"
            f"Cookies: <code>{ck}</code>\n"
            f"Proxy: <code>{'configured' if yt_engine.get_proxy_url() else 'off'}</code>\n"
            f"Cobalt API: <code>{'configured' if yt_engine.get_cobalt_urls() else ('auto-discover' if yt_engine.is_cobalt_auto_discover_enabled() else 'off')}</code>\n"
            f"Target: <code>{html.escape(_dest_label(message.from_user.id))}</code>\n"
            f"Uptime: <code>{uptime_m} min</code>",
            parse_mode=ParseMode.HTML,
        )

    @bot.on_message(filters.command(["settarget"]) & _auth_filter())
    async def _settarget(client: Client, message: Message):
        uid = message.from_user.id
        data = _load_targets()
        thread_id = getattr(message, "message_thread_id", None)
        if thread_id == 1:
            thread_id = None
        data[str(uid)] = {
            "chat_id": message.chat.id,
            "thread_id": thread_id,
            "title": message.chat.title or "Current chat",
        }
        _save_targets(data)
        await message.reply_text(f"✅ Destination saved: <b>{html.escape(message.chat.title or str(message.chat.id))}</b>", parse_mode=ParseMode.HTML)

    @bot.on_message(filters.command(["target"]) & _auth_filter())
    async def _target(client: Client, message: Message):
        await message.reply_text(f"🎯 <b>Current Destination:</b>\n<code>{html.escape(_dest_label(message.from_user.id))}</code>", parse_mode=ParseMode.HTML)

    @bot.on_message(filters.command(["cleartarget"]) & _auth_filter())
    async def _cleartarget(client: Client, message: Message):
        data = _load_targets()
        data.pop(str(message.from_user.id), None)
        _save_targets(data)
        await message.reply_text("✅ Destination reset to this chat (DM).")

    @bot.on_message(filters.command("setcookies") & _auth_filter())
    async def _setcookies(client: Client, message: Message):
        if OWNER_ID and message.chat.id != OWNER_ID:
            await message.reply_text("Send cookies.txt in your private chat with the bot.")
            return
        src = message.reply_to_message
        if not src or not src.document:
            await message.reply_text("Reply to a Netscape <code>cookies.txt</code> document with <code>/setcookies</code>.", parse_mode=ParseMode.HTML)
            return
        with tempfile.TemporaryDirectory(prefix="ytck-") as tmp:
            path = await client.download_media(src, file_name=str(Path(tmp) / "cookies.txt"))
            raw = Path(path).read_bytes()
        try:
            yt_engine.save_cookies(raw)
            os.environ.pop("YT_COOKIES_B64", None)
            await message.reply_text("✅ Cookies saved (mode 600). Set <code>YT_COOKIES_B64</code> on Render so they persist across restarts.", parse_mode=ParseMode.HTML)
        except Exception as exc:
            await message.reply_text(f"❌ {exc}")

    @bot.on_message(filters.command("clearcookies") & _auth_filter())
    async def _clearcookies(client: Client, message: Message):
        removed = yt_engine.clear_cookies()
        await message.reply_text("✅ Local cookies removed." if removed else "No local cookies found.")

    @bot.on_message(filters.command(["dl", "ytdl", "yt"]) & _auth_filter())
    async def _dl(client: Client, message: Message):
        args = (message.text or "").split()[1:]
        if not args:
            await message.reply_text("Just paste any YouTube link here — no command needed!")
            return
        try:
            url = yt_engine.validate_youtube_url(args[0])
        except ValueError as exc:
            await message.reply_text(f"❌ {exc}")
            return
        if len(args) == 1:
            await _show_link_menu(message, message.from_user.id, url)
            return
        quality = args[1].lower()
        if yt_engine.is_playlist_url(url):
            rng = args[2] if len(args) > 2 else ""
            await _run_playlist(client, message, message.from_user.id, url, quality if quality in yt_engine.ALLOWED_QUALITIES else "720p", rng)
        elif quality in yt_engine.ALLOWED_QUALITIES:
            await _run_single(client, message, message.from_user.id, url, quality)
        else:
            await _show_link_menu(message, message.from_user.id, url)

    @bot.on_message(filters.command(["pl", "ytpl", "playlist"]) & _auth_filter())
    async def _pl(client: Client, message: Message):
        args = (message.text or "").split()[1:]
        if not args:
            await message.reply_text("Just paste any YouTube playlist link here for the interactive menu!")
            return
        try:
            url = yt_engine.validate_youtube_url(args[0])
        except ValueError as exc:
            await message.reply_text(f"❌ {exc}")
            return
        if len(args) == 1:
            await _show_link_menu(message, message.from_user.id, url)
            return
        quality = "720p"
        range_spec = ""
        for tok in args[1:]:
            if tok.lower() in yt_engine.ALLOWED_QUALITIES:
                quality = tok.lower()
            elif re.fullmatch(r"\d*-\d*|\d+", tok):
                range_spec = tok
        await _run_playlist(client, message, message.from_user.id, url, quality, range_spec)

    @bot.on_message(filters.command(["subs", "captions"]) & _auth_filter())
    async def _subs(client: Client, message: Message):
        args = (message.text or "").split()[1:]
        if not args:
            await message.reply_text("Paste a YouTube link and tap <b>Subs (.srt + .txt)</b>!", parse_mode=ParseMode.HTML)
            return
        try:
            url = yt_engine.validate_youtube_url(args[0])
        except ValueError as exc:
            await message.reply_text(f"❌ {exc}")
            return
        await _run_subs(client, message, message.from_user.id, url, args[1] if len(args) > 1 else "en")

    # ── Interactive Dashboard Callbacks ──
    @bot.on_callback_query(_auth_filter() & filters.regex(r"^dash:"))
    async def _dash_cb(client: Client, query: CallbackQuery):
        action = query.data.split(":", 1)[1]
        uid = query.from_user.id
        await query.answer()
        back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="dash:home")]])
        if action == "home":
            await _safe_edit(query.message, _dashboard_text(uid), markup=_dashboard_kb())
        elif action == "status":
            try:
                import yt_dlp
                ytdlp_v = getattr(getattr(yt_dlp, "version", None), "__version__", "unknown")
            except Exception:
                ytdlp_v = "missing"
            try:
                ck = "Loaded ✅" if yt_engine.load_cookie_file() else "Not set ⚠️"
            except Exception as exc:
                ck = f"Invalid ({type(exc).__name__})"
            uptime_m = int((time.monotonic() - STARTED_AT) // 60)
            await _safe_edit(
                query.message,
                f"📊 <b>LIVE ENGINE STATUS</b>\n━━━━━━━━━━━━━━━━━━━━\n"
                f"yt-dlp: <code>{ytdlp_v}</code>\n"
                f"Node.js: <code>{'ok' if shutil.which('node') else 'missing'}</code>\n"
                f"FFmpeg: <code>{'ok' if shutil.which('ffmpeg') else 'missing'}</code>\n"
                f"Cookies: <code>{ck}</code>\n"
                f"Uptime: <code>{uptime_m} min</code>",
                markup=back_kb,
            )
        elif action == "target":
            await _safe_edit(
                query.message,
                f"🎯 <b>DESTINATION</b>\n━━━━━━━━━━━━━━━━━━━━\n"
                f"Current: <code>{html.escape(_dest_label(uid))}</code>\n\n"
                "To send uploads to a group or forum topic, add me there and send <code>/settarget</code> inside that chat/topic.\n"
                "Send <code>/cleartarget</code> anytime to reset back to DM.",
                markup=back_kb,
            )
        elif action == "cookies":
            await _safe_edit(
                query.message,
                "🍪 <b>COOKIE SETUP (STOPS BOT CHECKS)</b>\n━━━━━━━━━━━━━━━━━━━━\n"
                "1. Open Incognito in Chrome &amp; sign in to YouTube.\n"
                "2. Go to <code>youtube.com/robots.txt</code>.\n"
                "3. Export <b>Netscape</b> cookies (purple <i>Export</i> button).\n"
                "4. Close Incognito immediately (don't sign out).\n"
                "5. Upload the file here &amp; reply with <code>/setcookies</code> — or save its Base64 in Render as <code>YT_COOKIES_B64</code>.",
                markup=back_kb,
            )
        elif action == "tips":
            await _safe_edit(
                query.message,
                "📖 <b>TIPS</b>\n━━━━━━━━━━━━━━━━━━━━\n"
                "• <b>Paste any video/Short link</b> → instant quality &amp; subtitle menu.\n"
                "• <b>Paste any playlist link</b> → pick quality &amp; range, uploads in order with YouTube captions.\n"
                "• <b>480p</b> is fastest and safest on Render's free tier for long lectures.\n"
                "• Power commands: <code>/dl</code>, <code>/pl</code>, <code>/subs</code>, <code>/status</code>.",
                markup=back_kb,
            )

    # ── Single Video Interactive Menu ──
    @bot.on_callback_query(_auth_filter() & filters.regex(r"^vid:"))
    async def _vid_cb(client: Client, query: CallbackQuery):
        _, token, choice = query.data.split(":", 2)
        entry = _PENDING_VIDEOS.pop(token, None)
        if not entry:
            await query.answer("Menu expired — paste the link again.", show_alert=True)
            return
        uid, url, meta = entry
        if query.from_user.id != uid:
            await query.answer("Only the sender can tap this menu.", show_alert=True)
            return
        await query.answer()
        if choice == "cancel":
            await _safe_edit(query.message, "🛑 Cancelled.")
            return
        if choice == "subs":
            await _run_subs(client, query.message, uid, url, "en", status_msg=query.message)
            return
        if choice == "cap":
            title = meta.get("title") or "YouTube Video"
            author = meta.get("author") or ""
            cap = f"{title}\nChannel: {author}\n\n{url}" if author else f"{title}\n\n{url}"
            await _safe_edit(query.message, f"📄 <b>YouTube Caption</b>\n━━━━━━━━━━━━━━━━━━━━\n{html.escape(cap)}")
            return
        await _run_single(client, query.message, uid, url, choice, status_msg=query.message)

    # ── Playlist Step 1: Quality ──
    @bot.on_callback_query(_auth_filter() & filters.regex(r"^plq:"))
    async def _plq_cb(client: Client, query: CallbackQuery):
        _, token, quality = query.data.split(":", 2)
        entry = _PENDING_PLAYLISTS.get(token)
        if not entry:
            await query.answer("Menu expired — paste the playlist link again.", show_alert=True)
            return
        if query.from_user.id != entry["uid"]:
            await query.answer("Only the sender can tap this menu.", show_alert=True)
            return
        await query.answer()
        if quality == "cancel":
            _PENDING_PLAYLISTS.pop(token, None)
            _WAITING_RANGE.pop(entry["uid"], None)
            await _safe_edit(query.message, "🛑 Cancelled.")
            return
        entry["quality"] = quality
        _WAITING_RANGE[entry["uid"]] = token
        title = entry["meta"].get("title") or "YouTube Playlist"
        await _safe_edit(
            query.message,
            f"📃 <b>{html.escape(title[:100])}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Selected quality: <code>{quality}</code>\n\n"
            f"<b>Step 2 of 2:</b> Tap a range below — or just type one (e.g. <code>4-31</code>, <code>5-</code>, <code>12</code>):",
            markup=_playlist_range_kb(token),
        )

    # ── Playlist Step 2: Range ──
    @bot.on_callback_query(_auth_filter() & filters.regex(r"^plr:"))
    async def _plr_cb(client: Client, query: CallbackQuery):
        _, token, rng = query.data.split(":", 2)
        entry = _PENDING_PLAYLISTS.get(token)
        if not entry:
            await query.answer("Menu expired — paste the playlist link again.", show_alert=True)
            return
        uid = entry["uid"]
        if query.from_user.id != uid:
            await query.answer("Only the sender can tap this menu.", show_alert=True)
            return
        await query.answer()
        if rng == "cancel":
            _PENDING_PLAYLISTS.pop(token, None)
            _WAITING_RANGE.pop(uid, None)
            await _safe_edit(query.message, "🛑 Cancelled.")
            return
        if rng == "back":
            _WAITING_RANGE.pop(uid, None)
            await _safe_edit(
                query.message,
                _playlist_quality_text(entry["url"], entry["meta"], uid),
                markup=_playlist_quality_kb(token),
            )
            return
        _PENDING_PLAYLISTS.pop(token, None)
        _WAITING_RANGE.pop(uid, None)
        range_spec = "" if rng == "all" else rng
        await _run_playlist(client, query.message, uid, entry["url"], entry["quality"], range_spec, status_msg=query.message)

    @bot.on_callback_query(_auth_filter() & filters.regex(r"^cancel:"))
    async def _cancel(client: Client, query: CallbackQuery):
        uid = int(query.data.split(":", 1)[1])
        ev = _CANCEL_EVENTS.get(uid)
        if ev:
            ev.set()
            await query.answer("Stopping...")
        else:
            await query.answer("Already finished.")

    # ── Auto-Menu on ANY Pasted YouTube Link ──
    @bot.on_message(filters.private & filters.text & ~filters.command(
        ["start", "help", "menu", "status", "dl", "ytdl", "yt", "pl", "ytpl", "playlist",
         "subs", "captions", "settarget", "target", "cleartarget", "setcookies", "clearcookies"]
    ) & _auth_filter())
    async def _auto_link(client: Client, message: Message):
        raw_text = (message.text or "").strip()
        uid = message.from_user.id
        # Accept custom playlist range like "4-31", "5-", "-10", or "7" during Step 2.
        if uid in _WAITING_RANGE and re.fullmatch(r"\d+\s*-\s*\d*|\d*\s*-\s*\d+|\d+", raw_text):
            token = _WAITING_RANGE.pop(uid, None)
            entry = _PENDING_PLAYLISTS.pop(token, None) if token else None
            if entry:
                clean_range = re.sub(r"\s+", "", raw_text)
                await _run_playlist(client, message, uid, entry["url"], entry["quality"], clean_range)
                return
        m = re.search(r"https?://(?:www\.|m\.)?(?:youtube\.com|youtu\.be)/\S+", raw_text)
        if not m:
            return
        try:
            url = yt_engine.validate_youtube_url(m.group(0))
        except ValueError:
            return
        await _show_link_menu(message, message.from_user.id, url)


async def main() -> None:
    global BOT_STATE
    threading.Thread(target=_start_health_server, daemon=True).start()
    bot = _create_bot()
    _register_handlers(bot)
    await bot.start()
    me = await bot.get_me()
    logger.info("YouTube Studio Bot started as @%s", me.username)
    await bot.set_bot_commands([
        BotCommand("start", "Open the visual dashboard"),
        BotCommand("status", "Check engine & cookie status"),
        BotCommand("settarget", "Set destination group/topic"),
        BotCommand("target", "View current destination"),
        BotCommand("cleartarget", "Reset destination to DM"),
        BotCommand("setcookies", "Upload Netscape cookies.txt"),
        BotCommand("clearcookies", "Clear local cookies"),
    ])
    BOT_STATE = "running"
    await idle()
    await bot.stop()


if __name__ == "__main__":
    asyncio.run(main())
