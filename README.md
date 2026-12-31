<p align="left">
  <img src="public/logo.png" alt="Daily Digest Logo" width="72" />
</p>

# Daily Digest – AI News Summarizer

**Live Demo:** https://dailydigest.shenghaupeng.com

Daily Digest is a lightweight, AI‑powered news dashboard hosted on **Vercel** with **Neon Postgres**, using **Groq** as the primary LLM with automatic failover to **Google Gemini API**.  
It aggregates global news from **Google News** or selected **RSS sources** (BBC, CNN, NYT, Guardian, etc.) and produces parallel bilingual summaries (English + Traditional Chinese).

---

## 🌟 Overview

Daily Digest helps you quickly understand the most important news of the day.  
It supports:

- Google News (topic + region/city input)
- RSS source selector  
- AI summaries using Groq with automatic Gemini API fallback
- City‑level location detection  
- Dark mode UI  
- Email/password auth (**Neon Postgres** on Vercel, **SQLite** locally)
- Settings + saved preferences + notifications pages
- Scheduled daily digest notifications via **Vercel Schedules**
- Fast loading with Vercel CDN static assets and skeleton screens  

---

## ✨ Features

### 🔹 Multiple News Sources
- Default: Google News by topic + location  
- Optional: Choose specific RSS feeds (BBC, CNN, NYT, Guardian, WSJ, etc.)

### 🔹 AI‑Generated Summaries (Groq + Gemini Fallback)
- “Today’s Key Points”  
- Parallel English + Traditional Chinese summaries  
- Primary: Groq (`qwen/qwen3.8-27b`), automatic fallback to Gemini (`gemini-3.5-flash-lite`)

### 🔹 Modern UI
- Clean responsive layout  
- Dark mode  
- Loading skeleton  
- City‑level geolocation detection (e.g., “Chicago, United States”)
- Account menu with settings, notifications, and saved preferences
- Saved preferences history (multi‑entry, deletable, with timestamps)
- Notification settings for daily digest time
- Preferences saved from Home appear in Saved Preferences history
- Scheduled in‑app daily digest notifications via Vercel Schedules (`POST /api/cron/daily-digest`)

---

## 🚀 Quick Start (Local Development)

### 1. Install dependencies
```bash
pip install -r requirements.txt
```

### 2. Run the backend
```bash
python backend/app.py
```

### 3. Open in browser
```
http://localhost:5000
```

If port 5000 is in use, run:
```bash
PORT=5001 python backend/app.py
```

When `DATABASE_URL` is unset locally, the app automatically uses local SQLite (`backend/app.db`).

---

## ☁️ Deploying to Vercel

