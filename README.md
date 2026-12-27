# mcp-fx-server

[![CI](https://github.com/RixioMMT/mcp-fx-server/actions/workflows/ci.yml/badge.svg)](https://github.com/RixioMMT/mcp-fx-server/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)
![MCP Streamable HTTP](https://img.shields.io/badge/MCP-Streamable%20HTTP-0f766e.svg)
![Docker](https://img.shields.io/badge/docker-hardened-2496ed.svg)
![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)

A production-grade, 100% open-source, editor-agnostic **Model Context Protocol (MCP) Server** built in Python and Docker. It exposes live and historical European Central Bank (ECB) foreign exchange rates from the public [Frankfurter v1 API](https://api.frankfurter.dev/v1) over **Streamable HTTP (`/mcp`)** with constant-time Bearer token authentication—runnable anywhere with a single `docker compose up --build` command and zero third-party API keys or billing.

---

## Architecture

```mermaid
flowchart LR
    Client["MCP Client<br/>(VS Code / Copilot / Inspector / Any Agent)"]
    Docker["Docker Container (127.0.0.1:8000)<br/>python:3.12-slim | non-root appuser | read-only FS"]
    Auth["BearerAuthMiddleware<br/>(Pure ASGI, hmac.compare_digest)"]
    Health["GET /health<br/>(Unauthenticated Liveness)"]
    MCP["FastMCP Streamable HTTP<br/>(/mcp via Starlette + Uvicorn)"]
    FX["FrankfurterClient<br/>(httpx.AsyncClient, 10s timeout,<br/>follow_redirects=True)"]
    API["Frankfurter v1 API<br/>https://api.frankfurter.dev/v1"]

    Client -- "HTTPS/HTTP + Authorization: Bearer" --> Docker
    Docker --> Auth
    Auth -- "GET /health" --> Health
    Auth -- "Valid Bearer Token" --> MCP
    MCP --> FX
    FX -- "HTTPS GET /latest, /{date}" --> API
```

### Engineering & Security Highlights

- **Modern MCP Transport (Streamable HTTP):** Uses `FastMCP.streamable_http_app()` on `/mcp` instead of the deprecated dual-endpoint SSE transport.
- **Pure-ASGI Bearer Authentication:** `BearerAuthMiddleware` validates `Authorization: Bearer <MCP_API_KEY>` using `hmac.compare_digest` (constant-time comparison). Implemented directly as ASGI middleware (avoiding Starlette's `BaseHTTPMiddleware`) so streaming responses are never buffered and ASGI `lifespan` events pass cleanly to `StreamableHTTPSessionManager`.
  - Missing or invalid token → `401 Unauthorized` (`WWW-Authenticate: Bearer`)
  - Missing server `MCP_API_KEY` → `500 Internal Server Error` (fail-closed)
  - `GET /health` → unauthenticated `200 {"status": "ok"}` for container liveness probes
- **Resilient Upstream Client:** `src/client.py` wraps `httpx.AsyncClient` (`timeout=10.0s`, `follow_redirects=True`), validates ISO 4217 currency codes, strict `YYYY-MM-DD` dates, and positive finite amounts, handles same-currency edge cases locally, and translates all transport/HTTP errors into `FXClientError`.
- **Hardened Container Runtime:**
  - `python:3.12-slim` base image with `PYTHONDONTWRITEBYTECODE=1` and `PYTHONUNBUFFERED=1`
  - Dedicated non-root `appuser`
  - `read_only: true` root filesystem with ephemeral `/tmp` and `no-new-privileges:true`
  - Built-in Python `urllib.request` `HEALTHCHECK` (no extra `curl` package installed)
  - Strictly bound to `127.0.0.1:8000:8000` in `docker-compose.yml` so local runs are never exposed to the LAN/Wi-Fi network

---

## Exposed MCP Tools

| Tool | Parameters | Description |
| :--- | :--- | :--- |
| `get_latest_rates` | `base: str = "USD"`, `symbols: str \| None = None` | Fetches the latest ECB rates for `base`, optionally filtered to comma-separated ISO 4217 `symbols` (e.g. `"EUR,GBP,JPY"`). |
| `convert_currency` | `amount: float`, `from_currency: str`, `to_currency: str` | Validates `amount > 0`, retrieves the live unit exchange rate, and returns `converted_amount`, `rate`, and effective `date`. |
| `get_historical_rate` | `date: str`, `base: str = "USD"`, `target: str = "EUR"` | Validates `YYYY-MM-DD` and returns both `requested_date` and ECB `effective_date` (handling weekend/holiday fallback) with the historical `rate`. |

---

## Quickstart

### Prerequisites
- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (or Docker Engine + Docker Compose v2)

### 1. Clone and configure `.env`

```bash
git clone https://github.com/RixioMMT/mcp-fx-server.git
cd mcp-fx-server
cp .env.example .env
```

Generate a strong `MCP_API_KEY` and set it in `.env`:

- **PowerShell (Windows):**
  ```powershell
  Copy-Item .env.example .env
  $key = -join ((1..32) | ForEach-Object { '{0:x2}' -f (Get-Random -Maximum 256) })
  (Get-Content .env) -replace 'change-me-to-a-strong-random-secret', $key | Set-Content .env
  Write-Host "MCP_API_KEY=$key"
  ```
- **macOS / Linux (Python or OpenSSL):**
  ```bash
  python3 -c "import secrets; print(secrets.token_urlsafe(32))"
  # or: openssl rand -hex 32
  ```

### 2. Build and run with Docker Compose

```bash
docker compose up --build
```

The server starts on `http://127.0.0.1:8000/mcp` with liveness at `http://127.0.0.1:8000/health`.

### 3. Smoke test `/health` and `401` enforcement

```bash
# Unauthenticated healthcheck -> 200 {"status":"ok"}
curl -i http://127.0.0.1:8000/health

# Unauthenticated MCP request -> 401 Unauthorized
curl -i -X POST http://127.0.0.1:8000/mcp

# Confirm container runs as non-root appuser
docker exec mcp-fx-server whoami
```

---

## Client Configuration

### MCP Inspector

```bash
npx @modelcontextprotocol/inspector
```

1. Set **Transport Type** to **Streamable HTTP**.
2. Set **URL** to `http://localhost:8000/mcp`.
3. Under **Authentication / Custom Headers**, add:
   - **Header:** `Authorization`
   - **Value:** `Bearer <your-MCP_API_KEY>`
4. Click **Connect**, open **Tools → List Tools**, and invoke `get_latest_rates`, `convert_currency`, or `get_historical_rate`.

### VS Code / GitHub Copilot

This repository ships with [.vscode/mcp.json](.vscode/mcp.json) preconfigured for Streamable HTTP with a masked password prompt (zero hardcoded secrets):

```json
{
  "inputs": [
    {
      "type": "promptString",
      "id": "mcp_api_key",
      "description": "MCP Server API Key (matches MCP_API_KEY in .env)",
      "password": true
    }
  ],
  "servers": {
    "mcp-fx-server": {
      "type": "http",
      "url": "http://localhost:8000/mcp",
      "headers": {
        "Authorization": "Bearer ${input:mcp_api_key}"
      }
    }
  }
}
```

### Other MCP Clients (Editor-Agnostic)

Point any Streamable HTTP-compatible MCP client to:
- **Endpoint:** `http://localhost:8000/mcp`
- **Transport:** `streamable-http` / `http`
- **Header:** `Authorization: Bearer <your-MCP_API_KEY>`

---

## Local Development & Testing

### Run with local Python 3.12+

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1

pip install -e ".[dev]"

# Lint & format verification
ruff check src tests
ruff format --check src tests

# Unit & integration test suite (100% mocked upstream calls, no network required)
pytest -v
```

### Run tests & linting via Docker (no local Python required)

```bash
docker run --rm -v "$PWD:/app" -w /app python:3.12-slim \
  sh -c "pip install -q '.[dev]' && ruff check src tests && ruff format --check src tests && pytest -v"
```

### Run locally without Docker

```bash
python -m src.server
```

---

## Project Structure

```text
mcp-fx-server/
├── .github/workflows/ci.yml   # Ruff lint/format, pytest, Docker build & container smoke test
├── .vscode/mcp.json           # VS Code Streamable HTTP MCP config (${input:mcp_api_key})
├── src/
│   ├── __init__.py            # Package metadata
│   ├── client.py              # Async Frankfurter v1 client (httpx) + FXClientError
│   └── server.py              # FastMCP (/mcp), BearerAuthMiddleware, /health, Uvicorn entry
├── tests/
│   ├── test_client.py         # FrankfurterClient unit tests (httpx.MockTransport)
│   └── test_server.py         # BearerAuthMiddleware + Streamable HTTP integration tests
├── Dockerfile                 # Hardened python:3.12-slim image (non-root appuser)
├── docker-compose.yml         # Localhost-only binding, read-only FS, Python healthcheck
├── pyproject.toml             # PEP 621 metadata, dependencies, pytest & Ruff config
├── .env.example               # Committed environment template
├── .dockerignore
├── .gitignore
└── LICENSE
```

---

## Cloud Deployment Notes

`mcp-fx-server` is cloud-agnostic out of the box—the container reads `PORT`, `MCP_API_KEY`, `MCP_ALLOWED_HOSTS`, and `MCP_STATELESS_HTTP` from environment variables, so it deploys cleanly with **zero code changes** to Render, Google Cloud Run, Railway, Fly.io, AWS App Runner / ECS Fargate, Azure Container Apps, or Kubernetes.

### Environment Variables for Cloud Hosting

| Variable | Recommended Cloud Value | Purpose |
| :--- | :--- | :--- |
| `MCP_API_KEY` | Strong random secret (via secret manager) | Required Bearer token for `/mcp`. |
| `MCP_ALLOWED_HOSTS` | `<your-service-hostname>` (comma-separated) | Adds your public cloud hostname(s) to FastMCP's DNS rebinding `Host` allowlist (prevents `421 Misdirected Request` behind cloud proxies while keeping DNS rebinding protection active). |
| `MCP_STATELESS_HTTP` | `true` | Runs Streamable HTTP in stateless mode so scale-to-zero spin-downs, restarts, and multi-replica load balancers never fail on stale in-memory sessions. |
| `PORT` | Injected automatically by host (default `8000`) | Listening port (used by both Uvicorn and the Docker `HEALTHCHECK`). |

### Example: Deploying to Render (Free Tier)

1. Create a new **Web Service** in Render connected to this repository with **Runtime: Docker**.
2. Set **Health Check Path** to `/health`.
3. Add environment variables in the Render dashboard:
   - `MCP_API_KEY` = `<strong-random-secret>`
   - `MCP_ALLOWED_HOSTS` = `<your-service>.onrender.com`
   - `MCP_STATELESS_HTTP` = `true`
4. Verify with MCP Inspector (**Streamable HTTP** → `https://<your-service>.onrender.com/mcp`, header `Authorization: Bearer <your-render-key>`). *(Note: Render Free instances spin down after ~15 minutes of inactivity, so the first cold request may take 30–50 seconds.)*

### Production Hardening Checklist

1. **Terminate TLS at the Edge:** Always serve behind HTTPS (automatic on Render, Cloud Run, Fly.io, Railway, and App Runner; configure via ALB/Ingress on ECS/Kubernetes) so `Authorization: Bearer` tokens are never sent in plaintext.
2. **Use a Secret Manager:** Store `MCP_API_KEY` in your cloud provider's secret store and rotate it periodically.
3. **Keep Explicit `MCP_ALLOWED_HOSTS`:** Prefer explicit hostnames (e.g., `mcp.example.com`) rather than `*` so DNS rebinding protection stays active.
4. **Rate Limiting & Observability:** Add edge rate limiting at your gateway/WAF and point your platform's liveness/readiness probe to `GET /health`.

---

## Ecosystem / Companion RAG Backend

This repository is the companion MCP server to [`rag-doc-pipeline`](https://github.com/RixioMMT/rag-doc-pipeline), a Dockerized enterprise RAG document Q&A API built with FastAPI, LangChain LCEL, Gemini, and PostgreSQL (`pgvector`). Using the same async `httpx` client pattern in `src/client.py`—extended with an outbound `Authorization: Bearer` header for `RAG_API_KEY`—an MCP tool (e.g., `search_ops_knowledge_base`) can wrap `rag-doc-pipeline`'s `POST /query` endpoint so AI agents can retrieve grounded runbook and compliance citations alongside live FX tools without risking ungrounded hallucinations.

---

## License

Released under the [MIT License](LICENSE).
