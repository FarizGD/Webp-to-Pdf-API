import io
import os
import re
from urllib.parse import urlparse

import requests
from flask import Flask, jsonify, request, send_file
from fpdf import FPDF
from PIL import Image, UnidentifiedImageError
from enma import Enma, Sources, CloudFlareConfig

app = Flask(__name__)

# Keep requests bounded for serverless runtimes.
REQUEST_TIMEOUT = (8, 25)
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_PAGES = 300
USER_AGENT = "Webp-to-Pdf-API/2.0"


def error(message, status):
    return jsonify({"error": message}), status


def safe_identifier(value):
    # NHentai gallery IDs are numeric. Reject path fragments and arbitrary input.
    return bool(value and re.fullmatch(r"[0-9]{1,12}", value))


def fetch_image(session, uri):
    if not isinstance(uri, str):
        raise ValueError("Invalid image URL")

    parsed = urlparse(uri)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("Image URL must use HTTPS")

    response = session.get(uri, timeout=REQUEST_TIMEOUT, stream=True)
    response.raise_for_status()

    content_length = response.headers.get("Content-Length")
    if content_length and int(content_length) > MAX_IMAGE_BYTES:
        raise ValueError("Image exceeds the 20 MB limit")

    data = bytearray()
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if not chunk:
            continue
        data.extend(chunk)
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError("Image exceeds the 20 MB limit")

    if not data:
        raise ValueError("Image response was empty")

    try:
        image = Image.open(io.BytesIO(data))
        image.load()
        if image.width <= 0 or image.height <= 0:
            raise ValueError("Invalid image dimensions")
        if image.width * image.height > 60_000_000:
            raise ValueError("Image dimensions are too large")
        return image.convert("RGB")
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError("The source returned an unsupported or corrupt image") from exc
    finally:
        response.close()


def build_pdf(chapter):
    pages = list(chapter.pages or [])
    if not pages:
        raise ValueError("No pages found in this chapter")
    if len(pages) > MAX_PAGES:
        raise ValueError(f"Chapter is too large (maximum {MAX_PAGES} pages)")

    pdf = FPDF(unit="pt")
    pdf.set_auto_page_break(False)

    with requests.Session() as session:
        session.headers.update({"User-Agent": USER_AGENT})

        for index, page in enumerate(pages, start=1):
            image = fetch_image(session, getattr(page, "uri", None))
            width, height = image.size

            # A PDF page matches each image's aspect ratio, avoiding cropping.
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

    return bytes(pdf.output())


@app.get("/")
def index():
    return jsonify({
        "name": "WebP to PDF API",
        "status": "ok",
        "endpoint": "/api/nh_to_pdf?id=<gallery_id>",
        "usage": "Add ?download=1 to receive the PDF directly."
    })


@app.get("/api/nh_to_pdf")
def nh_to_pdf():
    nh_code = request.args.get("id", "").strip()
    if not safe_identifier(nh_code):
        return error("A valid numeric ?id parameter is required", 400)

    try:
        enma = Enma[Sources]()
        enma.source_manager.set_source(Sources.NHENTAI)

        # NHentai may reject datacenter requests without a valid Cloudflare
        # clearance cookie. Never hard-code browser credentials in the repo.
        nhentai_source = enma.source_manager.source
        nhentai_source.set_config(
            config=CloudFlareConfig(
                user_agent=os.environ.get(
                    "NHENTAI_USER_AGENT",
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36",
                ),
                cf_clearance=os.environ.get("NHENTAI_CF_CLEARANCE", ""),
            )
        )

        try:
            doujin = enma.get(identifier=nh_code, with_symbolic_links=True)
        except Exception as exc:
            if exc.__class__.__name__ == "Forbidden":
                app.logger.warning(
                    "NHentai rejected the request. Check NHENTAI_CF_CLEARANCE "
                    "and NHENTAI_USER_AGENT environment variables."
                )
                return error(
                    "NHentai blocked this server request (403). Configure "
                    "NHENTAI_CF_CLEARANCE and NHENTAI_USER_AGENT in Vercel "
                    "Environment Variables using a valid browser session, "
                    "then redeploy.",
                    502,
                )
            raise

        if not doujin:
            return error("Doujin not found", 404)

        title = (
            getattr(getattr(doujin, "title", None), "english", None)
            or f"NH-{nh_code}"
        )
        chapters = getattr(doujin, "chapters", None) or []
        if not chapters:
            return error("No chapters found", 404)

        chapter = enma.fetch_chapter_by_symbolic_link(chapters[0])
        pdf_bytes = build_pdf(chapter)

        safe_title = re.sub(r"[^A-Za-z0-9._-]+", "_", str(title)).strip("._")
        filename = f"{nh_code}_{safe_title or 'gallery'}.pdf"

        # PDF bytes are returned in this invocation. No cross-invocation /tmp state.
        return send_file(
            io.BytesIO(pdf_bytes),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=filename,
            max_age=0,
        )

    except requests.Timeout:
        return error("The image source timed out. Please retry.", 504)
    except requests.RequestException:
        app.logger.exception("Image source request failed")
        return error("Unable to retrieve one or more source images", 502)
    except ValueError as exc:
        return error(str(exc), 422)
    except Exception:
        app.logger.exception("PDF generation failed")
        return error("PDF generation failed. Check the server logs for details.", 500)


# Backward-compatible path: callers can use /api/download/<id>.pdf only
# when they have migrated to direct generation; old /tmp files are intentionally
# not assumed to exist on serverless infrastructure.
@app.get("/api/download/<path:filename>")
def download(filename):
    return error(
        "PDFs are no longer stored between requests. "
        "Generate and download directly using /api/nh_to_pdf?id=<gallery_id>.",
        410,
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "3000")))
