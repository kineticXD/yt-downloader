"""Lightweight subprocess yt-dlp engine tuned for Render 512MB free tier.

Handles:
- Single YouTube videos / Shorts / MP3 audio
- Sequential playlist scanning & per-item download
- YouTube captions formatted cleanly for Telegram (1024-char limit)
- Official & auto-generated subtitles -> .srt + clean .txt transcript
- Safe Netscape cookie loading from YT_COOKIES_B64 or local file
- Killable OS subprocesses with extract timeout & stall timeout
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
from urllib.parse import urlsplit

try:
    from PIL import Image
except ImportError:
    Image = None

logger = logging.getLogger("yt_engine")

DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
COOKIE_PATH = Path(os.environ.get("YT_COOKIES_FILE", str(DATA_DIR / "youtube_cookies.txt")))
MAX_YT_FILE_MB = max(0, int(os.environ.get("YT_MAX_FILE_MB", "1900") or 1900))
SOCKET_TIMEOUT = max(10, int(os.environ.get("YT_SOCKET_TIMEOUT", "15") or 15))
CLIENT_TIMEOUT = max(15, int(os.environ.get("YT_CLIENT_TIMEOUT", "40") or 40))
STALL_TIMEOUT = max(25, int(os.environ.get("YT_STALL_TIMEOUT", "45") or 45))
MAX_PLAYLIST_ITEMS = max(1, int(os.environ.get("MAX_PLAYLIST_ITEMS", "100") or 100))

ALLOWED_QUALITIES = {"best", "2160p", "1440p", "1080p", "720p", "480p", "360p", "audio"}
_COOKIE_LOCK = threading.Lock()


class YouTubeError(RuntimeError):
    """Raised when extraction or download fails across all strategies."""


def validate_youtube_url(value: str) -> str:
    candidate = (value or "").strip().strip("<>[](){}.,;\"'")
    if not candidate:
        raise ValueError("Send a valid YouTube URL.")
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
        raise ValueError("Only YouTube video, Shorts, playlist, and youtu.be links are supported.")
    if parsed.username or parsed.password:
        raise ValueError("URLs with login credentials are not accepted.")
    return candidate


def is_playlist_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    path = (parsed.path or "").lower()
    qs = parsed.query or ""
    has_list = bool(re.search(r"(?:^|&)list=[^&]+", qs))
    has_video = bool(re.search(r"(?:^|&)v=[^&]+", qs))
    return has_list and (path.startswith("/playlist") or not has_video)


def parse_playlist_range(spec: str, total: int) -> tuple[int, int]:
    """Parse 1-based range like '', '1-10', '5-', '-8', or '3'."""
    if total <= 0:
        raise ValueError("Playlist contains no accessible videos.")
    raw = (spec or "").strip()
    if not raw:
        return 1, total
    m = re.fullmatch(r"(\d+)?\s*-\s*(\d+)?", raw)
    if m:
        s_str, e_str = m.groups()
        if not s_str and not e_str:
            raise ValueError("Range must look like 1-10, 5-, -8, or 3.")
        start = int(s_str) if s_str else 1
        end = int(e_str) if e_str else total
    elif re.fullmatch(r"\d+", raw):
        start = end = int(raw)
    else:
        raise ValueError("Range must look like 1-10, 5-, -8, or 3.")
    start = max(1, start)
    end = min(total, end)
    if start > end:
        raise ValueError(f"Invalid range '{raw}' for a playlist with {total} video(s).")
    return start, end


def build_youtube_caption(info: dict, index: int | None = None, total: int | None = None) -> str:
    """Format a Telegram caption from YouTube's own title, channel, description & link."""
    title = str(info.get("title") or "YouTube video").strip()
    uploader = str(info.get("uploader") or info.get("channel") or "").strip()
    desc = str(info.get("description") or "").strip()
    webpage_url = str(info.get("webpage_url") or info.get("original_url") or "").strip()

    header = f"[{index}/{total}] {title}" if (index is not None and total is not None) else title
    lines = [header]
    if uploader:
        lines.append(f"Channel: {uploader}")
    if desc:
        compact = re.sub(r"\n{3,}", "\n\n", desc).strip()
        if len(compact) > 550:
            compact = compact[:547].rstrip() + "..."
        lines.extend(["", compact])
    if webpage_url:
        lines.extend(["", webpage_url])
    return "\n".join(lines)[:1024]


