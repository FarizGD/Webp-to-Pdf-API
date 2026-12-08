# WebP to PDF API

A lightweight Python service that converts gallery archives into downloadable PDF files.

Built with Flask, Requests, Pillow, and fpdf2. Designed for serverless deployment on Vercel.

## Features

- Request a CBZ archive from the upstream API.
- Convert archive pages into a PDF in a single request.
- Preserve image proportions on A4 pages.
- Return the PDF directly without temporary file hosting.
- Validate archive URLs, image types, and resource limits.
- Return structured JSON errors when an upstream request fails.

## API

### Convert a gallery

```http
GET /api/nh_to_pdf?id=123456
```

Returns an `application/pdf` attachment named with the gallery ID. The response also includes an `X-Page-Count` header.

### Search galleries

```http
GET /api/search?q=<search_terms>&page=1&sort=newest
```

Searches galleries using the upstream v2 search endpoint and returns its JSON response.

Parameters:

- `q` (required): Search terms. The `query` parameter is also accepted as an alias.
- `page` (optional): Page number, defaults to `1`.
- `sort` (optional): `newest`, `popular`, `popular-week`, or `popular-today`. Defaults to `newest`.

Example:

```http
GET /api/search?q=english&page=1&sort=popular
```

### Gallery information

```http
GET /api/info?id=<gallery_id>
```

Returns the full JSON metadata for a gallery, including its title, tags, artists, language, page count, and other fields provided by the upstream API.

Example:

```http
GET /api/info?id=123456
```

Search and gallery information use public v2 API endpoints and do not require the archive-download API key. They remain subject to upstream rate limits.

### Health check

```http
GET /
```

Returns a small JSON response indicating that the service is running.

## Deployment

The project uses Vercel's Python runtime.

1. Import this repository into Vercel.
2. Keep the project root as the deployment root.
3. Deploy using the included `vercel.json` configuration.
4. Configure the upstream API credentials described below.

## Configuration

| Variable | Required | Description |
|---|---|---|
| `NHENTAI_API_KEY` | Yes | API key authorized to request gallery archive downloads. |
| `NHENTAI_USER_AGENT` | No | Custom User-Agent used for upstream API and archive requests. |

The archive download operation requires an authenticated API key or user token and the account's download feature access. This service currently uses an API key via the `Authorization: Key ...` header.

Configure the key in **Vercel → Project Settings → Environment Variables**, then redeploy. Keep credentials out of source control.

## Resource limits

To keep serverless execution predictable, each conversion is subject to these limits:

- Gallery IDs must be numeric.
- Maximum of 300 pages per gallery.
- Maximum archive download size of 180 MB.
- Maximum uncompressed archive size of 350 MB.
- Maximum of 30 MB per image.
- Maximum of 60 megapixels per image.
- Bounded network request timeouts.

The archive is processed in memory. No archive or PDF is stored between invocations.

## Local development

Requires Python 3.10 or newer.

```bash
python -m pip install -r requirements.txt
python server.py
```

The development server listens on port 3000 by default. Set the `PORT` environment variable to use another port.

## Implementation

The service requests a CBZ download URL from the upstream v2 API, downloads the short-lived archive, reads its image entries, and creates a PDF with fpdf2.

The archive download operation is subject to the upstream account's download permissions and rate limits. Availability also depends on the upstream API and archive CDN.
