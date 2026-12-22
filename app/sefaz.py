from __future__ import annotations

import base64
import gzip
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from requests_pkcs12 import Pkcs12Adapter

from app.config import Settings
from app.db import NfeDB

NFE_NS = "http://www.portalfiscal.inf.br/nfe"


class SefazError(Exception):
    """Base error for SEFAZ operations."""


class ConfigError(SefazError):
    """Raised when CNPJ or certificate configuration is missing/invalid."""


class RateLimitError(SefazError):
    """Raised when local throttling or SEFAZ cStat 656 cooldown is active."""

    def __init__(self, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


@dataclass
class SefazResult:
    cstat: str
    xmotivo: str
    schema: str = ""
    xml_text: str | None = None
    metadata: dict[str, Any] | None = None


def clean_access_key(raw: str) -> str:
    return re.sub(r"\D", "", raw or "")


def compute_mod11_dv(first_43: str) -> int:
    total = 0
    weight = 2
    for ch in reversed(first_43):
        total += int(ch) * weight
        weight = 2 if weight == 9 else weight + 1
    rem = total % 11
    return 0 if rem < 2 else 11 - rem


def validate_access_key(access_key: str) -> tuple[bool, str]:
    key = clean_access_key(access_key)
    if len(key) != 44:
        return False, f"Access key must have 44 digits (got {len(key)})."
    expected_dv = compute_mod11_dv(key[:43])
    if int(key[43]) != expected_dv:
        return False, f"Invalid check digit (expected {expected_dv}, got {key[43]})."
    return True, key


def build_cons_ch_nfe_soap(access_key: str, cnpj: str, cuf: str | None = None) -> str:
    uf = cuf or access_key[:2]
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap12:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
        'xmlns:soap12="http://www.w3.org/2003/05/soap-envelope">'
        "<soap12:Body>"
        '<nfeDistDFeInteresse xmlns="http://www.portalfiscal.inf.br/nfe/wsdl/NFeDistribuicaoDFe">'
        "<nfeDadosMsg>"
        f'<distDFeInt xmlns="{NFE_NS}" versao="1.01">'
        "<tpAmb>1</tpAmb>"
        f"<cUFAutor>{uf}</cUFAutor>"
        f"<CNPJ>{cnpj}</CNPJ>"
        "<consChNFe>"
        f"<chNFe>{access_key}</chNFe>"
        "</consChNFe>"
        "</distDFeInt>"
        "</nfeDadosMsg>"
        "</nfeDistDFeInteresse>"
        "</soap12:Body>"
        "</soap12:Envelope>"
    )


def decode_doc_zip(b64_text: str) -> str:
    raw = base64.b64decode(b64_text.strip())
    try:
        raw = gzip.decompress(raw)
    except OSError:
        pass
    return raw.decode("utf-8")


def _find_text(root: ET.Element | None, path: str) -> str:
    if root is None:
        return ""
    el = root.find(path)
    return (el.text or "").strip() if el is not None else ""


def parse_nfe_xml(xml_text: str, schema: str = "") -> dict[str, Any]:
    root = ET.fromstring(xml_text)
    ns = f"{{{NFE_NS}}}"

    # Handle full procNFe
    inf_nfe = root.find(f".//{ns}infNFe")
    if inf_nfe is not None:
        ide = inf_nfe.find(f"{ns}ide")
        emit = inf_nfe.find(f"{ns}emit")
        dest = inf_nfe.find(f"{ns}dest")
        icms_tot = inf_nfe.find(f".//{ns}ICMSTot")
        inf_prot = root.find(f".//{ns}infProt")

        v_nf_raw = _find_text(icms_tot, f"{ns}vNF")
        valor_total = float(v_nf_raw) if v_nf_raw else None
        dh_emi = _find_text(ide, f"{ns}dhEmi") or _find_text(ide, f"{ns}dEmi")

        q_vols = [
            int(float(el.text.strip()))
            for el in inf_nfe.findall(f".//{ns}transp/{ns}vol/{ns}qVol")
            if el.text and el.text.strip()
        ]
        volumes = sum(q_vols) if q_vols else None

        return {
            "schema_type": schema or "procNFe",
            "numero": _find_text(ide, f"{ns}nNF"),
            "serie": _find_text(ide, f"{ns}serie"),
            "emissor_nome": _find_text(emit, f"{ns}xNome"),
            "emissor_cnpj": _find_text(emit, f"{ns}CNPJ") or _find_text(emit, f"{ns}CPF"),
            "dest_nome": _find_text(dest, f"{ns}xNome"),
            "dest_doc": _find_text(dest, f"{ns}CNPJ") or _find_text(dest, f"{ns}CPF"),
            "data_emissao": dh_emi[:10] if dh_emi else "",
            "valor_total": valor_total,
            "volumes": volumes,
            "protocolo": _find_text(inf_prot, f"{ns}nProt"),
        }

    # Handle resNFe summary
    res_nfe = root if root.tag.endswith("resNFe") else root.find(f".//{ns}resNFe")
    if res_nfe is not None:
        v_nf_raw = _find_text(res_nfe, f"{ns}vNF")
        dh_emi = _find_text(res_nfe, f"{ns}dhEmi")
        return {
            "schema_type": schema or "resNFe",
            "numero": "",
            "serie": "",
            "emissor_nome": _find_text(res_nfe, f"{ns}xNome"),
            "emissor_cnpj": _find_text(res_nfe, f"{ns}CNPJ") or _find_text(res_nfe, f"{ns}CPF"),
            "dest_nome": "",
            "dest_doc": "",
            "data_emissao": dh_emi[:10] if dh_emi else "",
            "valor_total": float(v_nf_raw) if v_nf_raw else None,
            "protocolo": _find_text(res_nfe, f"{ns}nProt"),
        }

    return {"schema_type": schema or "unknown"}