def format_selector(quality: str) -> str:
    q = (quality or "720p").lower()
    if q == "audio":
        return "bestaudio/best"
    if q == "best":
        return "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/best"
    height = int(q[:-1])
    return (
        f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/"
        f"bv*[height<={height}]+ba/"
        f"b[height<={height}]/best[height<={height}]/best"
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
        cols = line.split("\t")
        if len(cols) >= 7 and "youtube.com" in cols[0].lower():
            return True
    return False


def save_cookies(raw: bytes) -> Path:
    if not is_netscape_cookies(raw):
        raise ValueError("Invalid format. Export YouTube cookies in Netscape cookies.txt format.")
    COOKIE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = COOKIE_PATH.with_name(COOKIE_PATH.name + ".tmp")
    tmp.write_bytes(raw)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, COOKIE_PATH)
    try:
        os.chmod(COOKIE_PATH, 0o600)
    except OSError:
        pass
    return COOKIE_PATH


def load_cookie_file() -> Path | None:
    encoded = os.environ.get("YT_COOKIES_B64", "").strip()
    if encoded:
        compact = re.sub(r"\s+", "", encoded)
        compact += "=" * ((4 - len(compact) % 4) % 4)
        try:
            raw = base64.b64decode(compact, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("YT_COOKIES_B64 is not valid Base64.") from exc
        if not is_netscape_cookies(raw):
            raise ValueError("YT_COOKIES_B64 decoded, but is not a valid Netscape cookies.txt.")
        digest = hashlib.sha256(raw).hexdigest()
        with _COOKIE_LOCK:
            current = None
            try:
                current = hashlib.sha256(COOKIE_PATH.read_bytes()).hexdigest()
            except OSError:
                pass
            if current != digest:
                save_cookies(raw)
        return COOKIE_PATH

    if COOKIE_PATH.is_file():
        try:
            raw = COOKIE_PATH.read_bytes()
        except OSError:
            return None
        if raw and is_netscape_cookies(raw):
            return COOKIE_PATH
    return None


def clear_cookies() -> bool:
    os.environ.pop("YT_COOKIES_B64", None)
    if COOKIE_PATH.is_file():
        COOKIE_PATH.unlink()
        return True
    return False


def srt_to_plain_text(srt_text: str) -> str:
    """Strip SRT sequence numbers, timestamps, and inline tags into a readable transcript."""
    lines: list[str] = []
    seen_last = ""
    for raw in (srt_text or "").splitlines():
        s = raw.strip()
        if not s:
            continue
        if re.fullmatch(r"\d+", s):
            continue
        if "-->" in s:
            continue
        if s.upper().startswith(("WEBVTT", "KIND:", "LANGUAGE:")):
            continue
        cleaned = re.sub(r"<[^>]+>", "", s).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)
        if not cleaned or cleaned == seen_last:
            continue
        lines.append(cleaned)
        seen_last = cleaned
    return "\n".join(lines).strip()


def prepare_thumbnail(attempt_dir: Path) -> str | None:
    candidates = [
        p for p in attempt_dir.iterdir()
        if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
    ]
    if not candidates:
        return None
    src = max(candidates, key=lambda x: x.stat().st_mtime)
    out = attempt_dir / "yt_thumb.jpg"
    try:
        if Image is None:
            return None
        with Image.open(src) as img:
            img = img.convert("RGB")
            img.thumbnail((320, 320), Image.Resampling.LANCZOS)
            quality = 85
            img.save(out, format="JPEG", quality=quality, optimize=True)
            while out.stat().st_size > 200 * 1024 and quality > 45:
                quality -= 8
                img.save(out, format="JPEG", quality=quality, optimize=True)
        return str(out) if out.stat().st_size <= 200 * 1024 else None
    except Exception:
        return None


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if hasattr(os, "killpg"):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=3)
    except Exception:
        pass


