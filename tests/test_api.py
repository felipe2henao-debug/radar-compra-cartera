"""Pruebas de integración HTTP para el backend FastAPI (`app/main.py`)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from app.main import app
from src.ingestion.sfc_loader import init_duckdb


@pytest.fixture()
def api_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    db_path = tmp_path / "api_sfc.duckdb"
    conn = duckdb.connect(str(db_path))
    init_duckdb(conn)
    conn.executemany(
        """
        INSERT INTO sfc_tasas_credito (
            fecha_corte, codigo_entidad, nombre_entidad, tipo_entidad, nombre_tipo_entidad,
            tipo_de_persona, tipo_credito, tipo_garantia, producto_credito, plazo_credito,
            tipo_tasa, tasa_efectiva_promedio_pct, monto_desembolsado_cop, numero_creditos,
            registros_agregados, dataset_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                date(2026, 11, 27),
                "52",
                "AV Villas",
                "1",
                "Bancos",
                "Natural",
                "Consumo",
                "Sin garantía",
                "Libre inversión",
                "Más de 3 años y hasta 5 años",
                "FS",
                18.78,
                5_000_000_000.0,
                200,
                15,
                "qzsc-9esp",
            ),
            (
                date(2026, 11, 27),
                "7",
                "Bancolombia",
                "1",
                "Bancos",
                "Natural",
                "Consumo",
                "Sin garantía",
                "Libre inversión",
                "Más de 3 años y hasta 5 años",
                "FS",
                20.50,
                9_000_000_000.0,
                300,
                20,
                "qzsc-9esp",
            ),
        ],
    )
    conn.close()
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    return TestClient(app)


def test_serves_html_frontend_and_health(api_client: TestClient) -> None:
    home = api_client.get("/")
    assert home.status_code == 200
    assert "Radar de Compra de Cartera" in home.text

    health = api_client.get("/api/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["db_available"] is True
    assert body["db_max_fecha_corte"] == "2026-11-27"


def test_api_rates_returns_sfc_ranking(api_client: TestClient) -> None:
    res = api_client.get(
        "/api/rates",
        params={"credit_category": "libre_inversion", "remaining_months": 48, "top_n": 3},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["fecha_corte"] == "2026-11-27"
    assert data["market_summary"]["best_entity"] == "AV Villas"


def test_api_analyze_manual_returns_scenarios_and_letter(api_client: TestClient) -> None:
    res = api_client.post(
        "/api/analyze/manual",
        json={
            "credit_category": "libre_inversion",
            "balance_cop": 30_000_000,
            "current_rate_pct": 25.5,
            "rate_input_basis": "EA",
            "remaining_months": 48,
            "current_entity": "Bancolombia",
            "use_llm": False,
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["target_entity_reference"] == "AV Villas"
    assert data["simulation"]["recommended_scenario"] == "C"
    assert "Ley 1328 de 2009" in data["negotiation"]["retention_letter"]["body_markdown"]


def test_api_analyze_statement_redacts_pii(api_client: TestClient) -> None:
    res = api_client.post(
        "/api/analyze/statement",
        json={
            "raw_statement_text": (
                "BANCOLOMBIA\nTitular: Andrés Felipe Torres\nC.C. 1.144.222.333\n"
                "Obligación No. 998877665544\nSaldo de capital: $25.000.000\n"
                "Tasa de interés: 25.0% E.A.\nPlazo restante: 48 meses"
            ),
            "use_llm": False,
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["pii_redactions_count"] >= 3
    letter = data["negotiation"]["retention_letter"]["body_markdown"]
    assert "Andrés Felipe Torres" not in letter
    assert "1.144.222.333" not in letter


def test_api_analyze_pdf_rejects_non_pdf_extension(api_client: TestClient) -> None:
    res = api_client.post(
        "/api/analyze/pdf",
        files={"file": ("extracto.txt", b"contenido de prueba", "text/plain")},
    )
    assert res.status_code == 400

def test_frontend_includes_open_graph_and_security_headers(api_client: TestClient) -> None:
    res = api_client.get("/")
    assert res.status_code == 200
    assert 'property="og:title"' in res.text
    assert 'property="og:image"' in res.text
    assert res.headers.get("x-content-type-options") == "nosniff"
    assert res.headers.get("x-frame-options") == "DENY"

    fav = api_client.get("/static/favicon.svg")
    assert fav.status_code == 200


def test_api_rate_limit_blocks_excessive_requests(
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.main import analyze_rate_limiter

    analyze_rate_limiter.reset()
    monkeypatch.setattr(analyze_rate_limiter, "max_requests", 2)

    payload = {
        "credit_category": "libre_inversion",
        "balance_cop": 20_000_000,
        "current_rate_pct": 24.0,
        "rate_input_basis": "EA",
        "remaining_months": 36,
        "use_llm": False,
    }
    headers = {"X-Forwarded-For": "203.0.113.77"}

    try:
        assert api_client.post("/api/analyze/manual", json=payload, headers=headers).status_code == 200
        assert api_client.post("/api/analyze/manual", json=payload, headers=headers).status_code == 200
        blocked = api_client.post("/api/analyze/manual", json=payload, headers=headers)
        assert blocked.status_code == 429
        assert "retry-after" in blocked.headers
    finally:
        analyze_rate_limiter.reset()


def test_api_entities_returns_sorted_sfc_names(api_client: TestClient) -> None:
    res = api_client.get("/api/entities")
    assert res.status_code == 200
    body = res.json()
    assert body["entities"] == ["AV Villas", "Bancolombia"]
    assert body["total"] == 2


def test_frontend_includes_cop_formatter_datalist_and_print_css(api_client: TestClient) -> None:
    res = api_client.get("/")
    assert res.status_code == 200
    assert 'data-cop-input="true"' in res.text
    assert 'id="sfc-entities-list"' in res.text
    assert "@media print" in res.text
