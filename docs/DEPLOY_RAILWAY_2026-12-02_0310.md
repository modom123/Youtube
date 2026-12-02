<!--
  File:     docs/DEPLOY_RAILWAY_2026-12-02_0310.md
  Created:  2026-12-01 22:15 UTC
  Updated:  2026-12-02 03:10 UTC
  Project:  Social Optimize + Investing For Your Future
  Purpose:  Deploy the two separate sites from this one repo as two Railway
            services: setup, volumes, variables, domains, data, verification.
-->
# Deploying to Railway: two sites, one repo

This repo contains **two separate products**. Both build from the same Dockerfile; the `APP_MODULE` variable picks which app a service runs.

| | **Social Optimize** (marketing agency platform) | **Investing For Your Future** (channel + Investment Hub) |
|---|---|---|
| `APP_MODULE` | `app:app` (the default; can be left unset) | `iff.server:app` |
| Domain | socialoptimize.online | investing4thefuture.com |
| Sign-in | Social Optimize customer accounts (Supabase) | Its own team accounts (admins + managers) |
| Data | Supabase + its own `/data` volume | Its own `/data` volume only (no Supabase) |
| Daily YouTube autopilot | — | Yes (`IFF_SCHEDULER=1`) |

The repo already has what both need:
- **`railway.json`** builds from the Dockerfile, health-checks `/health` (both apps have it), and restarts on failure.
- **`docker-entrypoint.sh`** makes Railway's volume writable, then runs the app as the unprivileged `appuser`.
- **The port:** both apps listen on Railway's `PORT`.

Railway's dashboard labels change from time to time; if a button below is named slightly differently, look for the closest match.

---

## Service 1: Social Optimize

1. **New Project → Deploy from GitHub repo** → `modom123/Youtube`, branch `main`.
2. **Volume:** attach one with mount path `/data`.
3. **Variables** (🔒 = secret):
   - `DATABASE_URL` 🔒: Supabase connection string, **with a rotated password**. The old one is in git history.
   - `SECRET_KEY` 🔒: reuse the old Render value if you can; otherwise generate with `python -c "import secrets;print(secrets.token_hex(32))"`. A new key signs users out once.
   - `DATA_DIR` = `/data`
   - `APP_BASE_URL` = `https://socialoptimize.online`
   - Everything else it used on Render: `ANTHROPIC_API_KEY`, `PEXELS_API_KEY`, `GOOGLE_API_KEY`, `HIGGSFIELD_MCP_TOKEN`, the Stripe keys, the social OAuth apps (`YOUTUBE_*`, `TIKTOK_*`, `FACEBOOK_*`, `LINKEDIN_*`, `TWITTER_*`, `THREADS_*`, `TWITCH_*`, `SNAP_*`), `TWILIO_*`, `SMTP_*`, `WHOP_*`. See `.env.example`.
   - **Don't** set `IFF_SCHEDULER` here; the autopilot belongs to the investing service.
4. **Domain:** Settings → Networking → Custom Domain → `socialoptimize.online`, then add the DNS record Railway shows at your registrar.

## Service 2: Investing For Your Future

1. In the **same project**: **+ New → GitHub Repo** → `modom123/Youtube` again, branch `main`. Rename the service to something like `investing`.
2. **Volume:** attach a **separate** volume to this service, mount path `/data`. It holds the portfolio ledger, decision log, team logins and rendered videos.
3. **Variables:**

| Variable | Value |
|---|---|
| `APP_MODULE` | `iff.server:app` (**required**: this is what makes it the investing site) |
| `DATA_DIR` | `/data` |
| `IFF_BASE_URL` | `https://investing4thefuture.com` (until DNS is set, use the service's `*.up.railway.app` URL) |
| `SECRET_KEY` 🔒 | A **new** value, different from Social Optimize's (`python -c "import secrets;print(secrets.token_hex(32))"`) |
| `YOUTUBE_CLIENT_ID` / `YOUTUBE_CLIENT_SECRET` 🔒 | Google Cloud OAuth client (see "YouTube connection" below) |
| `ANTHROPIC_API_KEY` 🔒 | Claude scripts and AI research briefs |
| `IFF_SCHEDULER` | `1` (daily autopilot checker; nothing posts until enabled in the Hub) |
| `IFF_YOUTUBE_CHANNEL` | `@investingforthefuture2050` |
| `IFF_SCHEDULE_TZ` | `America/New_York` |

   It does **not** need `DATABASE_URL`, Stripe, or any Social Optimize keys.
4. **Domain:** Custom Domain → `investing4thefuture.com` (and `www.` if you want it), plus the DNS records Railway shows.
5. **Keep it at 1 replica.** The scheduler and the SQLite ledger must run in exactly one place.

### First sign-in
- Open `https://investing4thefuture.com/setup` and create the **first admin** account. This page works only once, before any account exists.
- Then open **Investment Hub → Managers**: assign the four managers (name + email) and click **Create login** for each, with a temporary password to send them. Admins can also be added there.
- No web access yet? From a Railway shell: `python -m iff users add you@example.com --admin`.

### YouTube connection
1. Google Cloud → APIs & Services → Credentials → your OAuth client (type *Web application*) → **Authorized redirect URIs** → add `https://investing4thefuture.com/oauth/youtube/callback`. It must match `IFF_BASE_URL` exactly.
2. Set the OAuth consent screen to **In production**. In *Testing*, Google login tokens expire after 7 days.
3. In the Hub: **Publishing → Connect YouTube**, signing in with the Google account that owns @investingforthefuture2050.

---

## Bringing data over
- **Social Optimize:** users, accounts, jobs and CRM live in Supabase and carry over automatically. Files on Render's old disk (rendered videos) can only be copied after the Render balance is settled.
- **Investing ledger:** if it ever ran on Render, it was at `/data/iff/iff_ledger.db` on Render's disk. Copy `/data/iff/` into the investing service's volume, e.g. with `railway ssh` and `tar`. If it never ran there, nothing needs moving; the four portfolios are created on first use.
- **YouTube:** the investing site keeps its own channel connection, so connect YouTube once in the Hub (see above) even if it was connected in Social Optimize before.

## Verify
- `https://socialoptimize.online/health` and `https://investing4thefuture.com/health` both return OK. The investing one says `"app": "investing-for-your-future"`.
- Investing deploy logs show `[entrypoint] fixing ownership of /data for appuser` (first boot) and `IFF autopilot scheduler started`.
- investing4thefuture.com shows the homepage with the four portfolios; `/hub` asks you to sign in.
- Social Optimize no longer shows an "Investing" section in its sidebar.

## Afterwards
- Delete or suspend the old Render service so it doesn't run anything twice.
- Back up `/data/iff/exports/` on the investing volume regularly; the daily run writes a timestamped ledger snapshot there.
