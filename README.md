# Private Telegram Playlist Downloader

A playlist-only Telegram bot designed to run as one small Docker web service on Render. It reads a YouTube playlist, then downloads and uploads one item at a time in playlist order.

## Included

- Playlist links only; no single-video, Shorts, MP3, or subtitle menu.
- Inline quality selection: 480p, 720p, or best up to 720p (kept capped for the free-tier resource budget).
- Preset and typed ranges, including `4-31`, `31-`, and `8`.
- Sequential downloads and Telegram uploads (one video at a time).
- Per-video download/upload progress and a five-second pause between items (configurable).
- Checkpoint plus `/resume` after an item failure, upload failure, or manual stop.
- Optional Netscape cookies for content the configured account is authorised to access.
- `/settarget` and `/cleartarget` for a group or forum topic.
- `GET` and `HEAD` `/health` for external health checks.
- No proxy rotation, public extractor API, or always-on secondary Node service.

## Required Render environment variables

- `API_ID` — Telegram API ID from `my.telegram.org`.
- `API_HASH` — Telegram API hash.
- `BOT_TOKEN` — token from `@BotFather`.
- `OWNER_ID` — your numeric Telegram user ID. The bot is private by default.

`YT_COOKIES_B64` is optional. It must be a Base64-encoded Netscape `cookies.txt` file. Treat it like a password. Prefer a dedicated account and only use it for content the account is entitled to access.

## Deploy

1. Create a GitHub repository and upload the files in this folder.
2. In Render, create a **Web Service** from that repository and select **Docker** with the **Free** plan.
3. Add the four required environment variables above. Add `YT_COOKIES_B64` only if needed.
4. Deploy. The health endpoint is `https://YOUR-SERVICE.onrender.com/health`.
5. Optionally configure cron-job.org to request `/health` every 10 minutes. This does not guarantee that Render will keep a free instance awake or that YouTube will allow its outbound requests.

## Telegram use

- Send a YouTube playlist URL to get the inline menu.
- Choose quality, then choose a range or type one such as `4-31`.
- `/pl PLAYLIST_URL 480p 4-31` starts a range directly.
- `/resume` resumes the last checkpoint while the Render instance's temporary filesystem still contains it.
- `/status` checks the runtime and checkpoint.

The default batch limit is 50 videos. Sending an un-ranged playlist starts at the first video and processes up to 50. A longer playlist can be processed in subsequent ranges.

Tests: run `python -m unittest discover -s tests -v` from the project folder.

## Important limitations

This is a best-effort downloader, not a guarantee of permanent YouTube availability. Render free services use shared cloud infrastructure and temporary storage. YouTube can return HTTP 403, HTTP 429, or a verification challenge to cloud IP addresses. The bot pauses at that point, saves the current position where possible, and reports the exact item to resume from. No code change can guarantee that YouTube will accept requests from a given free cloud IP.

A local checkpoint can be lost when Render restarts, redeploys, or spins down the free instance. The live Telegram progress message also shows a ready-to-copy `/pl` command with the current item number, so you can continue manually even if the local checkpoint disappears.