def _build_attempts(cookie_path: Path | None) -> list[tuple[str, Path | None]]:
    if cookie_path:
        return [
            ("web_safari", cookie_path),
            ("web_embedded", cookie_path),
            ("tv", cookie_path),
            ("mweb", cookie_path),
            ("default", cookie_path),
            # Fallback without cookies in case the cookie account is flagged/restricted
            ("android_vr", None),
            ("default", None),
        ]
    return [
        ("android_vr", None),
        ("tv", None),
        ("web_safari", None),
        ("mweb", None),
        ("default", None),
    ]


def _classify_error(err: str) -> str:
    low = (err or "").lower()
    if "not a bot" in low or "sign in to confirm" in low:
        return "bot-verification challenge"
    if "rotated" in low and "cookies" in low:
        return "cookies rotated/expired"
    if "requested format is not available" in low or "only images are available" in low:
        return "no compatible formats (check Node/yt-dlp-ejs)"
    if "private video" in low or "video unavailable" in low:
        return "private or unavailable video"
    if "429" in low:
        return "rate-limited (429)"
    if "403" in low:
        return "forbidden (403)"
    return "yt-dlp error"


def _copy_cookie_attempt(cookie_path: Path | None, out_dir: Path) -> Path | None:
    if not cookie_path or not cookie_path.is_file():
        return None
    copy_path = out_dir / "cookies_attempt.txt"
    try:
        shutil.copy2(cookie_path, copy_path)
        return copy_path
    except OSError:
        return cookie_path


def _find_media_file(info: dict, out_dir: Path) -> Path | None:
    for key in ("filepath", "_filename"):
        val = info.get(key)
        if val and Path(val).is_file():
            return Path(val)
    for item in (info.get("requested_downloads") or []):
        if isinstance(item, dict) and item.get("filepath") and Path(item["filepath"]).is_file():
            return Path(item["filepath"])
    media_exts = {".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".opus"}
    cands = [p for p in out_dir.iterdir() if p.is_file() and p.suffix.lower() in media_exts]
    return max(cands, key=lambda p: p.stat().st_size) if cands else None


def extract_playlist_sync(
    url: str,
    cookie_path: Path | None,
    cancel_event: asyncio.Event | None = None,
) -> tuple[str, list[dict]]:
    """Fast flat playlist scan using a killable yt-dlp subprocess."""
    with tempfile.TemporaryDirectory(prefix="ytpl-scan-") as tmp:
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--flat-playlist",
            "--dump-single-json",
            "--no-warnings",
            "--no-cache-dir",
            "--force-ipv4",
            "--socket-timeout", str(SOCKET_TIMEOUT),
        ]
        proxy = get_proxy_url()
        if proxy:
            cmd.extend(["--proxy", proxy])
        ck = _copy_cookie_attempt(cookie_path, Path(tmp))
        if ck:
            cmd.extend(["--cookies", str(ck)])
        cmd.append(url)

        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        deadline = time.monotonic() + 60.0
        while proc.poll() is None:
            if cancel_event and cancel_event.is_set():
                _kill_tree(proc)
                raise YouTubeError("Playlist scan cancelled.")
            if time.monotonic() > deadline:
                _kill_tree(proc)
                raise YouTubeError("Playlist scan timed out (60s).")
            time.sleep(0.25)
        stdout, stderr = proc.communicate(timeout=5)
        if proc.returncode != 0:
            raise YouTubeError(f"Could not read playlist: {(stderr or stdout or 'unknown error')[:400]}")
        payload = json.loads(stdout or "{}")

    title = str(payload.get("title") or "YouTube Playlist").strip()
    entries: list[dict] = []
    for item in (payload.get("entries") or []):
        if not isinstance(item, dict):
            continue
        vid_id = str(item.get("id") or "").strip()
        raw_url = str(item.get("url") or "").strip()
        entry_url = raw_url if raw_url.startswith("http") else (f"https://www.youtube.com/watch?v={vid_id}" if vid_id else "")
        if not entry_url:
            continue
        entries.append({
            "id": vid_id,
            "title": str(item.get("title") or vid_id or "Untitled").strip(),
            "url": entry_url,
        })
    return title, entries


