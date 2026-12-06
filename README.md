# SMART MUSIC API

A self-hosted YouTube metadata, audio/video stream URL and download API using FastAPI + yt-dlp. Includes Docker, FFmpeg, optional cookies, and the BgUtils PO Token provider sidecar.

> **Important:** This is a deployable implementation, not a guarantee that YouTube will serve every URL. PO tokens do not defeat IP-based blocks, login restrictions, DRM, private videos, or regional restrictions. Use only content you are authorized to access and download, and follow YouTube's terms and applicable law.

## Features

- FastAPI docs at `/docs`
- `GET /` and `GET /health`
- `GET /info?url=...` — media metadata and available format details
- `GET /stream?url=...&type=audio|video` — returns a temporary direct media URL
- `GET /download?url=...&type=audio|video` — downloads and returns a file
- BgUtils PO Token provider in Docker Compose; provider port is not exposed publicly
- Optional Netscape-format YouTube cookies file
- Optional API key protection via `X-API-Key`
- FFmpeg audio conversion to MP3

## Run with Docker Compose (recommended)

1. Install Docker Engine and the Docker Compose plugin.
2. Clone this repository.
3. Copy `.env.example` to `.env` and set a strong random `API_KEY`.
4. Optional: put your own authorized browser-exported Netscape cookies file at `data/cookies.txt`. Do not commit it.
5. Build and start:

```bash
cp .env.example .env
docker compose up -d --build
docker compose logs -f smart-music-api
```

Open `http://YOUR_SERVER:8000/docs`.

The BgUtils service uses the same pinned version as the Python plugin (2.0.2). The API container reaches it at `http://bgutil-provider:4416` over the private Compose network.

## API examples

If `API_KEY` is set, send it as a header:

```bash
curl -H "X-API-Key: YOUR_API_KEY" "http://localhost:8000/health"
curl -H "X-API-Key: YOUR_API_KEY" --get --data-urlencode "url=https://www.youtube.com/watch?v=VIDEO_ID" http://localhost:8000/info
curl -H "X-API-Key: YOUR_API_KEY" --get --data-urlencode "url=https://youtu.be/VIDEO_ID" --data-urlencode "type=audio" http://localhost:8000/stream
curl -H "X-API-Key: YOUR_API_KEY" --get --data-urlencode "url=https://youtu.be/VIDEO_ID" --data-urlencode "type=audio" http://localhost:8000/download -o audio.mp3
```

### Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /` | Service info |
| `GET /health` | Health check and yt-dlp version |
| `GET /info?url=URL` | Metadata and stream details |
| `GET /stream?url=URL&type=audio` | Temporary direct audio/video URL |
| `GET /download?url=URL&type=audio` | Download file response |
| `GET /docs` | Swagger UI |

The `/stream` response contains expiring media URLs. It is not a permanent hosted file URL. Live streams may return HLS/DASH manifest URLs. Some formats are adaptive and require separate audio/video tracks; clients must support the returned manifest or combine tracks.

## Cookies

Cookies are optional and must be supplied by the operator for an account they control:

- Preferred: mount a Netscape-format file at `./data/cookies.txt`.
- Keep it out of Git, logs, public URLs and issue reports.
- Cookies can grant access to private account data. Rotate/revoke them if exposed.

## PO Token provider and YouTube bot checks

The project installs `bgutil-ytdlp-pot-provider==2.0.2` and runs the matching `brainicism/bgutil-ytdlp-pot-provider:2.0.2` service. Check logs for provider errors:

```bash
docker compose logs -f bgutil-provider
docker compose logs -f smart-music-api
```

A PO token is not a universal bypass. If YouTube blocks the hosting IP, requires sign-in, or changes its extraction flow, requests can still fail. Do not expose port 4416 to the public internet.

## Deploying on Railway

Railway does not run this `docker-compose.yml` as one production service. Create two separate Railway services in the same project:

1. **PO Token provider:** add a service using the Docker image `brainicism/bgutil-ytdlp-pot-provider:2.0.2`. Do not generate a public domain for it. Railway private networking is used for service-to-service access.
2. **SMART MUSIC API:** add a service from this GitHub repository and branch `main`. Railway will detect the root `Dockerfile` and build it.

In the API service's Variables tab, set:

```env
API_KEY=replace-with-a-long-random-secret
YTDLP_POT_PROVIDER_URL=http://bgutil-ytdlp-pot-provider.railway.internal:4416
MAX_DOWNLOAD_MB=250
```

Replace `YOUR-POT-SERVICE` with the provider service's Railway private DNS name. The API service uses Railway's injected `PORT` variable automatically. Generate a public domain only for the **SMART MUSIC API** service.

Optional cookies: add `YOUTUBE_COOKIES_B64` as a Railway variable containing the base64-encoded contents of your own Netscape-format cookies file. Keep it secret and never commit it to GitHub. Cookies are not required for every video, and they do not guarantee that YouTube will allow the request.

After both services are deployed, open the API service's public domain and check `/health`, then `/docs`. Use the `X-API-Key` header for protected endpoints.

Official Railway guidance: Compose services must be created as separate Railway services; Docker image services and GitHub/Dockerfile services are configured separately. See Railway's [Docker Compose deployment guide](https://railway.com/guides/docker-compose) and [service documentation](https://docs.railway.com/services).

## Deploying on Render / VPS

The root Dockerfile can be used on a Docker-capable host. For a VPS, use `docker compose up -d --build`; this starts both the API and private PO Token provider. For Render or another platform, deploy the API and provider as separate services and set `YTDLP_POT_PROVIDER_URL` to a private provider address. Do not expose port 4416 publicly.


## Compatibility

This API exposes a small, documented JSON contract; it is not a drop-in clone of every third-party SMART API. Confirm the exact response schema expected by your Telegram bot before connecting it.

## Troubleshooting

- **403 / Sign in to confirm you're not a bot:** verify cookies if appropriate, inspect provider logs, and remember a PO token cannot remove IP restrictions.
- **No audio/video URL:** some YouTube formats are adaptive, DRM-restricted, unavailable, or live-only.
- **MP3 conversion fails:** verify FFmpeg is installed in the image.
- **API key error:** send `X-API-Key` exactly as configured.
- **Provider not found:** check that both Compose services are running and that the plugin and provider versions match.

## License

Choose and add a license before distributing this project. The BgUtils provider is a separate GPL-3.0 project; review its license and terms before redistribution.
