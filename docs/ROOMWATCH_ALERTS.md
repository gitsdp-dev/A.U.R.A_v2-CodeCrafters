# Room Watch Intruder Alerts (Telegram + Remote Lock)

This guide explains how to deploy the **free-plan** Cloudflare Worker relay once (developer) and how to connect your phone to A.U.R.A v2 Room Watch alerts (end user).

Neither the developer nor end users pay anything on Cloudflare Workers Free + D1 Free + Telegram Bot API, and **end users never see or enter the Telegram bot token**.

---

## Architecture

```text
A.U.R.A v2 (your PC)  <-->  Cloudflare Worker + D1 (free plan)  <-->  1 shared Telegram bot
```

- **OFF by default.** With Room Watch alerts disabled, A.U.R.A runs exactly as before (no extra thread, no network calls, no polling).
- **Silent on the PC.** Detection, alert sending, command polling (only for 2 minutes after an alert, every 2 seconds), and locking produce no speech, sound, popup, notification panel entry, or chat message. Diagnostics go only to `logs/room_watch_alerts.log`.
- **Secrets stay off disk in plain text.** `BOT_TOKEN` and `WEBHOOK_SECRET` live only in Cloudflare Wrangler secrets. Each PC stores its own `device_secret` only in the OS credential store (`keyring` — Windows Credential Manager on Windows).
- **Photos are never stored.** Alert JPEGs stay in memory on the PC and are streamed directly through the Worker to Telegram `sendPhoto`.

---

## Part 1 — Developer setup (once, Windows PowerShell)

You do not need any prior bot or Cloudflare experience. Every command below runs in **Windows PowerShell**.

### 1. Create a Telegram bot with `@BotFather`

1. Open Telegram (phone or desktop).
2. Search for **`@BotFather`** (verified blue checkmark) and open the chat.
3. Send: `/newbot`
4. Enter a friendly display name, for example: `AURA Room Watch`
5. Enter a unique username ending in `bot`, for example: `aura_roomwatch_example_bot`
6. `@BotFather` replies with a **bot token** that looks like `1234567890:AA...`.

**What you should see:** A message containing `Use this token to access the HTTP API:` followed by the token and a link `t.me/<your_bot_username>`.

> Keep this token private. Never paste it into GitHub, `config/api_keys.json`, `relay/wrangler.jsonc`, or logs.

### 2. Create a free Cloudflare account

1. Go to https://dash.cloudflare.com/sign-up and create a free account (verify your email).
2. Do **not** add a credit card or upgrade to a paid plan — Workers Free and D1 Free do not require billing.

**What you should see:** The Cloudflare dashboard with **Workers & Pages** and **Storage & Databases → D1** in the sidebar.

### 3. Check Node.js and install Wrangler

In PowerShell, move into the `relay` folder inside this repository:

```powershell
cd "F:\A.U.R.A. PROJECT FOLDERS\v2_main\relay"
node --version
npm --version
npm install -D wrangler
npx wrangler --version
```

**What you should see:** Node `v20+` (or newer), npm version, and Wrangler version printed cleanly (e.g. `4.x.x`).

### 4. Sign in to Cloudflare

```powershell
npx wrangler login
```

A browser window opens asking you to authorize Wrangler. Click **Allow**.

**What you should see:** `Successfully logged in.` in PowerShell.

### 5. Create the free D1 database

```powershell
npx wrangler d1 create aura-roomwatch
```

**What you should see:** Output containing a JSON/TOML snippet with a `database_id` UUID (for example `12345678-abcd-efgh-ijkl-1234567890ab`).

Copy that `database_id`, open `relay/wrangler.jsonc`, and replace **only** `REPLACE_WITH_D1_DATABASE_ID` with your real `database_id` (keep `"binding": "DB"` — do **not** rename it to `"aura_roomwatch"`, because `src/index.js` uses `env.DB`):

```jsonc
"d1_databases": [
  {
    "binding": "DB",
    "database_name": "aura-roomwatch",
    "database_id": "YOUR_REAL_DATABASE_ID_HERE"
  }
]
```

### 6. Apply the database schema

```powershell
npx wrangler d1 execute aura-roomwatch --remote --file=./schema.sql
```

**What you should see:** Confirmation that the SQL statements executed successfully (`devices`, `pairing_codes`, `alerts`, `rate_limits` tables created).

