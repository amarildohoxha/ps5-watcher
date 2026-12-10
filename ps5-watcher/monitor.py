import json, os, re, smtplib, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from collections import deque
from email.message import EmailMessage
from urllib.parse import urljoin
import requests, yaml
from bs4 import BeautifulSoup
from flask import Flask, render_template_string, redirect, request, jsonify

CFG = yaml.safe_load(open("config.yaml", encoding="utf-8"))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"
HEADERS = {"User-Agent": UA, "Accept-Language": "el-GR,el;q=0.9,en;q=0.8"}

CONSOLE_RE = re.compile(r"(playstation\s*®?\s*5|\bps\s?5\b)", re.I)
# Order matters: a sold-out page often also says "διαθέσιμο" somewhere, so OUT wins.
OUT_WORDS = ["μη διαθέσιμο", "μη διαθέσιμη", "εξαντλ", "out of stock", "outofstock", "unavailable",
             "sold out", "not available", "προπαραγγελ", "pre-order", "preorder", "backorder",
             "back-order", "κατόπιν παραγγελίας", "αναμονή παραλαβής"]
IN_WORDS = ["άμεσα διαθέσιμο", "διαθέσιμο", "προσθήκη στο καλάθι", "add to cart", "in stock", "στο καλάθι"]
CART_WORDS = ("καλάθι", "cart")
SKIP_NAME = ["portal", "vr2", "ps plus", "playstation plus", "gift", "δώρου"]
USED_WORDS = ["μεταχειρισμ", "refurb", "used", "ανακατασκευ"]

MIN_PRICE = CFG.get("min_price", 400)      # filters out games/controllers/headsets
MAX_PRICE = CFG.get("max_price", 10000)    # e.g. 700 to exclude the Pro
ALLOW_USED = CFG.get("allow_used", False)
INTERVAL = CFG.get("check_interval_seconds", 180)

# Email secrets can come from environment variables (used by GitHub Actions)
CFG["email"]["username"] = os.environ.get("SMTP_USER", CFG["email"]["username"])
CFG["email"]["password"] = os.environ.get("SMTP_PASS", CFG["email"]["password"])
CFG["email"]["to"] = os.environ.get("EMAIL_TO", CFG["email"]["to"])

STATE_FILE = "state.json"
HISTORY_LIMIT = 300      # price points kept per product URL
EVENT_LIMIT = 400        # events kept in memory
EVENT_SAVED = 120        # events written to state.json
SCAN_LOCK = threading.Lock()


def fmt(ts=None):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() if ts is None else ts))


def ago(seconds):
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_state = load_state()

results = []
last_best = {"key": _state.get("key")}
history = {k: v for k, v in (_state.get("history") or {}).items() if isinstance(v, list)}
prev_stock = dict(_state.get("stock") or {})
events = deque((_state.get("events") or [])[-EVENT_SAVED:], maxlen=EVENT_LIMIT)
scan_meta = {
    "cycles": int(_state.get("cycles") or 0),
    "started": None,
    "started_ts": None,
    "finished": None,
    "finished_ts": _state.get("finished_ts"),
    "duration": None,
    "last_email": _state.get("last_email"),
    "emails": int(_state.get("emails") or 0),
}


def log_event(kind, msg):
    events.append({"t": fmt(), "ts": time.time(), "kind": kind, "msg": msg})


def shop_key(shop):
    return f"{shop.get('name', '?')}|{shop.get('url', '')}"


# Every configured source, so the dashboard can list them before/without a scan.
shop_status = {}
for _s in CFG.get("shops", []):
    shop_status[shop_key(_s)] = {
        "name": _s.get("name", "?"), "url": _s.get("url", ""),
        "mode": _s.get("mode", "listing"), "render": bool(_s.get("render")),
        "state": "waiting", "checks": 0, "errors": 0, "items": 0, "in_stock": 0,
        "ms": None, "last_check": None, "last_check_ts": None,
        "last_ok": None, "error": None, "_last_err": None,
    }
log_event("info", f"Watcher started with {len(shop_status)} sources, interval {INTERVAL}s")


def save_state():
    data = {
        "key": last_best["key"],
        "history": history,
        "stock": prev_stock,
        "events": list(events)[-EVENT_SAVED:],
        "cycles": scan_meta["cycles"],
        "emails": scan_meta["emails"],
        "last_email": scan_meta["last_email"],
        "finished_ts": scan_meta["finished_ts"],
        # last scan rows, so build_site.py can draw a static page from this file
        "products": [{k: r.get(k) for k in ("shop", "name", "url", "price", "effective", "in_stock",
                                            "confirmed", "error")}
                     for r in results],
    }
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception as ex:
        print("State save failed:", ex)


_local = threading.local()   # one browser per thread: playwright's sync API is not shareable


# Cookie walls: click the accept button so the shop renders its products.
CONSENT = ["#onetrust-accept-btn-handler", "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
           "#CybotCookiebotDialogBodyButtonAccept", "button:has-text('Αποδοχή όλων')",
           "button:has-text('Αποδέχομαι')", "button:has-text('Αποδοχή')", "button:has-text('Accept all')",
           "button:has-text('Συμφωνώ')"]


def accept_cookies(page):
    for sel in CONSENT:
        try:
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible():
                loc.first.click(timeout=2500)
                page.wait_for_timeout(1200)
                return True
        except Exception:
            continue
    return False


