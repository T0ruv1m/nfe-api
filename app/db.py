from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS nfes (
    access_key TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    schema_type TEXT DEFAULT '',
    numero TEXT DEFAULT '',
    serie TEXT DEFAULT '',
    emissor_nome TEXT DEFAULT '',
    emissor_cnpj TEXT DEFAULT '',
    dest_nome TEXT DEFAULT '',
    dest_doc TEXT DEFAULT '',
    data_emissao TEXT DEFAULT '',
    valor_total REAL,
    volumes INTEGER,
    protocolo TEXT DEFAULT '',
    cstat TEXT DEFAULT '',
    xmotivo TEXT DEFAULT '',
    xml_path TEXT DEFAULT '',
    downloaded_at TEXT NOT NULL,
    checked_epoch REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_nfes_emissor_cnpj ON nfes(emissor_cnpj);
CREATE INDEX IF NOT EXISTS idx_nfes_numero ON nfes(numero);
CREATE INDEX IF NOT EXISTS idx_nfes_data_emissao ON nfes(data_emissao);
CREATE INDEX IF NOT EXISTS idx_nfes_status ON nfes(status);

CREATE TABLE IF NOT EXISTS sefaz_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sefaz_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    requested_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sefaz_requests_at ON sefaz_requests(requested_at);
"""


class NfeDB:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(nfes)").fetchall()
            }
            if "volumes" not in cols:
                conn.execute("ALTER TABLE nfes ADD COLUMN volumes INTEGER")

    def get_nfe(self, access_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM nfes WHERE access_key = ?", (access_key,)
            ).fetchone()
            return dict(row) if row else None

    def upsert_nfe(self, record: dict[str, Any]) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        now_epoch = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO nfes (
                    access_key, status, schema_type, numero, serie,
                    emissor_nome, emissor_cnpj, dest_nome, dest_doc,
                    data_emissao, valor_total, volumes, protocolo, cstat, xmotivo,
                    xml_path, downloaded_at, checked_epoch
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["access_key"],
                    record["status"],
                    record.get("schema_type", ""),
                    record.get("numero", ""),
                    record.get("serie", ""),
                    record.get("emissor_nome", ""),
                    record.get("emissor_cnpj", ""),
                    record.get("dest_nome", ""),
                    record.get("dest_doc", ""),
                    record.get("data_emissao", ""),
                    record.get("valor_total"),
                    record.get("volumes"),
                    record.get("protocolo", ""),
                    record.get("cstat", ""),
                    record.get("xmotivo", ""),
                    record.get("xml_path", ""),
                    record.get("downloaded_at", now_iso),
                    record.get("checked_epoch", now_epoch),
                ),
            )

    def search_nfes(
        self,
        q: str | None = None,
        cnpj_emit: str | None = None,
        numero: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        status: str | None = "ok",
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if status:
            clauses.append("status = ?")
            params.append(status)
        if cnpj_emit:
            clauses.append("emissor_cnpj = ?")
            params.append(cnpj_emit)
        if numero:
            clauses.append("numero = ?")
            params.append(numero)
        if date_from:
            clauses.append("data_emissao >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("data_emissao <= ?")
            params.append(date_to)
        if q:
            like = f"%{q}%"
            clauses.append(
                "(access_key LIKE ? OR emissor_nome LIKE ? OR dest_nome LIKE ? "
                "OR emissor_cnpj LIKE ? OR numero LIKE ?)"
            )
            params.extend([like, like, like, like, like])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM nfes
            {where}
            ORDER BY data_emissao DESC, downloaded_at DESC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def count_cached_ok(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM nfes WHERE status = 'ok'"
            ).fetchone()
            return int(row["cnt"]) if row else 0

    # ── SEFAZ rate-limit & cooldown state ─────────────────────────────────

    def get_cooldown_until(self) -> float:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM sefaz_state WHERE key = 'cooldown_until'"
            ).fetchone()
            return float(row["value"]) if row else 0.0

    def set_cooldown_until(self, epoch_ts: float) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO sefaz_state (key, value) VALUES ('cooldown_until', ?)",
                (str(epoch_ts),),
            )

    def record_sefaz_request(self, epoch_ts: float | None = None) -> None:
        ts = epoch_ts if epoch_ts is not None else time.time()
        cutoff = ts - 7200  # prune entries older than 2 hours
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO sefaz_requests (requested_at) VALUES (?)", (ts,)
            )
            conn.execute(
                "DELETE FROM sefaz_requests WHERE requested_at < ?", (cutoff,)
            )

    def recent_sefaz_requests(self, since_epoch: float) -> list[float]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT requested_at FROM sefaz_requests WHERE requested_at >= ? ORDER BY requested_at ASC",
                (since_epoch,),
            ).fetchall()
            return [float(r["requested_at"]) for r in rows]
