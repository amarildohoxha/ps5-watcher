"""Add a scan button to the static page after build_site.py writes it."""
import html
import os
from pathlib import Path

PAGE = Path("public/index.html")
URL_FILE = Path("scan_url.txt")
ACTIONS = "https://github.com/amarildohoxha/ps5-watcher/actions/workflows/main.yml"


def scan_url():
    url = os.environ.get("SCAN_URL", "").strip()
    if not url and URL_FILE.exists():
        url = URL_FILE.read_text(encoding="utf-8").strip()
    return url.rstrip("/")


def button(url):
    if url:
        return (f'<button id="scan" class="scan-btn" data-url="{html.escape(url, quote=True)}" '
                f'title="Start a scan now">Run scan now</button>')
    return (f'<a class="scan-btn" href="{ACTIONS}" target="_blank" rel="noopener" '
            f'title="Open GitHub Actions to run a scan">Run scan on GitHub</a>')


def main():
    if not PAGE.exists():
        print(f"Scan button skipped: {PAGE} does not exist")
        return
    text = PAGE.read_text(encoding="utf-8")
    if 'id="scan"' in text or 'class="scan-btn"' in text:
        print("Scan button already present")
        return
    if "</header>" not in text:
        print("Scan button skipped: no header in page")
        return

    url = scan_url()
    text = text.replace("</header>", f'''
  <div class="actions">
    {button(url)}
  </div>
</header>''', 1)
    text = text.replace("</style>", '''
.actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.scan-btn{display:inline-block;font:inherit;font-weight:600;cursor:pointer;border-radius:10px;padding:9px 15px;
  border:1px solid #3a4c85;background:linear-gradient(180deg,#33437a,#26325c);color:#eaf0ff;text-decoration:none}
.scan-btn:hover{filter:brightness(1.12);text-decoration:none}
.scan-btn:disabled{opacity:.6;cursor:wait}
</style>''', 1)
    text = text.replace("</body>", '''
<script>
(function () {
  var b = document.getElementById('scan');
  if (!b) return;
  b.addEventListener('click', function () {
    b.disabled = true;
    b.textContent = 'Starting…';
    fetch(b.dataset.url, {method: 'POST', headers: {'Content-Type': 'application/json'}})
      .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); b.textContent = 'Scan started'; })
      .catch(function () { b.disabled = false; b.textContent = 'Try again'; });
  });
})();
</script>
</body>''', 1)
    PAGE.write_text(text, encoding="utf-8")
    print(f"Added scan button ({'worker' if url else 'GitHub link'}) to {PAGE}")


if __name__ == "__main__":
    main()
