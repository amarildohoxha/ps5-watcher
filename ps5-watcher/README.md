# PS5 watcher
1. `pip install -r requirements.txt`
2. For JavaScript-heavy shops (Public, Kotsovolos, MediaMarkt, You.gr, Skroutz): `playwright install chromium`
3. Edit `config.yaml`: Gmail app password, coupon, filters.
4. `python monitor.py`, then open http://localhost:5000 (green rows = in stock).
Add any shop: open its search for "playstation 5", paste the URL as a `listing` entry.
Keep it running 24/7 (always-on PC, Raspberry Pi or cheap VPS).

## The dashboard (http://localhost:5000)
Everything the watcher does is on this one page:

- **Status bar** — live / stale / scanning, last scan age, and errors, plus a **Check now** button.
- **KPI cards** — offers in stock, cheapest live price and shop, sources searched, products
  processed, average price, scans run, seconds until the next scan, alerts sent.
- **In stock now** — only buyable offers, cheapest first, with listed price, applied coupon,
  effective price, 24h low and a price sparkline.
- **Every product processed** — every row each source returned, in stock or not, incl. errors,
  so you can see exactly what was read from each page.
- **Activity log** — timestamped feed of scans, stock appearing/disappearing, price drops,
  source errors, recoveries and alert emails.
- **Sources being searched** — each configured URL with its status (waiting / checking / ok /
  empty / error), mode (listing or product page), JS-render flag, last check time, response
  in ms, products found, how many checks it has had and the last error text.
- **Coupons & filters** and **Scan timeline** — price window, used-item policy, interval,
  history size, current/last scan times, last email.
- **`/api/state`** — the same data as JSON (useful for scripts or an uptime pinger).

The page refreshes itself as soon as a new scan finishes (`/api/ping` is polled every 6s).
History and the recent event log are stored in `state.json`, so the dashboard still shows
them after a restart.

## Hosting on GitHub (free, no server)
1. Create a **public** repo (public = unlimited free Actions minutes) and push this folder, including `.github/`.
2. Repo > Settings > Pages > Build and deployment > Source: **GitHub Actions**.
3. Repo > Settings > Secrets and variables > Actions > New secret: `SMTP_USER` (your Gmail), `SMTP_PASS` (Gmail app password), `EMAIL_TO`.
4. Settings > Actions > General > Workflow permissions > Read and write.
The first push starts a scan and deploys the page. Each scan then rebuilds and deploys the page, every ~5 minutes.
Notes: GitHub pauses scheduled runs after 60 days without repo activity; shops may block GitHub's IPs (check the run logs).
Test locally with: `python monitor.py --once`
