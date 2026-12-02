<!--
  File:     docs/DEPLOY_RAILWAY_2026-12-01_2215.md
  Created:  2026-12-01 22:15 UTC
  Updated:  2026-12-02 01:00 UTC
  Project:  Social Optimize / Investing For Your Future
  Purpose:  Move the app from Render to Railway: setup, variables, volume,
            domain, data migration, verification.
-->
# Deploying to Railway

The repo is ready for Railway:
- **`railway.json`** builds with the existing `Dockerfile`, health-checks `/health`, and restarts on failure.
- **`docker-entrypoint.sh`** makes Railway's volume (mounted owned by root) writable, then runs the app as the unprivileged `appuser`.
- **The app** already listens on Railway's `PORT` (see `gunicorn.conf.py`).

The database stays on **Supabase**; only the web app moves. Railway's dashboard labels change from time to time, so if a button below is named slightly differently, look for the closest match.

## 1. Create the service
1. Sign in at railway.com → **New Project** → **Deploy from GitHub repo** → choose `modom123/Youtube`, branch **main**.
2. Railway detects `railway.json` and builds from the Dockerfile. The first build takes about 5–10 minutes, because ffmpeg and the Python packages get installed.
3. Pick a plan with **at least 2 GB of RAM**, since video rendering needs it. Keep the service at **1 replica**, because the scheduler and the SQLite ledger must run in exactly one place.

## 2. Add the persistent volume (required)
In the service's settings (or right-click the service on the project canvas), choose **Add Volume**:
- **Mount path:** `/data`
- **Size:** 10 GB or more. Rendered videos need the space; the ledger itself is small.

Without the volume, the portfolio ledger, decision log and renders are **wiped on every deploy**.

## 3. Variables
Under the service's **Variables** tab, add these. Values marked 🔒 are secrets: paste them from your password manager or each provider's dashboard, and never commit them.

**Required**

| Variable | Value |
|---|---|
| `DATABASE_URL` 🔒 | Supabase pooler connection string. **Rotate the Supabase password first**: the old one was committed in `render.yaml` and is in git history. |
| `SECRET_KEY` 🔒 | Reuse the old Render value if you can still see it; otherwise generate one with `python -c "import secrets;print(secrets.token_hex(32))"`. A new key signs everyone out once and invalidates mobile-app tokens and signed media links; no stored data is lost. |
| `DATA_DIR` | `/data` |
| `APP_BASE_URL` | `https://socialoptimize.online` (or the Railway URL until DNS is moved, see step 4) |
| `ANTHROPIC_API_KEY` 🔒 | Needed for full-length Claude episode scripts and AI briefs |
| `YOUTUBE_CLIENT_ID` / `YOUTUBE_CLIENT_SECRET` 🔒 | From Google Cloud → APIs & Services → Credentials |
| `IFF_SCHEDULER` | `1` (turns on the daily YouTube autopilot checker; nothing posts until you enable it in the Hub) |
| `IFF_YOUTUBE_CHANNEL` | `@investingforthefuture2050` |
| `IFF_SCHEDULE_TZ` | `America/New_York` |

**Copy over from Render as needed:** `PEXELS_API_KEY`, `GOOGLE_API_KEY`, `HIGGSFIELD_MCP_TOKEN`, the Stripe keys (`STRIPE_SECRET_KEY`, `STRIPE_PUBLISHABLE_KEY`, `STRIPE_WEBHOOK_SECRET`, `STRIPE_PRICE_STARTER`, `STRIPE_PRICE_CREATOR`, `STRIPE_PRICE_AGENCY`), the social OAuth apps (TikTok, Facebook/Instagram, LinkedIn, X/Twitter, Threads, Twitch, Snapchat: `*_CLIENT_ID`, `*_CLIENT_SECRET`, `*_REDIRECT_URI`), Twilio (`TWILIO_*`), SMTP (`SMTP_*`), Whop (`WHOP_*`), and `ELEVENLABS_API_KEY` if used. `.env.example` lists them all.

Leave `PORT` unset; Railway provides it.

## 4. Domain
1. Service → **Settings → Networking → Generate Domain** gives you a `*.up.railway.app` URL for testing.
2. To keep **socialoptimize.online**: add it as a **Custom Domain** there, then create the DNS record Railway shows (usually a CNAME) at your domain registrar. HTTPS is issued automatically.
3. **investing4thefuture.com** (the channel's own domain): add it as a second custom domain on the same service, with the DNS record Railway shows. Railway serves the app on both domains. Video descriptions already link to it (`IFF_SITE_URL`, default `https://investing4thefuture.com`).
   - `APP_BASE_URL` must be the **one** domain you sign in and click "Connect YouTube" from, because login return addresses are built from it. To make investing4thefuture.com the main address, set `APP_BASE_URL=https://investing4thefuture.com` and add `https://investing4thefuture.com/oauth/youtube/callback` (and the other providers' callback URLs) as allowed redirect URIs in each provider's console.
4. If you keep the same domain, every OAuth redirect URI (YouTube `…/oauth/youtube/callback`, TikTok, Meta, etc.) and the Stripe webhook URL stay valid. If the domain changes, update each one in that provider's console **and** update `APP_BASE_URL`.

## 5. Bring data over from Render (only if you need it)
Render's disk at `/data` held rendered videos and any portfolio ledger (`/data/iff/iff_ledger.db`). Users, accounts, jobs and CRM data live in Supabase and are **not** affected.
- If the account is suspended, the disk can only be reached after settling the balance, or ask Render support for an export.
- To copy files, open a Shell on the old Render service, archive `/data` (`tar czf /tmp/data.tgz -C /data .`), download it, then upload it into the Railway volume, for example with `railway ssh` and `tar xzf`, or a one-off upload endpoint.
- The investing ledger was only just added; if it never ran on Render there's nothing to move. The four portfolios are created automatically on first use.

## 6. Verify
- Open `https://<your-domain>/health`; it should return OK.
- **Deploy logs** should show `[entrypoint] fixing ownership of /data for appuser` (first boot only) and `IFF autopilot scheduler started`.
- Sign in as admin, open **/hub**, and check that the four portfolios show $100,000 each.
- In **Hub → Publishing**, the red "scheduler is not running" warning should be gone. Click **Connect YouTube**, then **Render only (no upload)** to make a first test episode.

## 7. Afterwards
- Delete or suspend the Render service so it can't also run the scheduler. Only one host should run it.
- `render.yaml` no longer contains the database password, but the old value is still in git history, which is why the password must be rotated.
- Back up `/data/iff/exports/` regularly. The daily run writes a timestamped JSON snapshot of the ledger there.
