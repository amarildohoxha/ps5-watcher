"""Turn state.json into one static HTML page for GitHub Pages."""
import html
import json
import os
import time

STATE = "state.json"
OUT_DIR = "public"
OUT = os.path.join(OUT_DIR, "index.html")


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def money(v):
    if v is None:
        return "—"
    v = float(v)
    return f"{int(v) if v == int(v) else round(v, 2)}€"


def when(ts):
    return time.strftime("%d %b %Y, %H:%M", time.localtime(ts)) if ts else "—"


def build():
    st = load_state()
    rows = [r for r in (st.get("products") or []) if isinstance(r, dict)]
    rows.sort(key=lambda r: (not r.get("confirmed"), not r.get("in_stock"), r.get("effective") or 99999))
    # Only a result that repeated on two scans in a row counts as in stock.
    stock = [r for r in rows if r.get("confirmed") and r.get("effective")]
    waiting = [r for r in rows if r.get("in_stock") and not r.get("confirmed") and r.get("effective")]
    priced = [r["effective"] for r in rows if r.get("effective")]
    events = list(reversed((st.get("events") or [])[-60:]))

    shops = {}
    for r in rows:
        s = shops.setdefault(r.get("shop") or "?", {"rows": 0, "in": 0, "min": None})
        s["rows"] += 1
        if r.get("confirmed"):
            s["in"] += 1
        if r.get("effective") and (s["min"] is None or r["effective"] < s["min"]):
            s["min"] = r["effective"]

    def esc(v):
        return html.escape(str(v if v is not None else ""))

    def prod_row(r):
        name = esc(r.get("name") or "(product page)")
        url = esc(r.get("url") or "#")
        if r.get("confirmed"):
            tag, cls = '<span class="tag yes">in stock</span>', "hit"
        elif r.get("in_stock"):
            tag, cls = '<span class="tag wait">seen once · waiting</span>', "warn"
        else:
            tag, cls = '<span class="tag no">out</span>', ""
        return (f'<tr class="{cls}">'
                f'<td>{esc(r.get("shop"))}</td>'
                f'<td class="prod"><a href="{url}" target="_blank" rel="noopener">{name}</a></td>'
                f'<td>{tag}</td><td class="num">{money(r.get("effective"))}</td></tr>')

    stock_rows = "".join(prod_row(r) for r in stock) or \
        '<tr><td colspan="4" class="mut">Nothing confirmed in stock. A shop must show the same offer on two scans in a row.</td></tr>'
    wait_rows = "".join(prod_row(r) for r in waiting) or \
        '<tr><td colspan="4" class="mut">Nothing waiting.</td></tr>'
    all_rows = "".join(prod_row(r) for r in rows) or \
        '<tr><td colspan="4" class="mut">No scan data yet. Run the checker once.</td></tr>'
    shop_rows = "".join(
        f'<tr><td>{esc(k)}</td><td class="num">{v["rows"]}</td>'
        f'<td class="num">{v["in"]}</td><td class="num">{money(v["min"])}</td></tr>'
        for k, v in sorted(shops.items(), key=lambda kv: kv[0].lower())
    ) or '<tr><td colspan="4" class="mut">—</td></tr>'
    feed = "".join(
        f'<li><span class="time">{esc((e.get("t") or "")[11:16])}</span>'
        f'<span class="chip">{esc(e.get("kind"))}</span><span>{esc(e.get("msg"))}</span></li>'
        for e in events
    ) or '<li class="mut">No activity yet.</li>'

    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PS5 Watcher — Dashboard</title>