def fetch_rendered(url):
    """Load a page with headless Chromium and reuse the browser for the next source."""
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    if getattr(_local, "browser", None) is None:
        if getattr(_local, "pw", None) is None:
            _local.pw = sync_playwright().start()
        # full Chromium, not the headless shell: Public/MediaMarkt/You.gr answer 403 to the shell
        _local.browser = _local.pw.chromium.launch(channel="chromium")
    try:
        page = _local.browser.new_page(user_agent=UA, locale="el-GR",
                                       viewport={"width": 1366, "height": 900})
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(600)
            accept_cookies(page)
            try:
                page.wait_for_load_state("networkidle", timeout=12000)
            except PWTimeout:
                pass                       # ads never go idle: use the DOM we have
            page.wait_for_timeout(800)
            return page.content()
        finally:
            page.close()
    except Exception:
        _local.browser = None              # browser died: build a new one for the next source
        raise


def fetch(url, render=False):
    if render:
        return fetch_rendered(url)
    r = requests.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()
    return r.text


def prices_in(text):
    vals = []
    for m in re.finditer(r"(\d{1,3}(?:\.\d{3})*,\d{2}|\d{3,4}(?:\.\d{2})?)\s*€|€\s*(\d{3,4}(?:[.,]\d{2})?)", text):
        raw = (m.group(1) or m.group(2)).replace(".", "", 1) if (m.group(1) and "," in m.group(1)) else (m.group(1) or m.group(2))
        try: vals.append(float(raw.replace(",", ".")))
        except ValueError: pass
    return [v for v in vals if MIN_PRICE <= v <= MAX_PRICE]


def cart_open(soup):
    """True if the first cart button works, False if it is disabled, None if there is none."""
    for tag in soup.find_all(["button", "a", "input"]):
        label = " ".join([tag.get_text(" ", strip=True), tag.get("value") or "",
                          tag.get("aria-label") or ""]).lower()
        if not any(w in label for w in CART_WORDS):
            continue
        classes = " ".join(tag.get("class") or []).lower()
        return not (tag.has_attr("disabled") or tag.get("aria-disabled") == "true"
                    or "disabled" in classes or "not-allowed" in classes)
    return None


def stock_from_text(text, soup=None):
    """In stock only if the page sells it now: no sold-out words, cart button works."""
    t = text.lower()
    if any(w in t for w in OUT_WORDS):
        return False
    if soup is not None and cart_open(soup) is False:
        return False
    return any(w in t for w in IN_WORDS)


def jsonld_product(soup):
    for tag in soup.find_all("script", type="application/ld+json"):
        try: data = json.loads(tag.string or "")
        except Exception: continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            d = stack.pop()
            if isinstance(d, dict):
                if "@graph" in d: stack.extend(d["@graph"])
                if d.get("@type") == "Product" and d.get("offers"):
                    o = d["offers"]; o = o[0] if isinstance(o, list) else o
                    price = o.get("price") or o.get("lowPrice")
                    if price:
                        return d.get("name", ""), float(str(price).replace(",", ".")), "InStock" in str(o.get("availability", ""))
    return None


def parse_product_page(html, shop):
    soup = BeautifulSoup(html, "html.parser")
    found = jsonld_product(soup)
    if found:
        name, price, ok = found
        if ok and cart_open(soup) is False:
            ok = False                   # page data says InStock, but the cart button is dead
        if price is None:                # some shops leave the price out of the JSON-LD
            text = soup.get_text(" ")
            ps = prices_in(text)
            price = ps[0] if ps else None
    else:
        h1 = soup.find("h1")
        name = h1.get_text(" ", strip=True) if h1 else shop["name"]
        text = soup.get_text(" ")
        ps = prices_in(text)
        price, ok = (ps[0] if ps else None), stock_from_text(text, soup)
    return [{"name": name, "url": shop["url"], "price": price, "in_stock": bool(ok and price)}]


def parse_listing(html, shop):
    soup = BeautifulSoup(html, "html.parser")
    items, seen = [], set()
    for a in soup.find_all("a", href=True):
        name = a.get_text(" ", strip=True) or a.get("title", "")
        if not CONSOLE_RE.search(name) or len(name) > 200: continue
        if any(w in name.lower() for w in SKIP_NAME): continue
        card, node = None, a
        for _ in range(shop.get("depth", 9)):
            node = node.parent
            if node is None: break
            hrefs = {x["href"] for x in node.find_all("a", href=True)
                     if CONSOLE_RE.search(x.get_text(" ", strip=True) or x.get("title", ""))}
            if len(hrefs) > 1: break
            if prices_in(node.get_text(" ")): card = node
        if card is None: continue
        text = card.get_text(" ", strip=True)
        if not ALLOW_USED and any(w in (name + text).lower() for w in USED_WORDS): continue
        url = urljoin(shop["url"], a["href"])
        if url in seen: continue
        path = url.split("?")[0]
        if path.rstrip("/") == shop["url"].split("?")[0].rstrip("/"):
            continue                       # filter link on the same page, not a product
        if any(seg in path for seg in ("/c/", "/cat/", "/collection/", "/list/", "/search")):
            continue                       # category or filter path, not a product page
        seen.add(url)
        price = min(prices_in(text))
        items.append({"name": name, "url": url, "price": price, "in_stock": stock_from_text(text, card)})
    return items


