from __future__ import annotations

import base64
import gzip
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.db import NfeDB
from app.main import create_app
from app.sefaz import (
    SefazClient,
    parse_sefaz_response,
    validate_access_key,
)

VALID_KEY = "31261157370564000133550010000003941332058732"
VALID_KEY_2 = "31261202814497001260550200002918891355478338"

SAMPLE_PROC_NFE = f"""<?xml version="1.0" encoding="utf-8"?>
<nfeProc xmlns="http://www.portalfiscal.inf.br/nfe" versao="4.00">
  <NFe>
    <infNFe Id="NFe{VALID_KEY}" versao="4.00">
      <ide>
        <nNF>394</nNF>
        <serie>1</serie>
        <dhEmi>2026-11-27T13:50:00-03:00</dhEmi>
      </ide>
      <emit>
        <CNPJ>57370564000133</CNPJ>
        <xNome>MEDTREM MATERIAIS HOSPITALARES LTDA</xNome>
      </emit>
      <dest>
        <CNPJ>02334933000140</CNPJ>
        <xNome>CONSORCIO IMS ALTO DAS VERTENTES</xNome>
      </dest>
      <total>
        <ICMSTot>
          <vNF>343.40</vNF>
        </ICMSTot>
      </total>
      <transp>
        <vol>
          <qVol>2</qVol>
        </vol>
      </transp>
    </infNFe>
  </NFe>
  <protNFe versao="4.00">
    <infProt>
      <cStat>100</cStat>
      <nProt>131268138480206</nProt>
    </infProt>
  </protNFe>
</nfeProc>
"""


def _make_soap_response(cstat: str, xmotivo: str, xml_payload: str | None = None) -> str:
    doc_part = ""
    if xml_payload is not None:
        b64 = base64.b64encode(gzip.compress(xml_payload.encode("utf-8"))).decode("ascii")
        doc_part = (
            "<loteDistDFeInt>"
            f'<docZip NSU="000000000000001" schema="procNFe_v4.00.xsd">{b64}</docZip>'
            "</loteDistDFeInt>"
        )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope">
  <soap:Body>
    <nfeDistDFeInteresseResponse xmlns="http://www.portalfiscal.inf.br/nfe/wsdl/NFeDistribuicaoDFe">
      <nfeDistDFeInteresseResult>
        <retDistDFeInt xmlns="http://www.portalfiscal.inf.br/nfe" versao="1.01">
          <cStat>{cstat}</cStat>
          <xMotivo>{xmotivo}</xMotivo>
          {doc_part}
        </retDistDFeInt>
      </nfeDistDFeInteresseResult>
    </nfeDistDFeInteresseResponse>
  </soap:Body>