1. Import this repository in [Vercel](https://vercel.com/dashboard).
   - Static files in `public/` are served directly from Vercel's CDN (zero cold start).
   - Root `app.py` exports the Flask app for Vercel Python Functions (Fluid Compute).
   - `vercel.json` configures `maxDuration` and the `daily-digest` Vercel Schedule (runs every 15 minutes in `America/Chicago`).
2. Add **Neon Postgres** from the Vercel Storage Marketplace and connect it to the project (auto-injects `DATABASE_URL`).
3. Configure the environment variables below in **Project Settings → Environment Variables**, then redeploy.

---

## ⚙️ Environment Variables

This project supports **Groq / Gemini / OpenAI / Ollama**. On Vercel, set `AI_PROVIDER=groq` and provide `GEMINI_API_KEY` for automatic cloud fallback.

### ▶ Groq (primary) + Gemini (fallback)
```env
AI_PROVIDER=groq
GROQ_API_KEY=your_groq_key
GROQ_MODEL=qwen/qwen3.8-27b
GROQ_BASE_URL=https://api.groq.com/openai/v1

GEMINI_API_KEY=your_gemini_key
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
```

### ▶ Use Gemini as primary (optional)
```env
AI_PROVIDER=gemini
GEMINI_API_KEY=your_gemini_key
GEMINI_MODEL=gemini-3.5-flash-lite
```

### ▶ Switch to OpenAI (optional)
```env
AI_PROVIDER=openai
OPENAI_API_KEY=your_openai_key
OPENAI_MODEL=gpt-4o-mini
```

### ▶ Use local Ollama (local development only)
```env
AI_PROVIDER=ollama
OLLAMA_URL=http://localhost:11434/v1
OLLAMA_MODEL=llama3.2:3b
```

### ▶ App, Database & Schedule settings
```env
SECRET_KEY=your_fixed_random_secret_key
DATABASE_URL=postgresql://...   # Auto-injected by Neon Postgres on Vercel; omit locally to use SQLite
DB_PATH=backend/app.db          # Local SQLite path when DATABASE_URL is unset
CRON_SECRET=your_cron_secret    # Required by POST /api/cron/daily-digest (Vercel Schedules)
DIGEST_TIMEZONE=America/Chicago # Timezone for matching user digest_time (default: America/Chicago)
RESEND_API_KEY=re_...           # Optional: enables scheduled & on-demand Daily Email Digest via Resend
RESEND_FROM_EMAIL=Daily Digest <digest@dailydigest.shenghaupeng.com>
PUBLIC_APP_URL=https://dailydigest.shenghaupeng.com
```

---

## 📁 Project Structure

```
app.py                    # Vercel Flask entrypoint (re-exports backend.app:app)
vercel.json               # Vercel Functions & Schedules (daily-digest) config
backend/app.py            # Flask API, Neon Postgres / SQLite DB layer, Groq/Gemini LLM router
public/index.html         # Main UI + dot-matrix hero + auth entry (served via Vercel CDN)
public/account.html       # Settings (account, language & notification settings)
public/preferences.html   # Saved preferences history
public/notifications.html # Notifications feed
public/privacy.html       # Privacy Policy
public/terms.html         # Terms of Service
public/robots.txt         # Search engine crawl rules
public/sitemap.xml        # Public URL sitemap
public/digest.css         # Shared stylesheet
requirements.txt
```

---

## 🔐 API Endpoints

- `GET /api/health`
- `GET /api/test-llm`
- `GET /api/news`
- `GET /api/regions`
- `POST /api/auth/signup` (email + password)
- `POST /api/auth/login`
- `GET /api/me`
- `POST /api/auth/change-password`
- `POST /api/auth/update-profile`
- `GET /api/preferences`
- `PUT /api/preferences`
- `GET /api/saved-preferences`
- `POST /api/saved-preferences`
- `DELETE /api/saved-preferences/:id`
- `GET /api/notifications`
- `POST /api/notifications/:id/read`
- `DELETE /api/notifications/:id`
- `GET /api/notification-settings`
- `PUT /api/notification-settings`
- `POST /api/notifications/send-now`
- `POST /api/cron/daily-digest` (`Authorization: Bearer <CRON_SECRET>`)

---

## 🗺️ Roadmap

### Next Up (High Impact)
- [x] **Daily Email Digest (Resend)**: Deliver each user's personalized briefing and source links directly to their inbox on schedule (not only in-app notifications).
- [x] **Instant Topic Chips**: One-click preset topic/city chips below the hero inputs (e.g., `AI · Chicago`, `Semiconductors · Taiwan`, `Markets · US`) so first-time visitors experience a briefing in one tap.
- [x] **One-Click Share / Copy Briefing**: Copy a formatted briefing with source links or share via the native browser share sheet.

### Future Enhancements
- [ ] **Sign in with Google (OAuth)**: One-click authentication to reduce sign-up friction.
- [ ] **Past Editions Archive**: Browse the last 7+ days of saved digests stored in the `digests` table.
- [ ] **Point-Level Deep Dive ("Explain More")**: Expand any single key point with 2–3 sentences of background context and impact on demand.

---

## 📜 License

Free for personal and non‑commercial use.  
Feel free to modify and extend the project.