def apply_coupon(shop, price):
    if price is None: return None
    for c in CFG.get("coupons", []):
        if c["shop"].lower() == shop.lower():
            return round(price - c["value"] if c["type"] == "fixed" else price * (1 - c["value"] / 100), 2)
    return price


def coupon_for(shop_name):
    for c in CFG.get("coupons", []):
        if c["shop"].lower() == shop_name.lower():
            return c
    return None


def check(shop):
    try:
        html = fetch(shop["url"], shop.get("render", False))
        raw = parse_product_page(html, shop) if shop.get("mode", "listing") == "page" else parse_listing(html, shop)
        if not raw:
            hint = ("page loaded, no PS5 rows (cookie wall or new layout)" if shop.get("render")
                    else "no PS5 found - try render: true")
            return [{"shop": shop["name"], "name": f"({hint})",
                     "url": shop["url"], "price": None, "effective": None, "in_stock": False, "error": None}]
        return [{**r, "shop": shop["name"], "effective": apply_coupon(shop["name"], r["price"]), "error": None} for r in raw]
    except Exception as e:
        return [{"shop": shop["name"], "name": "", "url": shop["url"], "price": None, "effective": None,
                 "in_stock": False, "error": str(e)[:120]}]


def send_email(best, available):
    e = CFG["email"]
    msg = EmailMessage()
    msg["Subject"] = f"PS5 IN STOCK: {best['shop']} - {best['effective']}€"
    msg["From"], msg["To"] = e["username"], e["to"]
    lines = [f"BEST DEAL: {best['shop']} - {best['name']}", f"{best['effective']}€ after coupon (listed {best['price']}€)",
             best["url"], "", "All in stock, cheapest first:"]
    lines += [f"- {a['shop']}: {a['effective']}€ - {a['name']}\n  {a['url']}" for a in available]
    msg.set_content("\n".join(lines))
    with smtplib.SMTP_SSL(e["smtp_host"], e["smtp_port"]) as s:
        s.login(e["username"], e["password"]); s.send_message(msg)


def record_price(row, shop_name):
    """Append a history point and flag drops / stock changes."""
    url = row.get("url") or ""
    value = row.get("effective")
    if not url or value is None:
        return
    value = round(float(value), 2)
    hist = history.setdefault(url, [])
    if hist and abs(hist[-1][1] - value) < 0.005:
        hist[-1][0] = round(time.time(), 1)          # same price: just move the point forward
    else:
        hist.append([round(time.time(), 1), value])
        if len(hist) > HISTORY_LIMIT:
            del hist[:-HISTORY_LIMIT]
        if len(hist) > 1 and value < hist[-2][1]:
            log_event("drop", f"Price drop at {shop_name}: {hist[-2][1]}€ → {value}€ — {row['name'][:55]}")


def run_once():
    global results
    if not SCAN_LOCK.acquire(blocking=False):
        return False
    try:
        started = time.time()
        scan_meta["cycles"] += 1
        scan_meta["started"] = fmt(started)
        scan_meta["started_ts"] = started
        scan_meta["finished"] = None
        log_event("scan", f"Scan #{scan_meta['cycles']} started — {len(CFG['shops'])} sources")

        new = []
        # Run the (slow, often browser-rendered) checks in parallel; keep the
        # post-processing (prices, stock flags) sequential so shared state stays safe.
        for s in CFG["shops"]:
            k = shop_key(s)
            st = shop_status.setdefault(k, {})
            st.update({"name": s.get("name", "?"), "url": s.get("url", ""),
                       "mode": s.get("mode", "listing"), "render": bool(s.get("render")),
                       "state": "checking"})

        def _check_one(s):
            t0 = time.time()
            rows = check(s)
            return s, rows, int((time.time() - t0) * 1000)

        checked = []
        with ThreadPoolExecutor(max_workers=4) as ex:
            for s, rows, ms in ex.map(_check_one, CFG["shops"]):
                checked.append((s, rows, ms))

        for s, rows, ms in checked:
            k = shop_key(s)
            st = shop_status[k]
            for r in rows:
                r["shop_id"] = k
                r["mode"] = s.get("mode", "listing")
                r["confirmed"] = False      # set below once we know the previous scan

            products = [r for r in rows if r.get("price")]
            err = next((r["error"] for r in rows if r.get("error")), None)
            for r in products:
                record_price(r, s["name"])
                now_in = bool(r["in_stock"])
                was = prev_stock.get(r["url"])
                # Only a result that repeats on two scans in a row counts as in stock.
                r["confirmed"] = bool(now_in and was is True)
                if now_in and was is True:
                    log_event("stock", f"IN STOCK (2 scans): {s['name']} — {r['effective']}€ — {r['name'][:50]}")
                elif now_in:
                    log_event("watch", f"Seen in stock once, waiting for the next scan: {s['name']} — "
                                       f"{r['effective']}€ — {r['name'][:50]}")
                elif was is True:
                    log_event("out", f"Out of stock: {s['name']} — {r['name'][:50]}")
                prev_stock[r["url"]] = now_in
            if err and err != st.get("_last_err"):
                log_event("error", f"{s['name']}: {err}")
            if not err and st.get("_last_err"):
                log_event("ok", f"{s['name']} is responding again")

            st.update({
                "checks": st.get("checks", 0) + 1,
                "ms": ms,
                "last_check": fmt(),
                "last_check_ts": time.time(),
                "items": len(products),
                "in_stock": sum(1 for r in products if r.get("confirmed")),
                "pending": sum(1 for r in products if r["in_stock"] and not r.get("confirmed")),
                "error": err,
                "_last_err": err,
                "state": "error" if err else ("ok" if products else "empty"),
            })
            if err:
                st["errors"] = st.get("errors", 0) + 1
            else:
                st["last_ok"] = fmt()
            new += rows

        results = new
        live = sorted([r for r in new if r["in_stock"] and r["effective"]], key=lambda r: r["effective"])
        # A shop can show "in stock" for one scan and sell out again. Only a result
        # confirmed by two scans in a row may send an email.
        avail = [r for r in live if r["confirmed"]]
        if avail:
            key = (avail[0]["shop"], avail[0]["url"], avail[0]["effective"])
            if list(key) != last_best["key"]:
                try:
                    send_email(avail[0], avail)
                    last_best["key"] = list(key)
                    scan_meta["last_email"] = fmt()
                    scan_meta["emails"] += 1
                    log_event("email", f"Email sent: {avail[0]['shop']} at {avail[0]['effective']}€")
                    print("Email sent", key)
                except Exception as ex:
                    log_event("error", f"Email failed: {str(ex)[:120]}")
                    print("Email failed:", ex)
        else:
            last_best["key"] = None

        scan_meta["finished"] = fmt()
        scan_meta["finished_ts"] = time.time()
        scan_meta["duration"] = round(time.time() - started, 1)
        errs = sum(1 for st in shop_status.values() if st.get("state") == "error")
        log_event("done", f"Scan #{scan_meta['cycles']} finished in {scan_meta['duration']}s — "
                          f"{len(new)} products, {len(live)} in stock, {len(avail)} confirmed, "
                          f"{errs} source error(s)")
        save_state()

        for r in new:
            flag = "IN STOCK" if r.get("confirmed") else "SEEN ONCE" if r.get("in_stock") else "-"
            print(f"{flag:9} {r['shop']:12} {r['effective']} {r['name'][:60]} {r['error'] or ''}")
        return True
    finally:
        SCAN_LOCK.release()