### 7. Generate a webhook secret and store both secrets in Wrangler

First generate a random webhook secret (allowed characters: `A-Z`, `a-z`, `0-9`, `_`, `-`):

```powershell
$webhookSecret = -join ((48..57 + 65..90 + 97..122) | Get-Random -Count 40 | ForEach-Object { [char]$_ })
$webhookSecret
```

Copy that printed value temporarily (you need it in step 9). Now store both secrets in Cloudflare (never in any file in the repo):

```powershell
npx wrangler secret put BOT_TOKEN
```
Paste your `@BotFather` bot token when prompted and press Enter.

```powershell
npx wrangler secret put WEBHOOK_SECRET
```
Paste `$webhookSecret` when prompted and press Enter.

**What you should see:** `Success! Uploaded secret BOT_TOKEN` and `Success! Uploaded secret WEBHOOK_SECRET`.

### 8. Deploy the Worker

```powershell
npx wrangler deploy
```

**What you should see:** A line showing your deployed HTTPS URL, for example:
`https://aura-roomwatch-relay.<your-subdomain>.workers.dev`

Verify it responds:

```powershell
Invoke-RestMethod "https://aura-roomwatch-relay.<your-subdomain>.workers.dev/health"
```

**What you should see:** `ok: True`, `service: aura-roomwatch-relay`.

### 9. Register the Telegram webhook (with secret token)

Replace `<BOT_TOKEN>`, `<RELAY_URL>`, and `<WEBHOOK_SECRET>` with your real values:

```powershell
$botToken = "PASTE_YOUR_BOT_TOKEN"
$relayUrl = "https://aura-roomwatch-relay.<your-subdomain>.workers.dev"
$webhookSecret = "PASTE_YOUR_WEBHOOK_SECRET"

$body = @{
  url = "$relayUrl/telegram/webhook"
  secret_token = $webhookSecret
  allowed_updates = @("message", "callback_query")
} | ConvertTo-Json

Invoke-RestMethod -Method Post -Uri "https://api.telegram.org/bot$botToken/setWebhook" -ContentType "application/json" -Body $body
```

**What you should see:** `ok: True`, `result: True`, `description: Webhook was set`.

Clear the temporary variables from your PowerShell session:

```powershell
Remove-Variable botToken, webhookSecret -ErrorAction SilentlyContinue
```

### 10. Configure A.U.R.A with the relay URL and bot username

Edit `config/api_keys.json` (never put any bot token or secret here!) and add or merge the `room_watch_alerts` section:

```json
"room_watch_alerts": {
  "enabled": false,
  "relay_url": "https://aura-roomwatch-relay.<your-subdomain>.workers.dev",
  "bot_username": "aura_roomwatch_example_bot",
  "device_id": "",
  "paired": false,
  "paired_username": "",
  "cooldown_seconds": 120
}
```

- `relay_url`: your `https://...workers.dev` URL (no trailing slash needed).
- `bot_username`: your bot's username **without** `@` (for example `aura_roomwatch_example_bot`).
- Leave `enabled: false` for shipping so the feature remains opt-in.

---

## Part 2 — End-user setup

1. *(Recommended)* Enrol your face in **Face Unlock** first so A.U.R.A knows your face and suppresses alerts when you are visible in the frame (even if another person stands next to you).
2. Open the **Room Watch alerts** dialog from any of these places:
   - First-run **Initialisation** screen → **◈ ROOM WATCH ALERTS (TELEGRAM)**
   - **Room Watch** box `⚙` gear button → **◈ TELEGRAM ALERTS…**
   - Drawer → **⚙ CUSTOMISE ASSISTANT** → **◈ ROOM WATCH ALERTS (TELEGRAM)**
3. Click **PAIR WITH TELEGRAM**.
   - A single-use `https://t.me/<bot>?start=<code>` link (valid for **10 minutes**) and a **QR code** appear.
4. Click the link on desktop or scan the QR code on your phone, then tap **Start** in Telegram.
   - A.U.R.A automatically detects the link and shows your connected Telegram username.
   - Do **not** type your Telegram username or ID anywhere — bots can only message users who press **Start**.
5. Click **SEND TEST ALERT**.
   - Confirm a test message arrives in Telegram (test alerts do **not** include a lock button).