def parse_sefaz_response(soap_xml: str) -> SefazResult:
    try:
        root = ET.fromstring(soap_xml)
    except ET.ParseError as exc:
        raise SefazError(f"Failed to parse SEFAZ SOAP XML: {exc}") from exc

    ns = f"{{{NFE_NS}}}"
    ret = root.find(f".//{ns}retDistDFeInt")
    if ret is None:
        fault = root.find(".//faultstring")
        msg = fault.text.strip() if fault is not None and fault.text else "Missing retDistDFeInt"
        raise SefazError(f"Unexpected SEFAZ response: {msg}")

    cstat = _find_text(ret, f"{ns}cStat")
    xmotivo = _find_text(ret, f"{ns}xMotivo")

    doc_zip = ret.find(f".//{ns}docZip")
    if doc_zip is not None and doc_zip.text and doc_zip.text.strip():
        schema = doc_zip.get("schema", "")
        xml_text = decode_doc_zip(doc_zip.text)
        metadata = parse_nfe_xml(xml_text, schema=schema)
        return SefazResult(
            cstat=cstat,
            xmotivo=xmotivo,
            schema=schema,
            xml_text=xml_text,
            metadata=metadata,
        )

    return SefazResult(cstat=cstat, xmotivo=xmotivo)


class SefazClient:
    def __init__(self, settings: Settings, db: NfeDB) -> None:
        self.settings = settings
        self.db = db
        self._rate_lock = threading.Lock()
        self._key_locks_guard = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}
        self._session: requests.Session | None = None

    def key_lock(self, access_key: str) -> threading.Lock:
        with self._key_locks_guard:
            lock = self._key_locks.get(access_key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[access_key] = lock
            return lock

    def _get_session(self) -> requests.Session:
        if self._session is not None:
            return self._session

        if not self.settings.cnpj or len(self.settings.cnpj) != 14:
            raise ConfigError("NFE_CNPJ must be configured with 14 digits.")
        if not self.settings.pfx_path or not Path(self.settings.pfx_path).is_file():
            raise ConfigError(
                f"PKCS12 certificate file not found: {self.settings.pfx_path!r}"
            )

        session = requests.Session()
        session.mount(
            "https://",
            Pkcs12Adapter(
                pkcs12_filename=self.settings.pfx_path,
                pkcs12_password=self.settings.pfx_password,
            ),
        )
        self._session = session
        return session

    def _enforce_rate_limits(self) -> None:
        with self._rate_lock:
            now = time.time()

            # 1. Active cStat 656 cooldown
            cooldown_until = self.db.get_cooldown_until()
            if cooldown_until > now:
                raise RateLimitError(
                    "SEFAZ cooldown active (cStat 656). Wait before retrying.",
                    retry_after=int(cooldown_until - now) + 1,
                )

            # 2. Sliding 1-hour request cap
            recent = self.db.recent_sefaz_requests(now - 3600)
            if len(recent) >= self.settings.max_req_per_hour:
                oldest = recent[0]
                retry_after = int((oldest + 3600) - now) + 1
                raise RateLimitError(
                    f"Local hourly SEFAZ quota reached ({self.settings.max_req_per_hour}/hour).",
                    retry_after=retry_after,
                )

            # 3. Minimum spacing between calls
            if recent:
                elapsed = now - recent[-1]
                wait = self.settings.min_interval_sec - elapsed
                if wait > 0:
                    time.sleep(wait)

            self.db.record_sefaz_request(time.time())

    def _post_soap(self, soap_xml: str) -> str:
        session = self._get_session()
        headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
        resp = session.post(
            self.settings.sefaz_url,
            data=soap_xml.encode("utf-8"),
            headers=headers,
            verify=self.settings.verify_ssl,
            timeout=self.settings.request_timeout_sec,
        )
        # SEFAZ sometimes returns SOAP faults with HTTP 500; parse body if present
        if resp.status_code >= 400 and not resp.text.strip():
            resp.raise_for_status()
        return resp.text

    def fetch_by_access_key(self, access_key: str) -> SefazResult:
        self._enforce_rate_limits()
        soap_xml = build_cons_ch_nfe_soap(access_key, self.settings.cnpj)
        try:
            response_text = self._post_soap(soap_xml)
        except requests.RequestException as exc:
            raise SefazError(f"Network error calling SEFAZ: {exc}") from exc

        result = parse_sefaz_response(response_text)

        if result.cstat == "656":
            cooldown_sec = self.settings.cooldown_minutes * 60
            self.db.set_cooldown_until(time.time() + cooldown_sec)
            raise RateLimitError(
                f"SEFAZ returned cStat 656 ({result.xmotivo}). Cooldown set for "
                f"{self.settings.cooldown_minutes} minutes.",
                retry_after=cooldown_sec,
            )

        return result
