from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Response

from app.config import Settings
from app.db import NfeDB
from app.sefaz import (
    ConfigError,
    RateLimitError,
    SefazClient,
    SefazError,
    parse_nfe_xml,
    validate_access_key,
)


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".xml.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def create_app(
    settings: Settings | None = None,
    sefaz_client: SefazClient | None = None,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    db = NfeDB(cfg.db_path)
    client = sefaz_client or SefazClient(cfg, db)

    api = FastAPI(
        title="NF-e XML Downloader API",
        version="0.1.0",
        description="Minimalist API to fetch NF-e XMLs from SEFAZ by access key with local file storage and SQLite cache/search.",
    )

    def _get_or_download(raw_key: str, force: bool = False) -> tuple[dict[str, Any], bool]:
        valid, key_or_err = validate_access_key(raw_key)
        if not valid:
            raise HTTPException(status_code=400, detail=key_or_err)
        key = key_or_err

        with client.key_lock(key):
            existing = db.get_nfe(key)
            if existing and not force:
                if existing["status"] == "ok":
                    xml_path = Path(existing["xml_path"])
                    if xml_path.is_file():
                        if existing.get("volumes") is None:
                            parsed = parse_nfe_xml(xml_path.read_text(encoding="utf-8"))
                            if parsed.get("volumes") is not None:
                                existing["volumes"] = parsed["volumes"]
                                db.upsert_nfe(existing)
                        return existing, True
                elif existing["status"] == "not_found":
                    ttl_sec = cfg.not_found_ttl_minutes * 60
                    age = time.time() - float(existing["checked_epoch"])
                    if age < ttl_sec:
                        raise HTTPException(
                            status_code=404,
                            detail=(
                                f"NF-e not found at SEFAZ (cached {int(age)}s ago: "
                                f"cStat {existing['cstat']} - {existing['xmotivo']}). "
                                "Pass force=true to re-query."
                            ),
                        )

            try:
                res = client.fetch_by_access_key(key)
            except RateLimitError as exc:
                raise HTTPException(
                    status_code=429,
                    detail=str(exc),
                    headers={"Retry-After": str(exc.retry_after)},
                ) from exc
            except ConfigError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            except SefazError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

            if not res.xml_text:
                db.upsert_nfe(
                    {
                        "access_key": key,
                        "status": "not_found",
                        "cstat": res.cstat,
                        "xmotivo": res.xmotivo,
                    }
                )
                raise HTTPException(
                    status_code=404,
                    detail=f"Document not available at SEFAZ (cStat {res.cstat}: {res.xmotivo})",
                )

            xml_path = cfg.data_dir / f"{key}.xml"
            _write_atomic(xml_path, res.xml_text)

            meta = res.metadata or {}
            record = {
                "access_key": key,
                "status": "ok",
                "schema_type": meta.get("schema_type", res.schema),
                "numero": meta.get("numero", ""),
                "serie": meta.get("serie", ""),
                "emissor_nome": meta.get("emissor_nome", ""),
                "emissor_cnpj": meta.get("emissor_cnpj", ""),
                "dest_nome": meta.get("dest_nome", ""),
                "dest_doc": meta.get("dest_doc", ""),
                "data_emissao": meta.get("data_emissao", ""),
                "valor_total": meta.get("valor_total"),
                "volumes": meta.get("volumes"),
                "protocolo": meta.get("protocolo", ""),
                "cstat": res.cstat,
                "xmotivo": res.xmotivo,
                "xml_path": str(xml_path),
            }
            db.upsert_nfe(record)
            saved = db.get_nfe(key) or record
            return saved, False

    @api.get("/health")
    def health() -> dict[str, Any]:
        now = time.time()
        cooldown_until = db.get_cooldown_until()
        retry_after = max(0, int(cooldown_until - now))
        recent_count = len(db.recent_sefaz_requests(now - 3600))
        return {
            "status": "ok",
            "cached_nfes": db.count_cached_ok(),
            "sefaz_requests_last_hour": recent_count,
            "max_req_per_hour": cfg.max_req_per_hour,
            "cooldown_active": retry_after > 0,
            "cooldown_retry_after_sec": retry_after,
        }

    @api.get("/nfe/{access_key}")
    def get_nfe(
        access_key: str,
        force: bool = Query(False, description="Bypass local cache and re-query SEFAZ"),
    ) -> dict[str, Any]:
        record, cached = _get_or_download(access_key, force=force)
        src_prefix = "cache" if cached else "sefaz"
        return {
            "accessKey": record["access_key"],
            "nfeNumber": record["numero"],
            "volumes": record.get("volumes"),
            "source": f"{src_prefix}:{record['access_key']}.xml",
            "cached": cached,
            "nfe": record,
        }

    @api.get("/nfe/{access_key}/xml")
    def get_nfe_xml(
        access_key: str,
        force: bool = Query(False, description="Bypass local cache and re-query SEFAZ"),
    ) -> Response:
        record, cached = _get_or_download(access_key, force=force)
        xml_path = Path(record["xml_path"])
        content = xml_path.read_text(encoding="utf-8")
        return Response(
            content=content,
            media_type="application/xml",
            headers={
                "Content-Disposition": f'attachment; filename="{record["access_key"]}.xml"',
                "X-Cache": "HIT" if cached else "MISS",
            },
        )

    @api.get("/nfes")
    def search_nfes(
        q: str | None = Query(None, description="Search key, issuer/recipient name, CNPJ, or number"),
        cnpj_emit: str | None = Query(None, description="Exact issuer CNPJ (digits)"),
        numero: str | None = Query(None, description="Exact invoice number"),
        date_from: str | None = Query(None, description="Start emission date (YYYY-MM-DD)"),
        date_to: str | None = Query(None, description="End emission date (YYYY-MM-DD)"),
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        items = db.search_nfes(
            q=q,
            cnpj_emit=cnpj_emit,
            numero=numero,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
            offset=offset,
        )
        return {"count": len(items), "items": items}

    return api


app = create_app()
