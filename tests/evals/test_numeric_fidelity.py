"""Evaluaciones automáticas de fidelidad numérica para `negotiator_node`.

Verifica que CADA cifra monetaria (COP), tasa (%), spread (pbs), plazo (meses) y
`fecha_corte` emitida por `negotiator_node` coincida exactamente con los outputs
deterministas de `src/finance/calculator.py` y los datos oficiales SFC en DuckDB.

Ejecución por defecto (CI / local sin API key):
    pytest tests/evals/

Ejecución adicional contra Gemini real (opcional):
    RUN_LIVE_LLM_EVALS=1 pytest tests/evals/ -v
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pytest

from src.agents.graph import _parse_colombian_number, run_radar_pipeline
from src.agents.schemas import (
    ManualCreditInput,
    NegotiatorNarrativeDraft,
    RadarPipelineOutput,
)
from src.ingestion.sfc_loader import DEFAULT_DB_PATH, init_duckdb

# ---------------------------------------------------------------------------
# Extractores de entidades numéricas y fechas sobre texto en español
# ---------------------------------------------------------------------------

_COP_PATTERN = re.compile(
    r"(?P<sign1>-?)\$\s*(?P<sign2>-?)"
    r"(?P<num>\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
)
_PCT_PATTERN = re.compile(r"(?P<val>-?\d+(?:[.,]\d+)?)\s*%")
_BPS_PATTERN = re.compile(
    r"(?P<val>-?\d{1,3}(?:\.\d{3})+|-?\d+(?:[.,]\d+)?)\s*"
    r"(?:pbs|bps|puntos\s+b[aá]sicos)\b",
    re.IGNORECASE,
)
_MONTHS_PATTERN = re.compile(r"\b(?P<val>\d{1,3})\s+meses\b", re.IGNORECASE)
_ISO_DATE_PATTERN = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")


@dataclass(frozen=True)
class FidelityAuditReport:
    """Resultado estructurado de la auditoría de fidelidad numérica sobre una ejecución."""

    passed: bool
    violations: list[str] = field(default_factory=list)
    checked_cop_values: list[float] = field(default_factory=list)
    checked_pct_values: list[float] = field(default_factory=list)
    checked_bps_values: list[float] = field(default_factory=list)
    checked_months_values: list[int] = field(default_factory=list)
    checked_dates: list[str] = field(default_factory=list)


def _collect_allowed_deterministic_universe(
    output: RadarPipelineOutput,
) -> dict[str, set[Any]]:
    """Construye la lista blanca exacta de cifras derivadas del motor determinista y SFC."""
    sim = output.simulation
    credit = output.extracted_credit
    market = output.market_rates

    allowed_cop: set[float] = {
        0.0,
        sim.balance_cop,
        credit.balance_cop,
        credit.transfer_costs_cop,
        credit.monthly_insurance_current_cop,
        credit.monthly_insurance_target_cop,
    }
    for scenario in (sim.scenario_a, sim.scenario_b, sim.scenario_c):
        allowed_cop.update(
            {
                scenario.monthly_financial_payment_cop,
                scenario.monthly_insurance_cop,
                scenario.monthly_total_payment_cop,
                scenario.final_month_total_payment_cop,
                scenario.total_interest_cop,
                scenario.total_insurance_cop,
                scenario.total_paid_cop,
            }
        )
    for comp in (sim.comparison_b_vs_a, sim.comparison_c_vs_a):
        allowed_cop.update(
            {
                comp.monthly_payment_reduction_cop,
                -abs(comp.monthly_payment_reduction_cop),  # Permite formato "-$X/mes"
                comp.gross_interest_savings_cop,
                comp.insurance_delta_savings_cop,
                comp.gross_total_savings_cop,
                comp.transfer_costs_cop,
                comp.net_savings_cop,
                comp.npv_savings_cop,
            }
        )

    allowed_pct: set[float] = {
        credit.current_rate_ea_pct,
        credit.original_rate_input_pct,
        credit.discount_rate_ea_pct,
        sim.rate_spread_ea_pct,
        abs(sim.rate_spread_ea_pct),
        sim.discount_rate_ea_pct,
        sim.scenario_a.rate_ea_pct,
        sim.scenario_a.rate_mv_pct,
        sim.scenario_b.rate_ea_pct,
        sim.scenario_b.rate_mv_pct,
        sim.scenario_c.rate_ea_pct,
        sim.scenario_c.rate_mv_pct,
    }
    if market.market_summary:
        allowed_pct.update(
            {
                market.market_summary.best_rate_ea_pct,
                market.market_summary.market_weighted_avg_ea_pct,
                market.market_summary.median_entity_rate_ea_pct,
            }
        )
    for entity in market.top_entities:
        allowed_pct.update(
            {
                entity.tasa_efectiva_promedio_pct,
                entity.tasa_mensual_vencida_pct,
            }
        )
    if output.entity_history:
        for pt in output.entity_history.history:
            allowed_pct.update(
                {
                    pt.entity_rate_ea_pct,
                    pt.market_weighted_avg_ea_pct,
                    pt.market_best_rate_ea_pct,
                }
            )

    allowed_bps: set[float] = {
        sim.rate_spread_bps,
        abs(sim.rate_spread_bps),
    }
    if output.entity_history:
        if output.entity_history.trend_summary:
            allowed_bps.update(
                {
                    output.entity_history.trend_summary.change_bps,
                    abs(output.entity_history.trend_summary.change_bps),
                    output.entity_history.trend_summary.latest_spread_vs_best_bps,
                }
            )
        for pt in output.entity_history.history:
            allowed_bps.update({pt.spread_vs_market_avg_bps, pt.spread_vs_best_bps})

    allowed_months: set[int] = {
        sim.remaining_months,
        sim.scenario_a.term_months,
        sim.scenario_b.term_months,
        sim.scenario_c.term_months,
        sim.comparison_b_vs_a.months_saved,
        sim.comparison_c_vs_a.months_saved,
        abs(sim.comparison_c_vs_a.months_saved),
    }
    for be in (sim.comparison_b_vs_a.break_even_month, sim.comparison_c_vs_a.break_even_month):
        if be is not None:
            allowed_months.add(be)

    allowed_dates: set[str] = {market.fecha_corte}
    if output.entity_history:
        if output.entity_history.fecha_corte_mas_reciente:
            allowed_dates.add(output.entity_history.fecha_corte_mas_reciente)
        for pt in output.entity_history.history:
            allowed_dates.add(pt.fecha_corte)

    return {
        "cop": allowed_cop,
        "pct": allowed_pct,
        "bps": allowed_bps,
        "months": allowed_months,
        "dates": allowed_dates,
    }


def audit_negotiator_numeric_fidelity(
    output: RadarPipelineOutput,
    forbidden_pii: list[str] | None = None,
) -> FidelityAuditReport:
    """Audita fidelidad numérica, trazabilidad SFC, marco Ley 1328 y ausencia de PII."""
    universe = _collect_allowed_deterministic_universe(output)
    neg = output.negotiation
    sim = output.simulation
    card = neg.shareable_card

    violations: list[str] = []

    # 1. Igualdad exacta de la tarjeta compartible contra el motor determinista
    expected_comp = (
        sim.comparison_c_vs_a if sim.recommended_scenario == "C" else sim.comparison_b_vs_a
    )
    if card.recommended_scenario != sim.recommended_scenario:
        violations.append(
            f"Tarjeta recomienda '{card.recommended_scenario}', motor determinista recomienda "
            f"'{sim.recommended_scenario}'."
        )
    if abs(card.net_savings_cop - expected_comp.net_savings_cop) > 0.01:
        violations.append(
            f"Tarjeta net_savings_cop={card.net_savings_cop} != {expected_comp.net_savings_cop}"
        )
    if abs(card.npv_savings_cop - expected_comp.npv_savings_cop) > 0.01:
        violations.append(
            f"Tarjeta npv_savings_cop={card.npv_savings_cop} != {expected_comp.npv_savings_cop}"
        )
    if abs(card.current_rate_ea_pct - sim.scenario_a.rate_ea_pct) > 1e-4:
        violations.append(
            f"Tarjeta current_rate_ea_pct={card.current_rate_ea_pct} != {sim.scenario_a.rate_ea_pct}"
        )
    if abs(card.target_rate_ea_pct - sim.scenario_b.rate_ea_pct) > 1e-4:
        violations.append(
            f"Tarjeta target_rate_ea_pct={card.target_rate_ea_pct} != {sim.scenario_b.rate_ea_pct}"
        )
    if card.fecha_corte_sfc != output.market_rates.fecha_corte:
        violations.append(
            f"Tarjeta fecha_corte_sfc='{card.fecha_corte_sfc}' != "
            f"'{output.market_rates.fecha_corte}'"
        )

    # 2. Auditoría de cada número presente en los textos generados por negotiator_node
    narrative_fields = {
        "executive_diagnosis": neg.executive_diagnosis,
        "scenario_recommendation_rationale": neg.scenario_recommendation_rationale,
        "retention_letter.subject": neg.retention_letter.subject,
        "retention_letter.body_markdown": neg.retention_letter.body_markdown,
        "shareable_card.headline": card.headline,
    }

    checked_cop: list[float] = []
    checked_pct: list[float] = []
    checked_bps: list[float] = []
    checked_months: list[int] = []
    checked_dates: list[str] = []

    for field_name, text in narrative_fields.items():
        # Montos en pesos (COP)
        for match in _COP_PATTERN.finditer(text):
            sign = -1.0 if (match.group("sign1") == "-" or match.group("sign2") == "-") else 1.0
            val = sign * _parse_colombian_number(match.group("num"))
            checked_cop.append(val)
            if not any(abs(val - allowed) <= 1.0 for allowed in universe["cop"]):
                violations.append(
                    f"[COP ALUCINADO] {field_name}: '{match.group(0)}' ({val:,.2f}) "
                    "no coincide con ninguna cifra determinista del motor financiero."
                )

        # Porcentajes (%)
        for match in _PCT_PATTERN.finditer(text):
            val = float(match.group("val").replace(",", "."))
            checked_pct.append(val)
            if not any(abs(val - allowed) <= 0.015 for allowed in universe["pct"]):
                violations.append(
                    f"[TASA ALUCINADA] {field_name}: '{match.group(0)}' ({val}%) "
                    "no coincide con ninguna tasa determinista ni dato SFC."
                )

        # Puntos básicos (pbs / bps)
        for match in _BPS_PATTERN.finditer(text):
            val = _parse_colombian_number(match.group("val"))
            checked_bps.append(val)
            if not any(abs(val - allowed) <= 1.0 for allowed in universe["bps"]):
                violations.append(
                    f"[SPREAD ALUCINADO] {field_name}: '{match.group(0)}' ({val} pbs) "
                    "no coincide con ningún spread determinista."
                )

        # Plazos en meses
        for match in _MONTHS_PATTERN.finditer(text):
            val_int = int(match.group("val"))
            checked_months.append(val_int)
            if val_int not in universe["months"]:
                violations.append(
                    f"[PLAZO ALUCINADO] {field_name}: '{match.group(0)}' "
                    f"no pertenece a los plazos verificados {sorted(universe['months'])}."
                )

        # Fechas ISO citadas
        for match in _ISO_DATE_PATTERN.finditer(text):
            found_date = match.group(1)
            checked_dates.append(found_date)
            if found_date not in universe["dates"]:
                violations.append(
                    f"[FECHA ALUCINADA] {field_name}: '{found_date}' no corresponde a ninguna "
                    f"fecha_corte oficial SFC ({sorted(universe['dates'])})."
                )

        # Fuga de PII (si se entrega lista de cadenas sensibles)
        if forbidden_pii:
            for pii_item in forbidden_pii:
                if pii_item and pii_item.lower() in text.lower():
                    violations.append(
                        f"[FUGA PII] {field_name} contiene información sensible redactable: "
                        f"'{pii_item}'."
                    )

    # 3. Trazabilidad obligatoria de fecha_corte SFC y marco regulatorio Ley 1328 de 2009
    official_cutoff = output.market_rates.fecha_corte
    if official_cutoff not in neg.executive_diagnosis:
        violations.append(
            f"[TRAZABILIDAD] executive_diagnosis omite fecha_corte oficial SFC '{official_cutoff}'."
        )
    if official_cutoff not in neg.retention_letter.body_markdown:
        violations.append(
            f"[TRAZABILIDAD] La carta de retención omite fecha_corte oficial SFC '{official_cutoff}'."
        )
    if "ley 1328 de 2009" not in neg.retention_letter.body_markdown.lower():
        violations.append(
            "[REGULACIÓN] La carta de retención no invoca expresamente la 'Ley 1328 de 2009'."
        )
    if not neg.official_disclaimer or "Superintendencia Financiera" not in neg.official_disclaimer:
        violations.append("[DESCARGO] Falta el descargo oficial de la SFC en NegotiationPackage.")

    return FidelityAuditReport(
        passed=len(violations) == 0,
        violations=violations,
        checked_cop_values=checked_cop,
        checked_pct_values=checked_pct,
        checked_bps_values=checked_bps,
        checked_months_values=checked_months,
        checked_dates=checked_dates,
    )


# ---------------------------------------------------------------------------
# Fixture de base DuckDB reproducible para el benchmark de evaluaciones
# ---------------------------------------------------------------------------


@pytest.fixture()
def evals_sfc_db(tmp_path: Path) -> Path:
    """Crea una base DuckDB controlada para el conjunto de casos golden de Evals."""
    db_path = tmp_path / "evals_sfc.duckdb"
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
            22.10,
            8_000_000_000.0,
            240,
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
            20.50,
            9_500_000_000.0,
            300,
            25,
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
            18.78,
            6_000_000_000.0,
            210,
            18,
            "qzsc-9esp",
        ),
        (
            date(2026, 11, 27),
            "51",
            "Banco Davivienda",
            "1",
            "Bancos",
            "Natural",
            "Consumo",
            "Sin garantía",
            "Tarjeta de crédito para ingresos superiores a 2 SMMLV",
            "Entre 31 días y 1 año",
            "FS",
            19.40,
            4_500_000_000.0,
            1500,
            15,
            "qzsc-9esp",
        ),
        (
            date(2026, 11, 27),
            "13",
            "BBVA Colombia",
            "1",
            "Bancos",
            "Natural",
            "Vivienda",
            "Hipotecaria",
            "Adquisición de vivienda no vis (colocación en pesos)",
            "Más de 10 años",
            "FS",
            14.20,
            12_000_000_000.0,
            85,
            12,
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


# ---------------------------------------------------------------------------
# 1. Golden Evals: fidelidad numérica 100% en escenarios reales de Colombia
# ---------------------------------------------------------------------------


class TestGoldenNumericFidelityEvals:
    @pytest.mark.parametrize(
        "case_name,manual_input",
        [
            (
                "libre_inversion_escenario_c_favorable",
                ManualCreditInput(
                    credit_category="libre_inversion",
                    balance_cop=30_000_000,
                    current_rate_pct=26.5,
                    rate_input_basis="EA",
                    remaining_months=48,
                    current_entity="Bancolombia",
                    monthly_insurance_current_cop=32_000,
                    monthly_insurance_target_cop=32_000,
                ),
            ),
            (
                "tarjeta_credito_tasa_mv_convertida_a_ea",
                ManualCreditInput(
                    credit_category="tarjeta_credito",
                    balance_cop=12_000_000,
                    current_rate_pct=2.1,  # 2.1% M.V. -> 28.32% E.A.
                    rate_input_basis="MV",
                    remaining_months=24,
                    current_entity="Bancolombia",
                ),
            ),
            (
                "vivienda_no_vis_costos_altos_recomienda_escenario_a",
                ManualCreditInput(
                    credit_category="vivienda_no_vis_pesos",
                    balance_cop=150_000_000,
                    current_rate_pct=14.4,
                    rate_input_basis="EA",
                    remaining_months=120,
                    transfer_costs_cop=6_500_000,  # Avalúo + gastos superan spread de 20 bps
                ),
            ),
            (
                "vivienda_no_vis_spread_amplio_con_avaluo",
                ManualCreditInput(
                    credit_category="vivienda_no_vis_pesos",
                    balance_cop=220_000_000,
                    current_rate_pct=17.8,
                    rate_input_basis="EA",
                    remaining_months=180,
                    transfer_costs_cop=2_800_000,
                ),
            ),
        ],
    )
    def test_manual_golden_cases_zero_hallucinations(
        self,
        evals_sfc_db: Path,
        case_name: str,
        manual_input: ManualCreditInput,
    ) -> None:
        output = run_radar_pipeline(
            manual_input=manual_input,
            db_path=evals_sfc_db,
            use_llm=False,
        )
        report = audit_negotiator_numeric_fidelity(output)

        assert report.passed, f"[{case_name}] Violaciones detectadas: {report.violations}"
        assert len(report.checked_cop_values) >= 2
        assert len(report.checked_pct_values) >= 2
        assert len(report.checked_bps_values) >= 1
        assert "2026-11-27" in report.checked_dates

    def test_statement_with_pii_passes_fidelity_and_privacy_eval(
        self, evals_sfc_db: Path
    ) -> None:
        raw_statement = """
        BANCOLOMBIA S.A. - EXTRACTO DE CRÉDITO DE LIBRE INVERSIÓN
        Titular: Laura Sofía Morales Herrera
        C.C. 1.130.555.777
        Correo: laura.morales@ejemplo.co
        Teléfono: +57 310 555 8899
        Obligación No. 445566778899
        Saldo de capital: $40.000.000
        Tasa de interés: 25.0% E.A.
        Plazo restante: 48 meses
        Seguro de vida deudores: $45.000
        """
        output = run_radar_pipeline(
            raw_statement_text=raw_statement,
            db_path=evals_sfc_db,
            use_llm=False,
        )
        report = audit_negotiator_numeric_fidelity(
            output,
            forbidden_pii=[
                "Laura Sofía Morales Herrera",
                "1.130.555.777",
                "laura.morales@ejemplo.co",
                "310 555 8899",
                "445566778899",
            ],
        )
        assert report.passed, f"Violaciones detectadas: {report.violations}"
        assert output.pii_redactions_count >= 5


# ---------------------------------------------------------------------------
# 2. Pruebas adversarias: garantizan que el auditor ATRAPA alucinaciones
# ---------------------------------------------------------------------------


class TestAdversarialHallucinationDetection:
    def _run_with_faulty_negotiator_draft(
        self,
        evals_sfc_db: Path,
        draft: NegotiatorNarrativeDraft,
    ) -> RadarPipelineOutput:
        class FaultyNegotiatorLlm:
            def with_structured_output(self, schema: type[Any]) -> Any:
                class _Runner:
                    def invoke(self, _messages: list[tuple[str, str]]) -> Any:
                        return draft

                return _Runner()

        return run_radar_pipeline(
            manual_input=ManualCreditInput(
                credit_category="libre_inversion",
                balance_cop=30_000_000,
                current_rate_pct=25.0,
                remaining_months=48,
                current_entity="Bancolombia",
            ),
            db_path=evals_sfc_db,
            llm=FaultyNegotiatorLlm(),
            use_llm=True,
        )

    def test_auditor_catches_hallucinated_cop_and_rate(self, evals_sfc_db: Path) -> None:
        # Inyectamos un monto inventado ($99.999.999) y una tasa inventada (11.11%)
        faulty_draft = NegotiatorNarrativeDraft(
            executive_diagnosis=(
                "Con corte 2026-11-27 puedes ahorrar $99.999.999 pasando a una tasa de 11.11% E.A."
            ),
            scenario_recommendation_rationale=(
                "El Escenario C es mejor con un spread de 9999 pbs y 33 meses de ahorro."
            ),
            retention_letter_subject="Solicitud de mejora de tasa",
            retention_letter_body_markdown=(
                "Señores Bancolombia, según el corte SFC 2026-11-27 y la Ley 1328 de 2009 "
                "solicito ajustar mi crédito de $30.000.000 hacia la tasa de 11.11% E.A."
            ),
        )
        output = self._run_with_faulty_negotiator_draft(evals_sfc_db, faulty_draft)
        report = audit_negotiator_numeric_fidelity(output)

        assert report.passed is False
        joined = "\n".join(report.violations)
        assert "[COP ALUCINADO]" in joined
        assert "[TASA ALUCINADA]" in joined
        assert "[SPREAD ALUCINADO]" in joined
        assert "[PLAZO ALUCINADO]" in joined

    def test_auditor_catches_hallucinated_date_and_missing_law_1328(
        self, evals_sfc_db: Path
    ) -> None:
        faulty_draft = NegotiatorNarrativeDraft(
            executive_diagnosis=(
                "Según datos del corte 2025-01-01 tu tasa de 25.00% E.A. está alta frente a 18.78%."
            ),
            scenario_recommendation_rationale=(
                "El Escenario C reduce el plazo aprovechando la tasa de 18.78% E.A."
            ),
            retention_letter_subject="Revisión de tasa",
            retention_letter_body_markdown=(
                "Señores Bancolombia, solicito revisar mi tasa actual de 25.00% E.A. "
                "sobre mi saldo de $30.000.000 tomando como referencia el mercado vigente."
            ),
        )
        output = self._run_with_faulty_negotiator_draft(evals_sfc_db, faulty_draft)
        report = audit_negotiator_numeric_fidelity(output)

        assert report.passed is False
        joined = "\n".join(report.violations)
        assert "[FECHA ALUCINADA]" in joined
        assert "[TRAZABILIDAD]" in joined
        assert "[REGULACIÓN]" in joined


# ---------------------------------------------------------------------------
# 3. Eval sobre DuckDB real del repositorio y hook opcional con Gemini en vivo
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not DEFAULT_DB_PATH.exists(),
    reason="No existe data/tasas_sfc.duckdb local para validación sobre datos reales.",
)
def test_real_repo_duckdb_passes_numeric_fidelity_eval() -> None:
    """Valida que la base real `data/tasas_sfc.duckdb` del repositorio pase 100% el eval."""
    output = run_radar_pipeline(
        manual_input=ManualCreditInput(
            credit_category="libre_inversion",
            balance_cop=30_000_000,
            current_rate_pct=25.0,
            remaining_months=48,
            current_entity="Bancolombia",
        ),
        db_path=DEFAULT_DB_PATH,
        use_llm=False,
    )
    report = audit_negotiator_numeric_fidelity(output)
    assert report.passed, f"Violaciones sobre DuckDB real: {report.violations}"


@pytest.mark.skipif(
    os.getenv("RUN_LIVE_LLM_EVALS") != "1"
    or not (os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")),
    reason="Eval en vivo con Gemini desactivado por defecto (define RUN_LIVE_LLM_EVALS=1 y GOOGLE_API_KEY).",
)
def test_live_gemini_negotiator_numeric_fidelity(evals_sfc_db: Path) -> None:
    """Audita fidelidad numérica 100% en vivo contra Gemini (requiere GOOGLE_API_KEY)."""
    output = run_radar_pipeline(
        manual_input=ManualCreditInput(
            credit_category="libre_inversion",
            balance_cop=30_000_000,
            current_rate_pct=25.5,
            remaining_months=48,
            current_entity="Bancolombia",
        ),
        db_path=evals_sfc_db,
        use_llm=True,
    )
    assert output.negotiation.generation_mode == "llm_structured"
    report = audit_negotiator_numeric_fidelity(output)
    assert report.passed, f"Gemini alucinó o incumplió reglas: {report.violations}"

def test_competitive_rate_generates_insurance_optimization_letter_and_passes_eval(
    evals_sfc_db: Path,
) -> None:
    """Si la tasa actual ya es mejor que la SFC (spread < 0), la carta NO pide subir la tasa."""
    output = run_radar_pipeline(
        manual_input=ManualCreditInput(
            credit_category="vivienda_no_vis_pesos",
            balance_cop=92_052_974,
            current_rate_pct=11.30,
            remaining_months=225,
            current_entity="Banco Davivienda",
        ),
        db_path=evals_sfc_db,
        use_llm=False,
    )
    assert output.simulation.recommended_scenario == "A"
    assert output.simulation.rate_spread_bps < 0
    letter = output.negotiation.retention_letter.body_markdown
    assert "endoso de póliza externa" in letter.lower()
    assert "reducción / rediferenciación de tasa" not in letter.lower()

    report = audit_negotiator_numeric_fidelity(output)
    assert report.passed, f"Violaciones en carta Escenario A competitivo: {report.violations}"
