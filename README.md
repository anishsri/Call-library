# Call Library

A private earnings-call library: a checker finds new calls for your companies every 6 hours, records the audio, transcribes it with word timings and grabs the slides. The app plays each call with a transcript you can tap to jump to any word.

## How it fits together

| Part | Where it runs | What it does |
|---|---|---|
| `pipeline/run.py` | GitHub Actions, every 6 hours | Reads each company's IR events page, records new webcasts, transcribes with AssemblyAI, saves slides |
| `site/` | Cloudflare Workers (static assets) | The app (installable on the iPad home screen, works offline for saved calls) |
| `worker/index.js` + `wrangler.jsonc` | Cloudflare Workers | Keeps listening progress and the queue in sync between devices |

## One-time setup

### 1. GitHub
1. Repository **Settings → Secrets and variables → Actions → New repository secret**:
   - `ASSEMBLYAI_API_KEY`: your AssemblyAI key.
   - `REG_EMAIL` (optional): the email address used when a webcast asks you to register.
2. **Actions** tab → enable workflows if asked → **Daily checker → Run workflow** to do a first run.

### 2. Cloudflare Pages (the app)
1. Cloudflare dashboard → **Workers & Pages → Create → Pages → Connect to Git** → choose `call-library`.
2. Build settings: Framework preset **None**, Build command **empty**, Build output directory **`site`**. Save and deploy.
3. Every time the checker adds a call, Cloudflare redeploys automatically.

### 3. Sync storage
1. **Workers & Pages → KV → Create namespace** named `call-library-state`.
2. Your Pages project → **Settings → Bindings → Add → KV namespace**: variable name **`STATE`**, namespace `call-library-state`. Redeploy.

### 4. Keep it private
1. Cloudflare dashboard → **Zero Trust** (choose the Free plan if asked).
2. **Access → Applications → Add an application → Self-hosted**. Domain: your `*.pages.dev` address.
3. Policy: **Allow**, include **Emails** = your email address. Login method: One-time PIN.
Now only you can open the app; Cloudflare emails you a code when you sign in on a new device.

### 5. On the iPad
Open the site in Safari → Share → **Add to Home Screen**. Open a call and tap **Save offline** to keep it for flights.

## Day-to-day

- **Add or fix an event by hand:** edit `pipeline/manual.json`.
- **Capture a specific webcast now:** Actions → Daily checker → Run workflow, paste the webcast or audio link with ticker, date and title.
- **Add a company:** add it to `pipeline/companies.json` (ticker, name, events page URL) and to the `CO` list in `site/index.html`.
- **When a call isn't captured:** the app shows the reason under the event. Each run also keeps notes and a screenshot of the webcast page under the run's **Artifacts**.

## Costs
GitHub Actions, Cloudflare Pages, KV and Access are free at this size. AssemblyAI charges per hour of audio, a few dollars a year for about a dozen companies.