def download_media_sync(
    url: str,
    quality: str,
    root_dir: Path,
    cookie_path: Path | None,
    progress_state: dict,
    cancel_event: asyncio.Event | None = None,
) -> tuple[Path, dict]:
    """Download one YouTube video/Short/audio using low-RAM subprocess attempts."""
    use_node = os.environ.get("YT_USE_NODE", "1").strip().lower() in {"1", "true", "yes"}
    has_node = bool(shutil.which("node"))
    attempts = _build_attempts(cookie_path)
    failures: list[str] = []
    cobalt_tried = False
    if os.environ.get("COBALT_PREFER", "1").strip().lower() in {"1", "true", "yes"} and (get_cobalt_urls() or is_cobalt_auto_discover_enabled()):
        cobalt_tried = True
        try:
            return _cobalt_fallback_sync(url, quality, root_dir, progress_state, cancel_event)
        except Exception as c_exc:
            if cancel_event and cancel_event.is_set():
                raise
            failures.append(f"cobalt: {str(c_exc)[:220]}")

    for idx, (client_name, ck_source) in enumerate(attempts, start=1):
        if cancel_event and cancel_event.is_set():
            raise YouTubeError("Cancelled by user.")

        attempt_dir = root_dir / f"a{idx}_{client_name}"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        progress_state["text"] = f"Trying {client_name} ({idx}/{len(attempts)})..."

        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--no-playlist",
            "--newline",
            "--progress",
            "--no-colors",
            "--no-part",
            "--no-continue",
            "--no-cache-dir",
            "--force-ipv4",
            "--http-chunk-size", "10M",
            "--write-thumbnail",
            "--write-info-json",
            "--force-overwrites",
            "--socket-timeout", str(SOCKET_TIMEOUT),
            "--retries", "1",
            "--fragment-retries", "2",
            "--extractor-retries", "1",
            "--concurrent-fragments", os.environ.get("YT_CONCURRENT_FRAGMENTS", "1"),
            "--extractor-args", f"youtube:player_client={client_name}",
            "-f", format_selector(quality),
            "-o", str(attempt_dir / "%(title).95s [%(id)s].%(ext)s"),
        ]
        node_bin = shutil.which("node")
        if use_node and node_bin:
            cmd.extend(["--js-runtimes", f"node:{node_bin}"])
        if os.environ.get("YT_EJS_REMOTE", "0").strip().lower() in {"1", "true", "yes"}:
            cmd.extend(["--remote-components", "ejs:github"])
        proxy = get_proxy_url()
        if proxy:
            cmd.extend(["--proxy", proxy])
        ck = _copy_cookie_attempt(ck_source, attempt_dir)
        if ck:
            cmd.extend(["--cookies", str(ck)])
        if quality == "audio":
            cmd.extend(["-x", "--audio-format", "mp3", "--audio-quality", "192K"])
        else:
            cmd.extend(["--merge-output-format", "mp4"])
        if MAX_YT_FILE_MB:
            cmd.extend(["--max-filesize", f"{MAX_YT_FILE_MB}M"])
        cmd.append(url)

        proc: subprocess.Popen | None = None
        lines: list[str] = []
        started_dl = threading.Event()
        last_activity = [time.monotonic()]
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, errors="replace", start_new_session=True,
            )

            def _reader() -> None:
                assert proc is not None and proc.stdout is not None
                for raw in proc.stdout:
                    line = raw.strip()
                    if not line:
                        continue
                    lines.append(line)
                    if len(lines) > 80:
                        lines.pop(0)
                    if "[download]" in line and "%" in line:
                        started_dl.set()
                        last_activity[0] = time.monotonic()
                        detail = re.sub(r"\s+", " ", line.replace("[download]", "")).strip()[:72]
                        progress_state["text"] = f"{client_name}: {detail}"
                    elif "[Merger]" in line or "[ExtractAudio]" in line:
                        started_dl.set()
                        last_activity[0] = time.monotonic()
                        progress_state["text"] = f"{client_name}: merging/processing media..."

            reader = threading.Thread(target=_reader, daemon=True)
            reader.start()

            extract_deadline = time.monotonic() + CLIENT_TIMEOUT
            total_deadline = time.monotonic() + max(240, CLIENT_TIMEOUT * 6)
            while proc.poll() is None:
                if cancel_event and cancel_event.is_set():
                    _kill_tree(proc)
                    raise YouTubeError("Cancelled by user.")
                now = time.monotonic()
                if not started_dl.is_set() and now > extract_deadline:
                    _kill_tree(proc)
                    raise TimeoutError(f"{client_name} timed out extracting ({CLIENT_TIMEOUT}s)")
                if started_dl.is_set() and (now - last_activity[0]) > STALL_TIMEOUT:
                    _kill_tree(proc)
                    raise TimeoutError(f"{client_name} stalled for {STALL_TIMEOUT}s")
                if now > total_deadline:
                    _kill_tree(proc)
                    raise TimeoutError(f"{client_name} exceeded total timeout")
                time.sleep(0.3)

            reader.join(timeout=2)
            if proc.returncode != 0:
                key_lines = [
                    ln for ln in lines
                    if any(k in ln.lower() for k in ("ejs", "challenge", "node", "javascript", "heap", "memory", "sabr", "error:", "warning:"))
                ]
                chosen = (key_lines[-5:] if key_lines else lines[-4:])
                tail = " | ".join(chosen) or f"exit code {proc.returncode}"
                raise RuntimeError(tail[:800])

            info: dict = {}
            info_files = list(attempt_dir.glob("*.info.json"))
            if info_files:
                try:
                    info = json.loads(info_files[0].read_text(encoding="utf-8", errors="replace"))
                except Exception:
                    info = {}

            downloaded = _find_media_file(info, attempt_dir)
            if not downloaded:
                raise RuntimeError("yt-dlp finished but no media file was produced.")
            info.setdefault("webpage_url", url)
            return downloaded, info
        except Exception as exc:  # noqa: BLE001
            if proc is not None and proc.poll() is None:
                _kill_tree(proc)
            if cancel_event and cancel_event.is_set():
                raise
            err_str = re.sub(r"\s+", " ", str(exc)).strip()[:400]
            cat = _classify_error(err_str)
            logger.warning("Attempt %s/%s (%s) failed [%s]: %s", idx, len(attempts), client_name, cat, err_str)
            failures.append(f"{idx}. {client_name}: {cat}")
            shutil.rmtree(attempt_dir, ignore_errors=True)

    if not cobalt_tried and (get_cobalt_urls() or is_cobalt_auto_discover_enabled()):
        try:
            return _cobalt_fallback_sync(url, quality, root_dir, progress_state, cancel_event)
        except Exception as c_exc:
            failures.append(f"cobalt: {str(c_exc)[:220]}")
    raise YouTubeError("All YouTube clients failed:\n" + "\n".join(failures))


