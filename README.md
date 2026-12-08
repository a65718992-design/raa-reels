R.A.A ETERYNX V20

FULL UPGRADE & DEPLOYMENT GUIDE

A1 Express · Smart Media Hub

1. V20 Upgrade Files

ZIP bundle lo unna files:

- "index.html" — V20 premium frontend UI, animations and media controls
- "sw.js" — V20 service worker with updated cache namespace
- "eterynx-hero.jpg" — Decorative hero artwork

2. Backup First

Existing project files ni backup chesuko:

- "index.html"
- "sw.js"
- "server.py"
- "manifest.json"

3. Replace and Upload

Project root folder — "server.py" unna same directory — lo:

1. Old "index.html" ni V20 "index.html" tho replace cheyyi.
2. Old "sw.js" ni V20 "sw.js" tho replace cheyyi.
3. "eterynx-hero.jpg" ni same folder lo upload cheyyi.

4. Backend Compatibility

Existing V11 backend ni preserve cheyyali.

- Keep "server.py" unchanged.
- Keep "manifest.json" unchanged for the initial frontend deployment.
- Keep existing "/api/preview" endpoint.
- Keep existing "/api/download" endpoint.
- Existing API request and response contract ni preserve cheyyali.

5. Deploy

1. Updated files ni GitHub project lo commit cheyyi.
2. Render service redeploy/restart cheyyi.
3. Deployment successful ayyaka website ni Chrome lo open cheyyi.
4. Old cached UI kanipisthe site data/cache clear chesi reload cheyyi.

6. ETERYNX V20 Testing Checklist

- [ ] Website opens correctly.
- [ ] V20 design loads.
- [ ] Animations display correctly.
- [ ] Instagram link paste works.
- [ ] Media preview works.
- [ ] Video download works.
- [ ] Audio MP3 download works.
- [ ] Photo JPG download works.
- [ ] Carousel item selection works.
- [ ] Downloaded file opens correctly.
- [ ] Android Chrome download behavior verified.

7. Important Download Notes

- Instagram access depends on Instagram availability, privacy restrictions, rate limits and yt-dlp compatibility.
- No downloader can guarantee every Instagram post.
- Multi-item carousel posts require selecting an item before downloading with the supplied V11 backend.
- Download progress measures bytes received by the browser, not guaranteed Gallery storage.
- Android browser download behavior may save files to the Downloads folder.
- MP3 conversion and video merging depend on FFmpeg availability.

8. Optional App Branding Upgrade

To display ETERYNX V20 as the installed app name, update "manifest.json" separately:

- "name"
- "short_name"
- "theme_color"

Do this only after the frontend deployment is verified.

9. Version Information

Project: R.A.A ETERYNX
Frontend: V20
Backend: V11
Developer Credit: A1 Express
Platform: Render + FastAPI + PWA
Main APIs: "/api/preview" and "/api/download"

Upgrade principle: Preserve the working backend, upgrade the frontend, and verify every download type before calling the release complete.
