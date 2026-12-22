# nfe-api

Minimalist FastAPI service to download Brazilian NF-e XMLs from SEFAZ (`NFeDistribuicaoDFe` / `consChNFe`) by 44-digit access key, save them to a local `data/` folder, and index them in SQLite for instant caching and search.

## Setup

### Local (uv)
```bash
cp .env.example .env
# Edit .env with your CNPJ and A1 .pfx certificate path + password

uv sync
uv run uvicorn app.main:app --reload
```

### Docker Compose (shared CAF service)
```bash
docker compose up --build -d
```
This starts a single `nfe-api` instance on the shared `caf-shared` Docker network (reachable as `http://nfe-api:8000` by `tickets2` and other CAF apps, and on `http://127.0.0.1:18000` from the host). Running one shared instance ensures a single SQLite cache and SEFAZ rate-limiter for the CNPJ.

Interactive OpenAPI docs are available at `http://127.0.0.1:8000/docs`.

## Endpoints

| Endpoint | Description |
|---|---|
| `GET /health` | Service status, cached count, hourly SEFAZ usage, and 656 cooldown state |
| `GET /nfe/{access_key}` | Return cached NF-e metadata or download from SEFAZ (`?force=true` bypasses cache) |
| `GET /nfe/{access_key}/xml` | Return raw `.xml` file (`X-Cache: HIT` or `MISS`) |
| `GET /nfes` | Search cached NF-es in SQLite (`?q=`, `?cnpj_emit=`, `?numero=`, `?date_from=`, `?date_to=`) |

### Examples

```bash
# Download (or hit cache) and get JSON metadata
curl http://127.0.0.1:8000/nfe/31261157370564000133550010000003941332058732

# Download raw XML
curl -O -J http://127.0.0.1:8000/nfe/31261157370564000133550010000003941332058732/xml

# Search local SQLite index
curl "http://127.0.0.1:8000/nfes?q=MEDTREM&date_from=2026-11-01"
```

## SEFAZ Rate-Limit Protection (`cStat 656`)

SEFAZ enforces strict **Consumo Indevido (`cStat 656`)** limits on `NFeDistribuicaoDFe` (a 1-hour block per CNPJ when bursting requests or repeatedly querying the same/missing keys). This service mitigates that by:

1. **SQLite cache-first**: Already-downloaded XMLs are served from `data/{access_key}.xml` without calling SEFAZ.
2. **Mod-11 validation**: Invalid 44-digit keys are rejected locally (`400`) before any SEFAZ call.
3. **Negative cache**: `not_found` (`cStat 137`) responses are cached for `NFE_NOT_FOUND_TTL_MINUTES` (default 15m).
4. **Persistent rate limiter & cooldown**: Tracks hourly SEFAZ calls (`NFE_MAX_REQ_PER_HOUR`, default 20) and minimum spacing (`NFE_MIN_INTERVAL_SEC`, default 2s) in SQLite. If SEFAZ ever returns `cStat 656`, a 60-minute cooldown is persisted and requests immediately receive `429 Too Many Requests` with `Retry-After`.
5. **Per-key lock**: Concurrent requests for the same key make only one SEFAZ call.

## Tests

```bash
uv run pytest
```
