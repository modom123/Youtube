<!--
  File:     docs/DEPLOY_RAILWAY_2026-12-02_0345.md
  Created:  2026-12-01 22:15 UTC
  Updated:  2026-12-02 03:45 UTC
  Project:  Social Optimize (socialoptimize.online)
  Purpose:  Deploy Social Optimize to Railway: service, volume, variables,
            domain, data from Render, verification.
-->
# Deploying Social Optimize to Railway

**The Investing For Your Future site is a separate app**, in its own repository `modom123/investing4yourfuture`, deployed as its own Railway service on investing4thefuture.com. Follow that repo's `docs/DEPLOY_RAILWAY_*.md`. This guide covers Social Optimize only.

What this repo already provides:
- **`railway.json`** builds from the `Dockerfile`, health-checks `/health`, and restarts on failure.
- **`docker-entrypoint.sh`** makes Railway's root-owned volume writable, then runs the app as `appuser`.
- **The port:** gunicorn listens on Railway's `PORT`.

The database stays on **Supabase**. Railway's dashboard labels change from time to time; if a button is named slightly differently, look for the closest match.

## 1. Service
1. railway.com → **New Project** → **Deploy from GitHub repo** → `modom123/Youtube`, branch `main`.
2. **Volume:** attach one with mount path **`/data`** (rendered media, persisted secret key, local files).
3. **1 replica** and **at least 2 GB of RAM** for video generation.

## 2. Variables (🔒 = secret)
- `DATABASE_URL` 🔒: Supabase connection string, **with a rotated password**. The old one was committed in `render.yaml` and is still in git history.
- `SECRET_KEY` 🔒: reuse the old Render value if you can; otherwise generate with `python -c "import secrets;print(secrets.token_hex(32))"`. A new key signs users out once and invalidates mobile tokens and signed media links; no stored data is lost.
- `DATA_DIR` = `/data`
- `APP_BASE_URL` = `https://socialoptimize.online` (or the Railway URL until DNS moves)
- Everything else it used on Render: `ANTHROPIC_API_KEY`, `PEXELS_API_KEY`, `GOOGLE_API_KEY`, `HIGGSFIELD_MCP_TOKEN`, the Stripe keys, the social OAuth apps (`YOUTUBE_*`, `TIKTOK_*`, `FACEBOOK_*`, `LINKEDIN_*`, `TWITTER_*`, `THREADS_*`, `TWITCH_*`, `SNAP_*`), `TWILIO_*`, `SMTP_*`, `WHOP_*`. See `.env.example`.

Leave `PORT` unset.

## 3. Domain
Settings → Networking → **Custom Domain** → `socialoptimize.online`, then add the DNS record Railway shows at your registrar. Keeping the same domain means every OAuth redirect URI and the Stripe webhook URL stay valid. If the domain changes, update each provider's console and `APP_BASE_URL`.

## 4. Data from Render
Users, accounts, jobs and CRM data are in Supabase and carry over automatically. Files on Render's old `/data` disk (rendered videos) can only be copied after the Render balance is settled: archive them from a Render shell (`tar czf /tmp/data.tgz -C /data .`) and unpack them into the Railway volume.

## 5. Verify
- `https://socialoptimize.online/health` returns OK.
- Deploy logs show `[entrypoint] fixing ownership of /data for appuser` on first boot.
- Sign in and check that the dashboard loads and a test job runs.

## Afterwards
Delete or suspend the old Render service.
