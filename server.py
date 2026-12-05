import io
import os
import re
from urllib.parse import urlparse

import requests
from flask import Flask, jsonify, request, send_file
from fpdf import FPDF
from PIL import Image, UnidentifiedImageError

app = Flask(__name__)

API_BASE = "https://nhentai.net/api/v2"
REQUEST_TIMEOUT = (8, 25)
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 180 * 1024 * 1024
MAX_PAGES = 300
USER_AGENT = os.environ.get(
    "NHENTAI_USER_AGENT",
    "Webp-to-Pdf-API/3.0 (https://github.com/FarizGD/Webp-to-Pdf-API)",
)

# NHentai's image CDN. Each host serves the same gallery path.
IMAGE_HOSTS = (
    "i.nhentai.net",
    "i1.nhentai.net",
    "i2.nhentai.net",
    "i3.nhentai.net",
)
IMAGE_EXTENSIONS = {"j": "jpg", "p": "png", "g": "gif"}


class UpstreamError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def error(message, status):
    return jsonify({"error": message}), status


def safe_identifier(value):
    return bool(value and re.fullmatch(r"[0-9]{1,12}", value))


def api_headers():
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    api_key = os.environ.get("NHENTAI_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Key {api_key}"
    return headers


def fetch_gallery(session, gallery_id):
    url = f"{API_BASE}/galleries/{gallery_id}"
    try:
        response = session.get(
            url,
            headers=api_headers(),
            timeout=REQUEST_TIMEOUT,
        )
    except requests.Timeout as exc:
        raise UpstreamError("NHentai API request timed out", 504) from exc
    except requests.RequestException as exc:
        raise UpstreamError("Could not connect to the NHentai API", 502) from exc

    if response.status_code == 404:
        raise UpstreamError("Gallery not found", 404)
    if response.status_code == 429:
        raise UpstreamError(
            "NHentai API rate limit reached. Wait before retrying.", 429
        )
    if response.status_code in (401, 403):
        raise UpstreamError(
            "NHentai API denied this request. Check the API key (if configured) "
            "or whether NHentai is restricting this server's IP.",
            502,
        )
    if not response.ok:
        raise UpstreamError(
            f"NHentai API returned HTTP {response.status_code}", 502
        )

    try:
        gallery = response.json()
    except ValueError as exc:
        raise UpstreamError("NHentai API returned invalid JSON", 502) from exc
    finally:
        response.close()

    if not isinstance(gallery, dict):
        raise UpstreamError("NHentai API returned an unexpected response", 502)
    return gallery


def image_extension(page):
    image_type = page.get("t") if isinstance(page, dict) else None
    extension = IMAGE_EXTENSIONS.get(image_type)
    if not extension:
        raise UpstreamError(
            f"Unsupported NHentai image type: {image_type!r}", 502
        )
    return extension


def image_url(media_id, page_number, extension, host):
    # Host is selected only from IMAGE_HOSTS, never from user/API-provided URLs.
    if host not in IMAGE_HOSTS:
        raise ValueError("Untrusted image host")
    return (
        f"https://{host}/galleries/{media_id}/"
        f"{page_number}.{extension}"
    )


def fetch_image(session, media_id, page_number, extension):
    last_error = None

    for host in IMAGE_HOSTS:
        uri = image_url(media_id, page_number, extension, host)
        try:
            response = session.get(
                uri,
                headers={
                    "User-Agent": USER_AGENT,
                    "Referer": "https://nhentai.net/",
                },
                timeout=REQUEST_TIMEOUT,
                stream=True,
            )
            if response.status_code in (403, 404):
                last_error = requests.HTTPError(
                    f"Image CDN returned HTTP {response.status_code}"
                )
                response.close()
                continue
            response.raise_for_status()

            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > MAX_IMAGE_BYTES:
                raise UpstreamError("A source image exceeds the 20 MB limit", 413)

            data = bytearray()
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if chunk:
                    data.extend(chunk)
                    if len(data) > MAX_IMAGE_BYTES:
                        raise UpstreamError(
                            "A source image exceeds the 20 MB limit", 413
                        )

            response.close()
            if not data:
                raise UpstreamError("An image response was empty", 502)

            try:
                image = Image.open(io.BytesIO(data))
                image.load()
                if image.width <= 0 or image.height <= 0:
                    raise ValueError("Invalid image dimensions")
                if image.width * image.height > 60_000_000:
                    raise UpstreamError(
                        "An image exceeds the 60 megapixel limit", 413
                    )
                return image.convert("RGB"), len(data)
            except (UnidentifiedImageError, OSError) as exc:
                raise UpstreamError(
                    "The CDN returned an unsupported or corrupt image", 502
                ) from exc
        except UpstreamError:
            raise
        except requests.Timeout as exc:
            last_error = exc
        except requests.RequestException as exc:
            last_error = exc

    if isinstance(last_error, requests.Timeout):
        raise UpstreamError("Image CDN request timed out", 504)
    raise UpstreamError(
        "Could not retrieve this page from any NHentai image CDN host", 502
    )


def build_pdf(gallery, session):
    media_id = str(gallery.get("media_id", ""))
    if not re.fullmatch(r"[0-9]{1,24}", media_id):
        raise UpstreamError("NHentai returned an invalid media ID", 502)

    images = gallery.get("images") or {}
    pages = images.get("pages") if isinstance(images, dict) else None
    if isinstance(pages, dict):
        # Be tolerant of APIs returning an index-keyed page object.
        try:
            pages = [pages[key] for key in sorted(pages, key=lambda item: int(item))]
        except (ValueError, TypeError):
            pages = list(pages.values())

    if not isinstance(pages, list) or not pages:
        raise UpstreamError("No pages were found in this gallery", 404)
    if len(pages) > MAX_PAGES:
        raise UpstreamError(
            f"Gallery is too large (maximum {MAX_PAGES} pages)", 413
        )

    pdf = FPDF(unit="pt")
    pdf.set_auto_page_break(False)
    total_bytes = 0

    for page_number, page in enumerate(pages, start=1):
        extension = image_extension(page)
        image, byte_count = fetch_image(
            session, media_id, page_number, extension
        )
        total_bytes += byte_count
        if total_bytes > MAX_TOTAL_IMAGE_BYTES:
            raise UpstreamError(
                "Gallery exceeds the 180 MB total source-image limit", 413
            )

        width, height = image.size
        pdf_width = 595.28
        pdf_height = pdf_width * height / width
        if pdf_height > 841.89:
            pdf_height = 841.89
            pdf_width = pdf_height * width / height

        pdf.add_page(format=(pdf_width, pdf_height))
        image_buffer = io.BytesIO()
        image.save(image_buffer, format="JPEG", quality=92, optimize=True)
        image_buffer.seek(0)
        pdf.image(image_buffer, x=0, y=0, w=pdf_width, h=pdf_height)

    title = gallery.get("title") or {}
    if isinstance(title, dict):
        pdf.set_title(
            title.get("english") or title.get("pretty") or title.get("japanese") or "NHentai Gallery"
        )
    pdf.set_author("WebP to PDF API")
    return bytes(pdf.output())


@app.get("/")
def index():
    return jsonify({
        "name": "WebP to PDF API",
        "status": "ok",
        "api": "NHentai API v2",
        "endpoint": "/api/nh_to_pdf?id=<gallery_id>",
        "usage": "Returns the generated PDF directly.",
    })


@app.get("/api/nh_to_pdf")
def nh_to_pdf():
    gallery_id = request.args.get("id", "").strip()
    if not safe_identifier(gallery_id):
        return error("A valid numeric ?id parameter is required", 400)

    try:
        with requests.Session() as session:
            gallery = fetch_gallery(session, gallery_id)
            pdf_bytes = build_pdf(gallery, session)

        title_data = gallery.get("title") or {}
        title = (
            title_data.get("english") or title_data.get("pretty")
            if isinstance(title_data, dict)
            else None
        )
        safe_title = re.sub(
            r"[^A-Za-z0-9._-]+", "_", str(title or "gallery")
        ).strip("._")
        filename = f"{gallery_id}_{safe_title or 'gallery'}.pdf"

        return send_file(
            io.BytesIO(pdf_bytes),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=filename,
            max_age=0,
        )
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
