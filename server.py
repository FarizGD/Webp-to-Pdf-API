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
    return jsonify({
        "name": "WebP to PDF API",
        "status": "ok",
        "source": "NHentai v2 CBZ download",
        "endpoint": "/api/nh_to_pdf?id=<gallery_id>",
        "usage": "Returns the generated PDF directly.",
    })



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

    try:
        payload = public_api_get(
            "/search",
            params={"query": query, "page": page, "sort": sort},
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
