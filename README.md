# Standalone YouTube Downloader Bot (Render Free Tier)

Ultra-lightweight Telegram bot built strictly for **Render's 512 MB free tier** (~55 MB idle RAM).

## Features
- **Single videos, Shorts & MP3:** `/dl URL [best|1080p|720p|480p|360p|audio]` — or just paste any YouTube link in DM.
- **Sequential playlists:** `/pl PLAYLIST_URL [quality] [1-20]` — downloads and uploads one by one with YouTube's own caption (`[index/total] Title`, channel, description snippet, link).
- **Subtitles / Transcripts:** `/subs URL [lang]` — sends both `.srt` and a clean plain-text `.txt` transcript.
- **Optional group/topic target:** `/settarget`, `/target`, `/cleartarget` (defaults to your DM).
- **Cookies:** `/setcookies` (DM only) or persistent `YT_COOKIES_B64` env var.
- **2 GB MTProto uploads** via `kurigram` (single bot client, `in_memory=True`, `workers=2`).
- **Keep-alive endpoint:** `GET` and `HEAD` `/health` returning tiny JSON (~80 bytes) — works cleanly with `cron-job.org`.

## Deploy on Render (Free Tier)
1. Push this folder to a new GitHub repo.
2. Create a **New Web Service** on Render → select **Docker** → **Free** plan.
3. Add Environment Variables:
   - `API_ID` — from my.telegram.org
   - `API_HASH` — from my.telegram.org
   - `BOT_TOKEN` — fresh token from `@BotFather`
   - `OWNER_ID` — your Telegram user ID (e.g. `7889403389`)
   - `YT_COOKIES_B64` — Base64 of your YouTube-only Netscape `cookies.txt` (exported from Incognito `youtube.com/robots.txt`)
4. Deploy!
5. Point `cron-job.org` at `https://YOUR-SERVICE.onrender.com/health` every 10 minutes (`GET` or `HEAD`).
