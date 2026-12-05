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

## NHentai access configuration

NHentai can reject requests from serverless/datacenter IP addresses with HTTP 403. This is an upstream access-control response, not a PDF conversion failure.

If the API returns that response, configure these Vercel Production environment variables:

- `NHENTAI_USER_AGENT`: the User-Agent copied from your browser's NHentai request.
- `NHENTAI_CF_CLEARANCE`: the current `cf_clearance` cookie from the same browser session.

Find them in your browser's developer tools under Network, select the request to `nhentai.net`, then inspect Request Headers and Cookies. Add the values under Vercel Project Settings → Environment Variables, then redeploy. Do not commit cookies or API credentials to GitHub. Clearance cookies expire and may need refreshing.

The application reads these values at runtime and passes them to Enma's NHentai source configuration. If NHentai still rejects the request, its access policy may be blocking the Vercel egress IP; changing PDF code cannot override that upstream restriction.

