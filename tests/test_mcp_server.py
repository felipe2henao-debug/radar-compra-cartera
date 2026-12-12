"""Pruebas unitarias e integración de protocolo MCP para `src/mcp_server/server.py`."""

from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pytest
from fastmcp import Client

from src.ingestion.sfc_loader import init_duckdb
from src.mcp_server.server import (
    SFC_OFFICIAL_DISCLAIMER,
    map_months_to_sfc_term_bucket,
    mcp,
    query_best_market_rates,
    query_entity_rate_history,
    run_buyout_simulation_service,
)


def _extract_tool_json(result: Any) -> dict[str, Any]:
    """Extrae el diccionario JSON del resultado de `fastmcp.Client.call_tool` (compatible v2/v3)."""
    if hasattr(result, "data") and isinstance(result.data, dict):
        return result.data
    if hasattr(result, "structured_content") and isinstance(result.structured_content, dict):
        return result.structured_content
    content = result.content if hasattr(result, "content") else result
    if isinstance(content, list) and content:
        first = content[0]
        text = getattr(first, "text", None)
        if isinstance(text, str):
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
    raise AssertionError(f"No se pudo decodificar la respuesta MCP: {result!r}")


@pytest.fixture()
def sample_sfc_db(tmp_path: Path) -> Path:
    """Crea una base DuckDB temporal realista con taxonomía SFC (COP, UVR, plazos y 2 cortes)."""
    db_path = tmp_path / "test_tasas_sfc.duckdb"
    conn = duckdb.connect(str(db_path))
    init_duckdb(conn)

    # Columnas:
    # fecha_corte, codigo_entidad, nombre_entidad, tipo_entidad, nombre_tipo_entidad,
    # tipo_de_persona, tipo_credito, tipo_garantia, producto_credito, plazo_credito,
    # tipo_tasa, tasa_efectiva_promedio_pct, monto_desembolsado_cop, numero_creditos,
    # registros_agregados, dataset_id
    rows = [
        # --- Corte 2026-11-20 (Libre inversión, 3 a 5 años) ---
        (
            date(2026, 11, 20),
            "1",
            "Banco de Bogotá",
            "1",
            "Bancos",
            "Natural",
            "Consumo",
            "Sin garantía",
            "Libre inversión",
            "Más de 3 años y hasta 5 años",
            "FS",
            17.50,
            1_000_000_000.0,
            40,
            10,
            "qzsc-9esp",
        ),
        (
            date(2026, 11, 20),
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
            21.00,
            2_000_000_000.0,
            80,
            15,
            "qzsc-9esp",
        ),
        (
            date(2026, 11, 20),
            "23",
            "Banco de Occidente",
            "1",
            "Bancos",
            "Natural",
            "Consumo",
            "Sin garantía",
            "Libre inversión",
            "Más de 3 años y hasta 5 años",
            "FS",
            19.20,
            1_500_000_000.0,
            50,
            12,
            "qzsc-9esp",
        ),
        # --- Corte 2026-11-27 (Último corte - Libre inversión, 3 a 5 años) ---
        # Banco de Bogotá con dos filas (ponderación por monto: (15*3B + 19*1B)/4B = 16.0%)
        (
            date(2026, 11, 27),
            "1",
            "Banco de Bogotá",
            "1",
            "Bancos",
            "Natural",
            "Consumo",
            "Sin garantía",
            "Libre inversión",
            "Más de 3 años y hasta 5 años",
            "FS",
            15.00,
            3_000_000_000.0,
            90,
            20,
            "qzsc-9esp",
        ),
        (
            date(2026, 11, 27),
            "1",
            "Banco de Bogotá",
            "1",
            "Bancos",
            "Natural",
            "Consumo",
            "Garantía idónea",
            "Libre inversión",
            "Más de 3 años y hasta 5 años",
            "IB1",
            19.00,
            1_000_000_000.0,
            15,
            5,
            "qzsc-9esp",
        ),
        (
            date(2026, 11, 27),
            "23",
            "Banco de Occidente",
            "1",
            "Bancos",
            "Natural",
            "Consumo",
            "Sin garantía",
            "Libre inversión",
            "Más de 3 años y hasta 5 años",
            "FS",
            17.20,
            2_000_000_000.0,
            70,
            14,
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
            19.80,
            3_000_000_000.0,
            100,
            25,
            "qzsc-9esp",
        ),
        # Fila con tasa 0% (ruido/promoción que debe ser ignorada)
        (
            date(2026, 11, 27),
            "99",
            "Banco Cero",
            "1",
            "Bancos",
            "Natural",
            "Consumo",
            "Sin garantía",
            "Libre inversión",
            "Más de 3 años y hasta 5 años",
            "FS",
            0.0,
            50_000_000.0,
            2,
            1,
            "qzsc-9esp",
        ),
        # --- Vivienda VIS Pesos vs. UVR (corte 2026-11-27) ---
        (
            date(2026, 11, 27),
            "51",
            "Davivienda",
            "1",
            "Bancos",
            "Natural",
            "Vivienda",
            "Hipotecaria",
            "Adquisición de vivienda vis (colocación en pesos)",
            "Más de 10 años",
            "FS",
            12.40,
            5_000_000_000.0,
            35,
            8,
            "qzsc-9esp",
        ),
        (
            date(2026, 11, 27),
            "7",
            "Bancolombia",
            "1",
            "Bancos",
            "Natural",
            "Vivienda",
            "Hipotecaria",
            "Adquisición de vivienda vis (colocación en uvr)",
            "Más de 10 años",
            "VUVR",
            7.20,
            4_000_000_000.0,
            30,
            8,
            "qzsc-9esp",
        ),
        # --- Tarjeta de crédito consumo vs. empresarial ---
        (
            date(2026, 11, 27),
            "51",
            "Davivienda",
            "1",
            "Bancos",
            "Natural",
            "Consumo",
            "Sin garantía",
            "Tarjeta de crédito para ingresos superiores a 2 SMMLV",
            "Entre 31 días y 1 año",
            "FS",
            22.50,
            1_200_000_000.0,
            300,
            10,
            "qzsc-9esp",
        ),
        (
            date(2026, 11, 27),
            "7",
            "Bancolombia",
            "1",
            "Bancos",
            "Natural",
            "Comercial ordinario",
            "Sin garantía",
            "Tarjeta de crédito empresarial",
            "Entre 31 días y 1 año",
            "FS",
            16.00,
            900_000_000.0,
            50,
            5,
            "qzsc-9esp",
        ),
    ]

    conn.executemany(
        """
        INSERT INTO sfc_tasas_credito (
            fecha_corte, codigo_entidad, nombre_entidad, tipo_entidad, nombre_tipo_entidad,
            tipo_de_persona, tipo_credito, tipo_garantia, producto_credito, plazo_credito,
            tipo_tasa, tasa_efectiva_promedio_pct, monto_desembolsado_cop, numero_creditos,
            registros_agregados, dataset_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.close()
    return db_path


class TestMcpDomainServices:
    def test_term_bucket_mapping(self) -> None:
        assert map_months_to_sfc_term_bucket(1) == "Hasta 30 días"
        assert map_months_to_sfc_term_bucket(12) == "Entre 31 días y 1 año"
        assert map_months_to_sfc_term_bucket(24) == "Más de 1 año y hasta 3 años"
        assert map_months_to_sfc_term_bucket(48) == "Más de 3 años y hasta 5 años"
        assert map_months_to_sfc_term_bucket(72) == "Más de 5 años y hasta 7 años"
        assert map_months_to_sfc_term_bucket(96) == "Más de 7 años y hasta 10 años"
        assert map_months_to_sfc_term_bucket(180) == "Más de 10 años"

    def test_best_market_rates_weighted_avg_and_zero_filtering(self, sample_sfc_db: Path) -> None:
        res = query_best_market_rates(
            credit_category="libre_inversion",
            remaining_months=48,
            top_n=5,
            db_path=sample_sfc_db,
        )
        assert res.fecha_corte == "2026-11-27"
        assert res.plazo_bucket_sfc == "Más de 3 años y hasta 5 años"
        assert res.plazo_fallback_usado is False
        assert res.disclaimer == SFC_OFFICIAL_DISCLAIMER
        assert res.market_summary is not None

        # Banco Cero (0.0%) debe ser excluido
        names = [e.nombre_entidad for e in res.top_entities]
        assert "Banco Cero" not in names
        assert names == ["Banco de Bogotá", "Banco de Occidente", "Bancolombia"]

        # Banco de Bogotá ponderado: (15*3B + 19*1B) / 4B = 16.0%
        assert res.top_entities[0].tasa_efectiva_promedio_pct == pytest.approx(16.0, abs=1e-4)
        assert res.market_summary.best_rate_ea_pct == pytest.approx(16.0, abs=1e-4)

    def test_best_market_rates_only_fixed_rate_and_exclude_entity(
        self, sample_sfc_db: Path
    ) -> None:
        res = query_best_market_rates(
            credit_category="libre_inversion",
            remaining_months=48,
            only_fixed_rate=True,
            exclude_entity="Bogotá",
            db_path=sample_sfc_db,
        )
        assert res.solo_tasa_fija_aplicado is True
        assert all("Bogotá" not in e.nombre_entidad for e in res.top_entities)
        assert res.top_entities[0].nombre_entidad == "Banco de Occidente"

    def test_best_market_rates_term_fallback(self, sample_sfc_db: Path) -> None:
        # No hay datos de Libre Inversión para "Hasta 30 días", debe hacer fallback limpio
        res = query_best_market_rates(
            credit_category="libre_inversion",
            remaining_months=1,
            db_path=sample_sfc_db,
        )
        assert res.plazo_fallback_usado is True
        assert res.plazo_bucket_sfc is None
        assert res.warning is not None
        assert len(res.top_entities) == 3

    def test_vivienda_pesos_never_mixes_uvr(self, sample_sfc_db: Path) -> None:
        res_pesos = query_best_market_rates(
            credit_category="vivienda_vis_pesos",
            remaining_months=180,
            db_path=sample_sfc_db,
        )
        assert res_pesos.moneda_referencia == "COP"
        assert len(res_pesos.top_entities) == 1
        assert res_pesos.top_entities[0].nombre_entidad == "Davivienda"
        assert res_pesos.top_entities[0].tasa_efectiva_promedio_pct == pytest.approx(12.4, abs=1e-4)

        res_uvr = query_best_market_rates(
            credit_category="vivienda_uvr",
            remaining_months=180,
            db_path=sample_sfc_db,
        )
        assert res_uvr.moneda_referencia == "UVR"
        assert len(res_uvr.top_entities) == 1
        assert res_uvr.top_entities[0].nombre_entidad == "Bancolombia"
        assert res_uvr.warning is not None

    def test_tarjeta_credito_excludes_empresarial(self, sample_sfc_db: Path) -> None:
        res = query_best_market_rates(
            credit_category="tarjeta_credito",
            db_path=sample_sfc_db,
        )
        assert len(res.top_entities) == 1
        assert res.top_entities[0].nombre_entidad == "Davivienda"
        assert res.top_entities[0].tasa_efectiva_promedio_pct == pytest.approx(22.5, abs=1e-4)

    def test_entity_rate_history_tracks_trend_and_spreads(self, sample_sfc_db: Path) -> None:
        res = query_entity_rate_history(
            entity_name="Occidente",
            credit_category="libre_inversion",
            remaining_months=48,
            db_path=sample_sfc_db,
        )
        assert res.entidad_encontrada == "Banco de Occidente"
        assert res.fecha_corte_mas_reciente == "2026-11-27"
        assert len(res.history) == 2
        assert [h.fecha_corte for h in res.history] == ["2026-11-20", "2026-11-27"]
        assert res.trend_summary is not None
        # Bajó de 19.20% a 17.20% = -200 bps
        assert res.trend_summary.change_bps == pytest.approx(-200.0, abs=1e-2)
        assert res.trend_summary.direction == "bajando"
        # Spread vs líder (16.0%) en 2026-11-27 = +120 bps
        assert res.trend_summary.latest_spread_vs_best_bps == pytest.approx(120.0, abs=1e-2)

    def test_simulate_buyout_auto_fetches_sfc_benchmark(self, sample_sfc_db: Path) -> None:
        res = run_buyout_simulation_service(
            balance_cop=30_000_000,
            current_rate_ea_pct=26.0,
            remaining_months=48,
            credit_category="libre_inversion",
            exclude_entity="Bancolombia",
            db_path=sample_sfc_db,
        )
        assert res.fecha_corte_referencia == "2026-11-27"
        assert res.target_entity_reference == "Banco de Bogotá"
        assert res.simulation.scenario_b.rate_ea_pct == pytest.approx(16.0, abs=1e-4)
        assert res.simulation.rate_spread_bps == pytest.approx(1000.0, abs=1e-2)
        assert res.simulation.recommended_scenario == "C"
        assert res.disclaimer == SFC_OFFICIAL_DISCLAIMER

    def test_filters_low_sample_and_subsidized_outliers(self, sample_sfc_db: Path) -> None:
            conn = duckdb.connect(str(sample_sfc_db))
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
                    # Caso real observado: tasa subsidiada 5% con 25 créditos (outlier estadístico)
                    (
                        date(2026, 11, 27),
                        "88",
                        "Banco Atípico",
                        "1",
                        "Bancos",
                        "Natural",
                        "Consumo",
                        "Sin garantía",
                        "Libre inversión",
                        "Más de 3 años y hasta 5 años",
                        "FS",
                        5.0,
                        200_000_000.0,
                        25,
                        3,
                        "qzsc-9esp",
                    ),
                    # Caso real observado: 1 solo crédito desembolsado (baja muestra)
                    (
                        date(2026, 11, 27),
                        "89",
                        "Coop Muestra Uno",
                        "1",
                        "Bancos",
                        "Natural",
                        "Consumo",
                        "Sin garantía",
                        "Libre inversión",
                        "Más de 3 años y hasta 5 años",
                        "FS",
                        14.5,
                        25_000_000.0,
                        1,
                        1,
                        "qzsc-9esp",
                    ),
                ],
            )
            conn.close()

            res = query_best_market_rates(
                credit_category="libre_inversion",
                remaining_months=48,
                db_path=sample_sfc_db,
            )
            names = [e.nombre_entidad for e in res.top_entities]
            assert "Banco Atípico" not in names
            assert "Coop Muestra Uno" not in names
            assert res.entidades_excluidas_baja_muestra_o_atipicas == 2
            assert res.top_entities[0].nombre_entidad == "Banco de Bogotá"

class TestFastMcpProtocolIntegration:
    def test_mcp_exposes_three_tools_and_executes_end_to_end(
        self,
        sample_sfc_db: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("RADAR_DB_PATH", str(sample_sfc_db))

        async def _run_protocol_checks() -> None:
            async with Client(mcp) as client:
                tools = await client.list_tools()
                tool_names = {t.name for t in tools}
                assert {
                    "get_best_market_rates",
                    "get_entity_rate_history",
                    "simulate_portfolio_buyout",
                }.issubset(tool_names)

                rates_raw = await client.call_tool(
                    "get_best_market_rates",
                    {"credit_category": "libre_inversion", "remaining_months": 48, "top_n": 3},
                )
                rates_data = _extract_tool_json(rates_raw)
                assert rates_data["fecha_corte"] == "2026-11-27"
                assert rates_data["market_summary"]["best_entity"] == "Banco de Bogotá"

                hist_raw = await client.call_tool(
                    "get_entity_rate_history",
                    {
                        "entity_name": "Bancolombia",
                        "credit_category": "libre_inversion",
                        "remaining_months": 48,
                    },
                )
                hist_data = _extract_tool_json(hist_raw)
                assert hist_data["entidad_encontrada"] == "Bancolombia"
                assert hist_data["trend_summary"]["direction"] == "bajando"

                sim_raw = await client.call_tool(
                    "simulate_portfolio_buyout",
                    {
                        "balance_cop": 25_000_000,
                        "current_rate_ea_pct": 25.0,
                        "remaining_months": 36,
                        "credit_category": "libre_inversion",
                    },
                )
                sim_data = _extract_tool_json(sim_raw)
                assert sim_data["fecha_corte_referencia"] == "2026-11-27"
                assert sim_data["simulation"]["recommended_scenario"] == "C"
                assert sim_data["simulation"]["comparison_c_vs_a"]["net_savings_cop"] > 0

        asyncio.run(_run_protocol_checks())