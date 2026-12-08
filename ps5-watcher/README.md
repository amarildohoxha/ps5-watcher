# PS5 watcher
1. `pip install -r requirements.txt`
2. For JavaScript-heavy shops (Public, Kotsovolos, MediaMarkt, You.gr, Skroutz): `playwright install chromium`
3. Edit `config.yaml`: Gmail app password, coupon, filters.
4. `python monitor.py`, then open http://localhost:5000 (green rows = in stock).
Add any shop: open its search for "playstation 5", paste the URL as a `listing` entry.
Keep it running 24/7 (always-on PC, Raspberry Pi or cheap VPS).

## Hosting on GitHub (free, no server)
1. Create a **public** repo (public = unlimited free Actions minutes) and push this folder, including `.github/`.
2. Repo > Settings > Secrets and variables > Actions > New secret: `SMTP_USER` (your Gmail), `SMTP_PASS` (Gmail app password), `EMAIL_TO`.
3. Settings > Actions > General > Workflow permissions > Read and write.
4. Actions tab > "PS5 watcher" > Run workflow to test. It then runs every ~5 minutes.
Notes: GitHub pauses scheduled runs after 60 days without repo activity; shops may block GitHub's IPs (check the run logs).
Test locally with: `python monitor.py --once`
