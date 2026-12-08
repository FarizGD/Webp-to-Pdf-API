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
    pdf.set_author("FarizDev")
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
  <title>FarizDev's NHentai API · Documentation</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #0b0c10;
      --surface: #12141b;
      --surface-raised: #181b25;
      --surface-soft: #202432;
      --text: #f4f4f8;
      --muted: #a3a8b8;
      --subtle: #73798c;
      --line: #292e3d;
      --accent: #b69cff;
      --accent-strong: #8e6bfa;
      --green: #8de4b1;
      --blue: #8fc9ff;
      --orange: #ffc58c;
      --radius: 18px;
    }
    * { box-sizing: border-box; }
    html { scroll-behavior: smooth; scroll-padding-top: 24px; }
    body {
      margin: 0;
      background:
        radial-gradient(ellipse at 12% 0%, #38265b55 0, transparent 34rem),
        radial-gradient(ellipse at 100% 30%, #1a315022 0, transparent 32rem),
        var(--bg);
      color: var(--text);
      font: 15px/1.7 ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      -webkit-font-smoothing: antialiased;
    }
    a { color: var(--accent); text-decoration: none; }
    a:hover { color: #d3c3ff; text-decoration: underline; }
    code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
    code { overflow-wrap: anywhere; }
    .wrap { width: min(100% - 48px, 1120px); margin: 0 auto; }
    header { padding: 86px 0 58px; }
    .eyebrow {
      display: inline-flex; align-items: center; gap: 9px;
      color: var(--accent); font-size: 11px; font-weight: 850;
      letter-spacing: .17em; text-transform: uppercase;
    }
    .eyebrow::before { content: ""; width: 22px; height: 1px; background: var(--accent); }
    h1 {
      max-width: 850px; margin: 18px 0 14px;
      font-size: clamp(42px, 7vw, 76px); line-height: .99;
      letter-spacing: -.065em; font-weight: 820;
      background: linear-gradient(105deg, #fff 28%, #c6b4ff 78%);
      -webkit-background-clip: text; background-clip: text; color: transparent;
    }
    .lead { max-width: 660px; margin: 0; color: var(--muted); font-size: clamp(15px, 2vw, 18px); line-height: 1.75; }
    .toplinks { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 28px; }
    .toplinks a {
      display: inline-flex; align-items: center; min-height: 40px; padding: 0 15px;
      border: 1px solid var(--line); border-radius: 999px;
      background: #ffffff06; color: #e5e0f5; font-size: 13px; font-weight: 650;
      transition: border-color .18s, background .18s, transform .18s;
    }
    .toplinks a:hover { border-color: #8068bd; background: #b69cff12; text-decoration: none; transform: translateY(-1px); }
    .layout { display: grid; grid-template-columns: 220px minmax(0, 1fr); gap: 34px; padding-bottom: 76px; align-items: start; }
    nav {
      position: sticky; top: 22px; align-self: start; padding: 18px 14px;
      border: 1px solid var(--line); border-radius: 16px;
      background: #12141bd9; backdrop-filter: blur(16px);
    }
    nav strong {
      display: block; margin: 0 9px 12px; color: var(--subtle);
      font-size: 10px; font-weight: 850; text-transform: uppercase; letter-spacing: .16em;
    }
    nav a {
      display: block; padding: 8px 10px; border-radius: 9px;
      color: #c5c8d4; font-size: 13px; font-weight: 570;
      transition: color .15s, background .15s;
    }
    nav a:hover { color: #fff; background: #ffffff0a; text-decoration: none; }
    section { margin: 0 0 34px; scroll-margin-top: 24px; }
    h2 { display: flex; align-items: center; gap: 11px; margin: 0 0 14px; font-size: 23px; line-height: 1.25; letter-spacing: -.035em; }
    h2::before { content: ""; width: 4px; height: 23px; flex: 0 0 4px; border-radius: 5px; background: linear-gradient(var(--accent), #6d54b8); }
    h3 { margin: 0; font-size: 17px; }
    p { color: var(--muted); }
    .card {
      margin: 0; padding: 25px; border: 1px solid var(--line); border-radius: var(--radius);
      background: linear-gradient(145deg, #171a23, #11131a 75%);
      box-shadow: 0 12px 34px #00000016;
    }
    .card > p:first-of-type { margin-top: 8px; }
    .route { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin: 0 0 12px; }
    .method {
      padding: 4px 10px; border-radius: 7px; color: #07150d; background: var(--green);
      font-size: 10px; font-weight: 900; letter-spacing: .08em;
    }
    .path { overflow-wrap: anywhere; color: #fff; font-size: 13px; }
    .tag { margin-left: auto; color: var(--subtle); font-size: 11px; }
    pre {
      overflow-x: auto; max-width: 100%; margin: 16px 0 0; padding: 16px 18px;
      border: 1px solid #303548; border-radius: 12px;
      background: #0a0c12; color: #dce0ed; font-size: 12px; line-height: 1.75;
      white-space: pre; scrollbar-width: thin; scrollbar-color: #45405d transparent;
    }
    .params { width: 100%; border-collapse: collapse; margin-top: 16px; font-size: 12px; }
    .params th, .params td { padding: 11px 10px; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }
    .params th { color: var(--subtle); font-size: 10px; font-weight: 800; letter-spacing: .1em; text-transform: uppercase; }
    .params td { color: #c5c9d5; }
    .params code { color: var(--blue); }
    .note { padding: 14px 16px; border: 1px solid #ffc58c30; border-left: 3px solid var(--orange); border-radius: 10px; background: #ffc58c0a; color: #e0d5c8; font-size: 13px; }
    .playground { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 18px; }
    input, select, button {
      min-height: 44px; border: 1px solid var(--line); border-radius: 10px;
      background: var(--surface-soft); color: var(--text); padding: 0 13px; font: inherit;
    }
    input { flex: 1 1 190px; min-width: 0; }
    input::placeholder { color: #777d90; }
    select { cursor: pointer; }
    button {
      cursor: pointer; border-color: #8e70db; color: #fff;
      background: linear-gradient(135deg, #8060d4, #6548b2);
      font-size: 13px; font-weight: 750; transition: filter .15s, transform .15s;
    }
    button:hover { filter: brightness(1.15); transform: translateY(-1px); }
    footer { padding: 26px 0 42px; border-top: 1px solid var(--line); color: var(--muted); font-size: 12px; }
    footer .wrap { display: flex; justify-content: space-between; align-items: center; gap: 14px; }
    .watermark { color: #777b88; font-size: 11px; letter-spacing: .16em; font-weight: 800; text-transform: uppercase; white-space: nowrap; }
    .watermark span { color: var(--accent); }
    @media (max-width: 760px) {
      .wrap { width: min(100% - 32px, 620px); }
      header { padding: 58px 0 38px; }
      h1 { font-size: clamp(39px, 12vw, 58px); }
      .layout { grid-template-columns: minmax(0, 1fr); gap: 26px; padding-bottom: 54px; }
      nav {
        position: static; display: flex; flex-wrap: nowrap; gap: 5px;
        overflow-x: auto; padding: 10px; border-radius: 12px;
        scrollbar-width: none; -webkit-overflow-scrolling: touch;
      }
      nav::-webkit-scrollbar { display: none; }
      nav strong { display: none; }
      nav a { flex: 0 0 auto; padding: 7px 11px; border: 1px solid transparent; white-space: nowrap; font-size: 12px; }
      nav a:first-of-type { margin-left: 0; }
      nav a:hover { border-color: var(--line); }
      section { margin-bottom: 27px; }
      h2 { font-size: 21px; }
      .card { padding: 19px; border-radius: 15px; }
      .tag { margin-left: 0; }
      .params { display: block; overflow-x: auto; white-space: normal; -webkit-overflow-scrolling: touch; }
      .params th, .params td { min-width: 88px; padding: 10px 9px; }
      .params td:last-child, .params th:last-child { min-width: 170px; }
      .playground { display: grid; grid-template-columns: minmax(0, 1fr); }
      .playground input, .playground select, .playground button { width: 100%; min-height: 46px; }
      footer .wrap { align-items: flex-start; flex-direction: column; }
    }
    @media (max-width: 390px) {
      .wrap { width: calc(100% - 24px); }
      header { padding-top: 44px; }
      .card { padding: 16px; }
      .toplinks { gap: 8px; }
      .toplinks a { min-height: 38px; padding: 0 12px; }
      pre { padding: 13px; font-size: 11px; }
      .route { gap: 8px; }
    }
    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after { scroll-behavior: auto !important; transition-duration: .01ms !important; }
    }
  </style>
</head>
<body>
  <header class="wrap">
    <div class="eyebrow">API documentation</div>
    <h1>FarizDev's NHentai API</h1>
    <p class="lead">An API for searching NHentai galleries, retrieving gallery metadata, and converting gallery archives into PDF files.</p>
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
      <div>FarizDev's NHentai API · <a href="https://github.com/FarizGD/Webp-to-Pdf-API">Source code on GitHub</a></div>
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
