"""Low-memory, sequential playlist engine for a private Telegram bot.

Uses yt-dlp's normal extractor/client selection. It does not rotate proxies,
forge tokens, or attempt to bypass access controls. A YouTube 403/429 stops the
queue so the bot does not waste time repeating the same blocked request.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

logger = logging.getLogger("yt_engine")

DATA_DIR = Path(os.environ.get("DATA_DIR", "/tmp/yt-playlist-bot-data"))
COOKIE_PATH = Path(os.environ.get("YT_COOKIES_FILE", str(DATA_DIR / "youtube_cookies.txt")))
MAX_PLAYLIST_ITEMS = max(1, int(os.environ.get("MAX_PLAYLIST_ITEMS", "50") or 50))
MAX_PLAYLIST_SCAN = max(1, int(os.environ.get("MAX_PLAYLIST_SCAN", "1000") or 1000))
MAX_YT_FILE_MB = max(0, int(os.environ.get("YT_MAX_FILE_MB", "1900") or 1900))
SOCKET_TIMEOUT = max(10, int(os.environ.get("YT_SOCKET_TIMEOUT", "20") or 20))
SCAN_TIMEOUT = max(30, int(os.environ.get("YT_SCAN_TIMEOUT", "120") or 120))
EXTRACT_TIMEOUT = max(30, int(os.environ.get("YT_EXTRACT_TIMEOUT", "120") or 120))
STALL_TIMEOUT = max(45, int(os.environ.get("YT_STALL_TIMEOUT", "180") or 180))
DOWNLOAD_TIMEOUT = max(300, int(os.environ.get("YT_DOWNLOAD_TIMEOUT", "3600") or 3600))
COOKIE_LOCK = threading.Lock()


class YouTubeError(RuntimeError):
    """An extraction or download failure, with a machine-readable category."""

    def __init__(self, message: str, category: str = "other") -> None:
        super().__init__(message)
        self.category = category


class YouTubeAccessError(YouTubeError):
    """YouTube or the source server refused automated access / rate-limited us."""


def validate_youtube_url(value: str) -> str:
    candidate = (value or "").strip().strip("<>()[]{}.,;\"'")
    if not candidate:
        raise ValueError("Send a YouTube playlist URL.")
    if not re.match(r"^https?://", candidate, re.IGNORECASE):
        candidate = "https://" + candidate
    try:
        parsed = urlsplit(candidate)
    except ValueError as exc:
        raise ValueError("That URL is not valid.") from exc

    host = (parsed.hostname or "").lower().rstrip(".")
    allowed = (
        host == "youtu.be"
        or host == "youtube.com"
        or host.endswith(".youtube.com")
        or host == "youtube-nocookie.com"
        or host.endswith(".youtube-nocookie.com")
    )
    if parsed.scheme not in {"http", "https"} or not allowed or not parsed.path:
        raise ValueError("Only YouTube playlist links are supported.")
    if parsed.username or parsed.password:
        raise ValueError("URLs containing login credentials are not accepted.")
    if not parse_qs(parsed.query).get("list"):
        raise ValueError("That link does not contain a playlist ID (list=...).")
    return candidate


def is_playlist_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return bool(parse_qs(parsed.query).get("list"))
    except ValueError:
        return False


def parse_playlist_range(spec: str, total: int) -> tuple[int, int]:
    """Parse a 1-based range: '', '1-10', '5-', '-8', or '3'."""
    if total <= 0:
        raise ValueError("The playlist contains no accessible entries.")
    raw = (spec or "").strip()
    if not raw:
        start, end = 1, total
    else:
        match = re.fullmatch(r"(\d+)?\s*-\s*(\d+)?", raw)
        if match:
            left, right = match.groups()
            if not left and not right:
                raise ValueError("Use a range such as 1-10, 5-, -8, or 3.")
            start = int(left) if left else 1
            end = int(right) if right else total
        elif re.fullmatch(r"\d+", raw):
            start = end = int(raw)
        else:
            raise ValueError("Use a range such as 1-10, 5-, -8, or 3.")

    start = max(1, start)
    end = min(total, end)
    if start > end:
        raise ValueError(f"Invalid range '{raw}' for a playlist with {total} entries.")
    return start, end


def format_selector(quality: str) -> str:
    q = (quality or "480p").lower()
    if q == "best":
        # Keep the free-tier memory and file-size profile predictable.
        return "bv*[height<=720][ext=mp4]+ba[ext=m4a]/bv*[height<=720]+ba/b[height<=720]/best[height<=720]"
    if q not in {"360p", "480p", "720p", "1080p"}:
        q = "480p"
    height = int(q[:-1])
    return (
        f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/"
        f"bv*[height<={height}]+ba/"
        f"b[height<={height}]/best"
    )


def is_netscape_cookies(raw: bytes) -> bool:
    if not raw or len(raw) > 2 * 1024 * 1024:
        return False
    try:
        text = raw.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        return False
    if "# Netscape HTTP Cookie File" in text or "# HTTP Cookie File" in text:
        return True
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        columns = line.split("\t")
        if len(columns) >= 7 and "youtube.com" in columns[0].lower():
            return True
    return False


def save_cookies(raw: bytes) -> Path:
    if not is_netscape_cookies(raw):
        raise ValueError("Invalid cookies file. Use Netscape cookies.txt format.")
    COOKIE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = COOKIE_PATH.with_name(COOKIE_PATH.name + ".tmp")
    temporary.write_bytes(raw)
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    os.replace(temporary, COOKIE_PATH)
    try:
        os.chmod(COOKIE_PATH, 0o600)
    except OSError:
        pass
    return COOKIE_PATH


def load_cookie_file() -> Path | None:
    """Load an optional Netscape cookie file; env secret takes precedence."""
    encoded = os.environ.get("YT_COOKIES_B64", "").strip()
    if encoded:
        compact = re.sub(r"\s+", "", encoded)
        compact += "=" * ((4 - len(compact) % 4) % 4)
        try:
            raw = base64.b64decode(compact, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("YT_COOKIES_B64 is not valid Base64.") from exc
        if not is_netscape_cookies(raw):
            raise ValueError("YT_COOKIES_B64 is not a Netscape cookies.txt file.")
        digest = hashlib.sha256(raw).hexdigest()
        with COOKIE_LOCK:
            existing_digest = None
            try:
                existing_digest = hashlib.sha256(COOKIE_PATH.read_bytes()).hexdigest()
            except OSError:
                pass
            if digest != existing_digest:
                save_cookies(raw)
        return COOKIE_PATH

    if COOKIE_PATH.is_file():
        try:
            raw = COOKIE_PATH.read_bytes()
        except OSError:
            return None
        if is_netscape_cookies(raw):
            return COOKIE_PATH
    return None


def clear_cookies() -> bool:
    os.environ.pop("YT_COOKIES_B64", None)
    try:
        COOKIE_PATH.unlink()
        return True
    except FileNotFoundError:
        return False


def build_youtube_caption(info: dict, index: int, total: int) -> str:
    title = str(info.get("title") or "YouTube video").strip()
    channel = str(info.get("uploader") or info.get("channel") or "").strip()
    description = re.sub(r"\n{3,}", "\n\n", str(info.get("description") or "").strip())
    webpage_url = str(info.get("webpage_url") or info.get("original_url") or "").strip()
    lines = [f"[{index}/{total}] {title}"]
    if channel:
        lines.append(f"Channel: {channel}")
    if description:
        lines.extend(["", description[:350]])
    if webpage_url:
        lines.extend(["", webpage_url])
    return "\n".join(lines)[:1024]


def classify_error(error_text: str) -> str:
    low = (error_text or "").lower()
    if "429" in low or "too many requests" in low or "rate limit" in low:
        return "rate_limited"
    if "403" in low or "forbidden" in low:
        return "forbidden"
    if "sign in to confirm" in low or "not a bot" in low or "bot verification" in low:
        return "verification_required"
    if "private video" in low or "video unavailable" in low or "unavailable" in low:
        return "unavailable"
    if "timed out" in low or "timeout" in low:
        return "timeout"
    return "other"


def _kill_process_tree(proc: subprocess.Popen) -> None:
    try:
        if hasattr(os, "killpg"):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=3)
    except Exception:
        pass


def _copy_cookie(cookie_path: Path | None, folder: Path) -> Path | None:
    if not cookie_path or not cookie_path.is_file():
        return None
    target = folder / "cookies.txt"
    try:
        shutil.copy2(cookie_path, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        return target
    except OSError:
        return cookie_path


def _communicate_cancellable(
    proc: subprocess.Popen,
    timeout: int,
    cancel_event: asyncio.Event | None,
) -> tuple[str, str]:
    """Drain stdout/stderr while polling timeout and cancellation (avoids pipe deadlocks)."""
    result: dict[str, str] = {}
    errors: list[BaseException] = []

    def collect() -> None:
        try:
            stdout, stderr = proc.communicate()
            result["stdout"] = stdout or ""
            result["stderr"] = stderr or ""
        except BaseException as exc:  # pragma: no cover - defensive thread boundary
            errors.append(exc)

    thread = threading.Thread(target=collect, daemon=True)
    thread.start()
    deadline = time.monotonic() + timeout
    while thread.is_alive():
        if cancel_event and cancel_event.is_set():
            _kill_process_tree(proc)
            raise YouTubeError("Playlist scan cancelled.", "cancelled")
        if time.monotonic() >= deadline:
            _kill_process_tree(proc)
            raise YouTubeError(f"Playlist scan timed out after {timeout}s.", "timeout")
        thread.join(timeout=0.25)
    if errors:
        raise YouTubeError(f"Could not read extractor output: {errors[0]}", "other")
    return result.get("stdout", ""), result.get("stderr", "")


def extract_playlist_sync(
    url: str,
    cookie_path: Path | None,
    cancel_event: asyncio.Event | None = None,
) -> tuple[str, list[dict]]:
    """Read the first MAX_PLAYLIST_SCAN playlist entries using flat extraction."""
    clean_url = validate_youtube_url(url)
    with tempfile.TemporaryDirectory(prefix="ytpl-scan-") as temp:
        folder = Path(temp)
        command = [
            sys.executable, "-m", "yt_dlp",
            "--flat-playlist",
            "--dump-single-json",
            "--playlist-end", str(MAX_PLAYLIST_SCAN),
            "--yes-playlist",
            "--no-warnings",
            "--no-cache-dir",
            "--force-ipv4",
            "--socket-timeout", str(SOCKET_TIMEOUT),
            "--retries", "2",
            "--extractor-retries", "2",
        ]
        cookies = _copy_cookie(cookie_path, folder)
        if cookies:
            command.extend(["--cookies", str(cookies)])
        command.append(clean_url)
        try:
            proc = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            raise YouTubeError(f"Could not start yt-dlp: {exc}", "runtime") from exc
        stdout, stderr = _communicate_cancellable(proc, SCAN_TIMEOUT, cancel_event)
        if proc.returncode != 0:
            message = (stderr or stdout or f"yt-dlp exited with code {proc.returncode}").strip()
            category = classify_error(message)
            cls = YouTubeAccessError if category in {"forbidden", "rate_limited", "verification_required"} else YouTubeError
            raise cls(message[-1200:], category)

    try:
        payload = json.loads(stdout or "{}")
    except json.JSONDecodeError as exc:
        raise YouTubeError(f"yt-dlp returned invalid playlist data: {exc}", "parse") from exc

    title = str(payload.get("title") or "YouTube Playlist").strip()
    entries: list[dict] = []
    for item in payload.get("entries") or []:
        if not isinstance(item, dict):
            continue
        video_id = str(item.get("id") or "").strip()
        item_url = str(item.get("webpage_url") or item.get("url") or "").strip()
        if not item_url.startswith(("http://", "https://")):
            if not video_id:
                continue
            item_url = f"https://www.youtube.com/watch?v={video_id}"
        entries.append({
            "id": video_id,
            "title": str(item.get("title") or video_id or "Untitled").strip(),
            "url": item_url,
        })

    if not entries:
        raise YouTubeError("No playlist entries were returned. The playlist may be empty, private, or inaccessible.", "empty")
    return title, entries


def _find_media(folder: Path, info: dict) -> Path | None:
    for key in ("filepath", "_filename"):
        value = info.get(key)
        if value and Path(value).is_file():
            return Path(value)
    for item in info.get("requested_downloads") or []:
        if isinstance(item, dict):
            value = item.get("filepath")
            if value and Path(value).is_file():
                return Path(value)
    extensions = {".mp4", ".m4v", ".mkv", ".webm", ".mov"}
    candidates = [
        path for path in folder.iterdir()
        if path.is_file() and path.suffix.lower() in extensions and not path.name.endswith(".part")
    ]
    return max(candidates, key=lambda path: path.stat().st_size) if candidates else None


def download_media_sync(
    url: str,
    quality: str,
    root_dir: Path,
    cookie_path: Path | None,
    progress_state: dict,
    cancel_event: asyncio.Event | None = None,
) -> tuple[Path, dict]:
    """Download exactly one playlist entry using yt-dlp's normal client selection."""
    root_dir.mkdir(parents=True, exist_ok=True)
    use_node = os.environ.get("YT_USE_NODE", "1").strip().lower() in {"1", "true", "yes"}
    node_binary = shutil.which("node") if use_node else None

    command = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist",
        "--newline",
        "--progress",
        "--no-colors",
        "--no-cache-dir",
        "--force-ipv4",
        "--socket-timeout", str(SOCKET_TIMEOUT),
        "--retries", "2",
        "--fragment-retries", "2",
        "--extractor-retries", "2",
        "--concurrent-fragments", "1",
        "--write-info-json",
        "--merge-output-format", "mp4",
        "--format", format_selector(quality),
        "--output", str(root_dir / "%(title).90B [%(id)s].%(ext)s"),
    ]
    if node_binary:
        command.extend(["--js-runtimes", f"node:{node_binary}"])
    cookies = _copy_cookie(cookie_path, root_dir)
    if cookies:
        command.extend(["--cookies", str(cookies)])
    if MAX_YT_FILE_MB:
        command.extend(["--max-filesize", f"{MAX_YT_FILE_MB}M"])
    command.append(url)

    progress_state["text"] = "Starting yt-dlp..."
    output_lines: list[str] = []
    started_download = threading.Event()
    last_activity = [time.monotonic()]
    try:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
    except OSError as exc:
        raise YouTubeError(f"Could not start yt-dlp: {exc}", "runtime") from exc

    def read_output() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            output_lines.append(line)
            if len(output_lines) > 100:
                del output_lines[:20]
            last_activity[0] = time.monotonic()
            low = line.lower()
            if "[download]" in low and "%" in line:
                started_download.set()
                detail = re.sub(r"\s+", " ", line.replace("[download]", "")).strip()
                progress_state["text"] = detail[:100]
            elif any(marker in line for marker in ("[Merger]", "[Fixup", "[Metadata]")):
                started_download.set()
                progress_state["text"] = line[:100]
            elif "destination:" in low:
                progress_state["text"] = line[-100:]

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    start_time = time.monotonic()
    extract_deadline = start_time + EXTRACT_TIMEOUT
    total_deadline = start_time + DOWNLOAD_TIMEOUT

    try:
        while proc.poll() is None:
            if cancel_event and cancel_event.is_set():
                _kill_process_tree(proc)
                raise YouTubeError("Cancelled by user.", "cancelled")
            now = time.monotonic()
            if not started_download.is_set() and now > extract_deadline:
                _kill_process_tree(proc)
                raise YouTubeError(f"yt-dlp did not start the media download within {EXTRACT_TIMEOUT}s.", "timeout")
            if started_download.is_set() and now - last_activity[0] > STALL_TIMEOUT:
                _kill_process_tree(proc)
                raise YouTubeError(f"Download made no progress for {STALL_TIMEOUT}s.", "stalled")
            if now > total_deadline:
                _kill_process_tree(proc)
                raise YouTubeError(f"Video download exceeded {DOWNLOAD_TIMEOUT}s.", "timeout")
            time.sleep(0.35)

        reader.join(timeout=5)
        if proc.returncode != 0:
            message = " | ".join(output_lines[-12:]) or f"yt-dlp exited with code {proc.returncode}"
            category = classify_error(message)
            cls = YouTubeAccessError if category in {"forbidden", "rate_limited", "verification_required"} else YouTubeError
            raise cls(message[-1500:], category)

        info: dict = {}
        info_candidates = list(root_dir.glob("*.info.json"))
        if info_candidates:
            try:
                info = json.loads(max(info_candidates, key=lambda p: p.stat().st_mtime).read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                info = {}
        media = _find_media(root_dir, info)
        if media is None:
            raise YouTubeError("yt-dlp finished but no video file was produced.", "missing_output")
        info.setdefault("webpage_url", url)
        return media, info
    except Exception:
        if proc.poll() is None:
            _kill_process_tree(proc)
        raise


def render_progress_bar(percent: float, width: int = 10) -> str:
    value = max(0.0, min(100.0, float(percent)))
    filled = int(round((value / 100.0) * width))
    return ("█" * filled) + ("░" * (width - filled)) + f" {value:.0f}%"
