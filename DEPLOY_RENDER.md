# Deploy Thought Circle API to Render (step by step)

## What you will upload
Extract `thought-circle-render.zip` into a folder, e.g. `D:\thought-circle\render-deploy`.
It contains:
- `ThoughtCircle_Backend.py` - the complete backend in one file
- `requirements.txt`
- `render.yaml` - Render Blueprint (optional but recommended)
- `.env.example` - template only, no secrets
- `database/schema.sql` - run once in Supabase SQL Editor
- `.gitignore`
- `README.md`

## 1. Prepare Supabase (one time)
1. Open your Supabase project -> SQL Editor -> New query.
2. Paste all of `database/schema.sql` and run it. This creates every table, index, badge seed and RLS policy.
3. From Project Settings -> API, note the Project URL and the `service_role` key. Keep them private.

## 2. Push the files to GitHub
Render deploys from Git, not from a local ZIP upload in the dashboard.

```bash
cd D:\thought-circle\render-deploy
git init
git add .
git commit -m "Thought Circle API for Render"
git branch -M main
git remote add origin https://github.com/<YOUR-GITHUB-USERNAME>/thought-circle-api.git
git push -u origin main
```
Create the empty repository `thought-circle-api` on GitHub first. Do NOT commit a real `.env`.

## 3. Create the Render service
1. Go to https://dashboard.render.com -> New + -> Blueprint.
2. Connect the GitHub repo `thought-circle-api`. Render reads `render.yaml`.
3. Name: `thought-circle-api`. Plan: Free. Region: any.
4. Add these Environment Variables in Render (exact names):
   - `TC_ENV` = `production`
   - `SUPABASE_URL` = your Supabase Project URL
   - `SUPABASE_SERVICE_ROLE_KEY` = your Supabase service_role key
   - `TC_ADMIN_EMAIL` = moderator email for the first admin account
   - `TC_ADMIN_PASSWORD` = a long random password
5. Click Create Web Service. Build command and start command come from `render.yaml`:
   - Build: `pip install -r requirements.txt`
   - Start: `uvicorn ThoughtCircle_Backend:app --host 0.0.0.0 --port $PORT`

## 4. Verify
When deploy finishes, open:
- `https://thought-circle-api.onrender.com/health` -> `{"status":"ok","database":"supabase-rest"}`
- `https://thought-circle-api.onrender.com/docs` -> FastAPI docs

If `/health` says `sqlite`, your environment variables were not picked up: check Render -> Environment.

## 5. Update the frontend / APK
You can use the deployed URL without rebuilding the APK: open **Server connection** on the sign-in
screen, enter `https://thought-circle-api.onrender.com`, and press **Test & save**.

To make it the default for a web build or APK:
```bash
cd frontend
VITE_API_URL=https://thought-circle-api.onrender.com npm run build
```
Then `npx cap sync android` and rebuild the APK (see docs/APK_BUILD.md). Ask Hermes to do this and it will produce the updated APK.

## Notes
- Free Render services sleep after inactivity; the first request after sleep can take ~30-60s. This is normal.
- Never put the service-role key in the frontend or APK.
- The same backend also works with a direct Postgres `DATABASE_URL` if you ever prefer that; it is optional.
