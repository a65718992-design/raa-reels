# R.A.A Reels v3.0

## What is included
- Mobile-first, ad-free black/neon-lime frontend.
- Instagram public Reel URL validation.
- FastAPI backend using yt-dlp to attempt downloading public Reels.
- No Instagram login, cookies, private-account access, or access-control bypass.

## Important limitation
This is a deployable project, not a live hosted service. It cannot download until the backend is deployed and the frontend is served from the same origin (or the frontend fetch URL/CORS configuration is adjusted). Instagram may change its systems or block automated access, so public Reel downloads are not guaranteed. Respect creators' rights and Instagram's terms.

## Deploy
1. Create a new web service from this folder using Docker.
2. Set the service's start command to the Dockerfile default (automatic).
3. Deploy and wait for the service to become healthy.
4. Host `index.html` on the same service/domain, or configure a reverse proxy so `/api/*` and `/health` route to this FastAPI app.
5. Test `https://YOUR-DOMAIN/health`; it should return `{"ok":true,...}`.
6. Open the website on Android Chrome and test with a public Reel you have permission to download.

For a separate frontend domain, set `ALLOWED_ORIGINS` to the exact frontend origin, and change the frontend fetch URL from `/api/download` to `https://YOUR-BACKEND-DOMAIN/api/download`.

## Local test
```bash
pip install -r requirements.txt
uvicorn server:app --host 0.0.0.0 --port 8000
```
Then serve `index.html` from the same origin/reverse proxy. Do not expose this service without rate limits if you make it public.