</soap:Envelope>
"""


class FakeSefazClient(SefazClient):
    """Uses real rate-limiting/cooldown/parsing logic, only mocks the HTTP POST."""

    def __init__(self, settings: Settings, db: NfeDB, responses: list[str]) -> None:
        super().__init__(settings, db)
        self._responses = list(responses)
        self.calls = 0

    def _post_soap(self, soap_xml: str) -> str:
        self.calls += 1
        return self._responses.pop(0)


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = dict(
        cnpj="02334933000140",
        pfx_path="unused.pfx",
        pfx_password="secret",
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "nfe_cache.db",
        min_interval_sec=0.0,
        max_req_per_hour=20,
        cooldown_minutes=60,
        not_found_ttl_minutes=15,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_mod11_validation():
    ok, key = validate_access_key(VALID_KEY)
    assert ok is True
    assert key == VALID_KEY

    # Wrong check digit
    ok, msg = validate_access_key(VALID_KEY[:-1] + "9")
    assert ok is False
    assert "check digit" in msg.lower()

    # Wrong length
    ok, msg = validate_access_key("12345")
    assert ok is False
    assert "44 digits" in msg


def test_parse_sefaz_response_proc_nfe():
    soap = _make_soap_response("138", "Documento localizado", SAMPLE_PROC_NFE)
    res = parse_sefaz_response(soap)
    assert res.cstat == "138"
    assert res.xml_text is not None
    assert res.metadata["numero"] == "394"
    assert res.metadata["emissor_cnpj"] == "57370564000133"
    assert res.metadata["valor_total"] == 343.40
    assert res.metadata["data_emissao"] == "2026-11-27"


def test_download_caches_xml_and_searches_sqlite(tmp_path: Path):
    cfg = _make_settings(tmp_path)
    db = NfeDB(cfg.db_path)
    fake = FakeSefazClient(
        cfg, db, [_make_soap_response("138", "Documento localizado", SAMPLE_PROC_NFE)]
    )
    client = TestClient(create_app(cfg, fake))

    # 1. First fetch hits SEFAZ and writes file to data/
    r1 = client.get(f"/nfe/{VALID_KEY}")
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["cached"] is False
    assert body1["accessKey"] == VALID_KEY
    assert body1["nfeNumber"] == "394"
    assert body1["volumes"] == 2
    assert body1["source"] == f"sefaz:{VALID_KEY}.xml"
    assert body1["nfe"]["numero"] == "394"
    assert (cfg.data_dir / f"{VALID_KEY}.xml").is_file()
    assert fake.calls == 1

    # 2. Second fetch hits SQLite cache (no extra SEFAZ call)
    r2 = client.get(f"/nfe/{VALID_KEY}")
    assert r2.status_code == 200
    assert r2.json()["cached"] is True
    assert fake.calls == 1

    # 3. Raw XML endpoint also serves from cache
    r_xml = client.get(f"/nfe/{VALID_KEY}/xml")
    assert r_xml.status_code == 200
    assert r_xml.headers["x-cache"] == "HIT"
    assert "<nNF>394</nNF>" in r_xml.text
    assert fake.calls == 1

    # 4. Search endpoint finds the invoice
    r_search = client.get("/nfes", params={"q": "MEDTREM"})
    assert r_search.status_code == 200
    assert r_search.json()["count"] == 1
    assert r_search.json()["items"][0]["access_key"] == VALID_KEY


def test_not_found_is_negatively_cached(tmp_path: Path):
    cfg = _make_settings(tmp_path)
    db = NfeDB(cfg.db_path)
    fake = FakeSefazClient(
        cfg, db, [_make_soap_response("137", "Nenhum documento localizado")]
    )
    client = TestClient(create_app(cfg, fake))

    r1 = client.get(f"/nfe/{VALID_KEY}")
    assert r1.status_code == 404
    assert fake.calls == 1

    # Second call within TTL does NOT hit SEFAZ again
    r2 = client.get(f"/nfe/{VALID_KEY}")
    assert r2.status_code == 404
    assert "cached" in r2.json()["detail"].lower()
    assert fake.calls == 1


def test_cstat_656_sets_persistent_cooldown(tmp_path: Path):
    cfg = _make_settings(tmp_path, cooldown_minutes=60)
    db = NfeDB(cfg.db_path)
    fake = FakeSefazClient(
        cfg, db, [_make_soap_response("656", "Consumo Indevido")]
    )
    client = TestClient(create_app(cfg, fake))

    r1 = client.get(f"/nfe/{VALID_KEY}")
    assert r1.status_code == 429
    assert int(r1.headers["retry-after"]) > 0
    assert fake.calls == 1

    # Subsequent request for a DIFFERENT key is blocked locally without calling SEFAZ
    r2 = client.get(f"/nfe/{VALID_KEY_2}")
    assert r2.status_code == 429
    assert fake.calls == 1

    # Health reflects active cooldown
    h = client.get("/health").json()
    assert h["cooldown_active"] is True
    assert h["cooldown_retry_after_sec"] > 0


def test_hourly_quota_blocks_excess_requests(tmp_path: Path):
    cfg = _make_settings(tmp_path, max_req_per_hour=1)
    db = NfeDB(cfg.db_path)
    fake = FakeSefazClient(
        cfg,
        db,
        [
            _make_soap_response("138", "OK", SAMPLE_PROC_NFE),
            _make_soap_response("138", "OK", SAMPLE_PROC_NFE),
        ],
    )
    client = TestClient(create_app(cfg, fake))

    assert client.get(f"/nfe/{VALID_KEY}").status_code == 200
    assert fake.calls == 1

    # 2nd uncached key exceeds max_req_per_hour=1
    r2 = client.get(f"/nfe/{VALID_KEY_2}")
    assert r2.status_code == 429
    assert fake.calls == 1
