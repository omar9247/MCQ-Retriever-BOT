# Deploying the MCQ bot to Render (free tier, no credit card)

## What changed from the local version
- No more `bot.infinity_polling()`. Telegram now pushes updates to your bot
  via a **webhook** instead of your bot constantly asking "any updates?".
- All secrets (`TELEGRAM_BOT_TOKEN`, Gemini keys, xAI key) are read from
  **environment variables**, not hardcoded. Nothing secret is in the code.
- A tiny Flask app handles two routes:
  - `POST /webhook/<secret>` — Telegram delivers updates here.
  - `GET /` — a health-check route for the uptime pinger (step 5).

## 1. Push to GitHub
Commit `bot.py` and `requirements.txt` to a repo. **Do not commit any `.env`
file or paste real keys into the code** — they only ever live in Render's
dashboard.

## 2. Create the Render service
1. Go to https://dashboard.render.com → **New +** → **Web Service**.
2. Connect your GitHub repo.
3. Settings:
   - **Runtime**: Python 3
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `gunicorn bot:app --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120`
   - **Instance Type**: Free
4. Increase the timeout/threads if you notice PDF processing getting cut off —
   `--threads 4` lets Flask handle the webhook while your background thread
   chews on a PDF.

## 3. Add environment variables
In the Render dashboard → your service → **Environment** → add:

| Key | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | your bot token from @BotFather |
| `GEMINI_API_KEYS` | your Gemini keys, comma-separated, no spaces: `key1,key2,key3` |
| `XAI_API_KEY` | your xAI/Grok key (optional — omit if unused) |
| `WEBHOOK_SECRET` | any random string you make up (optional but recommended) |

`RENDER_EXTERNAL_URL` and `PORT` are set automatically by Render — you don't
need to add them.

## 4. Deploy
Click **Deploy**. On startup the app calls `configure_webhook()`, which
registers `https://<your-app>.onrender.com/webhook/<secret>` with Telegram
automatically. Check the logs for:
```
🚀 Webhook registered at https://your-app.onrender.com/webhook/...
```
Then message your bot on Telegram — it should respond.

## 5. Keep it awake (important — free tier sleeps after ~15 min idle)
Free Render web services spin down without traffic. Since Telegram only hits
your webhook when someone messages the bot, you need something pinging the
`GET /` route regularly:

1. Go to https://uptimerobot.com → free account, no card required.
2. **Add New Monitor** → HTTP(s) → paste `https://your-app.onrender.com/`.
3. Set the check interval to 5 minutes.

That keeps the service warm so the bot responds instantly instead of waking
up cold on the first message.

## 6. Regenerate your existing keys
Since your Telegram token, Gemini keys, and xAI key were sitting in plaintext
in the version you shared here, treat them as compromised: regenerate all of
them (BotFather → `/revoke` or `/token`, Google AI Studio, xAI console) and
only put the *new* ones into Render's environment variables.

## Local testing (optional)
Webhooks need a public HTTPS URL, so you can't easily test this locally the
old way. For local testing, temporarily swap the bottom of the file back to
`bot.remove_webhook(); bot.infinity_polling()`, or use a tunnel tool like
`ngrok` and set `RENDER_EXTERNAL_URL` manually to the ngrok URL before
running `python bot.py`.
