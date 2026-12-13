"""Pruebas unitarias e integración para PII redactor y grafo LangGraph de 4 nodos."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pytest

from src.agents.graph import build_radar_graph, run_radar_pipeline
from src.agents.pii_redactor import redact_pii_in_memory
from src.agents.schemas import (
    ManualCreditInput,
    NegotiatorNarrativeDraft,
    RawStatementExtractionDraft,
)
from src.finance.calculator import mv_decimal_to_ea_pct
from src.ingestion.sfc_loader import init_duckdb


@pytest.fixture()
def agents_sfc_db(tmp_path: Path) -> Path:
    """Crea una base DuckDB temporal para probar el grafo LangGraph -> MCP -> Calculator."""
    db_path = tmp_path / "agents_sfc.duckdb"
    conn = duckdb.connect(str(db_path))
    init_duckdb(conn)
    rows = [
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
            22.5,
            5_000_000_000.0,
            150,
            20,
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
            21.0,
            6_000_000_000.0,
            180,
            20,
            "qzsc-9esp",
        ),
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
            17.5,
            3_000_000_000.0,
            90,
            12,
            "qzsc-9esp",
        ),
        (
            date(2026, 11, 27),
            "51",
            "Banco Davivienda",
            "1",
            "Bancos",
            "Natural",
            "Vivienda",
            "Hipotecaria",
            "Adquisición de vivienda no vis (colocación en pesos)",
            "Más de 10 años",
            "FS",
            13.2,
            8_000_000_000.0,
            40,
            10,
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


class TestPiiRedactorInMemory:
    def test_redacts_colombian_pii_while_preserving_financial_figures(self) -> None:
        raw_statement = """
        BANCOLOMBIA S.A. - EXTRACTO CRÉDITO DE LIBRE INVERSIÓN
        Titular: Juan Carlos Pérez Gómez
        C.C. 1.144.098.765
        Correo: juan.perez@ejemplo.com
        Teléfono: +57 315 489 2210
        Dirección: Calle 15 # 42-88 Apto 502
        Obligación No. 987654321012
        Tarjeta asociada: 4532-8910-2233-4455

        Saldo de capital: $35.000.000
        Tasa de interés: 26.50% E.A.
        Plazo restante: 48 cuotas
        Seguro de vida deudores: $42.000
        """
        res = redact_pii_in_memory(raw_statement)

        # Ningún dato personal debe sobrevivir
        for sensitive in (
            "Juan Carlos Pérez Gómez",
            "1.144.098.765",
            "juan.perez@ejemplo.com",
            "315 489 2210",
            "Calle 15 # 42-88",
            "987654321012",
            "4532-8910-2233-4455",
        ):
            assert sensitive not in res.redacted_text

        # Las cifras financieras clave DEBEN preservarse intactas
        assert "$35.000.000" in res.redacted_text
        assert "26.50% E.A." in res.redacted_text
        assert "48 cuotas" in res.redacted_text
        assert "$42.000" in res.redacted_text
        assert res.total_redactions >= 7


class TestLangGraphFourNodePipeline:
    def test_manual_input_mv_rate_converts_deterministically_and_runs_all_4_nodes(
        self, agents_sfc_db: Path
    ) -> None:
        manual = ManualCreditInput(
            credit_category="libre_inversion",
            balance_cop=30_000_000,
            current_rate_pct=2.0,  # 2.0% M.V. = 26.8242% E.A.
            rate_input_basis="MV",
            remaining_months=48,
            current_entity="Bancolombia",
        )
        graph = build_radar_graph(use_llm=False)
        state = graph.invoke(
            {
                "manual_input": manual,
                "db_path": str(agents_sfc_db),
                "node_trace": [],
                "errors": [],
            }
        )

        assert state["node_trace"] == [
            "extractor_node",
            "market_analyst_node",
            "financial_simulator_node",
            "negotiator_node",
        ]
        expected_ea = round(mv_decimal_to_ea_pct(0.02), 4)
        assert state["extracted_credit"].current_rate_ea_pct == pytest.approx(expected_ea, abs=1e-4)
        # Bancolombia excluida como entidad actual -> líder alternativo debe ser AV Villas (17.5%)
        assert state["target_entity_reference"] == "AV Villas"
        assert state["simulation"].recommended_scenario == "C"
        assert state["entity_history"] is not None
        assert state["entity_history"].entidad_encontrada == "Bancolombia"

        letter = state["negotiation"].retention_letter
        assert "Ley 1328 de 2009" in letter.body_markdown
        assert "2026-11-27" in letter.body_markdown
        assert "AV Villas" in letter.body_markdown

    def test_statement_text_pipeline_redacts_pii_and_generates_package(
        self, agents_sfc_db: Path
    ) -> None:
        statement = """
        Extracto Banco Bancolombia
        Titular: María Fernanda López
        C.C. 1.098.765.432
        Obligación: 554433221100
        Producto: Crédito de Libre Inversión
        Saldo de capital: $25.000.000
        Tasa de interés: 25.0% E.A.
        Cuotas restantes: 36
        Seguro de vida deudores: $30.000
        """
        out = run_radar_pipeline(
            raw_statement_text=statement,
            db_path=agents_sfc_db,
            use_llm=False,
        )

        assert out.pii_redactions_count >= 3
        assert out.extracted_credit.balance_cop == 25_000_000.0
        assert out.extracted_credit.current_rate_ea_pct == 25.0
        assert out.extracted_credit.remaining_months == 36
        assert out.extracted_credit.monthly_insurance_current_cop == 30_000.0
        assert out.target_entity_reference == "AV Villas"
        assert out.negotiation.shareable_card.fecha_corte_sfc == "2026-11-27"
        assert out.negotiation.shareable_card.net_savings_cop == (
            out.simulation.comparison_c_vs_a.net_savings_cop
        )
        # Privacidad: ningún PII en la carta final
        assert "María Fernanda López" not in out.negotiation.retention_letter.body_markdown
        assert "1.098.765.432" not in out.negotiation.retention_letter.body_markdown

    def test_vivienda_adds_specific_mortgage_hidden_cost_alerts(
        self, agents_sfc_db: Path
    ) -> None:
        manual = ManualCreditInput(
            credit_category="vivienda_no_vis_pesos",
            balance_cop=180_000_000,
            current_rate_pct=16.5,
            remaining_months=180,
            transfer_costs_cop=2_500_000,
        )
        out = run_radar_pipeline(
            manual_input=manual,
            db_path=agents_sfc_db,
            use_llm=False,
        )
        codes = {a.code for a in out.negotiation.hidden_cost_checklist}
        assert "avaluo_estudio_titulos" in codes
        assert "seguro_incendio_terremoto" in codes
        assert "punto_equilibrio_traslado" in codes

    def test_structured_llm_injection_does_not_receive_pii(
        self, agents_sfc_db: Path
    ) -> None:
        seen_prompts: list[str] = []

        class FakeStructuredRunner:
            def __init__(self, schema: type[Any]) -> None:
                self.schema = schema

            def invoke(self, messages: list[tuple[str, str]]) -> Any:
                joined = "\n".join(content for _, content in messages)
                seen_prompts.append(joined)
                if self.schema is RawStatementExtractionDraft:
                    return RawStatementExtractionDraft(
                        credit_category="libre_inversion",
                        balance_cop=20_000_000,
                        raw_rate_pct=1.9,
                        rate_input_basis="MV",
                        remaining_months=36,
                        current_entity="Bancolombia",
                        monthly_insurance_current_cop=25_000,
                    )
                if self.schema is NegotiatorNarrativeDraft:
                    return NegotiatorNarrativeDraft(
                        executive_diagnosis=(
                            "Diagnóstico estructurado con datos oficiales del corte 2026-11-27."
                        ),
                        scenario_recommendation_rationale=(
                            "El Escenario C maximiza el ahorro neto reduciendo el plazo."
                        ),
                        retention_letter_subject="Solicitud formal de revisión de tasa",
                        retention_letter_body_markdown=(
                            "Señores Bancolombia, amparado en la Ley 1328 de 2009 solicito "
                            "revisión de mi tasa actual tomando como referencia el corte SFC "
                            "2026-11-27 y las tasas vigentes del mercado."
                        ),
                    )
                raise AssertionError(f"Schema inesperado: {self.schema}")

        class FakeLlm:
            def with_structured_output(self, schema: type[Any]) -> FakeStructuredRunner:
                return FakeStructuredRunner(schema)

        raw_text = (
            "Titular: Carlos Andrés Ramírez\nC.C. 80.123.456\n"
            "Saldo: $20.000.000\nTasa: 1.9% M.V.\nCuotas restantes: 36"
        )
        out = run_radar_pipeline(
            raw_statement_text=raw_text,
            db_path=agents_sfc_db,
            llm=FakeLlm(),
            use_llm=True,
        )

        # El LLM recibió únicamente el texto redactado
        assert len(seen_prompts) == 2
        assert "Carlos Andrés Ramírez" not in seen_prompts[0]
        assert "80.123.456" not in seen_prompts[0]
        assert "[NOMBRE_REDACTADO]" in seen_prompts[0]
        assert "[DOCUMENTO_REDACTADO]" in seen_prompts[0]

        # La conversión de 1.9% M.V. a E.A. la hizo Python determinísticamente
        assert out.extracted_credit.current_rate_ea_pct == pytest.approx(
            round(mv_decimal_to_ea_pct(0.019), 4), abs=1e-4
        )
        assert out.negotiation.generation_mode == "llm_structured"

def test_fna_target_entity_adds_specific_housing_alert(agents_sfc_db: Path) -> None:
    from src.agents.prompts import (
        EXTRACTOR_SYSTEM_PROMPT,
        NEGOTIATOR_SYSTEM_PROMPT,
        build_hidden_cost_checklist,
    )

    out = run_radar_pipeline(
        manual_input=ManualCreditInput(
            credit_category="vivienda_no_vis_pesos",
            balance_cop=150_000_000,
            current_rate_pct=15.5,
            remaining_months=180,
        ),
        db_path=agents_sfc_db,
        use_llm=False,
    )
    alerts = build_hidden_cost_checklist(
        out.extracted_credit,
        out.simulation,
        target_entity="Fondo Nacional del Ahorro",
        market=out.market_rates,
    )
    fna_alert = next((a for a in alerts if a.code == "condiciones_fna"), None)
    assert fna_alert is not None
    assert "cesantías" in fna_alert.explanation.lower()
    assert "Banco Davivienda" in fna_alert.explanation

    # Reglas clave presentes en prompts de sistema
    assert "Tasa Cobrada" in EXTRACTOR_SYSTEM_PROMPT
    assert "costos de traslado ($0)" in NEGOTIATOR_SYSTEM_PROMPT
