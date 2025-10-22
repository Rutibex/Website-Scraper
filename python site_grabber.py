import os
import re
import threading
import queue
import time
from urllib.parse import urljoin, urlparse, urldefrag
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from tkinter import (
    Tk, StringVar, IntVar, BooleanVar, ttk, filedialog, messagebox, Text, END, DISABLED, NORMAL
)

# ---- Optional Playwright (for JavaScript-rendered pages / SPAs) ----
try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_OK = True
except Exception:
    PLAYWRIGHT_OK = False

# ---------------- Settings / helpers ----------------

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; SiteGrabber/1.2; +https://local)"
}
TIMEOUT = 20

CSS_URL_RE = re.compile(r"url\(\s*([\"']?)(.*?)\1\s*\)", re.IGNORECASE)
STYLE_BG_RE = re.compile(r"background(?:-image)?:\s*url\(\s*(['\"]?)(.*?)\1\s*\)", re.I)

# Assets we want to capture from standard tags/attrs
ASSET_TAG_ATTRS = [
    ("img", "src"),
    ("img", "srcset"),
    ("img", "data-src"),
    ("img", "data-srcset"),
    ("source", "src"),
    ("source", "srcset"),
    ("source", "data-src"),
    ("source", "data-srcset"),
    ("link", "href"),          # stylesheets, icons
    ("script", "src"),
    ("video", "poster"),
    ("audio", "src"),
    ("embed", "src"),
    ("iframe", "src"),
    ("track", "src"),
    ("meta", "content"),       # e.g., og:image
]
LINK_ASSET_RELS = {"stylesheet", "icon", "shortcut icon", "apple-touch-icon", "preload", "image_src"}

SAVEABLE_CT_PREFIXES = ("image/", )
SAVEABLE_CT_CONTAINS = ("font/", "text/css")  # also grab fonts/CSS seen during rendering

def safe_filename(name: str) -> str:
    name = re.sub(r"[^\w\-. ]", "_", name)
    name = re.sub(r"\s+", "_", name).strip("_")
    return name or "file"

def is_data_url(u: str) -> bool:
    return u.strip().startswith("data:")

def normalize_url(base_url: str, candidate: str) -> str:
    if not candidate:
        return ""
    candidate, _ = urldefrag(candidate)  # strip #fragment
    return urljoin(base_url, candidate)

def within_scope(start_netloc: str, url: str, include_external: bool) -> bool:
    if include_external:
        return True
    try:
        return urlparse(url).netloc == start_netloc
    except Exception:
        return False

def ensure_unique_path(root: Path, rel_path: Path) -> Path:
    dest = root / rel_path
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        return dest
    stem, suffix = dest.stem, dest.suffix
    i = 2
    while True:
        cand = dest.with_name(f"{stem}_{i}{suffix}")
        if not cand.exists():
            cand.parent.mkdir(parents=True, exist_ok=True)
            return cand
        i += 1

def guess_extension_from_content_type(ct: str) -> str:
    if not ct:
        return ""
    ct = ct.split(";")[0].strip().lower()
    mapping = {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "image/svg+xml": ".svg",
        "text/css": ".css",
        "text/javascript": ".js",
        "application/javascript": ".js",
        "application/x-javascript": ".js",
        "text/html": ".html",
        "application/json": ".json",
        "font/ttf": ".ttf",
        "font/otf": ".otf",
        "font/woff": ".woff",
        "font/woff2": ".woff2",
        "application/octet-stream": "",
    }
    return mapping.get(ct, "")

def _extract_inline_style_urls(el):
    urls = []
    style = el.get("style") or ""
    for m in CSS_URL_RE.finditer(style):
        u = m.group(2).strip()
        if u:
            urls.append(u)
    for m in STYLE_BG_RE.finditer(style):
        u = m.group(2).strip()
        if u:
            urls.append(u)
    return urls

# ---------------- Core scraper ----------------