def loop():
    while True:
        run_once()
        time.sleep(INTERVAL)


# ---------------------------------------------------------------- dashboard ---

def sparkline(points, w=84, h=22):
    pts = [p for p in points if p is not None]
    if len(pts) < 2:
        return ""
    lo, hi = min(pts), max(pts)
    span = (hi - lo) or 1
    step = w / (len(pts) - 1)
    return " ".join(f"{i * step:.1f},{(h - 2) - ((v - lo) / span) * (h - 4):.1f}" for i, v in enumerate(pts))


def money(v):
    if v is None:
        return None
    v = float(v)
    return int(v) if v == int(v) else round(v, 2)


def view_rows():
    out = []
    now = time.time()
    for r in list(results):
        hist = history.get(r.get("url") or "", [])
        pts = [(t, p) for t, p in hist if isinstance(p, (int, float))]
        day = [p for t, p in pts if t >= now - 86400] or [p for _, p in pts]
        spark = sparkline([p for _, p in pts][-40:])
        first = pts[max(0, len(pts) - 40)][1] if len(pts) >= 2 else None
        last = pts[-1][1] if pts else None
        out.append({**r,
                    "price": money(r.get("price")),
                    "effective": money(r.get("effective")),
                    "spark": spark,
                    "low": money(min(day)) if day else None,
                    "high": money(max(day)) if day else None,
                    "points": len(pts),
                    "trend": ("down" if last is not None and first is not None and last < first
                              else "up" if last is not None and first is not None and last > first else "flat"),
                    "coupon": coupon_for(r.get("shop", ""))})
    out.sort(key=lambda x: (not x.get("in_stock"), x.get("effective") or 99999))
    return out


def split_stock(rows):
    """Priced rows, split into confirmed in stock and seen once (waiting)."""
    priced = [r for r in rows if r.get("in_stock") and r.get("effective")]
    return ([r for r in priced if r.get("confirmed")],
            [r for r in priced if not r.get("confirmed")])


def dashboard_stats(rows):
    stock, waiting = split_stock(rows)
    priced = [r["effective"] for r in rows if r.get("effective")]
    errs = [st for st in shop_status.values() if st.get("state") == "error"]
    empties = [st for st in shop_status.values() if st.get("state") == "empty"]
    return {
        "shops": len(shop_status),
        "render": sum(1 for st in shop_status.values() if st.get("render")),
        "products": len(rows),
        "in_stock": len(stock),
        "pending": len(waiting),
        "cheapest": money(stock[0]["effective"]) if stock else None,
        "cheapest_shop": stock[0]["shop"] if stock else None,
        "avg_price": money(sum(priced) / len(priced)) if priced else None,
        "errors": len(errs),
        "empty": len(empties),
        "scanning": SCAN_LOCK.locked(),
        "cycles": scan_meta["cycles"],
        "duration": scan_meta["duration"],
        "started": scan_meta["started"],
        "finished": scan_meta["finished"],
        "last_email": scan_meta["last_email"],
        "emails": scan_meta["emails"],
        "age": (time.time() - scan_meta["finished_ts"]) if scan_meta.get("finished_ts") else None,
        "next_in": max(0, int(INTERVAL - (time.time() - scan_meta["finished_ts"]))) if scan_meta.get("finished_ts") else INTERVAL,
    }