def download_subtitles_sync(
    url: str,
    lang: str,
    root_dir: Path,
    cookie_path: Path | None,
) -> tuple[str, Path, Path]:
    """Download official or auto-generated subtitles and produce (.srt, .txt)."""
    clean_lang = re.sub(r"[^a-zA-Z0-9_-]", "", lang or "en") or "en"
    out_dir = root_dir / "subs"
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist",
        "--skip-download",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs", f"{clean_lang},en.*",
        "--convert-subs", "srt",
        "--write-info-json",
        "--no-cache-dir",
        "--force-ipv4",
        "--socket-timeout", str(SOCKET_TIMEOUT),
        "-o", str(out_dir / "%(title).80s [%(id)s].%(ext)s"),
    ]
    if os.environ.get("YT_USE_NODE", "1").strip().lower() in {"1", "true", "yes"} and shutil.which("node"):
        cmd.extend(["--js-runtimes", "node"])
    proxy = get_proxy_url()
    if proxy:
        cmd.extend(["--proxy", proxy])
    ck = _copy_cookie_attempt(cookie_path, out_dir)
    if ck:
        cmd.extend(["--cookies", str(ck)])
    cmd.append(url)

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, start_new_session=True,
    )
    deadline = time.monotonic() + 60.0
    while proc.poll() is None:
        if time.monotonic() > deadline:
            _kill_tree(proc)
            raise YouTubeError("Subtitle extraction timed out (60s).")
        time.sleep(0.25)
    out, _ = proc.communicate(timeout=5)
    srt_files = sorted(out_dir.glob("*.srt"))
    if not srt_files:
        raise YouTubeError(f"No subtitles found for '{clean_lang}'. {(out or '')[-300:]}")
    srt_path = srt_files[0]
    title = srt_path.stem
    info_files = list(out_dir.glob("*.info.json"))
    if info_files:
        try:
            info = json.loads(info_files[0].read_text(encoding="utf-8", errors="replace"))
            title = str(info.get("title") or title).strip()
        except Exception:
            pass
    txt_path = out_dir / f"{srt_path.stem}.txt"
    plain = srt_to_plain_text(srt_path.read_text(encoding="utf-8", errors="replace"))
    txt_path.write_text(plain or "(empty transcript)", encoding="utf-8")
    return title, srt_path, txt_path



