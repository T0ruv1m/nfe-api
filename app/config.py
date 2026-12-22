from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _parse_bool(val: str | None, default: bool = True) -> bool:
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    cnpj: str
    pfx_path: str
    pfx_password: str
    data_dir: Path
    db_path: Path
    min_interval_sec: float = 2.0
    max_req_per_hour: int = 20
    cooldown_minutes: int = 60
    not_found_ttl_minutes: int = 15
    verify_ssl: bool = True
    sefaz_url: str = (
        "https://www1.nfe.fazenda.gov.br/NFeDistribuicaoDFe/NFeDistribuicaoDFe.asmx"
    )
    request_timeout_sec: int = 30

    @classmethod
    def from_env(cls) -> "Settings":
        cnpj = re.sub(r"\D", "", os.getenv("NFE_CNPJ", ""))
        data_dir = Path(os.getenv("NFE_DATA_DIR", "./data"))
        db_path = Path(os.getenv("NFE_DB_PATH", str(data_dir / "nfe_cache.db")))
        return cls(
            cnpj=cnpj,
            pfx_path=os.getenv("NFE_PFX_PATH", ""),
            pfx_password=os.getenv("NFE_PFX_PASSWORD", ""),
            data_dir=data_dir,
            db_path=db_path,
            min_interval_sec=float(os.getenv("NFE_MIN_INTERVAL_SEC", "2.0")),
            max_req_per_hour=int(os.getenv("NFE_MAX_REQ_PER_HOUR", "20")),
            cooldown_minutes=int(os.getenv("NFE_COOLDOWN_MINUTES", "60")),
            not_found_ttl_minutes=int(os.getenv("NFE_NOT_FOUND_TTL_MINUTES", "15")),
            verify_ssl=_parse_bool(os.getenv("NFE_VERIFY_SSL"), default=True),
        )