PAGE = """
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PS5 Watcher — Dashboard</title>
<style>
:root{
  --bg:#0b1020;--panel:#141a2e;--panel2:#1a2340;--line:#26304d;--txt:#e7ecff;--mut:#8d9ac2;
  --ok:#22c55e;--warn:#f59e0b;--bad:#ef4444;--acc:#6d8bff;
}
*{box-sizing:border-box}
body{margin:0;padding:24px 18px 60px;color:var(--txt);font:14px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  background:#0b1020;background-image:radial-gradient(900px 500px at 8% -12%,#1b2755 0,transparent 60%),radial-gradient(700px 400px at 95% -5%,#2a1b46 0,transparent 55%);}
a{color:#9db4ff;text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:1240px;margin:0 auto}
header{display:flex;flex-wrap:wrap;gap:16px;justify-content:space-between;align-items:center;margin-bottom:20px}
.brand{display:flex;align-items:center;gap:12px}
.logo{width:38px;height:38px;border-radius:11px;background:linear-gradient(135deg,#6d8bff,#a855f7);display:grid;place-items:center;font-weight:800;font-size:15px}
h1{font-size:19px;margin:0;letter-spacing:.2px}
.sub{color:var(--mut);font-size:12.5px}
.badge{display:inline-flex;align-items:center;gap:7px;padding:4px 11px;border-radius:999px;font-size:12px;font-weight:600;
  border:1px solid var(--line);background:var(--panel2);white-space:nowrap}
.dot{width:8px;height:8px;border-radius:50%;background:var(--mut);box-shadow:0 0 0 3px rgba(255,255,255,.04)}
.b-ok{color:#bff5cf;border-color:#1d4d34}.b-ok .dot{background:var(--ok);animation:pulse 2s infinite}
.b-live{color:#cfe0ff;border-color:#2a3c6b}.b-live .dot{background:var(--acc);animation:pulse 1.2s infinite}
.b-bad{color:#ffc9c9;border-color:#5b2226}.b-bad .dot{background:var(--bad)}
.b-warn{color:#ffe0b0;border-color:#5a411a}.b-warn .dot{background:var(--warn)}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
button{font:inherit;font-weight:600;cursor:pointer;border-radius:10px;padding:9px 15px;border:1px solid #3a4c85;
  background:linear-gradient(180deg,#33437a,#26325c);color:#eaf0ff}
button:hover{filter:brightness(1.12)}button:disabled{opacity:.5;cursor:not-allowed}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:12px;margin-bottom:20px}
.card{background:linear-gradient(180deg,var(--panel),#111729);border:1px solid var(--line);border-radius:14px;padding:14px 15px}
.card .k{color:var(--mut);font-size:11.5px;text-transform:uppercase;letter-spacing:.7px;font-weight:600}
.card .v{font-size:26px;font-weight:700;margin-top:4px;line-height:1.1}
.card .s{color:var(--mut);font-size:12px;margin-top:3px}
.card.hot{border-color:#1d4d34;background:linear-gradient(180deg,#12261d,#0d1a17)}
.card.hot .v{color:#6fe89a}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:16px;margin-bottom:18px;overflow:hidden}
.panel h2{font-size:13px;text-transform:uppercase;letter-spacing:.9px;color:#b9c6ea;margin:0;padding:14px 16px;border-bottom:1px solid var(--line);
  display:flex;justify-content:space-between;align-items:center;gap:10px;font-weight:700}
.panel h2 .n{color:var(--mut);font-weight:600;letter-spacing:0;text-transform:none;font-size:12px}
table{width:100%;border-collapse:collapse;font-size:13px}
th{text-align:left;padding:9px 12px;color:var(--mut);font-size:11.5px;text-transform:uppercase;letter-spacing:.6px;
  border-bottom:1px solid var(--line);font-weight:600;white-space:nowrap;background:#111830}
td{padding:9px 12px;border-bottom:1px solid #1d2540;vertical-align:middle}
tr:last-child td{border-bottom:0}
tbody tr:hover{background:#182144}
tr.hit{background:#10281c}tr.hit:hover{background:#153323}
tr.hit td:first-child{box-shadow:inset 3px 0 0 var(--ok)}
.tag{display:inline-block;padding:2px 8px;border-radius:6px;font-size:11.5px;font-weight:700;letter-spacing:.3px}
.t-yes{background:#123523;color:#7bf0a4;border:1px solid #1f5c39}
.t-no{background:#1e2438;color:#93a0c4;border:1px solid #2b3552}
.t-err{background:#3a1a1e;color:#ffabab;border:1px solid #66282d}
.t-js{background:#2a2350;color:#c3b4ff;border:1px solid #463a86}
.t-wait{background:#3d2f12;color:#ffd79a;border:1px solid #6b5320}
tr.warn{background:#241d0e}tr.warn:hover{background:#2d2411}
.price{font-variant-numeric:tabular-nums;font-weight:600}
.eff{font-variant-numeric:tabular-nums;font-weight:800;color:#8ff0b0}
.mut{color:var(--mut)}
.small{font-size:12px}
.prod{max-width:420px}
.prod .u{color:var(--mut);font-size:11.5px;display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.urls{max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.feed{list-style:none;margin:0;padding:6px 0;max-height:340px;overflow:auto}
.feed li{display:flex;gap:10px;padding:8px 16px;border-bottom:1px solid #1a2138;font-size:13px;align-items:flex-start}
.feed li:last-child{border-bottom:0}
.feed .time{color:var(--mut);font-size:11.5px;white-space:nowrap;font-variant-numeric:tabular-nums;padding-top:1px}
.chip{font-size:10.5px;font-weight:800;letter-spacing:.5px;text-transform:uppercase;padding:2px 7px;border-radius:5px;white-space:nowrap}
.c-scan{background:#222c4e;color:#a9bcff}.c-stock{background:#123523;color:#7bf0a4}
.c-drop{background:#123523;color:#7bf0a4}.c-out{background:#3a2a12;color:#ffcf8a}
.c-error{background:#3a1a1e;color:#ffabab}.c-email{background:#2a2350;color:#c3b4ff}
.c-done{background:#1b2f45;color:#9ecbff}.c-ok{background:#123523;color:#7bf0a4}
.c-info{background:#1e2438;color:#9aa8cc}
.grid2{display:grid;grid-template-columns:1.55fr 1fr;gap:18px}
@media(max-width:900px){.grid2{grid-template-columns:1fr}}
.kv{display:grid;grid-template-columns:1fr auto;gap:7px 12px;padding:14px 16px;font-size:13px}
.kv .v{color:#cfd9ff;font-variant-numeric:tabular-nums;text-align:right}
footer{color:var(--mut);font-size:12px;text-align:center;margin-top:8px}
.spark{display:block}
</style>
</head>
<body>
<div class="wrap">

<header>
  <div class="brand">
    <div class="logo">PS5</div>
    <div>
      <h1>PS5 Watcher</h1>
      <div class="sub">{{ stats.shops }} sources · scanning every {{ interval }}s · updates in place</div>
    </div>
  </div>
  <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    {% if stats.scanning %}
      <span class="badge b-live"><span class="dot"></span>Scanning now…</span>
    {% elif stats.age is not none and stats.age < interval * 3 %}
      <span class="badge b-ok"><span class="dot"></span>Live · last scan {{ ago_text }}</span>
    {% elif stats.finished %}
      <span class="badge b-warn"><span class="dot"></span>Stale · last scan {{ ago_text }}</span>
    {% else %}
      <span class="badge b-warn"><span class="dot"></span>Waiting for first scan</span>
    {% endif %}
    {% if stats.errors %}<span class="badge b-bad"><span class="dot"></span>{{ stats.errors }} source error(s)</span>{% endif %}
    <form method="post" action="/refresh" style="margin:0">
      <button type="submit" {% if stats.scanning %}disabled{% endif %}>{% if stats.scanning %}Scanning…{% else %}Check now{% endif %}</button>
    </form>
  </div>
</header>

<section class="cards">
  <div class="card hot"><div class="k">In stock now</div><div class="v">{{ stats.in_stock }}</div>
    <div class="s">{% if stats.cheapest %}{{ stats.cheapest }}€ at {{ stats.cheapest_shop }}{% else %}no live offers{% endif %}</div>
    <div class="s">{% if stats.pending %}{{ stats.pending }} seen once, waiting for the next scan{% else %}confirmed on two scans{% endif %}</div></div>
  <div class="card"><div class="k">Sources searched</div><div class="v">{{ stats.shops }}</div>
    <div class="s">{{ stats.render }} need a real browser</div></div>
  <div class="card"><div class="k">Products processed</div><div class="v">{{ stats.products }}</div>
    <div class="s">{% if stats.avg_price %}avg price {{ stats.avg_price }}€{% else %}no prices yet{% endif %}</div></div>
  <div class="card"><div class="k">Scans run</div><div class="v">{{ stats.cycles }}</div>
    <div class="s">{% if stats.duration %}last took {{ stats.duration }}s{% else %}none yet{% endif %}</div></div>
  <div class="card"><div class="k">Next scan</div><div class="v">{{ stats.next_in }}s</div>
    <div class="s">interval {{ interval }}s</div></div>
  <div class="card"><div class="k">Alerts sent</div><div class="v">{{ stats.emails }}</div>
    <div class="s">{{ stats.last_email or "none yet" }}</div></div>
</section>

<div class="panel">
  <h2>In stock now <span class="n">{{ stats.in_stock }} offer(s) · confirmed on two scans in a row</span></h2>
  {% if in_stock %}
  <table>
    <thead><tr><th>Source</th><th>Product</th><th>Listed</th><th>Coupon</th><th>Effective</th>
      <th>24h low</th><th>Trend</th><th></th></tr></thead>
    <tbody>
    {% for r in in_stock %}
      <tr class="hit">
        <td><strong>{{ r.shop }}</strong></td>
        <td class="prod"><a href="{{ r.url }}" target="_blank" rel="noopener">{{ r.name or "(product page)" }}</a>
          <span class="u">{{ r.url }}</span></td>
        <td class="price mut">{% if r.price %}{{ r.price }}€{% else %}—{% endif %}</td>
        <td class="small">{% if r.coupon %}<span class="tag t-js">{{ r.coupon.type }} {{ r.coupon.value }}</span>{% else %}<span class="mut">—</span>{% endif %}</td>
        <td class="eff">{{ r.effective }}€</td>
        <td class="price">{% if r.low %}{{ r.low }}€{% else %}—{% endif %}</td>
        <td>{% if r.spark %}<svg class="spark" width="84" height="22"><polyline points="{{ r.spark }}" fill="none"
              stroke="{% if r.trend == 'down' %}#22c55e{% elif r.trend == 'up' %}#f59e0b{% else %}#8d9ac2{% endif %}" stroke-width="1.6"/></svg>
            {% else %}<span class="mut small">—</span>{% endif %}</td>
        <td><a href="{{ r.url }}" target="_blank" rel="noopener">open →</a></td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
  {% else %}
    <div style="padding:22px 16px" class="mut">Nothing confirmed in stock right now. A shop must show the same offer on two scans in a row.</div>
  {% endif %}
</div>

<div class="panel">
  <h2>Seen once, waiting for the next scan <span class="n">{{ pending|length }} row(s) · no email yet</span></h2>
  {% if pending %}
  <table>
    <thead><tr><th>Source</th><th>Product</th><th>Listed</th><th>Effective</th><th></th></tr></thead>
    <tbody>
    {% for r in pending %}
      <tr class="warn">
        <td><strong>{{ r.shop }}</strong></td>
        <td class="prod"><a href="{{ r.url }}" target="_blank" rel="noopener">{{ r.name or "(product page)" }}</a>
          <span class="u">{{ r.url }}</span></td>
        <td class="price mut">{% if r.price %}{{ r.price }}€{% else %}—{% endif %}</td>
        <td class="eff">{{ r.effective }}€</td>
        <td><a href="{{ r.url }}" target="_blank" rel="noopener">open →</a></td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
  {% else %}
    <div style="padding:22px 16px" class="mut">Nothing waiting. A shop that says "in stock" on one scan shows up here until the next scan agrees.</div>
  {% endif %}
</div>

<div class="grid2">
  <div class="panel">
    <h2>Every product processed <span class="n">{{ stats.products }} row(s)</span></h2>
    <table>
      <thead><tr><th>Source</th><th>Product</th><th>Stock</th><th>Price</th><th>After coupon</th><th>24h</th></tr></thead>
      <tbody>
      {% for r in all_rows %}
        <tr class="{% if r.confirmed %}hit{% elif r.in_stock %}warn{% endif %}">
          <td>{{ r.shop }}</td>
          <td class="prod">{% if r.error %}<span class="tag t-err">error</span> {% endif %}
            {% if r.price %}<a href="{{ r.url }}" target="_blank" rel="noopener">{{ r.name }}</a>
            {% else %}<span class="mut">{{ r.name or "—" }}</span>{% endif %}</td>
          <td>{% if r.confirmed %}<span class="tag t-yes">in stock</span>{% elif r.in_stock %}<span class="tag t-wait">seen once · waiting</span>{% else %}<span class="tag t-no">out</span>{% endif %}</td>
          <td class="price">{% if r.price %}{{ r.price }}€{% else %}—{% endif %}</td>
          <td class="price">{% if r.effective %}{{ r.effective }}€{% else %}—{% endif %}</td>
          <td class="small mut">{% if r.low and r.high %}{{ r.low }}–{{ r.high }}€{% else %}—{% endif %}</td>
        </tr>
      {% else %}
        <tr><td colspan="6" class="mut" style="padding:20px 16px">No results yet — the first scan is on its way.</td></tr>
      {% endfor %}
      </tbody>
    </table>
  </div>

  <div class="panel">
    <h2>Activity log <span class="n">{{ events|length }} event(s)</span></h2>
    <ul class="feed">
      {% for e in events %}
      <li><span class="time">{{ e.t[11:] }}</span>
        <span class="chip c-{{ e.kind }}">{{ e.kind }}</span>
        <span>{{ e.msg }}</span></li>
      {% else %}
      <li class="mut">No activity yet.</li>
      {% endfor %}
    </ul>
  </div>
</div>

<div class="panel">
  <h2>Sources being searched <span class="n">{{ stats.shops }} configured · {{ stats.errors }} failing · {{ stats.empty }} empty</span></h2>
  <table>
    <thead><tr><th>Status</th><th>Source</th><th>Mode</th><th>Last check</th><th>Response</th>
      <th>Products</th><th>In stock</th><th>Checks</th><th>Error</th></tr></thead>
    <tbody>
    {% for s in shops %}
      <tr>
        <td>
          {% if s.state == "checking" %}<span class="badge b-live"><span class="dot"></span>checking</span>
          {% elif s.state == "ok" %}<span class="badge b-ok"><span class="dot"></span>ok</span>
          {% elif s.state == "empty" %}<span class="badge b-warn"><span class="dot"></span>empty</span>
          {% elif s.state == "error" %}<span class="badge b-bad"><span class="dot"></span>error</span>
          {% else %}<span class="badge"><span class="dot"></span>waiting</span>{% endif %}
        </td>
        <td><strong>{{ s.name }}</strong><br><a class="small urls" href="{{ s.url }}" target="_blank" rel="noopener">{{ s.url }}</a></td>
        <td><span class="tag t-no">{{ s.mode }}</span>{% if s.render %} <span class="tag t-js">JS</span>{% endif %}</td>
        <td class="small">{% if s.last_check %}{{ s.last_check[11:] }}{% else %}<span class="mut">—</span>{% endif %}</td>
        <td class="small">{% if s.ms is not none %}{{ s.ms }} ms{% else %}<span class="mut">—</span>{% endif %}</td>
        <td class="price">{{ s.items }}</td>
        <td class="price">{% if s.in_stock %}<span class="tag t-yes">{{ s.in_stock }}</span>{% else %}0{% endif %}
          {% if s.pending %}<span class="tag t-wait">{{ s.pending }} seen once</span>{% endif %}</td>
        <td class="small mut">{{ s.checks }}{% if s.errors %} · {{ s.errors }} err{% endif %}</td>
        <td class="small">{% if s.error %}<span class="tag t-err">{{ s.error }}</span>{% else %}<span class="mut">—</span>{% endif %}</td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
</div>

<div class="grid2">
  <div class="panel">
    <h2>Coupons &amp; filters</h2>
    <div class="kv">
      <div class="mut">Price window</div><div class="v">{{ min_price }}€ – {{ max_price }}€</div>
      <div class="mut">Used / refurbished</div><div class="v">{{ "allowed" if allow_used else "excluded" }}</div>
      <div class="mut">Check interval</div><div class="v">{{ interval }}s</div>
      <div class="mut">State file</div><div class="v">{{ state_file }}</div>
      <div class="mut">Price history points</div><div class="v">{{ history_points }}</div>
      <div class="mut">Tracked product URLs</div><div class="v">{{ history_products }}</div>
      {% for c in coupons %}
      <div class="mut">Coupon · {{ c.shop }}</div><div class="v">{{ c.type }} {{ c.value }}</div>
      {% endfor %}
    </div>
  </div>
  <div class="panel">
    <h2>Scan timeline</h2>
    <div class="kv">
      <div class="mut">Current scan started</div><div class="v">{{ stats.started or "—" }}</div>
      <div class="mut">Last scan finished</div><div class="v">{{ stats.finished or "—" }}</div>
      <div class="mut">Last scan duration</div><div class="v">{% if stats.duration %}{{ stats.duration }}s{% else %}—{% endif %}</div>
      <div class="mut">Last alert email</div><div class="v">{{ stats.last_email or "—" }}</div>
      <div class="mut">Next scan due in</div><div class="v">{{ stats.next_in }}s</div>
      <div class="mut">Browser-rendered sources</div><div class="v">{{ stats.render }} / {{ stats.shops }}</div>
      <div class="mut">Sources returning nothing</div><div class="v">{{ stats.empty }}</div>
    </div>
  </div>
</div>

<footer>Auto-refreshes when a new scan completes · JSON: <a href="/api/state">/api/state</a> ·
  manual check via the button above</footer>
</div>
<script>
(function () {
  var cycles = {{ stats.cycles }};
  setInterval(function () {
    fetch('/api/ping', {cache: 'no-store'}).then(function (r) { return r.json(); }).then(function (j) {
      if (j.cycles !== cycles) location.reload();
    }).catch(function () {});
  }, 6000);
})();
</script>
</body>
</html>
"""

