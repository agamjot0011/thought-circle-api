# THOUGHT CIRCLE - Launch Guide

Think. Share. Inspire. Small student project for Thought Lab, NIT Kurukshetra.

The app now uses a **real Supabase/PostgreSQL database only**. The localStorage preview mode,
sample posts and demo accounts have been removed. Users must sign up in the app.

## 1. Create the database

1. Open Supabase -> SQL Editor -> New query.
2. Paste and run the contents of `database/schema.sql` (also printable as SQL commands).
   It creates every table, index, seed badges and RLS policies. Safe to re-run.
3. The backend uses Supabase REST with the project URL and service-role key.
   A `DATABASE_URL` is optional; it is not required.

## 2. Configure secrets

Copy `backend/.env.example` to `backend/.env` and fill in:

```
DATABASE_URL=postgresql://postgres.<ref>:<password>@<host>:6543/postgres
TC_ADMIN_EMAIL=admin@your-domain.edu
TC_ADMIN_PASSWORD=<long-random-password>
PORT=4100
TC_ENV=production
```

Never paste secrets into chat or commit `.env`. The admin account is created once at startup
from the two `TC_ADMIN_*` values; change the password in `.env` before launch.

## 3. Start the backend

```bash
cd backend
python -m venv venv
venv/Scripts/python.exe -m pip install -r requirements.txt
venv/Scripts/python.exe -m uvicorn server:app --host 0.0.0.0 --port 4100
```
API docs: `http://127.0.0.1:4100/docs`

Tests (SQLite test mode, no Supabase needed):
```bash
cd backend && venv/Scripts/python.exe -m pytest tests/test_api.py -v
```

## 4. Build the frontend / APK

```bash
cd frontend
npm install
npm run build                                         # static bundle in frontend/dist
npm run preview                                       # serve the built app at 4173 with /api proxied
npm run dev                                           # local browser at 5173
```
To bake a specific backend into the web bundle, prefix the build with
`VITE_API_URL=http://<PC-LAN-IP>:4100` (the in-app setting still overrides it). Mind Ladders
itself works fully offline.

Web builds fall back to same-origin `/api` (the Vite proxy handles it in dev). The APK has a
**Server connection** panel on the sign-in screen: open it, enter the backend address, and press
**Test & save**. Use either a deployed HTTPS URL such as `https://thought-circle-api.onrender.com`
or a LAN address such as `http://192.168.1.20:4100` while the phone is on the same Wi-Fi. Debug
APKs allow plain HTTP for that LAN case; release builds should use HTTPS.

Capacitor APK recipe is in `docs/APK_BUILD.md`. Final artifacts:
- `ThoughtCircle_Backend.py` - the complete backend in one Python file
- `Thought_Circle.apk` - debug-signed Android APK with the in-app Server connection setting
- `frontend/dist/` - built web app (same-origin `/api`)
- `thought-circle-render.zip` - Render deployment bundle (see `render-deploy/DEPLOY_RENDER.md`)

## Product rules
Text-only posts. Preset avatars only, no photo uploads. No dislike button and no popularity
leaderboard. Journal is private. Mind Ladders is offline and uses no API during play.
