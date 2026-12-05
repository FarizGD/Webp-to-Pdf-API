# WebP to PDF API

Convert an NHentai gallery into a PDF and download it in one request.

## Deploy

This project targets Vercel's Python runtime. Import the repository into Vercel and deploy. The repository root contains `server.py`, `requirements.txt`, and `vercel.json`.

## API

```http
GET /api/nh_to_pdf?id=123456
```

The endpoint returns an `application/pdf` attachment directly. No second download request or server-side persistent storage is required.

## Health check

```http
GET /
```

Returns JSON with the service status and endpoint information.

## Limits

- Numeric gallery IDs only.
- Up to 300 pages per gallery.
- Up to 20 MB per source image.
- Bounded image download timeouts.
- Unsupported or corrupt images fail explicitly rather than silently producing an incomplete PDF.

## Local development

```bash
python -m pip install -r requirements.txt
python server.py
```

The server listens on port 3000 by default.