class SiteGrabber:
    def __init__(self, base_url, out_dir, crawl_depth=0, include_external=False, status_cb=None, render_js=False):
        self.base_url = base_url
        self.base_netloc = urlparse(base_url).netloc
        self.out_dir = Path(out_dir)
        self.crawl_depth = max(0, crawl_depth)
        self.include_external = include_external
        self.status_cb = status_cb or (lambda *_a, **_k: None)
        self.render_js = render_js

        self.session = requests.Session()
        self.session.headers.update(HEADERS)

        # Maps absolute URL → local relative path (from out_dir)
        self.downloaded_assets = {}
        # Maps page absolute URL → local file path
        self.saved_pages = {}
        # BFS crawl state
        self.visited_pages = set()
        self.to_visit = queue.Queue()

        # folders
        self.assets_root = self.out_dir / "assets"
        self.pages_root = self.out_dir / "pages"

    def log(self, msg):
        self.status_cb(msg)

    def fetch(self, url, stream=False):
        resp = self.session.get(url, timeout=TIMEOUT, stream=stream, allow_redirects=True)
        resp.raise_for_status()
        return resp

    def choose_asset_relpath(self, url, content_type=None):
        parsed = urlparse(url)
        url_path = parsed.path
        if not url_path or url_path.endswith("/"):
            base = safe_filename(parsed.netloc or "asset")
            ext = guess_extension_from_content_type(content_type) or ".bin"
            rel = Path(parsed.netloc) / f"{base}{ext}"
        else:
            fname = Path(url_path).name
            if "." not in fname and content_type:
                fname = fname + (guess_extension_from_content_type(content_type) or "")
            rel = Path(parsed.netloc) / Path(url_path).parent.relative_to("/") / safe_filename(fname)
        return Path("assets") / rel

    def _record_asset_bytes(self, url, content_type, body_bytes):
        # Save bytes directly (used by Playwright response capture)
        rel_path = self.choose_asset_relpath(url, content_type)
        dest = ensure_unique_path(self.out_dir, rel_path)
        try:
            with open(dest, "wb") as f:
                f.write(body_bytes)
            self.downloaded_assets[url] = str(dest.relative_to(self.out_dir))
            self.log(f"⬇️  (captured) {url} → {dest.relative_to(self.out_dir)}")
        except Exception as e:
            self.log(f"⚠️  Capture save failed: {url} ({e})")

    def download_asset(self, asset_url):
        if not asset_url or is_data_url(asset_url):
            return None
        if asset_url in self.downloaded_assets:
            return self.downloaded_assets[asset_url]
        try:
            r = self.fetch(asset_url, stream=True)
        except Exception as e:
            self.log(f"⚠️  Failed asset: {asset_url} ({e})")
            return None

        ct = r.headers.get("Content-Type", "")
        rel_path = self.choose_asset_relpath(asset_url, ct)
        dest = ensure_unique_path(self.out_dir, rel_path)
        try:
            with open(dest, "wb") as f:
                for chunk in r.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
            self.log(f"⬇️  Asset: {asset_url} → {dest.relative_to(self.out_dir)}")
            self.downloaded_assets[asset_url] = str(dest.relative_to(self.out_dir))
            if ct and "text/css" in ct.lower():
                self.rewrite_css_file(dest, asset_url)
            return str(dest.relative_to(self.out_dir))
        except Exception as e:
            self.log(f"⚠️  Save failed: {asset_url} ({e})")
            return None

    def _extract_srcset_urls(self, srcset_value):
        urls = []
        for part in srcset_value.split(","):
            url_part = part.strip().split(" ")[0]
            if url_part:
                urls.append(url_part)
        return urls

    def collect_asset_urls(self, soup, page_url):
        urls = set()

        # 1) tag/attr combos (including data-*, srcset)
        for tag, attr in ASSET_TAG_ATTRS:
            for el in soup.find_all(tag):
                if not el.has_attr(attr):
                    continue
                val = el.get(attr)
                if not val:
                    continue

                if tag == "link":
                    rels = {r.lower() for r in el.get("rel", [])}
                    as_attr = (el.get("as") or "").lower()
                    if not (rels & LINK_ASSET_RELS or as_attr in {"style", "script", "image", "font"}):
                        continue

                candidates = []
                if attr.endswith("srcset"):
                    candidates = self._extract_srcset_urls(val)
                else:
                    candidates = [val]

                for cand in candidates:
                    absu = normalize_url(page_url, cand)
                    if absu and not is_data_url(absu):
                        urls.add(absu)

        # 2) inline style background images
        for el in soup.find_all(True):
            for raw in _extract_inline_style_urls(el):
                absu = normalize_url(page_url, raw)
                if absu and not is_data_url(absu):
                    urls.add(absu)

        # 3) <noscript> fallbacks with <img>
        for ns in soup.find_all("noscript"):
            try:
                inner = BeautifulSoup(ns.decode_contents(), "lxml")
                for img in inner.find_all("img"):
                    cand = img.get("src")
                    if cand:
                        absu = normalize_url(page_url, cand)
                        if absu and not is_data_url(absu):
                            urls.add(absu)
            except Exception:
                pass

        return urls

    def rewrite_html(self, soup, page_url):
        # Rewrite known asset attrs
        for tag, attr in ASSET_TAG_ATTRS:
            for el in soup.find_all(tag):
                if not el.has_attr(attr):
                    continue
                val = el.get(attr)
                if not val:
                    continue

                if attr == "srcset" or attr.endswith("srcset"):
                    parts = []
                    for item in val.split(","):
                        item = item.strip()
                        if not item:
                            continue
                        bits = item.split()
                        raw_url = bits[0]
                        absu = normalize_url(page_url, raw_url)
                        repl = self.downloaded_assets.get(absu)
                        if repl:
                            bits[0] = repl
                            parts.append(" ".join(bits))
                        else:
                            parts.append(item)
                    el[attr] = ", ".join(parts)
                else:
                    absu = normalize_url(page_url, val)
                    repl = self.downloaded_assets.get(absu)
                    if repl:
                        el[attr] = repl

        # Inline style url(...) rewrites
        for el in soup.find_all(True):
            style = el.get("style") or ""
            if "url(" in style:
                def repl(m):
                    raw = m.group(2).strip()
                    absu = normalize_url(page_url, raw)
                    local = self.downloaded_assets.get(absu)
                    return f"url({local})" if local else m.group(0)
                new_style = CSS_URL_RE.sub(repl, style)
                el["style"] = new_style

        # Link saved local pages if any
        for a in soup.find_all("a"):
            href = a.get("href")
            if not href:
                continue
            absu = normalize_url(page_url, href)
            if absu in self.saved_pages:
                el_path = Path(self.saved_pages[absu])
                rel_from_pages_root = os.path.relpath(el_path, start=self.pages_root)
                a["href"] = f"../pages/{rel_from_pages_root}"

        return soup

    def rewrite_css_file(self, css_path: Path, css_url: str):
        try:
            text = css_path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            return
        base = css_url

        def repl(m):
            raw = m.group(2).strip()
            if not raw or is_data_url(raw):
                return m.group(0)
            absu = normalize_url(base, raw)
            if not absu:
                return m.group(0)
            local = self.download_asset(absu)
            if not local:
                return m.group(0)
            css_dir = css_path.parent
            target_abs = self.out_dir / local
            rel_from_css = os.path.relpath(target_abs, start=css_dir)
            return f"url({rel_from_css})"

        new_text = CSS_URL_RE.sub(repl, text)
        try:
            css_path.write_text(new_text, encoding="utf-8", errors="ignore")
        except Exception:
            pass

    def save_page(self, html_text, page_url):
        parsed = urlparse(page_url)
        path = Path(parsed.path or "/")
        if str(path).endswith("/") or not path.name:
            fname = "index.html"
            rel = Path(parsed.netloc) / path.relative_to("/") / fname
        else:
            fname = path.name
            if "." not in fname:
                fname += ".html"
            rel = Path(parsed.netloc) / path.parent.relative_to("/") / safe_filename(fname)

        rel = Path("pages") / rel
        dest = ensure_unique_path(self.out_dir, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(html_text, encoding="utf-8", errors="ignore")
        self.saved_pages[page_url] = str(dest)
        self.log(f"💾 Saved page: {page_url} → {dest.relative_to(self.out_dir)}")
        return dest

    # -------- Playwright rendering with thorough auto-scroll & network capture --------
    def _render_with_playwright_and_capture(self, url, max_minutes=3, settle_loops=4, scroll_pause=0.35):
        if not PLAYWRIGHT_OK:
            raise RuntimeError("Playwright not installed. Run: pip install playwright && python -m playwright install")

        captured = []  # list of (url, content_type, bytes)
        last_request_time = [time.time()]
        in_flight = {"count": 0}

        def should_save(ct: str) -> bool:
            if not ct:
                return False
            ct = ct.lower()
            if ct.startswith(SAVEABLE_CT_PREFIXES):
                return True
            for s in SAVEABLE_CT_CONTAINS:
                if s in ct:
                    return True
            return False

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(java_script_enabled=True)
                page = ctx.new_page()

                # Track network
                def on_request(_req):
                    in_flight["count"] += 1

                def on_response(resp):
                    try:
                        ct = resp.headers.get("content-type", "")
                        if should_save(ct):
                            body = resp.body()
                            captured.append((resp.url, ct, body))
                    except Exception:
                        pass
                    finally:
                        in_flight["count"] = max(0, in_flight["count"] - 1)
                        last_request_time[0] = time.time()

                page.on("request", on_request)
                page.on("response", on_response)

                page.goto(url, wait_until="networkidle", timeout=90000)

                # Auto-scroll until stable: height & image count stop increasing
                stable_rounds = 0
                last_height = -1
                last_img_count = -1
                start_ts = time.time()
                while True:
                    # Scroll by viewport height chunk
                    page.evaluate("window.scrollBy(0, window.innerHeight * 0.9)")
                    page.wait_for_timeout(int(scroll_pause * 1000))

                    # Force <img> decode to encourage loads
                    page.evaluate("""
                        (async () => {
                            const imgs = Array.from(document.images || []);
                            await Promise.all(imgs.map(img => img.decode().catch(() => {})));
                        })();
                    """)

                    # Read metrics
                    height = page.evaluate("document.body.scrollHeight")
                    img_count = page.evaluate("document.images ? document.images.length : 0")

                    if height == last_height and img_count == last_img_count:
                        stable_rounds += 1
                    else:
                        stable_rounds = 0

                    last_height, last_img_count = height, img_count

                    # Break conditions:
                    # - stable for several loops
                    # - hit max time budget
                    if stable_rounds >= settle_loops:
                        break
                    if (time.time() - start_ts) > (max_minutes * 60):
                        break

                # One final settle for any trailing network
                page.wait_for_timeout(1200)
                # Wait until no network for ~1s or time cap
                deadline = time.time() + 10
                while time.time() < deadline and (time.time() - last_request_time[0] < 1.0 or in_flight["count"] > 0):
                    page.wait_for_timeout(200)

                html = page.content()
                final_url = page.url
                return html, final_url, captured
            finally:
                browser.close()

    def process_single_page(self, page_url, depth_remaining):
        # Get HTML (rendered if requested)
        try:
            if self.render_js:
                try:
                    self.log("🧠 Rendering with headless browser + full auto-scroll…")
                    html, effective_url, captured = self._render_with_playwright_and_capture(
                        page_url, max_minutes=5, settle_loops=5, scroll_pause=0.30
                    )
                    page_url = effective_url
                    # Seed captured assets into our map BEFORE parsing HTML
                    for url, ct, body in captured:
                        if url not in self.downloaded_assets:
                            self._record_asset_bytes(url, ct, body)
                    content_type = "text/html"
                except Exception as e:
                    self.log(f"⚠️  JS render failed ({e}); falling back to direct fetch.")
                    r = self.fetch(page_url)
                    content_type = r.headers.get("Content-Type", "")
                    html = r.text
            else:
                r = self.fetch(page_url)
                content_type = r.headers.get("Content-Type", "")
                html = r.text
        except Exception as e:
            self.log(f"⚠️  Failed page: {page_url} ({e})")
            return

        if "text/html" not in content_type:
            self.log(f"ℹ️  Skipped non-HTML: {page_url} ({content_type})")
            return

        soup = BeautifulSoup(html, "lxml")

        # Download assets referenced in the final DOM/CSS that we didn't already capture
        asset_urls = self.collect_asset_urls(soup, page_url)
        for au in sorted(asset_urls):
            if au in self.downloaded_assets:
                continue
            if not within_scope(self.base_netloc, au, self.include_external) and not au.endswith((
                ".css", ".js", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".ico",
                ".woff", ".woff2", ".ttf", ".otf")):
                continue  # allow common CDN assets even if external not allowed
            self.download_asset(au)

        # Rewrite and save HTML
        soup = self.rewrite_html(soup, page_url)
        final_html = str(soup)
        self.save_page(final_html, page_url)

        # Crawl linked pages if depth allows
        if depth_remaining > 0:
            for a in soup.find_all("a"):
                href = a.get("href")
                if not href:
                    continue
                absu = normalize_url(page_url, href)
                if not within_scope(self.base_netloc, absu, self.include_external):
                    continue
                if absu in self.visited_pages:
                    continue
                if absu.startswith("mailto:") or absu.startswith("javascript:"):
                    continue
                self.to_visit.put((absu, depth_remaining - 1))

    def run(self):
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.assets_root.mkdir(parents=True, exist_ok=True)
        self.pages_root.mkdir(parents=True, exist_ok=True)

        # Queue the start URL; do NOT pre-mark visited (fix for first page)
        self.to_visit.put((self.base_url, self.crawl_depth))

        while not self.to_visit.empty():
            url, depth = self.to_visit.get()
            if url in self.visited_pages:
                continue
            self.visited_pages.add(url)
            self.log(f"🔎 Fetching ({self.crawl_depth - depth}/{self.crawl_depth}): {url}")
            self.process_single_page(url, depth)

        self.log("✅ Done.")

# ---------------- GUI ----------------

class App:
    def __init__(self, root):
        self.root = root
        self.root.title("Site Grabber — Save page with all assets")
        self.root.geometry("860x600")

        self.url = StringVar()
        self.outdir = StringVar()
        self.depth = IntVar(value=0)
        self.external = BooleanVar(value=True)
        self.render_js = BooleanVar(value=True)  # default ON for SPAs

        frm = ttk.Frame(root, padding=12)
        frm.pack(fill="both", expand=True)

        ttk.Label(frm, text="URL to download:").grid(row=0, column=0, sticky="w")
        ttk.Entry(frm, textvariable=self.url, width=95).grid(row=0, column=1, columnspan=3, sticky="we", pady=4)

        ttk.Label(frm, text="Save to folder:").grid(row=1, column=0, sticky="w")
        ttk.Entry(frm, textvariable=self.outdir, width=60).grid(row=1, column=1, sticky="we", pady=4)
        ttk.Button(frm, text="Browse…", command=self.choose_outdir).grid(row=1, column=2, sticky="w")

        ttk.Label(frm, text="Crawl linked pages (depth):").grid(row=2, column=0, sticky="w")
        ttk.Spinbox(frm, from_=0, to=5, textvariable=self.depth, width=5).grid(row=2, column=1, sticky="w")
        ttk.Checkbutton(frm, text="Allow external assets/CDNs", variable=self.external).grid(row=2, column=2, sticky="w")
        ttk.Checkbutton(frm, text="Render JavaScript (headless)", variable=self.render_js).grid(row=2, column=3, sticky="w")

        self.start_btn = ttk.Button(frm, text="Start", command=self.start)
        self.start_btn.grid(row=3, column=0, pady=8, sticky="w")

        self.progress = ttk.Progressbar(frm, mode="indeterminate")
        self.progress.grid(row=3, column=1, columnspan=3, sticky="we", padx=8)

        ttk.Label(frm, text="Log:").grid(row=4, column=0, sticky="w", pady=(8, 0))
        self.logbox = Text(frm, height=22, wrap="word")
        self.logbox.grid(row=5, column=0, columnspan=4, sticky="nsew")
        frm.rowconfigure(5, weight=1)
        frm.columnconfigure(1, weight=1)
        frm.columnconfigure(3, weight=1)

        ttk.Label(frm, text="Tip: this version scrolls until no new cards load and captures every image response.").grid(
            row=6, column=0, columnspan=4, sticky="w", pady=(6, 0)
        )

    def choose_outdir(self):
        d = filedialog.askdirectory(title="Choose output folder")
        if d:
            self.outdir.set(d)

    def append_log(self, msg):
        self.logbox.configure(state=NORMAL)
        self.logbox.insert(END, msg + "\n")
        self.logbox.see(END)
        self.logbox.configure(state=DISABLED)
        self.root.update_idletasks()

    def start(self):
        url = self.url.get().strip()
        outdir = self.outdir.get().strip()
        if not url:
            messagebox.showerror("Missing URL", "Please enter a URL.")
            return
        if not outdir:
            messagebox.showerror("Missing folder", "Please choose a download folder.")
            return

        self.logbox.configure(state=NORMAL)
        self.logbox.delete("1.0", END)
        self.logbox.configure(state=DISABLED)

        self.start_btn.config(state=DISABLED)
        self.progress.start(12)

        def _status_cb(m):
            self.root.after(0, lambda: self.append_log(m))

        def worker():
            try:
                grab = SiteGrabber(
                    base_url=url,
                    out_dir=outdir,
                    crawl_depth=self.depth.get(),
                    include_external=self.external.get(),
                    status_cb=_status_cb,
                    render_js=self.render_js.get(),
                )
                grab.run()
                # Convenience index.html pointing to the saved base page if present
                if url in grab.saved_pages:
                    target = Path(grab.saved_pages[url])
                    root_index = Path(outdir) / "index.html"
                    if not root_index.exists():
                        rel = os.path.relpath(target, start=Path(outdir))
                        redir = f"""<!doctype html>
<html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="0; url={rel}">
<link rel="canonical" href="{rel}">
<title>Saved Site</title></head>
<body><p>Open <a href="{rel}">{rel}</a></p></body></html>"""
                        root_index.write_text(redir, encoding="utf-8")
                        _status_cb(f"✨ Created {root_index}")
            finally:
                self.root.after(0, self.finish)

        threading.Thread(target=worker, daemon=True).start()

    def finish(self):
        self.progress.stop()
        self.start_btn.config(state=NORMAL)
        self.append_log("All done!")

def main():
    root = Tk()
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAware()
    except Exception:
        pass
    style = ttk.Style(root)
    try:
        style.theme_use("vista")
    except Exception:
        pass
    App(root)
    root.mainloop()

if __name__ == "__main__":
    main()