6. Toggle **Enable Telegram intruder alerts** ON when you want monitoring active.
7. To stop alerts and wipe your PC's stored credential, click **UNLINK** (or send `/unlink` to the bot in Telegram).

In Telegram, the bot supports:
- `/start <code>` — links that private chat to the PC
- `/status` — shows whether this chat is linked and the last alert time
- `/unlink` — disconnects this chat from the PC

When a real alert arrives, Telegram shows the snapshot, local time, label (**Unknown person** or **Unidentified person**), and two buttons:
- **YES, lock** — sends `"Lock request sent"`, removes the buttons, and waits for A.U.R.A to confirm. Replies **`"PC locked"`** only after the PC actually confirms locking (or reports the error if locking fails).
- **NO** — dismisses the alert and removes the buttons.
- Buttons work **once**, only from the **paired chat**, and expire after **2 minutes** (late taps receive `"Alert expired"`).

---

## Privacy, Legal Notice, and Limits

- **Privacy:** When enabled, alert JPEG photos pass through Cloudflare Workers and Telegram to reach your phone. Photos are never written to PC disk, D1, or Cloudflare storage, and face embeddings are never uploaded.
- **Consent & law:** Tell anyone who shares the room/workspace that camera monitoring is active, and follow local privacy/recording laws.
- **Free-tier quotas:** Cloudflare Workers Free allows 100,000 requests/day and 10 ms CPU/request; D1 Free allows 5M rows read/day and 100,000 rows written/day. Because alerts poll every 2 seconds only for 2 minutes after an alert (max 60 polls per alert), idle PCs use zero quota. If the shared quota is hit, the relay returns HTTP 429 cleanly and A.U.R.A logs it to `logs/room_watch_alerts.log`.
- **Availability:** Your PC must be awake, online, and running A.U.R.A with Room Watch open.
- **Camera LED:** Many webcams turn on a hardware indicator light while Room Watch uses the camera.
- **Range:** Typical 720p/1080p webcams cannot identify faces at 10 m. OpenCV HOG detects people as far as the silhouette is clear in frame; YuNet + SFace identifies faces only when they are close enough (~1–2 m on typical webcams). Distant, backlit, or turned-away people without a usable face after a few seconds are labeled **Unidentified person**.
- **macOS locking:** Uses `pmset displaysleepnow`, which locks immediately only when macOS is set to require a password immediately after sleep/screen saver.
- **Locked-screen camera access:** Some camera drivers, Windows privacy settings, macOS, or Linux lock screens may pause or block webcam frames while locked. Verify on your own hardware using the manual checklist.

---

## Troubleshooting

| Symptom | Cause & fix |
|---|---|
| Dialog says **"Relay not configured yet"** | Set `room_watch_alerts.relay_url` and `room_watch_alerts.bot_username` in `config/api_keys.json` (no bot token!). |
| Dialog says **"OS credential store (keyring) is unavailable"** | Install/enable an OS keyring backend (Windows Credential Manager, macOS Keychain, or Linux Secret Service / `libsecret`). A.U.R.A refuses to store device secrets in plain text. |
| Tapping **Start** in Telegram replies **"expired or was already used"** | Pairing codes expire after 10 minutes and work once. Click **PAIR WITH TELEGRAM** in A.U.R.A again for a fresh code. |
| `setWebhook` worked but bot ignores `/start` | Verify `WEBHOOK_SECRET` in Wrangler matches `secret_token` sent to `setWebhook`, and inspect live Worker logs with `npx wrangler tail`. |
| **Test alert** fails with HTTP 409 | The device is not paired yet (or was unlinked via `/unlink`). Pair again. |
| **Test alert** or alert fails with HTTP 429 | Rate limit (10 alerts per 10 min per device, 5 registrations per 10 min per IP) or Cloudflare daily free-plan quota reached. Wait and retry. |
| Network errors not shown in chat | By design, alert/network/lock errors are silent on the PC. Check `logs/room_watch_alerts.log`. |
| **PC locked** never arrives after **YES, lock** | Check `logs/room_watch_alerts.log` on the PC. Confirm the PC stayed awake/online and the lock command succeeded. On Linux, ensure `loginctl`, `xdg-screensaver`, or `gnome-screensaver-command` is installed. |
| Alert fired on you while looking away | Enrol Face Unlock so your face suppresses alerts, and consider raising `unidentified_after_seconds` in `config/api_keys.json` (default `4.0`). |
