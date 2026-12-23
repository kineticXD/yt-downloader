"""Private, playlist-only Telegram downloader for a small Render instance."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from pyrogram import Client, filters, idle
from pyrogram.enums import ParseMode
from pyrogram.types import BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import yt_engine

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
)
logging.getLogger("pyrogram").setLevel(logging.WARNING)
logger = logging.getLogger("yt_playlist_bot")

API_ID = int(os.environ.get("API_ID", "0") or 0)
API_HASH = os.environ.get("API_HASH", "").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_ID = int(os.environ.get("OWNER_ID", "0") or 0)
ALLOWED_IDS: set[int] = {OWNER_ID} if OWNER_ID else set()
for raw_id in os.environ.get("ALLOWED_USER_IDS", "").split(","):
    if raw_id.strip().isdigit():
        ALLOWED_IDS.add(int(raw_id.strip()))

DATA_DIR = Path(os.environ.get("DATA_DIR", "/tmp/yt-playlist-bot-data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
TARGET_FILE = DATA_DIR / "targets.json"
CHECKPOINT_FILE = DATA_DIR / "playlist_resume.json"
ITEM_PAUSE = max(0.0, float(os.environ.get("ITEM_PAUSE_SECONDS", "5") or 3))

BOT_STATE = "starting"
STARTED_AT = time.monotonic()
DOWNLOAD_LOCK = asyncio.Lock()
CANCEL_EVENTS: dict[int, asyncio.Event] = {}
PENDING_PLAYLISTS: dict[str, dict[str, Any]] = {}
WAITING_RANGE: dict[int, str] = {}
PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)%")


def _auth_filter():
    async def check(_filter, _client, update) -> bool:
        user = getattr(update, "from_user", None)
        return bool(user and int(user.id) in ALLOWED_IDS)

    return filters.create(check)


def _remember_playlist(user_id: int, url: str) -> str:
    import secrets

    token = secrets.token_hex(4)
    PENDING_PLAYLISTS[token] = {"uid": user_id, "url": url, "quality": "480p"}
    while len(PENDING_PLAYLISTS) > 100:
        PENDING_PLAYLISTS.pop(next(iter(PENDING_PLAYLISTS)))
    return token


def _load_json(path: Path, fallback: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return fallback


def _atomic_json_write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    temp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp_path, path)


def _load_targets() -> dict[str, dict[str, Any]]:
    value = _load_json(TARGET_FILE, {})
    return value if isinstance(value, dict) else {}


def _save_targets(value: dict[str, dict[str, Any]]) -> None:
    _atomic_json_write(TARGET_FILE, value)


def _get_destination(message: Message, user_id: int) -> tuple[int, int | None]:
    target = _load_targets().get(str(user_id))
    if target and target.get("chat_id"):
        thread = target.get("thread_id")
        return int(target["chat_id"]), int(thread) if thread else None
    thread_id = getattr(message, "message_thread_id", None)
    return int(message.chat.id), int(thread_id) if thread_id else None


def _destination_label(user_id: int) -> str:
    target = _load_targets().get(str(user_id))
    if not target:
        return "This chat"
    label = str(target.get("title") or target.get("chat_id") or "Saved destination")
    if target.get("thread_id"):
        label += f" • Topic {target['thread_id']}"
    return label


class HealthHandler(BaseHTTPRequestHandler):
    def _respond(self, head_only: bool) -> None:
        path = self.path.split("?", 1)[0]
        if path not in {"/", "/health", "/ping", "/ready"}:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps({
            "ok": True,
            "service": "playlist-only-telegram-bot",
            "state": BOT_STATE,
            "uptime_seconds": int(time.monotonic() - STARTED_AT),
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self._respond(False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._respond(True)

    def log_message(self, _format: str, *_args) -> None:  # noqa: A003
        return


def _start_health_server() -> None:
    port = int(os.environ.get("PORT", "10000") or 10000)
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    logger.info("Health endpoint listening on port %s", port)
    server.serve_forever(poll_interval=1)


async def _safe_edit(message: Message, text: str, markup=None) -> None:
    try:
        await message.edit_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )
    except Exception as exc:
        logger.debug("Could not edit status message: %s", exc)


def _cancel_keyboard(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Stop playlist", callback_data=f"cancel:{user_id}")]])


def _dashboard_text(user_id: int) -> str:
    try:
        cookie_status = "configured" if yt_engine.load_cookie_file() else "not configured"
    except Exception:
        cookie_status = "invalid"
    return (
        "📚 <b>PLAYLIST DOWNLOADER</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Send a YouTube playlist link. Choose a quality and range, then videos are "
        "downloaded and uploaded <b>one at a time in playlist order</b>.\n\n"
        f"🎯 <b>Destination:</b> <code>{html.escape(_destination_label(user_id))}</code>\n"
        f"🍪 <b>Optional account cookies:</b> <code>{cookie_status}</code>\n"
        f"📦 <b>Batch limit:</b> <code>{yt_engine.MAX_PLAYLIST_ITEMS}</code> videos\n"
        "Use <code>/resume</code> to continue from the last saved position."
    )


def _dashboard_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📊 Status", callback_data="dash:status"),
            InlineKeyboardButton("🎯 Destination", callback_data="dash:target"),
        ],
        [
            InlineKeyboardButton("🍪 Cookie status", callback_data="dash:cookies"),
            InlineKeyboardButton("📖 Commands", callback_data="dash:help"),
        ],
    ])


def _playlist_quality_text(url: str, user_id: int) -> str:
    return (
        "📃 <b>YouTube playlist received</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 Destination: <code>{html.escape(_destination_label(user_id))}</code>\n"
        "Videos will be processed sequentially, with a short pause between items.\n\n"
        "<b>Step 1:</b> Choose video quality."
    )


def _playlist_quality_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("480p (recommended)", callback_data=f"plq:{token}:480p"),
            InlineKeyboardButton("720p", callback_data=f"plq:{token}:720p"),
        ],
        [
            InlineKeyboardButton("Best ≤720p", callback_data=f"plq:{token}:best"),
            InlineKeyboardButton("Cancel", callback_data=f"plq:{token}:cancel"),
        ],
    ])


def _playlist_range_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"⬇️ First batch (up to {yt_engine.MAX_PLAYLIST_ITEMS})", callback_data=f"plr:{token}:all")],
        [
            InlineKeyboardButton("1–10", callback_data=f"plr:{token}:1-10"),
            InlineKeyboardButton("11–20", callback_data=f"plr:{token}:11-20"),
        ],
        [
            InlineKeyboardButton("21–30", callback_data=f"plr:{token}:21-30"),
            InlineKeyboardButton("31–50", callback_data=f"plr:{token}:31-50"),
        ],
        [
            InlineKeyboardButton("1–5 (test)", callback_data=f"plr:{token}:1-5"),
            InlineKeyboardButton("Back", callback_data=f"plr:{token}:back"),
        ],
        [InlineKeyboardButton("Cancel", callback_data=f"plr:{token}:cancel")],
    ])


def _resume_instruction(url: str, quality: str, position: int, end_position: int) -> str:
    command = f"/pl {url} {quality} {position}-{end_position}"
    return f"\n\n<code>{html.escape(command[:1800])}</code>"


def _progress_card(
    position: int, end_position: int, title: str, raw_state: str, elapsed: int,
    url: str, quality: str,
) -> str:
    match = PERCENT_RE.search(raw_state or "")
    progress = f"\n<code>{yt_engine.render_progress_bar(float(match.group(1)))}</code>" if match else ""
    return (
        f"⏬ <b>Video {position}/{end_position}</b>\n"
        f"{html.escape(title[:100])}{progress}\n"
        f"<i>{html.escape((raw_state or 'Preparing…')[:110])} • {elapsed}s</i>"
        f"\n<i>Restart command if Render resets:</i>"
        f"{_resume_instruction(url, quality, position, end_position)}"
    )


def _write_checkpoint(
    url: str,
    quality: str,
    title: str,
    total: int,
    next_index: int,
    end_index: int,
) -> None:
    _atomic_json_write(CHECKPOINT_FILE, {
        "url": url,
        "quality": quality,
        "title": title,
        "total": total,
        "next_index": next_index,
        "end_index": end_index,
        "updated_at": int(time.time()),
    })


def _read_checkpoint() -> dict[str, Any] | None:
    value = _load_json(CHECKPOINT_FILE, None)
    if not isinstance(value, dict) or not value.get("url"):
        return None
    try:
        value["next_index"] = int(value["next_index"])
        value["end_index"] = int(value["end_index"])
        value["quality"] = str(value.get("quality") or "480p")
        if value["next_index"] > value["end_index"]:
            return None
        return value
    except (KeyError, TypeError, ValueError):
        return None


def _remove_checkpoint() -> None:
    try:
        CHECKPOINT_FILE.unlink()
    except FileNotFoundError:
        pass


async def _upload_video(
    client: Client,
    destination_chat: int,
    thread_id: int | None,
    media_path: Path,
    info: dict,
    caption: str,
    status_message: Message,
    position: int,
    end_position: int,
    user_id: int,
    playlist_url: str,
    quality: str,
) -> None:
    last_edit = [0.0]

    async def upload_progress(current: int, total: int, *_args) -> None:
        now = time.monotonic()
        if total <= 0 or (now - last_edit[0] < 4 and current < total):
            return
        last_edit[0] = now
        pct = current * 100.0 / total
        await _safe_edit(
            status_message,
            f"⬆️ <b>Uploading video {position}/{end_position}</b>\n"
            f"<code>{yt_engine.render_progress_bar(pct)}</code>\n"
            f"<i>{current / 1048576:.1f} / {total / 1048576:.1f} MB</i>"
            f"\n<i>Restart command:</i>"
            f"{_resume_instruction(playlist_url, quality, position, end_position)}",
            markup=_cancel_keyboard(user_id),
        )

    common = {
        "chat_id": destination_chat,
        "caption": caption[:1024],
        "parse_mode": ParseMode.DISABLED,
        "message_thread_id": thread_id,
        "progress": upload_progress,
    }
    if media_path.suffix.lower() == ".mp4":
        await client.send_video(
            video=str(media_path),
            duration=max(0, int(info.get("duration") or 0)),
            supports_streaming=True,
            **common,
        )
    else:
        await client.send_document(document=str(media_path), **common)


async def _run_playlist(
    client: Client,
    message: Message,
    user_id: int,
    url: str,
    quality: str,
    range_spec: str,
    status_message: Message | None = None,
) -> None:
    if DOWNLOAD_LOCK.locked():
        text = "⏳ Another playlist is already running. Please wait for it to finish."
        if status_message:
            await _safe_edit(status_message, text)
        else:
            await message.reply_text(text)
        return

    await DOWNLOAD_LOCK.acquire()
    destination_chat, thread_id = int(message.chat.id), None
    cancel_event = asyncio.Event()
    CANCEL_EVENTS[user_id] = cancel_event
    status = status_message
    uploaded = 0
    skipped: list[str] = []
    current_position = 1
    selected_end = 1
    playlist_title = "YouTube Playlist"
    entries: list[dict[str, str]] = []
    checkpoint_active = False

    try:
        destination_chat, thread_id = _get_destination(message, user_id)
        if status is None:
            status = await message.reply_text(
                "🔎 Scanning playlist…",
                reply_markup=_cancel_keyboard(user_id),
            )
        cookie_path = yt_engine.load_cookie_file()
        await _safe_edit(status, "🔎 <b>Reading playlist entries…</b>", markup=_cancel_keyboard(user_id))
        playlist_title, entries = await asyncio.to_thread(
            yt_engine.extract_playlist_sync, url, cookie_path, cancel_event
        )
        total = len(entries)
        start_index, selected_end = yt_engine.parse_playlist_range(range_spec, total)
        if not range_spec.strip():
            selected_end = min(selected_end, start_index + yt_engine.MAX_PLAYLIST_ITEMS - 1)
        elif selected_end - start_index + 1 > yt_engine.MAX_PLAYLIST_ITEMS:
            raise ValueError(
                f"This deployment processes at most {yt_engine.MAX_PLAYLIST_ITEMS} videos per batch. "
                f"Choose a smaller range, for example {start_index}-{start_index + yt_engine.MAX_PLAYLIST_ITEMS - 1}."
            )
        selected = entries[start_index - 1:selected_end]

        current_position = start_index
        _write_checkpoint(url, quality, playlist_title, total, current_position, selected_end)
        checkpoint_active = True
        await _safe_edit(
            status,
            f"📃 <b>{html.escape(playlist_title[:100])}</b>\n"
            f"Queue: <code>{start_index}–{selected_end}</code> of <code>{total}</code>\n"
            f"Quality: <code>{html.escape(quality)}</code> • Sequential mode",
            markup=_cancel_keyboard(user_id),
        )

        for position, entry in enumerate(selected, start=start_index):
            current_position = position
            if cancel_event.is_set():
                await _safe_edit(
                    status,
                    f"🛑 <b>Stopped by you.</b>\nUploaded this run: <code>{uploaded}</code>\n"
                    f"Resume from: <code>{position}</code> using <code>/resume</code>."
                    f"{_resume_instruction(url, quality, position, selected_end)}",
                )
                return

            video_dir = Path(tempfile.mkdtemp(prefix="ytpl-item-", dir="/tmp"))
            state = {"text": "Starting yt-dlp…"}
            video_started = time.monotonic()
            try:
                task = asyncio.create_task(asyncio.to_thread(
                    yt_engine.download_media_sync,
                    entry["url"], quality, video_dir, cookie_path, state, cancel_event,
                ))
                previous_card = ""
                while not task.done():
                    await asyncio.sleep(3)
                    elapsed = int(time.monotonic() - video_started)
                    card = _progress_card(
                        position, selected_end, entry.get("title") or "Video", state.get("text", ""), elapsed,
                        url, quality,
                    )
                    if card != previous_card:
                        previous_card = card
                        await _safe_edit(status, card, markup=_cancel_keyboard(user_id))
                media_path, info = await task
                info.setdefault("webpage_url", entry["url"])
                caption = yt_engine.build_youtube_caption(info, index=position, total=total)
            except yt_engine.YouTubeAccessError as exc:
                _write_checkpoint(url, quality, playlist_title, total, position, selected_end)
                checkpoint_active = True
                logger.warning("Stopping playlist at item %s due to %s: %s", position, exc.category, exc)
                explanation = {
                    "forbidden": "YouTube returned HTTP 403 for this cloud request.",
                    "rate_limited": "YouTube returned HTTP 429 (rate limiting).",
                    "verification_required": "YouTube requires an additional sign-in or verification step.",
                }.get(exc.category, "The source refused this request.")
                await _safe_edit(
                    status,
                    f"⚠️ <b>Playlist paused at video {position}</b>\n"
                    f"{html.escape(explanation)}\n\n"
                    f"Uploaded this run: <code>{uploaded}</code>\n"
                    f"Checkpoint saved. Try <code>/resume</code> later if access becomes available.\n"
                    f"<i>Manual restart command:</i>"
                    f"{_resume_instruction(url, quality, position, selected_end)}\n"
                    f"The bot will not rotate proxies or repeatedly retry a blocked request.",
                )
                return
            except Exception as exc:
                if cancel_event.is_set():
                    _write_checkpoint(url, quality, playlist_title, total, position, selected_end)
                    checkpoint_active = True
                    await _safe_edit(
                        status,
                        f"🛑 <b>Cancelled.</b> Resume position: <code>{position}</code>."
                        f"{_resume_instruction(url, quality, position, selected_end)}",
                    )
                    return
                category = getattr(exc, "category", "other")
                message_text = str(exc)
                logger.warning("Playlist item %s failed (%s): %s", position, category, message_text[:500])
                skipped.append(f"#{position} {entry.get('title', 'Untitled')[:36]}")
                # A single unavailable entry can be skipped, but do not keep burning
                # resources after multiple consecutive extraction failures.
                if category in {"timeout", "stalled", "runtime"}:
                    _write_checkpoint(url, quality, playlist_title, total, position, selected_end)
                    checkpoint_active = True
                    await _safe_edit(
                        status,
                        f"⚠️ <b>Playlist paused at video {position}</b>\n"
                        f"{html.escape(message_text[-450:])}\n"
                        f"Uploaded: <code>{uploaded}</code> • Skipped: <code>{len(skipped)}</code>\n"
                        f"Resume with <code>/resume</code> or use this command after a reset:"
                        f"{_resume_instruction(url, quality, position, selected_end)}",
                    )
                    return
                _write_checkpoint(url, quality, playlist_title, total, position + 1, selected_end)
                current_position = position + 1
                if ITEM_PAUSE and position < selected_end:
                    await asyncio.sleep(ITEM_PAUSE)
                continue
            else:
                try:
                    await _upload_video(
                        client,
                        destination_chat,
                        thread_id,
                        media_path,
                        info,
                        caption,
                        status,
                        position,
                        selected_end,
                        user_id,
                        url,
                        quality,
                    )
                except Exception as upload_exc:
                    _write_checkpoint(url, quality, playlist_title, total, position, selected_end)
                    checkpoint_active = True
                    logger.exception("Telegram upload failed at playlist position %s", position)
                    await _safe_edit(
                        status,
                        f"⚠️ <b>Telegram upload failed at video {position}</b>\n"
                        f"<code>{html.escape(str(upload_exc)[:400])}</code>\n"
                        f"Checkpoint saved. Use <code>/resume</code> to retry this video.",
                    )
                    return

                uploaded += 1
                current_position = position + 1
                _write_checkpoint(url, quality, playlist_title, total, current_position, selected_end)
                checkpoint_active = current_position <= selected_end
                if current_position <= selected_end:
                    await _safe_edit(
                        status,
                        f"✅ <b>Uploaded video {position}/{selected_end}</b>\n"
                        f"Next position: <code>{current_position}</code>.\n"
                        f"<i>Use this command if Render restarts:</i>"
                        f"{_resume_instruction(url, quality, current_position, selected_end)}",
                        markup=_cancel_keyboard(user_id),
                    )
                else:
                    await _safe_edit(
                        status,
                        f"✅ <b>Batch uploaded through video {position}/{total}</b>.\n"
                        f"Next range begins at <code>{selected_end + 1}</code> if the playlist has more videos.",
                    )
            finally:
                shutil.rmtree(video_dir, ignore_errors=True)

            if ITEM_PAUSE and position < selected_end:
                await asyncio.sleep(ITEM_PAUSE)

        _remove_checkpoint()
        checkpoint_active = False
        summary = (
            f"✅ <b>Batch finished</b>\n"
            f"📃 {html.escape(playlist_title[:100])}\n"
            f"Uploaded: <code>{uploaded}</code> • Skipped: <code>{len(skipped)}</code>\n"
            f"Processed range: <code>{start_index}–{selected_end}</code> of <code>{total}</code>"
        )
        if skipped:
            summary += "\nSkipped: " + html.escape(", ".join(skipped[:12]))
        if selected_end < total:
            summary += f"\nNext range begins at <code>{selected_end + 1}</code>."
        await _safe_edit(status, summary)
    except Exception as exc:
        logger.exception("Playlist job failed")
        if checkpoint_active and entries and current_position <= selected_end:
            try:
                _write_checkpoint(url, quality, playlist_title, len(entries), current_position, selected_end)
            except Exception:
                pass
        if status is not None:
            await _safe_edit(
                status,
                f"❌ <b>Playlist failed</b>\n<code>{html.escape(str(exc)[:700])}</code>" +
                (f"\nCheckpoint retained. Use <code>/resume</code>." if checkpoint_active else ""),
            )
    finally:
        CANCEL_EVENTS.pop(user_id, None)
        DOWNLOAD_LOCK.release()


async def _show_playlist_menu(message: Message, user_id: int, url: str) -> None:
    token = _remember_playlist(user_id, url)
    await message.reply_text(
        _playlist_quality_text(url, user_id),
        reply_markup=_playlist_quality_keyboard(token),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


def _create_bot() -> Client:
    missing = [name for name, value in {
        "API_ID": API_ID,
        "API_HASH": API_HASH,
        "BOT_TOKEN": BOT_TOKEN,
    }.items() if not value]
    if missing:
        raise RuntimeError("Missing environment variables: " + ", ".join(missing))
    if not ALLOWED_IDS:
        raise RuntimeError("Set OWNER_ID or ALLOWED_USER_IDS. The bot is private by default.")
    return Client(
        "yt_playlist_bot",
        api_id=API_ID,
        api_hash=API_HASH,
        bot_token=BOT_TOKEN,
        in_memory=True,
        workers=2,
        max_concurrent_transmissions=1,
        sleep_threshold=30,
    )


def _register_handlers(bot: Client) -> None:
    auth = _auth_filter()

    @bot.on_message(filters.command(["start", "help", "menu"]) & auth)
    async def start_handler(_client: Client, message: Message) -> None:
        await message.reply_text(
            _dashboard_text(message.from_user.id),
            reply_markup=_dashboard_keyboard(),
            parse_mode=ParseMode.HTML,
        )

    @bot.on_message(filters.command("status") & auth)
    async def status_handler(_client: Client, message: Message) -> None:
        try:
            import yt_dlp
            version = getattr(getattr(yt_dlp, "version", None), "__version__", "unknown")
        except Exception:
            version = "missing"
        try:
            cookies = "configured" if yt_engine.load_cookie_file() else "not configured"
        except Exception:
            cookies = "invalid"
        checkpoint = _read_checkpoint()
        checkpoint_text = f"video {checkpoint['next_index']}" if checkpoint else "none"
        await message.reply_text(
            "📊 <b>BOT STATUS</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            f"yt-dlp: <code>{html.escape(version)}</code>\n"
            f"Node.js: <code>{'available' if shutil.which('node') else 'not found'}</code>\n"
            f"FFmpeg: <code>{'available' if shutil.which('ffmpeg') else 'not found'}</code>\n"
            f"Cookies: <code>{cookies}</code>\n"
            f"Resume checkpoint: <code>{checkpoint_text}</code>\n"
            f"Destination: <code>{html.escape(_destination_label(message.from_user.id))}</code>\n"
            f"Uptime: <code>{int((time.monotonic() - STARTED_AT) // 60)} min</code>",
            parse_mode=ParseMode.HTML,
        )

    @bot.on_message(filters.command("settarget") & auth)
    async def settarget_handler(_client: Client, message: Message) -> None:
        user_id = message.from_user.id
        thread_id = getattr(message, "message_thread_id", None)
        targets = _load_targets()
        targets[str(user_id)] = {
            "chat_id": int(message.chat.id),
            "thread_id": int(thread_id) if thread_id else None,
            "title": str(message.chat.title or message.chat.first_name or message.chat.id),
        }
        _save_targets(targets)
        await message.reply_text(
            f"✅ Destination saved: <b>{html.escape(targets[str(user_id)]['title'])}</b>",
            parse_mode=ParseMode.HTML,
        )

    @bot.on_message(filters.command("target") & auth)
    async def target_handler(_client: Client, message: Message) -> None:
        await message.reply_text(
            f"🎯 Destination: <code>{html.escape(_destination_label(message.from_user.id))}</code>",
            parse_mode=ParseMode.HTML,
        )

    @bot.on_message(filters.command("cleartarget") & auth)
    async def cleartarget_handler(_client: Client, message: Message) -> None:
        targets = _load_targets()
        targets.pop(str(message.from_user.id), None)
        _save_targets(targets)
        await message.reply_text("✅ Destination reset to this chat.")

    @bot.on_message(filters.command("setcookies") & auth)
    async def setcookies_handler(client: Client, message: Message) -> None:
        if OWNER_ID and message.from_user.id != OWNER_ID:
            await message.reply_text("Only the configured owner can change cookies.")
            return
        replied = message.reply_to_message
        if not replied or not replied.document:
            await message.reply_text(
                "Reply to a Netscape-format <code>cookies.txt</code> file with <code>/setcookies</code>.",
                parse_mode=ParseMode.HTML,
            )
            return
        temp_dir = Path(tempfile.mkdtemp(prefix="yt-cookie-", dir="/tmp"))
        try:
            downloaded = await client.download_media(replied, file_name=str(temp_dir / "cookies.txt"))
            raw = Path(downloaded).read_bytes()
            yt_engine.save_cookies(raw)
            os.environ.pop("YT_COOKIES_B64", None)
            await message.reply_text(
                "✅ Cookie file stored in this running instance. It may be lost after a Render restart; "
                "use the YT_COOKIES_B64 environment secret for persistence.",
            )
        except Exception as exc:
            await message.reply_text(f"❌ {html.escape(str(exc)[:350])}")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    @bot.on_message(filters.command("clearcookies") & auth)
    async def clearcookies_handler(_client: Client, message: Message) -> None:
        removed = yt_engine.clear_cookies()
        await message.reply_text("✅ Local cookie file removed." if removed else "No local cookie file was present.")

    @bot.on_message(filters.command(["pl", "playlist", "ytpl"]) & auth)
    async def playlist_command(_client: Client, message: Message) -> None:
        args = (message.text or "").split()
        if len(args) < 2:
            await message.reply_text("Usage: <code>/pl PLAYLIST_URL [480p|720p|best] [range]</code>", parse_mode=ParseMode.HTML)
            return
        try:
            url = yt_engine.validate_youtube_url(args[1])
            quality = args[2].lower() if len(args) > 2 else "480p"
            if quality not in {"360p", "480p", "720p", "best"}:
                quality = "480p"
            range_spec = args[3] if len(args) > 3 else ""
        except ValueError as exc:
            await message.reply_text(f"❌ {html.escape(str(exc))}")
            return
        await _run_playlist(_client, message, message.from_user.id, url, quality, range_spec)

    @bot.on_message(filters.command("resume") & auth)
    async def resume_handler(client: Client, message: Message) -> None:
        checkpoint = _read_checkpoint()
        if not checkpoint:
            await message.reply_text(
                "There is no saved playlist checkpoint in this running instance. "
                "Render's free filesystem is temporary, so a redeploy/restart can erase it. "
                "Copy the /pl command with the next item number from the last progress message to continue."
            )
            return
        next_index = max(1, int(checkpoint["next_index"]))
        end_index = max(next_index, int(checkpoint["end_index"]))
        url = yt_engine.validate_youtube_url(str(checkpoint["url"]))
        await message.reply_text(f"▶️ Resuming at playlist position {next_index}…")
        await _run_playlist(
            client,
            message,
            message.from_user.id,
            url,
            str(checkpoint.get("quality") or "480p"),
            f"{next_index}-{end_index}",
        )

    @bot.on_callback_query(auth & filters.regex(r"^dash:"))
    async def dashboard_callback(_client: Client, query: CallbackQuery) -> None:
        action = query.data.split(":", 1)[1]
        user_id = query.from_user.id
        await query.answer()
        back = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="dash:home")]])
        if action == "home":
            await _safe_edit(query.message, _dashboard_text(user_id), _dashboard_keyboard())
        elif action == "status":
            checkpoint = _read_checkpoint()
            cp = f"video {checkpoint['next_index']}" if checkpoint else "none"
            await _safe_edit(
                query.message,
                f"📊 <b>STATUS</b>\n"
                f"yt-dlp: <code>{html.escape(__import__('yt_dlp').version.__version__)}</code>\n"
                f"Node: <code>{'available' if shutil.which('node') else 'missing'}</code>\n"
                f"FFmpeg: <code>{'available' if shutil.which('ffmpeg') else 'missing'}</code>\n"
                f"Resume checkpoint: <code>{cp}</code>",
                back,
            )
        elif action == "target":
            await _safe_edit(
                query.message,
                f"🎯 <b>DESTINATION</b>\nCurrent: <code>{html.escape(_destination_label(user_id))}</code>\n\n"
                "Add the bot to a group/forum topic and send <code>/settarget</code> there. "
                "Use <code>/cleartarget</code> to return to this chat.",
                back,
            )
        elif action == "cookies":
            await _safe_edit(
                query.message,
                "🍪 <b>OPTIONAL COOKIES</b>\n"
                "Cookies are only for content your own account is allowed to access.\n"
                "Configure <code>YT_COOKIES_B64</code> as a private Render environment secret, "
                "or send a Netscape cookies.txt file and reply with <code>/setcookies</code>. "
                "Do not share cookie files; they can grant account access.",
                back,
            )
        elif action == "help":
            await _safe_edit(
                query.message,
                "📖 <b>COMMANDS</b>\n"
                "• Send a playlist URL for the interactive menu.\n"
                "• <code>/pl URL 480p 4-31</code> downloads a custom range.\n"
                "• <code>/resume</code> continues from the saved position.\n"
                "• <code>/status</code> shows engine status.\n"
                "• <code>/settarget</code> / <code>/cleartarget</code> choose the destination.\n"
                "• <code>/setcookies</code> / <code>/clearcookies</code> manage optional cookies.\n\n"
                f"Batch limit: <code>{yt_engine.MAX_PLAYLIST_ITEMS}</code> videos per run.",
                back,
            )

    @bot.on_callback_query(auth & filters.regex(r"^plq:"))
    async def quality_callback(_client: Client, query: CallbackQuery) -> None:
        _, token, quality = query.data.split(":", 2)
        entry = PENDING_PLAYLISTS.get(token)
        if not entry or entry["uid"] != query.from_user.id:
            await query.answer("This menu expired. Send the playlist link again.", show_alert=True)
            return
        await query.answer()
        if quality == "cancel":
            PENDING_PLAYLISTS.pop(token, None)
            await _safe_edit(query.message, "🛑 Cancelled.")
            return
        entry["quality"] = quality
        WAITING_RANGE[query.from_user.id] = token
        await _safe_edit(
            query.message,
            f"✅ Quality: <code>{html.escape(quality)}</code>\n\n"
            "<b>Step 2:</b> Choose a playlist range, or type one yourself (for example <code>4-31</code>, <code>31-</code>, or <code>8</code>).",
            _playlist_range_keyboard(token),
        )

    @bot.on_callback_query(auth & filters.regex(r"^plr:"))
    async def range_callback(client: Client, query: CallbackQuery) -> None:
        _, token, selected_range = query.data.split(":", 2)
        entry = PENDING_PLAYLISTS.get(token)
        if not entry or entry["uid"] != query.from_user.id:
            await query.answer("This menu expired. Send the playlist link again.", show_alert=True)
            return
        await query.answer()
        if selected_range == "cancel":
            PENDING_PLAYLISTS.pop(token, None)
            WAITING_RANGE.pop(query.from_user.id, None)
            await _safe_edit(query.message, "🛑 Cancelled.")
            return
        if selected_range == "back":
            WAITING_RANGE.pop(query.from_user.id, None)
            await _safe_edit(query.message, _playlist_quality_text(entry["url"], query.from_user.id), _playlist_quality_keyboard(token))
            return
        PENDING_PLAYLISTS.pop(token, None)
        WAITING_RANGE.pop(query.from_user.id, None)
        range_spec = "" if selected_range == "all" else selected_range
        await _run_playlist(client, query.message, query.from_user.id, entry["url"], entry["quality"], range_spec, query.message)

    @bot.on_callback_query(auth & filters.regex(r"^cancel:"))
    async def cancel_callback(_client: Client, query: CallbackQuery) -> None:
        user_id = int(query.data.split(":", 1)[1])
        event = CANCEL_EVENTS.get(user_id)
        if event:
            event.set()
            await query.answer("Stopping after the current operation…")
        else:
            await query.answer("No active playlist.")

    @bot.on_message(filters.private & filters.text & ~filters.command(
        ["start", "help", "menu", "status", "pl", "playlist", "ytpl", "resume", "settarget", "target",
         "cleartarget", "setcookies", "clearcookies"]
    ) & auth)
    async def auto_playlist_link(_client: Client, message: Message) -> None:
        text = (message.text or "").strip()
        user_id = message.from_user.id
        # A plain number/range is accepted after the user has chosen quality.
        if user_id in WAITING_RANGE and re.fullmatch(r"\s*(?:\d+\s*-\s*\d*|\d*\s*-\s*\d+|\d+)\s*", text):
            token = WAITING_RANGE.pop(user_id, None)
            entry = PENDING_PLAYLISTS.pop(token, None) if token else None
            if entry:
                clean_range = re.sub(r"\s+", "", text)
                await _run_playlist(_client, message, user_id, entry["url"], entry["quality"], clean_range)
                return
        match = re.search(r"https?://(?:www\.|m\.)?(?:youtube\.com|youtu\.be)/\S+", text)
        if not match:
            return
        try:
            url = yt_engine.validate_youtube_url(match.group(0))
        except ValueError:
            await message.reply_text("Please send a YouTube playlist link containing <code>list=...</code>.", parse_mode=ParseMode.HTML)
            return
        await _show_playlist_menu(message, user_id, url)


async def main() -> None:
    global BOT_STATE
    threading.Thread(target=_start_health_server, name="health-http", daemon=True).start()
    bot = _create_bot()
    _register_handlers(bot)
    await bot.start()
    me = await bot.get_me()
    BOT_STATE = "running"
    logger.info("Playlist bot started as @%s", me.username)
    await bot.set_bot_commands([
        BotCommand("start", "Open playlist downloader"),
        BotCommand("pl", "Download a playlist range"),
        BotCommand("resume", "Resume the last playlist"),
        BotCommand("status", "Show downloader status"),
        BotCommand("settarget", "Set a group/topic destination"),
        BotCommand("target", "Show the current destination"),
        BotCommand("cleartarget", "Reset destination to this chat"),
        BotCommand("setcookies", "Set optional Netscape cookies"),
        BotCommand("clearcookies", "Remove local cookies"),
    ])
    try:
        await idle()
    finally:
        BOT_STATE = "stopping"
        await bot.stop()
        BOT_STATE = "stopped"


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
