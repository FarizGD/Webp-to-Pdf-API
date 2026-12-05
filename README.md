# WebP to PDF API

Convert an NHentai gallery into a PDF and receive it in one request.

This version uses the official NHentai API v2 for gallery metadata and the NHentai image CDN for page images. Enma has been removed.

## Deploy

This project targets Vercel's Python runtime. Import the repository into Vercel and deploy.

## API

```http
GET /api/nh_to_pdf?id=123456
```

The endpoint returns an `application/pdf` attachment directly. No second download request or persistent server-side storage is needed.

## Health check

```http
GET /
```

Returns JSON showing the service status and the API version in use.

## Configuration

The API works without an API key for public gallery metadata. To use an NHentai API key, add this Vercel environment variable:

- `NHENTAI_API_KEY`: your NHentai API key. The application sends it as `Authorization: Key YOUR_API_KEY`.

Optional:

- `NHENTAI_USER_AGENT`: descriptive User-Agent sent to NHentai. Defaults to this project's name and repository URL.

Set variables in Vercel Project Settings → Environment Variables, then redeploy. Never commit API keys or browser cookies to GitHub.

## Limits and behavior

- Numeric gallery IDs only.
- Up to 300 pages per gallery.
- Up to 20 MB per source image.
- Up to 180 MB total source-image data per conversion.
- Image dimensions are limited to 60 megapixels per page.
- Bounded request timeouts.
- PDF pages preserve the source image aspect ratio.
- API and CDN errors are returned as JSON with useful HTTP status codes.
- The image CDN hosts are restricted to known NHentai image domains. No arbitrary image URLs are fetched.

## Local development

```bash
python -m pip install -r requirements.txt
python server.py
```

The server listens on port 3000 by default.

## Notes

NHentai API v2 documents gallery metadata at `/api/v2/galleries/{gallery_id}`. Public gallery metadata does not require an API key, but requests are rate-limited. An API key may increase the available rate limit where the API permits it.

The API v2 gallery download route provides archive formats such as ZIP/CBZ, not PDF. This project intentionally downloads the individual page images and builds a PDF with fpdf2 so the existing PDF endpoint and response format remain unchanged.

NHentai can still restrict requests from particular hosting-provider IP addresses. Moving from Enma to API v2 removes the old Enma integration and its legacy request path, but cannot guarantee that Vercel's network egress will always be allowed by NHentai.
