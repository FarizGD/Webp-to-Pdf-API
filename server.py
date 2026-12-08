import io
import os
import re
import zipfile
from pathlib import PurePosixPath
from urllib.parse import urlparse, urljoin

import requests
from flask import Flask, jsonify, request, send_file
from fpdf import FPDF
from PIL import Image, UnidentifiedImageError

app = Flask(__name__)

API_BASE = "https://nhentai.net/api/v2"
REQUEST_TIMEOUT = (8, 30)
MAX_ARCHIVE_BYTES = 180 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 350 * 1024 * 1024
MAX_IMAGE_BYTES = 30 * 1024 * 1024
MAX_PAGES = 300
MAX_IMAGE_PIXELS = 60_000_000
USER_AGENT = os.environ.get(
    "NHENTAI_USER_AGENT",
    "Webp-to-Pdf-API/4.0 (https://github.com/FarizGD/Webp-to-Pdf-API)",
)
IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".bmp",
    ".gif", ".tif", ".tiff",
}


class UpstreamError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def error(message, status):
    return jsonify({"error": message}), status


def safe_identifier(value):
    return bool(value and re.fullmatch(r"[0-9]{1,12}", value))


def api_headers():
    api_key = os.environ.get("NHENTAI_API_KEY", "").strip()
    if not api_key:
        raise UpstreamError(
            "NHENTAI_API_KEY is required. Configure an NHentai API key with "
            "gallery download access in the deployment environment.",
            503,
        )

    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Authorization": f"Key {api_key}",
    }