def get_proxy_url() -> str:
    return os.environ.get("YT_PROXY", "").strip()


_COBALT_CACHE: dict[str, object] = {"ts": 0.0, "urls": []}
_COBALT_FAILED_UNTIL: dict[str, float] = {}
_COBALT_CACHE_TTL = 300.0
_COBALT_FAIL_COOLDOWN = 120.0
_COBALT_SEED_URLS = ("https://cobalt.cloudwaddie.com",)
_COBALT_DIRECTORY_TESTS_URL = "https://cobalt.directory/api/tests"
_COBALT_DIRECTORY_WORKING_URL = "https://cobalt.directory/api/working?type=api"


def is_cobalt_auto_discover_enabled() -> bool:
    return os.environ.get("COBALT_AUTO_DISCOVER", "1").strip().lower() in {"1", "true", "yes", "on"}


def get_cobalt_urls() -> list[str]:
    raw = os.environ.get("COBALT_API_URL", "").strip()
    if not raw:
        return []
    return [u.strip().rstrip("/") for u in raw.split(",") if u.strip()]


def _normalize_cobalt_url(raw: str) -> str:
    u = str(raw or "").strip().rstrip("/")
    if not u:
        return ""
    if not u.startswith(("http://", "https://")):
        u = "https://" + u
    return u.rstrip("/")


