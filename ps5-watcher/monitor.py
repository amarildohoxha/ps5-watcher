import json, os, re, smtplib, sys, threading, time
from email.message import EmailMessage
from urllib.parse import urljoin
import requests, yaml
from bs4 import BeautifulSoup
from flask import Flask, render_template_string

CFG = yaml.safe_load(open("config.yaml", encoding="utf-8"))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"
HEADERS = {"User-Agent": UA, "Accept-Language": "el-GR,el;q=0.9,en;q=0.8"}

CONSOLE_RE = re.compile(r"(playstation\s*®?\s*5|\bps\s?5\b)", re.I)
OUT_WORDS = ["μη διαθέσιμο", "μη διαθέσιμη", "εξαντλ", "out of stock", "unavailable", "sold out"]
IN_WORDS = ["άμεσα διαθέσιμο", "διαθέσιμο", "προσθήκη στο καλάθι", "add to cart", "in stock", "στο καλάθι"]
SKIP_NAME = ["portal", "vr2", "ps plus", "playstation plus", "gift", "δώρου"]
USED_WORDS = ["μεταχειρισμ", "refurb", "used", "ανακατασκευ"]

MIN_PRICE = CFG.get("min_price", 400)      # filters out games/controllers/headsets
MAX_PRICE = CFG.get("max_price", 10000)    # e.g. 700 to exclude the Pro
ALLOW_USED = CFG.get("allow_used", False)

# Email secrets can come from environment variables (used by GitHub Actions)
CFG["email"]["username"] = os.environ.get("SMTP_USER", CFG["email"]["username"])
CFG["email"]["password"] = os.environ.get("SMTP_PASS", CFG["email"]["password"])
CFG["email"]["to"] = os.environ.get("EMAIL_TO", CFG["email"]["to"])

STATE_FILE = "state.json"
def load_state():
    try: return {"key": json.load(open(STATE_FILE)).get("key")}
    except Exception: return {"key": None}
results, last_best = [], load_state()

def fetch(url, render=False):
    if render:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page(user_agent=UA, locale="el-GR")
            pg.goto(url, wait_until="networkidle", timeout=45000)
            html = pg.content(); b.close(); return html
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

def stock_from_text(text):
    t = text.lower()
    if any(w in t for w in OUT_WORDS): return False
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
    else:
        h1 = soup.find("h1")
        name = h1.get_text(" ", strip=True) if h1 else shop["name"]
        ps = prices_in(soup.get_text(" "))
        price, ok = (ps[0] if ps else None), stock_from_text(soup.get_text(" "))
    return [{"name": name, "url": shop["url"], "price": price, "in_stock": bool(ok and price)}]

def parse_listing(html, shop):
    soup = BeautifulSoup(html, "html.parser")
    items, seen = [], set()
    for a in soup.find_all("a", href=True):
        name = a.get_text(" ", strip=True) or a.get("title", "")
        if not CONSOLE_RE.search(name) or len(name) > 200: continue
        if any(w in name.lower() for w in SKIP_NAME): continue
        card, node = None, a
        for _ in range(6):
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
        seen.add(url)
        price = min(prices_in(text))
        items.append({"name": name, "url": url, "price": price, "in_stock": stock_from_text(text)})
    return items

def apply_coupon(shop, price):
    if price is None: return None
    for c in CFG.get("coupons", []):
        if c["shop"].lower() == shop.lower():
            return round(price - c["value"] if c["type"] == "fixed" else price * (1 - c["value"] / 100), 2)
    return price

def check(shop):
    try:
        html = fetch(shop["url"], shop.get("render", False))
        raw = parse_product_page(html, shop) if shop.get("mode", "listing") == "page" else parse_listing(html, shop)
        if not raw:
            return [{"shop": shop["name"], "name": "(no PS5 found on page - JS-rendered or blocked? try render: true)",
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

def run_once():
    global results
    new = []
    for s in CFG["shops"]:
        new += check(s)
    results = new
    avail = sorted([r for r in new if r["in_stock"] and r["effective"]], key=lambda r: r["effective"])
    if avail:
        key = (avail[0]["shop"], avail[0]["url"], avail[0]["effective"])
        if list(key) != last_best["key"]:
            try: send_email(avail[0], avail); print("Email sent", key)
            except Exception as ex: print("Email failed:", ex)
            last_best["key"] = list(key)
    else:
        last_best["key"] = None
    json.dump({"key": last_best["key"]}, open(STATE_FILE, "w"))
    for r in new:
        flag = "IN STOCK" if r["in_stock"] else "-"
        print(f"{flag:9} {r['shop']:12} {r['effective']} {r['name'][:60]} {r['error'] or ''}")

def loop():
    while True:
        run_once()
        time.sleep(CFG["check_interval_seconds"])

app = Flask(__name__)
PAGE = """<meta http-equiv=refresh content=30><h2>PS5 watcher</h2><table border=1 cellpadding=6 style="border-collapse:collapse;font-family:sans-serif">
<tr><th>Shop<th>Product<th>Stock<th>Price<th>After coupon<th>Error</tr>
{% for r in results|sort(attribute='sortkey') %}<tr style="{{'background:#d6f5d6' if r.in_stock else ''}}"><td>{{r.shop}}
<td><a href="{{r.url}}">{{r.name}}</a><td>{{'YES' if r.in_stock else 'no'}}<td>{{r.price}}<td>{{r.effective}}<td>{{r.error or ''}}</tr>{% endfor %}</table>"""
@app.route("/")
def index():
    for r in results: r["sortkey"] = (not r["in_stock"], r["effective"] or 99999)
    return render_template_string(PAGE, results=results)

if __name__ == "__main__":
    if "--once" in sys.argv:      # for GitHub Actions / cron
        run_once(); sys.exit(0)
    threading.Thread(target=loop, daemon=True).start()
    app.run(port=5000)