def request_download_url(session, gallery_id):
    url = f"{API_BASE}/galleries/{gallery_id}/download"

    try:
        response = session.post(
            url,
            params={"format": "cbz"},
            headers=api_headers(),
            timeout=REQUEST_TIMEOUT,
        )
    except requests.Timeout as exc:
        raise UpstreamError("NHentai download request timed out", 504) from exc
    except requests.RequestException as exc:
        raise UpstreamError("Could not connect to the NHentai API", 502) from exc

    if response.status_code == 404:
        raise UpstreamError("Gallery not found", 404)
    if response.status_code == 401:
        raise UpstreamError("NHentai rejected the configured API key", 503)
    if response.status_code == 403:
        raise UpstreamError(
            "NHentai denied archive downloads. Check that the API key is valid "
            "and the account has the allow_downloads feature enabled.",
            503,
        )
    if response.status_code == 422:
        raise UpstreamError(
            "NHentai could not create an archive for this gallery", 422
        )
    if response.status_code == 429:
        retry_after = response.headers.get("Retry-After")
        message = "NHentai download rate limit reached. Wait before retrying."
        if retry_after:
            message += f" Retry-After: {retry_after} seconds."
        raise UpstreamError(message, 429)
    if response.status_code == 503:
        raise UpstreamError("NHentai download service is temporarily unavailable", 503)
    if not response.ok:
        raise UpstreamError(
            f"NHentai download endpoint returned HTTP {response.status_code}",
            502,
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise UpstreamError("NHentai returned invalid download metadata", 502) from exc
    finally:
        response.close()

    download_url = payload.get("url") if isinstance(payload, dict) else None
    if not isinstance(download_url, str) or not download_url:
        raise UpstreamError("NHentai response did not contain a download URL", 502)

    return download_url


def validate_download_url(url):
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()

    if (
        parsed.scheme != "https"
        or not host
        or parsed.username
        or parsed.password
        or not (host == "nhentai.net" or host.endswith(".nhentai.net"))
    ):
        raise UpstreamError(
            "NHentai returned an unexpected archive download host", 502
        )

    return url


def download_archive(session, url):
    current_url = validate_download_url(url)

    # Validate every redirect target before following it.
    for _ in range(4):
        try:
            response = session.get(
                current_url,
                headers={"User-Agent": USER_AGENT},
                timeout=REQUEST_TIMEOUT,
                stream=True,
                allow_redirects=False,
            )
        except requests.Timeout as exc:
            raise UpstreamError("Archive download timed out", 504) from exc
        except requests.RequestException as exc:
            raise UpstreamError("Could not download the gallery archive", 502) from exc

        if response.is_redirect or response.is_permanent_redirect:
            location = response.headers.get("Location")
            response.close()
            if not location:
                raise UpstreamError("Archive redirect did not include a location", 502)
            current_url = validate_download_url(urljoin(current_url, location))
            continue

        if response.status_code == 429:
            response.close()
            raise UpstreamError("Archive CDN rate limit reached", 429)
        if not response.ok:
            status = response.status_code
            response.close()
            raise UpstreamError(
                f"Archive server returned HTTP {status}", 502
            )

        content_length = response.headers.get("Content-Length")
        if content_length:
            try:
                if int(content_length) > MAX_ARCHIVE_BYTES:
                    response.close()
                    raise UpstreamError("Archive exceeds the 180 MB limit", 413)
            except ValueError:
                pass

        archive_data = io.BytesIO()
        total = 0
        try:
            for chunk in response.iter_content(chunk_size=1024 * 256):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_ARCHIVE_BYTES:
                    raise UpstreamError("Archive exceeds the 180 MB limit", 413)
                archive_data.write(chunk)
        finally:
            response.close()

        if not total:
            raise UpstreamError("NHentai returned an empty archive", 502)

        return archive_data.getvalue()

    raise UpstreamError("Archive download exceeded the redirect limit", 502)


def natural_key(name):
    return [
        int(part) if part.isdigit() else part.lower()
        for part in re.split(r"(\d+)", name)
    ]


def archive_image_entries(archive):
    entries = []
    total_uncompressed = 0

    for info in archive.infolist():
        if info.is_dir():
            continue

        path = PurePosixPath(info.filename)
        if (
            path.is_absolute()
            or ".." in path.parts
            or not path.name
            or path.name.startswith(".")
            or path.suffix.lower() not in IMAGE_EXTENSIONS
        ):
            continue

        if info.file_size > MAX_IMAGE_BYTES:
            raise UpstreamError(
                f"Archive image {path.name} exceeds the 30 MB limit", 413
            )

        total_uncompressed += info.file_size
        if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
            raise UpstreamError(
                "Archive expands beyond the 350 MB processing limit", 413
            )

        entries.append(info)

    entries.sort(key=lambda info: natural_key(info.filename))
    if not entries:
        raise UpstreamError(
            "The downloaded archive contains no supported image pages", 422
        )
    if len(entries) > MAX_PAGES:
        raise UpstreamError(
            f"Gallery exceeds the {MAX_PAGES}-page limit", 413
        )

    return entries


def build_pdf_from_archive(archive_data, gallery_id):
    try:
        archive = zipfile.ZipFile(io.BytesIO(archive_data), "r")
    except zipfile.BadZipFile as exc:
        raise UpstreamError("NHentai download was not a valid ZIP/CBZ archive", 502) from exc

    pdf = FPDF(unit="pt")
    pdf.set_auto_page_break(False)

    with archive:
        entries = archive_image_entries(archive)

        for index, info in enumerate(entries, start=1):
            try:
                with archive.open(info) as image_file:
                    image_data = image_file.read(MAX_IMAGE_BYTES + 1)

                if len(image_data) > MAX_IMAGE_BYTES:
                    raise UpstreamError(
                        f"Image {info.filename} exceeds the 30 MB limit", 413
                    )

                with Image.open(io.BytesIO(image_data)) as source:
                    source.load()
                    width, height = source.size

                    if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                        raise UpstreamError(
                            f"Image {info.filename} exceeds the image dimension limit",
                            413,
                        )

                    image = source.convert("RGB")

                # Fit each image on an A4 page without cropping.
                page_width = 595.28
                page_height = 841.89
                scale = min(page_width / width, page_height / height)
                draw_width = width * scale
                draw_height = height * scale
                x = (page_width - draw_width) / 2
                y = (page_height - draw_height) / 2

                pdf.add_page(format=(page_width, page_height))
                image_buffer = io.BytesIO()
                image.save(image_buffer, format="JPEG", quality=92, optimize=True)
                image_buffer.seek(0)
                pdf.image(
                    image_buffer,
                    x=x,
                    y=y,
                    w=draw_width,
                    h=draw_height,
                )

            except UpstreamError:
                raise
            except (UnidentifiedImageError, OSError, zipfile.BadZipFile) as exc:
                raise UpstreamError(
                    f"Could not process archive page {info.filename}", 422
                ) from exc

            app.logger.info(
                "Converted gallery %s page %s/%s",
                gallery_id,
                index,
                len(entries),
            )

    pdf.set_title(f"Gallery {gallery_id}")
    pdf.set_author("WebP to PDF API")
    return bytes(pdf.output()), len(entries)


@app.get("/")
def index():
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#101114">
  <meta name="description" content="API documentation for gallery search, gallery information, and PDF conversion.">
  <title>WebP to PDF API · Documentation</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #101114;
      --panel: #181a20;
      --panel-2: #1e2129;
      --text: #f2f3f5;
      --muted: #a1a5b0;
      --line: #2d303a;
      --accent: #a78bfa;
      --green: #86efac;
      --blue: #93c5fd;
      --orange: #fdba74;
    }
    * { box-sizing: border-box; }
    html { scroll-behavior: smooth; }
    body {
      margin: 0;
      background: radial-gradient(ellipse at 15% 0%, #28203b 0, transparent 38%), var(--bg);
      color: var(--text);
      font: 15px/1.65 ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    a { color: var(--accent); text-decoration: none; }
    a:hover { text-decoration: underline; }
    code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
    .wrap { width: min(100% - 36px, 1040px); margin: 0 auto; }
    header { padding: 64px 0 38px; }
    .eyebrow { color: var(--accent); font-size: 12px; font-weight: 800; letter-spacing: .16em; text-transform: uppercase; }
    h1 { margin: 10px 0; font-size: clamp(34px, 6vw, 58px); line-height: 1.08; letter-spacing: -.045em; }
    .lead { max-width: 650px; color: var(--muted); font-size: 17px; }
    .toplinks { display: flex; flex-wrap: wrap; gap: 18px; margin-top: 22px; font-size: 14px; }
    .layout { display: grid; grid-template-columns: 210px minmax(0, 1fr); gap: 28px; padding-bottom: 64px; }
    nav { position: sticky; top: 20px; align-self: start; padding: 18px; border: 1px solid var(--line); border-radius: 14px; background: #15171cdd; }
    nav strong { display: block; margin-bottom: 10px; font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: .1em; }
    nav a { display: block; padding: 6px 0; color: #d5d7df; font-size: 14px; }
    section { margin-bottom: 26px; scroll-margin-top: 20px; }
    h2 { margin: 0 0 12px; font-size: 23px; letter-spacing: -.025em; }
    h3 { margin: 0; font-size: 17px; }
    p { color: var(--muted); }
    .card { margin: 14px 0; padding: 22px; border: 1px solid var(--line); border-radius: 15px; background: linear-gradient(145deg, var(--panel), #15171c); }
    .route { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin: 12px 0; }
    .method { padding: 3px 9px; border-radius: 6px; color: #08130c; background: var(--green); font-size: 11px; font-weight: 900; letter-spacing: .06em; }
    .path { overflow-wrap: anywhere; color: #fff; font-size: 14px; }
    .tag { margin-left: auto; color: var(--muted); font-size: 12px; }
    pre { overflow-x: auto; margin: 14px 0 0; padding: 14px 16px; border: 1px solid var(--line); border-radius: 10px; background: #0c0d10; color: #d8dbe5; font-size: 13px; }
    .params { width: 100%; border-collapse: collapse; margin-top: 14px; font-size: 13px; }
    .params th, .params td { padding: 9px 8px; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }
    .params th { color: var(--muted); font-weight: 600; }
    .params code { color: var(--blue); }
    .note { padding: 13px 15px; border-left: 3px solid var(--orange); border-radius: 7px; background: #fdba7410; color: #d6d0c7; font-size: 13px; }
    .playground { display: flex; flex-wrap: wrap; gap: 9px; margin-top: 12px; }
    input, select, button { min-height: 42px; border: 1px solid var(--line); border-radius: 8px; background: var(--panel-2); color: var(--text); padding: 0 12px; font: inherit; }
    input { flex: 1 1 190px; min-width: 0; }
    button { cursor: pointer; border-color: #8067c5; background: #6d52ad; font-weight: 700; }
    button:hover { background: #8067c5; }
    footer { padding: 24px 0 38px; border-top: 1px solid var(--line); color: var(--muted); font-size: 13px; }
    .watermark { color: #777b88; font-size: 12px; letter-spacing: .16em; font-weight: 800; text-transform: uppercase; }
    .watermark span { color: var(--accent); }
    @media (max-width: 720px) {
      header { padding-top: 42px; }
      .layout { grid-template-columns: 1fr; }
      nav { position: static; display: flex; flex-wrap: wrap; gap: 4px 16px; }
      nav strong { width: 100%; }
      nav a { padding: 2px 0; }
      .tag { margin-left: 0; }
    }
  </style>
</head>
<body>
  <header class="wrap">
    <div class="eyebrow">API documentation</div>
    <h1>WebP to PDF API</h1>
    <p class="lead">A small HTTP API for searching galleries, retrieving gallery metadata, and converting gallery archives into PDF files.</p>
    <div class="toplinks">
      <a href="https://github.com/FarizGD/Webp-to-Pdf-API">GitHub repository ↗</a>
      <a href="https://github.com/FarizGD/Webp-to-Pdf-API/blob/main/README.md">README ↗</a>
    </div>
  </header>

  <main class="wrap layout">
    <nav aria-label="Documentation">
      <strong>On this page</strong>
      <a href="#quickstart">Quick start</a>
      <a href="#search">Search</a>
      <a href="#info">Gallery information</a>
      <a href="#pdf">PDF conversion</a>
      <a href="#errors">Errors and limits</a>
      <a href="#config">Configuration</a>
    </nav>

    <div>
      <section id="quickstart">
        <h2>Quick start</h2>
        <div class="card">
          <p>All endpoints use HTTP GET and return JSON, except PDF conversion which returns a PDF attachment.</p>
          <pre>GET /api/search?q=english
GET /api/info?id=123456
GET /api/nh_to_pdf?id=123456</pre>
        </div>
      </section>

      <section id="search">
        <h2>Search galleries</h2>
        <div class="card">
          <div class="route"><span class="method">GET</span><code class="path">/api/search?q=&lt;terms&gt;</code><span class="tag">JSON</span></div>
          <p>Search for galleries. The response follows the upstream API's search result structure.</p>
          <table class="params">
            <thead><tr><th>Parameter</th><th>Required</th><th>Description</th></tr></thead>
            <tbody>
              <tr><td><code>q</code></td><td>Yes</td><td>Search terms. You can use <code>query</code> as an alias.</td></tr>
              <tr><td><code>page</code></td><td>No</td><td>Page number from 1 to 1000. Default: <code>1</code>.</td></tr>
              <tr><td><code>sort</code></td><td>No</td><td><code>newest</code>, <code>popular</code>, <code>popular-week</code>, or <code>popular-today</code>.</td></tr>
            </tbody>
          </table>
          <pre>GET /api/search?q=english&amp;page=1&amp;sort=popular</pre>
          <form class="playground" action="/api/search" method="get" target="_blank">
            <input name="q" placeholder="Try a search query..." aria-label="Search query" required>
            <select name="sort" aria-label="Sort order">
              <option value="newest">Newest</option>
              <option value="popular">Popular</option>
              <option value="popular-week">Popular this week</option>
              <option value="popular-today">Popular today</option>
            </select>
            <button type="submit">Try search ↗</button>
          </form>
        </div>
      </section>

      <section id="info">
        <h2>Gallery information</h2>
        <div class="card">
          <div class="route"><span class="method">GET</span><code class="path">/api/info?id=&lt;gallery_id&gt;</code><span class="tag">JSON</span></div>
          <p>Retrieve metadata for one gallery, including its titles, tags, artists, groups, language, category, page count, upload date, and image metadata.</p>
          <table class="params">
            <thead><tr><th>Parameter</th><th>Required</th><th>Description</th></tr></thead>
            <tbody><tr><td><code>id</code></td><td>Yes</td><td>Numeric gallery ID.</td></tr></tbody>
          </table>
          <pre>GET /api/info?id=123456</pre>
          <form class="playground" action="/api/info" method="get" target="_blank">
            <input name="id" inputmode="numeric" pattern="[0-9]+" placeholder="Gallery ID" aria-label="Gallery ID" required>
            <button type="submit">Get info ↗</button>
          </form>
        </div>
      </section>

      <section id="pdf">
        <h2>PDF conversion</h2>
        <div class="card">
          <div class="route"><span class="method">GET</span><code class="path">/api/nh_to_pdf?id=&lt;gallery_id&gt;</code><span class="tag">application/pdf</span></div>
          <p>Requests a CBZ archive from the upstream API, downloads it, converts its image pages into an A4 PDF, and returns the PDF as an attachment named <code>{gallery_id}.pdf</code>.</p>
          <table class="params">
            <thead><tr><th>Parameter</th><th>Required</th><th>Description</th></tr></thead>
            <tbody><tr><td><code>id</code></td><td>Yes</td><td>Numeric gallery ID.</td></tr></tbody>
          </table>
          <pre>GET /api/nh_to_pdf?id=123456

Response:
Content-Type: application/pdf
Content-Disposition: attachment; filename="123456.pdf"
X-Page-Count: 24</pre>
          <form class="playground" action="/api/nh_to_pdf" method="get">
            <input name="id" inputmode="numeric" pattern="[0-9]+" placeholder="Gallery ID" aria-label="Gallery ID for PDF conversion" required>
            <button type="submit">Convert to PDF ↓</button>
          </form>
          <p class="note">PDF conversion requires <code>NHENTAI_API_KEY</code> with gallery archive-download access enabled. Search and gallery information do not require this key.</p>
        </div>
      </section>

      <section id="errors">
        <h2>Errors and limits</h2>
        <div class="card">
          <p>Errors are returned as JSON with an <code>error</code> message.</p>
          <pre>{
  "error": "A valid numeric ?id parameter is required"
}</pre>
          <table class="params">
            <thead><tr><th>Status</th><th>Meaning</th></tr></thead>
            <tbody>
              <tr><td><code>400</code></td><td>Invalid or missing parameters.</td></tr>
              <tr><td><code>404</code></td><td>Gallery or resource not found.</td></tr>
              <tr><td><code>413</code></td><td>Archive or image exceeds a processing limit.</td></tr>
              <tr><td><code>422</code></td><td>Archive or gallery content could not be processed.</td></tr>
              <tr><td><code>429</code></td><td>Upstream rate limit reached.</td></tr>
              <tr><td><code>502</code>/<code>504</code></td><td>Upstream service or network error.</td></tr>
              <tr><td><code>503</code></td><td>Required download credentials or access are unavailable.</td></tr>
            </tbody>
          </table>
          <p>PDF conversion limits: 300 pages, 180 MB downloaded archive, 350 MB uncompressed archive, 30 MB per image, and 60 megapixels per image.</p>
        </div>
      </section>

      <section id="config">
        <h2>Configuration</h2>
        <div class="card">
          <table class="params">
            <thead><tr><th>Environment variable</th><th>Required</th><th>Description</th></tr></thead>
            <tbody>
              <tr><td><code>NHENTAI_API_KEY</code></td><td>PDF only</td><td>API key authorized for gallery archive downloads.</td></tr>
              <tr><td><code>NHENTAI_USER_AGENT</code></td><td>No</td><td>Optional custom User-Agent string.</td></tr>
              <tr><td><code>PORT</code></td><td>No</td><td>Local development server port. Defaults to <code>3000</code>.</td></tr>
            </tbody>
          </table>
          <p>Set environment variables in your deployment dashboard. Keep API credentials out of source control.</p>
        </div>
      </section>
    </div>
  </main>

  <footer>
    <div class="wrap">
      <div>WebP to PDF API · <a href="https://github.com/FarizGD/Webp-to-Pdf-API">Source code on GitHub</a></div>
      <div class="watermark" aria-label="FarizGD watermark">Built by <span>FarizGD</span></div>
    </div>
  </footer>
</body>
</html>"""



def public_api_get(path, params=None):
    url = f"{API_BASE}{path}"
    try:
        response = requests.get(
            url,
            params=params or {},
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout=REQUEST_TIMEOUT,
        )
    except requests.Timeout as exc:
        raise UpstreamError("NHentai API request timed out", 504) from exc
    except requests.RequestException as exc:
        raise UpstreamError("Could not connect to the NHentai API", 502) from exc

    if response.status_code == 404:
        raise UpstreamError("Gallery or resource not found", 404)
    if response.status_code == 400:
        raise UpstreamError("NHentai rejected the supplied search parameters", 400)
    if response.status_code == 429:
        retry_after = response.headers.get("Retry-After")
        message = "NHentai API rate limit reached. Wait before retrying."
        if retry_after:
            message += f" Retry-After: {retry_after} seconds."
        raise UpstreamError(message, 429)
    if not response.ok:
        raise UpstreamError(
            f"NHentai API returned HTTP {response.status_code}", 502
        )

    try:
        return response.json()
    except ValueError as exc:
        raise UpstreamError("NHentai returned invalid JSON", 502) from exc
    finally:
        response.close()


@app.get("/api/search")
def search_galleries():
    query = request.args.get("q", request.args.get("query", "")).strip()
    if not query:
        return error("A search query is required. Use ?q=<search terms>.", 400)
    if len(query) > 200:
        return error("Search query must be 200 characters or fewer", 400)

    try:
        page = int(request.args.get("page", "1"))
    except (TypeError, ValueError):
        return error("page must be a positive integer", 400)
    if page < 1 or page > 1000:
        return error("page must be between 1 and 1000", 400)

    sort = request.args.get("sort", "newest").strip().lower()
    allowed_sorts = {"newest", "popular", "popular-week", "popular-today"}
    if sort not in allowed_sorts:
        return error(
            "sort must be one of: newest, popular, popular-week, popular-today",
            400,
        )

    # NHentai's API uses "date" for its newest/date-ordered results.
    # Keep "newest" as a friendly public alias, but translate it upstream.
    upstream_sort = "date" if sort == "newest" else sort

    try:
        payload = public_api_get(
            "/search",
            params={"query": query, "page": page, "sort": upstream_sort},
        )
        return jsonify(payload)
    except UpstreamError as exc:
        if exc.status >= 500:
            app.logger.warning("Search API error: %s", exc)
        return error(str(exc), exc.status)


@app.get("/api/info")
def gallery_info():
    gallery_id = request.args.get("id", "").strip()
    if not safe_identifier(gallery_id):
        return error("A valid numeric ?id parameter is required", 400)

    try:
        payload = public_api_get(f"/galleries/{gallery_id}")
        return jsonify(payload)
    except UpstreamError as exc:
        if exc.status >= 500:
            app.logger.warning("Gallery info API error: %s", exc)
        return error(str(exc), exc.status)


@app.get("/api/nh_to_pdf")
def nh_to_pdf():
    gallery_id = request.args.get("id", "").strip()
    if not safe_identifier(gallery_id):
        return error("A valid numeric ?id parameter is required", 400)

    try:
        with requests.Session() as session:
            archive_url = request_download_url(session, gallery_id)
            archive_data = download_archive(session, archive_url)

        pdf_bytes, page_count = build_pdf_from_archive(archive_data, gallery_id)
        filename = f"{gallery_id}.pdf"

        response = send_file(
            io.BytesIO(pdf_bytes),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=filename,
            max_age=0,
        )
        response.headers["X-Page-Count"] = str(page_count)
        return response

    except UpstreamError as exc:
        if exc.status >= 500:
            app.logger.warning("Upstream conversion error: %s", exc)
        return error(str(exc), exc.status)
    except Exception:
        app.logger.exception("PDF generation failed")
        return error("PDF generation failed. Check the server logs.", 500)


@app.get("/api/download/<path:filename>")
def download(filename):
    return error(
        "PDFs are generated and returned directly. "
        "Use /api/nh_to_pdf?id=<gallery_id>.",
        410,
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "3000")))