def parse_cobalt_directory_response(data: object) -> list[str]:
    """Parse working non-Turnstile YouTube Cobalt API endpoints from cobalt.directory JSON."""
    candidates: list[tuple[float, str]] = []
    if isinstance(data, dict):
        inner = data.get("data") if isinstance(data.get("data"), dict) else None
        if inner and isinstance(inner.get("youtube"), list):
            for item in inner["youtube"]:
                u = _normalize_cobalt_url(item if isinstance(item, str) else (item.get("api") if isinstance(item, dict) else ""))
                if u:
                    candidates.append((100.0, u))
        entries = data.get("instances") or data.get("results") or data.get("data")
        if isinstance(entries, dict):
            entries = list(entries.values())
        elif not isinstance(entries, list):
            entries = list(data.values())
        for item in entries:
            if isinstance(item, str):
                u = _normalize_cobalt_url(item)
                if u:
                    candidates.append((50.0, u))
                continue
            if not isinstance(item, dict):
                continue
            if item.get("turnstile") is True:
                continue
            api_url = _normalize_cobalt_url(item.get("api") or item.get("url") or item.get("endpoint") or "")
            if not api_url:
                continue
            services = item.get("services") or item.get("tests") or {}
            yt_status = None
            if isinstance(services, dict):
                yt_entry = services.get("youtube")
                if isinstance(yt_entry, bool):
                    yt_status = yt_entry
                elif isinstance(yt_entry, dict):
                    yt_status = yt_entry.get("working") if "working" in yt_entry else yt_entry.get("ok")
                    if yt_status is None and "status" in yt_entry:
                        yt_status = str(yt_entry["status"]).lower() in {"ok", "pass", "working", "true"}
                elif isinstance(yt_entry, str):
                    yt_status = yt_entry.lower() in {"ok", "pass", "working", "true"}
            if yt_status is False:
                continue
            score = float(item.get("score") or (100.0 if yt_status else 50.0))
            candidates.append((score, api_url))
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, str):
                u = _normalize_cobalt_url(item)
                if u:
                    candidates.append((50.0, u))
            elif isinstance(item, dict) and not item.get("turnstile"):
                api_url = _normalize_cobalt_url(item.get("api") or item.get("url") or item.get("endpoint") or "")
                if api_url:
                    candidates.append((float(item.get("score") or 50.0), api_url))

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    seen: set[str] = set()
    out: list[str] = []
    for _, u in candidates:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def fetch_cobalt_directory_urls(force_refresh: bool = False) -> list[str]:
    """Fetch and cache live working YouTube Cobalt API instances from cobalt.directory."""
    import urllib.request

    now = time.monotonic()
    cached = _COBALT_CACHE.get("urls") or []
    cached_ts = float(_COBALT_CACHE.get("ts") or 0.0)
    if not force_refresh and cached and (now - cached_ts) < _COBALT_CACHE_TTL:
        return list(cached)  # type: ignore[arg-type]

    found: list[str] = []
    for tracker_url in (_COBALT_DIRECTORY_TESTS_URL, _COBALT_DIRECTORY_WORKING_URL):
        try:
            req = urllib.request.Request(
                tracker_url,
                headers={"Accept": "application/json", "User-Agent": "yt-studio-bot/1.0"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            found = parse_cobalt_directory_response(data)
            if found:
                logger.info("Discovered %s Cobalt API instances from %s", len(found), tracker_url)
                break
        except Exception as exc:
            logger.warning("Cobalt directory fetch failed (%s): %s", tracker_url, exc)

    _COBALT_CACHE["ts"] = now
    _COBALT_CACHE["urls"] = found
    return list(found)


def resolve_cobalt_urls(limit: int = 6) -> list[str]:
    """Return prioritized Cobalt API URLs: env COBALT_API_URL, live directory, seed fallback."""
    now = time.monotonic()
    combined: list[str] = []
    seen: set[str] = set()

    def _add(items: list[str] | tuple[str, ...]) -> None:
        for raw in items:
            u = _normalize_cobalt_url(raw)
            if not u or u in seen:
                continue
            seen.add(u)
            combined.append(u)

    _add(get_cobalt_urls())
    if is_cobalt_auto_discover_enabled():
        _add(fetch_cobalt_directory_urls())
        _add(_COBALT_SEED_URLS)

    healthy = [u for u in combined if float(_COBALT_FAILED_UNTIL.get(u, 0.0)) <= now]
    chosen = healthy if healthy else combined
    return chosen[:max(1, limit)]


def build_cobalt_payload(url: str, quality: str) -> dict:
    """Build a Cobalt v10 JSON request body for video or audio."""
    q = (quality or "720p").lower()
    if q == "audio":
        return {
            "url": url,
            "downloadMode": "audio",
            "audioFormat": "mp3",
            "audioBitrate": "192",
        }
    vq = "max" if q == "best" else q.replace("p", "")
    if vq not in {"max", "2160", "1440", "1080", "720", "480", "360", "240", "144"}:
        vq = "720"
    return {
        "url": url,
        "downloadMode": "auto",
        "videoQuality": vq,
        "youtubeVideoCodec": "h264",
    }


def _cobalt_fallback_sync(
    url: str,
    quality: str,
    root_dir: Path,
    progress_state: dict,
    cancel_event: asyncio.Event | None = None,
) -> tuple[Path, dict]:
    """Try configured Cobalt API instance(s) and stream the file in 1MB chunks (low RAM)."""
    import urllib.error
    import urllib.request

    endpoints = resolve_cobalt_urls(limit=6)
    if not endpoints:
        raise YouTubeError("No Cobalt API instances available.")

    api_key = os.environ.get("COBALT_API_KEY", "").strip()
    payload_bytes = json.dumps(build_cobalt_payload(url, quality)).encode("utf-8")
    errors: list[str] = []

    for idx, endpoint in enumerate(endpoints, start=1):
        if cancel_event and cancel_event.is_set():
            raise YouTubeError("Cancelled by user.")
        progress_state["text"] = f"Trying Cobalt fallback ({idx}/{len(endpoints)})..."
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "yt-studio-bot/1.0",
        }
        if api_key:
            headers["Authorization"] = f"Api-Key {api_key}"
        req = urllib.request.Request(endpoint, data=payload_bytes, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            _COBALT_FAILED_UNTIL[endpoint] = time.monotonic() + _COBALT_FAIL_COOLDOWN
            errors.append(f"{endpoint}: {str(exc)[:120]}")
            continue

        status = str(data.get("status") or "").lower()
        dl_url = str(data.get("url") or "").strip()
        if status not in {"tunnel", "redirect"} or not dl_url:
            err_code = (data.get("error") or {}).get("code") if isinstance(data.get("error"), dict) else data.get("text")
            _COBALT_FAILED_UNTIL[endpoint] = time.monotonic() + _COBALT_FAIL_COOLDOWN
            errors.append(f"{endpoint}: status={status or 'unknown'} ({err_code or 'no url'})")
            continue

        out_dir = root_dir / f"cobalt_{idx}"
        out_dir.mkdir(parents=True, exist_ok=True)
        raw_name = str(data.get("filename") or ("audio.mp3" if quality == "audio" else "video.mp4"))
        safe_name = re.sub(r'[\\/:*?"<>|]+', "_", raw_name).strip()[:120] or "media.mp4"
        dest = out_dir / safe_name

        progress_state["text"] = "Cobalt: downloading stream..."
        dl_req = urllib.request.Request(dl_url, headers={"User-Agent": "Mozilla/5.0"})
        downloaded_bytes = 0
        try:
            with urllib.request.urlopen(dl_req, timeout=60) as stream, dest.open("wb") as fh:
                total = int(stream.headers.get("Content-Length") or 0)
                while True:
                    if cancel_event and cancel_event.is_set():
                        raise YouTubeError("Cancelled by user.")
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    fh.write(chunk)
                    downloaded_bytes += len(chunk)
                    if total > 0:
                        pct = (downloaded_bytes / total) * 100.0
                        progress_state["text"] = f"Cobalt: {pct:.1f}% ({downloaded_bytes / (1024 * 1024):.1f} MB)"
                    else:
                        progress_state["text"] = f"Cobalt: {downloaded_bytes / (1024 * 1024):.1f} MB"
                    if MAX_YT_FILE_MB and downloaded_bytes > MAX_YT_FILE_MB * 1024 * 1024:
                        raise RuntimeError(f"File exceeds YT_MAX_FILE_MB={MAX_YT_FILE_MB}")
        except Exception as exc:
            dest.unlink(missing_ok=True)
            _COBALT_FAILED_UNTIL[endpoint] = time.monotonic() + _COBALT_FAIL_COOLDOWN
            errors.append(f"{endpoint}: stream error ({str(exc)[:120]})")
            continue

        if downloaded_bytes <= 0:
            dest.unlink(missing_ok=True)
            errors.append(f"{endpoint}: empty stream")
            continue

        meta = fetch_oembed_preview(url)
        info = {
            "title": meta.get("title") or dest.stem,
            "uploader": meta.get("author") or "",
            "webpage_url": url,
            "duration": 0,
        }
        return dest, info

    raise YouTubeError("Cobalt fallback failed: " + " | ".join(errors))


def fetch_oembed_preview(url: str, timeout: float = 3.5) -> dict:
    """Fast, cookie-free YouTube oEmbed metadata lookup (~150ms, 0 extra RAM)."""
    import urllib.parse
    import urllib.request

    api = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(url, safe="")
    req = urllib.request.Request(api, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return {
                "title": str(data.get("title") or "").strip(),
                "author": str(data.get("author_name") or "").strip(),
                "thumbnail_url": str(data.get("thumbnail_url") or "").strip(),
            }
    except Exception:
        return {"title": "", "author": "", "thumbnail_url": ""}


def render_progress_bar(pct: float, width: int = 10) -> str:
    """Render a compact Unicode progress bar like '██████░░░░ 60%'."""
    clamped = max(0.0, min(100.0, float(pct)))
    filled = int(round((clamped / 100.0) * width))
    return ("█" * filled) + ("░" * (width - filled)) + f" {clamped:.0f}%"