app = Flask(__name__)


def render_dashboard():
    rows = view_rows()
    stats = dashboard_stats(rows)
    in_stock, pending = split_stock(rows)
    events_view = list(events)[::-1]
    return render_template_string(
        PAGE,
        stats=stats,
        all_rows=rows,
        in_stock=in_stock,
        pending=pending,
        shops=sorted(shop_status.values(), key=lambda s: (s.get("state") != "error", s["name"].lower())),
        events=events_view,
        ago_text=ago(stats["age"]) if stats["age"] is not None else "",
        interval=INTERVAL,
        min_price=MIN_PRICE,
        max_price=MAX_PRICE,
        allow_used=ALLOW_USED,
        coupons=CFG.get("coupons", []),
        state_file=STATE_FILE,
        history_points=sum(len(v) for v in history.values()),
        history_products=len(history),
    )


@app.route("/")
def index():
    return render_dashboard()


@app.route("/refresh", methods=["POST", "GET"])
def refresh():
    if not SCAN_LOCK.locked():
        threading.Thread(target=run_once, daemon=True).start()
    return redirect("/")


@app.route("/api/ping")
def api_ping():
    return jsonify({"cycles": scan_meta["cycles"], "scanning": SCAN_LOCK.locked()})


@app.route("/api/state")
def api_state():
    rows = view_rows()
    return jsonify({
        "scanning": SCAN_LOCK.locked(),
        "interval": INTERVAL,
        "stats": dashboard_stats(rows),
        "sources": [
            {k: v for k, v in s.items() if not k.startswith("_")}
            for s in shop_status.values()
        ],
        "products": [
            {k: r.get(k) for k in ("shop", "name", "url", "price", "effective", "in_stock", "confirmed", "error")}
            for r in rows
        ],
        "events": list(events)[-60:][::-1],
    })


def listen_port():
    """PORT may be set (some launchers set it to 0 = random); fall back to 5000."""
    try:
        port = int(os.environ.get("PORT") or 0)
    except ValueError:
        port = 0
    return port or 5000


if __name__ == "__main__":
    if "--once" in sys.argv:      # for GitHub Actions / cron
        run_once(); sys.exit(0)
    threading.Thread(target=loop, daemon=True).start()
    app.run(host="127.0.0.1", port=listen_port())