<style>
:root{{--bg:#0b1020;--panel:#141a2e;--line:#26304d;--txt:#e7ecff;--mut:#8d9ac2;--ok:#22c55e}}
*{{box-sizing:border-box}}
body{{margin:0;padding:24px 18px 60px;color:var(--txt);font:14px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  background:var(--bg);background-image:radial-gradient(900px 500px at 8% -12%,#1b2755 0,transparent 60%),radial-gradient(700px 400px at 95% -5%,#2a1b46 0,transparent 55%)}}
a{{color:#9db4ff;text-decoration:none}}a:hover{{text-decoration:underline}}
.btn{{display:inline-block;font-weight:600;border-radius:10px;padding:9px 15px;border:1px solid #3a4c85;
  background:linear-gradient(180deg,#33437a,#26325c);color:#eaf0ff;text-decoration:none}}
.btn:hover{{filter:brightness(1.12);text-decoration:none}}
.wrap{{max-width:1100px;margin:0 auto}}
header{{display:flex;flex-wrap:wrap;gap:12px;justify-content:space-between;align-items:center;margin-bottom:18px}}
.brand{{display:flex;align-items:center;gap:12px}}
.logo{{width:38px;height:38px;border-radius:11px;background:linear-gradient(135deg,#6d8bff,#a855f7);display:grid;place-items:center;font-weight:800;font-size:15px}}
h1{{font-size:19px;margin:0}}.sub{{color:var(--mut);font-size:12.5px}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:18px}}
.card{{background:linear-gradient(180deg,var(--panel),#111729);border:1px solid var(--line);border-radius:14px;padding:14px 15px}}
.card .k{{color:var(--mut);font-size:11.5px;text-transform:uppercase;letter-spacing:.7px;font-weight:600}}
.card .v{{font-size:26px;font-weight:700;margin-top:4px;line-height:1.1}}
.card .s{{color:var(--mut);font-size:12px;margin-top:3px}}
.card.hot{{border-color:#1d4d34;background:linear-gradient(180deg,#12261d,#0d1a17)}}.card.hot .v{{color:#6fe89a}}
.panel{{background:var(--panel);border:1px solid var(--line);border-radius:16px;margin-bottom:18px;overflow:hidden}}
.panel h2{{font-size:13px;text-transform:uppercase;letter-spacing:.9px;color:#b9c6ea;margin:0;padding:14px 16px;
  border-bottom:1px solid var(--line);display:flex;justify-content:space-between;gap:10px;font-weight:700}}
.panel h2 .n{{color:var(--mut);font-weight:600;letter-spacing:0;text-transform:none;font-size:12px}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th{{text-align:left;padding:9px 12px;color:var(--mut);font-size:11.5px;text-transform:uppercase;letter-spacing:.6px;
  border-bottom:1px solid var(--line);font-weight:600;background:#111830}}
td{{padding:9px 12px;border-bottom:1px solid #1d2540;vertical-align:middle}}
tr:last-child td{{border-bottom:0}}tbody tr:hover{{background:#182144}}
tr.hit{{background:#10281c}}tr.hit td:first-child{{box-shadow:inset 3px 0 0 var(--ok)}}
tr.warn{{background:#241d0e}}.wait{{background:#3d2f12;color:#ffd79a;border:1px solid #6b5320}}
.num{{font-variant-numeric:tabular-nums;font-weight:600}}
.prod{{max-width:520px}}.prod a{{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.tag{{display:inline-block;padding:2px 8px;border-radius:6px;font-size:11.5px;font-weight:700}}
.yes{{background:#123523;color:#7bf0a4;border:1px solid #1f5c39}}
.no{{background:#1e2438;color:#93a0c4;border:1px solid #2b3552}}
.mut{{color:var(--mut)}}
.feed{{list-style:none;margin:0;padding:6px 0;max-height:360px;overflow:auto}}
.feed li{{display:flex;gap:10px;padding:8px 16px;border-bottom:1px solid #1a2138;font-size:13px;align-items:flex-start}}
.feed li:last-child{{border-bottom:0}}
.feed .time{{color:var(--mut);font-size:11.5px;white-space:nowrap;font-variant-numeric:tabular-nums}}
.chip{{font-size:10.5px;font-weight:800;letter-spacing:.5px;text-transform:uppercase;padding:2px 7px;border-radius:5px;
  background:#1e2438;color:#9aa8cc;white-space:nowrap}}
footer{{color:var(--mut);font-size:12px;text-align:center;margin-top:8px}}
</style>
</head>
<body>
<div class="wrap">
<header>
  <div class="brand">
    <div class="logo">PS5</div>
    <div><h1>PS5 Watcher</h1>
      <div class="sub">Static page from the last scan · {esc(when(st.get("finished_ts")))}</div></div>
  </div>
  <div class="sub">Scan #{esc(st.get("cycles") or 0)} · {len(rows)} products · {len(shops)} shops</div>
  <div><a class="btn" href="https://github.com/amarildohoxha/ps5-watcher/actions/workflows/main.yml" target="_blank" rel="noopener" title="Open GitHub Actions to run a scan">Run scan on GitHub</a></div>
</header>

<section class="cards">
  <div class="card hot"><div class="k">In stock now</div><div class="v">{len(stock)}</div>
    <div class="s">{("cheapest " + money(stock[0]["effective"]) + " at " + esc(stock[0]["shop"])) if stock else "no live offers"}</div>
    <div class="s">{(str(len(waiting)) + " seen once, waiting for the next scan") if waiting else "confirmed on two scans"}</div></div>
  <div class="card"><div class="k">Shops</div><div class="v">{len(shops)}</div><div class="s">in the last scan</div></div>
  <div class="card"><div class="k">Products</div><div class="v">{len(rows)}</div>
    <div class="s">{("avg " + money(sum(priced) / len(priced))) if priced else "no prices yet"}</div></div>
  <div class="card"><div class="k">Alerts sent</div><div class="v">{esc(st.get("emails") or 0)}</div>
    <div class="s">{esc(st.get("last_email") or "none yet")}</div></div>
</section>

<div class="panel">
  <h2>In stock now <span class="n">{len(stock)} offer(s) · confirmed on two scans in a row</span></h2>
  <table><thead><tr><th>Shop</th><th>Product</th><th>Stock</th><th>Price</th></tr></thead>
  <tbody>{stock_rows}</tbody></table>
</div>

<div class="panel">
  <h2>Seen once, waiting for the next scan <span class="n">{len(waiting)} row(s) · no email yet</span></h2>
  <table><thead><tr><th>Shop</th><th>Product</th><th>Stock</th><th>Price</th></tr></thead>
  <tbody>{wait_rows}</tbody></table>
</div>

<div class="panel">
  <h2>Every product <span class="n">{len(rows)} row(s)</span></h2>
  <table><thead><tr><th>Shop</th><th>Product</th><th>Stock</th><th>Price</th></tr></thead>
  <tbody>{all_rows}</tbody></table>
</div>

<div class="panel">
  <h2>Shops <span class="n">{len(shops)} in the last scan</span></h2>
  <table><thead><tr><th>Shop</th><th>Rows</th><th>In stock</th><th>Cheapest</th></tr></thead>
  <tbody>{shop_rows}</tbody></table>
</div>

<div class="panel">
  <h2>Activity <span class="n">{len(events)} event(s)</span></h2>
  <ul class="feed">{feed}</ul>
</div>

<footer>Updated by GitHub Actions · data from state.json</footer>
</div>
</body>
</html>
"""
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(page)
    print(f"Wrote {OUT}: {len(rows)} products, {len(stock)} in stock, {len(waiting)} seen once, {len(shops)} shops")


if __name__ == "__main__":
    build()
