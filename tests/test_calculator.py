"""Suite de pruebas unitarias para el motor financiero determinista y detección de esquema SFC."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from src.finance.calculator import (
    BuyoutSimulationInput,
    build_fixed_term_schedule,
    calculate_french_payment,
    calculate_spread_bps,
    ea_to_mv_decimal,
    mv_decimal_to_ea_pct,
    namv_to_ea_pct,
    simulate_portfolio_buyout,
)
from src.ingestion.sfc_loader import SchemaDetectionError, detect_schema_from_sample


class TestRateConversions:
    def test_ea_to_mv_exact_benchmark(self) -> None:
        # (1.02)^12 - 1 = 26.82417945625455% E.A.
        mv = ea_to_mv_decimal(26.82417945625455)
        assert float(mv) == pytest.approx(0.02, abs=1e-12)

    def test_mv_to_ea_roundtrip(self) -> None:
        ea = mv_decimal_to_ea_pct(0.02)
        assert ea == pytest.approx(26.824179, abs=1e-6)

    def test_zero_rate_conversion(self) -> None:
        assert ea_to_mv_decimal(0.0) == Decimal("0")
        assert mv_decimal_to_ea_pct(0.0) == 0.0

    def test_namv_to_ea_conversion(self) -> None:
        # 24% N.A.M.V. -> 2% M.V. -> 26.824179% E.A.
        assert namv_to_ea_pct(24.0) == pytest.approx(26.824179, abs=1e-6)

    def test_spread_in_basis_points(self) -> None:
        assert calculate_spread_bps(28.5, 16.0) == 1250.0
        assert calculate_spread_bps(15.0, 15.0) == 0.0
        assert calculate_spread_bps(14.0, 16.5) == -250.0


class TestAmortizationMath:
    def test_french_payment_known_value(self) -> None:
        # $10.000.000 al 2.0% M.V. por 12 meses = $945.595,97
        payment = calculate_french_payment(
            principal_cop=Decimal("10000000"),
            rate_mv_decimal=Decimal("0.02"),
            months=12,
        )
        assert payment == Decimal("945595.97")

    def test_french_payment_zero_interest(self) -> None:
        payment = calculate_french_payment(
            principal_cop=Decimal("12000000"),
            rate_mv_decimal=Decimal("0"),
            months=12,
        )
        assert payment == Decimal("1000000.00")

    def test_schedule_accounting_invariants(self) -> None:
        principal = Decimal("25000000.00")
        mv = ea_to_mv_decimal(24.0)
        schedule = build_fixed_term_schedule(
            principal_cop=principal,
            rate_mv_decimal=mv,
            months=36,
            monthly_insurance_cop=Decimal("35000.00"),
        )
        assert len(schedule) == 36
        assert schedule[-1].ending_balance_cop == 0.0

        total_principal = sum(Decimal(str(r.principal_cop)) for r in schedule)
        total_interest = sum(Decimal(str(r.interest_cop)) for r in schedule)
        total_insurance = sum(Decimal(str(r.insurance_cop)) for r in schedule)
        total_paid = sum(Decimal(str(r.total_payment_cop)) for r in schedule)

        assert total_principal == principal
        assert total_paid == total_principal + total_interest + total_insurance


class TestPortfolioBuyoutScenarios:
    def test_libre_inversion_favorable_buyout_a_vs_b_vs_c(self) -> None:
        params = BuyoutSimulationInput(
            balance_cop=30_000_000,
            current_rate_ea_pct=28.0,
            target_rate_ea_pct=15.5,
            remaining_months=48,
            transfer_costs_cop=0,
            discount_rate_ea_pct=10.0,
            include_schedules=True,
        )
        res = simulate_portfolio_buyout(params)

        assert res.rate_spread_ea_pct == 12.5
        assert res.rate_spread_bps == 1250.0

        # Escenario B baja cuota manteniendo los 48 meses
        assert res.scenario_b.term_months == 48
        assert res.scenario_b.monthly_total_payment_cop < res.scenario_a.monthly_total_payment_cop
        assert res.comparison_b_vs_a.monthly_payment_reduction_cop > 0
        assert res.comparison_b_vs_a.months_saved == 0
        assert res.comparison_b_vs_a.net_savings_cop > 0
        assert res.comparison_b_vs_a.npv_savings_cop > 0
        assert res.comparison_b_vs_a.is_financially_beneficial is True

        # Escenario C mantiene cuota y recorta plazo ahorrando más intereses que B
        assert res.scenario_c.viable is True
        assert res.scenario_c.term_months < res.scenario_a.term_months
        assert res.comparison_c_vs_a.months_saved > 0
        assert (
            res.scenario_c.monthly_total_payment_cop
            == res.scenario_a.monthly_total_payment_cop
        )
        assert (
            res.scenario_c.final_month_total_payment_cop
            <= res.scenario_a.monthly_total_payment_cop
        )
        assert (
            res.comparison_c_vs_a.gross_interest_savings_cop
            > res.comparison_b_vs_a.gross_interest_savings_cop
        )
        assert res.recommended_scenario == "C"

    def test_hidden_transfer_costs_can_destroy_profitability(self) -> None:
        params = BuyoutSimulationInput(
            balance_cop=10_000_000,
            current_rate_ea_pct=18.0,
            target_rate_ea_pct=17.0,
            remaining_months=12,
            transfer_costs_cop=1_500_000,  # Avalúo / gastos excesivos para un spread pequeño
            discount_rate_ea_pct=10.0,
        )
        res = simulate_portfolio_buyout(params)

        assert res.comparison_b_vs_a.gross_interest_savings_cop > 0
        assert res.comparison_b_vs_a.net_savings_cop < 0
        assert res.comparison_b_vs_a.break_even_month is None
        assert res.comparison_b_vs_a.is_financially_beneficial is False
        assert res.recommended_scenario == "A"

    def test_break_even_month_with_moderate_transfer_costs(self) -> None:
        params = BuyoutSimulationInput(
            balance_cop=50_000_000,
            current_rate_ea_pct=24.0,
            target_rate_ea_pct=14.0,
            remaining_months=60,
            transfer_costs_cop=1_000_000,
            discount_rate_ea_pct=9.0,
        )
        res = simulate_portfolio_buyout(params)

        assert res.comparison_b_vs_a.break_even_month is not None
        assert 1 <= res.comparison_b_vs_a.break_even_month <= 10
        assert res.comparison_b_vs_a.is_financially_beneficial is True

    def test_higher_target_insurance_erodes_savings(self) -> None:
        base_input = BuyoutSimulationInput(
            balance_cop=20_000_000,
            current_rate_ea_pct=22.0,
            target_rate_ea_pct=18.0,
            remaining_months=36,
            monthly_insurance_current_cop=20_000,
            monthly_insurance_target_cop=20_000,
        )
        expensive_insurance_input = BuyoutSimulationInput(
            balance_cop=20_000_000,
            current_rate_ea_pct=22.0,
            target_rate_ea_pct=18.0,
            remaining_months=36,
            monthly_insurance_current_cop=20_000,
            monthly_insurance_target_cop=120_000,
        )
        res_base = simulate_portfolio_buyout(base_input)
        res_exp = simulate_portfolio_buyout(expensive_insurance_input)

        assert res_exp.comparison_b_vs_a.insurance_delta_savings_cop == -3_600_000.0
        assert res_exp.comparison_b_vs_a.net_savings_cop < res_base.comparison_b_vs_a.net_savings_cop
        assert res_exp.recommended_scenario == "A"

    def test_unfavorable_rate_handles_inviable_scenario_c_cleanly(self) -> None:
        params = BuyoutSimulationInput(
            balance_cop=40_000_000,
            current_rate_ea_pct=10.0,
            target_rate_ea_pct=65.0,  # Cuota actual ni siquiera cubriría intereses nuevos
            remaining_months=60,
        )
        res = simulate_portfolio_buyout(params)

        assert res.scenario_c.viable is False
        assert res.scenario_c.inviability_reason is not None
        assert res.comparison_b_vs_a.is_financially_beneficial is False
        assert res.recommended_scenario == "A"

    def test_single_remaining_month_edge_case(self) -> None:
        params = BuyoutSimulationInput(
            balance_cop=5_000_000,
            current_rate_ea_pct=30.0,
            target_rate_ea_pct=15.0,
            remaining_months=1,
        )
        res = simulate_portfolio_buyout(params)

        assert res.scenario_a.term_months == 1
        assert res.scenario_b.term_months == 1
        assert res.scenario_c.term_months == 1
        assert res.comparison_b_vs_a.gross_interest_savings_cop > 0

    def test_pydantic_rejects_invalid_inputs(self) -> None:
        with pytest.raises(ValidationError):
            BuyoutSimulationInput(
                balance_cop=-100,
                current_rate_ea_pct=20.0,
                target_rate_ea_pct=15.0,
                remaining_months=12,
            )

        with pytest.raises(ValidationError):
            BuyoutSimulationInput(
                balance_cop=10_000_000,
                current_rate_ea_pct=20.0,
                target_rate_ea_pct=15.0,
                remaining_months=0,
            )


class TestSfcSchemaDetection:
    def test_detects_standard_sfc_columns_dynamically(self) -> None:
        sample_row = {
            "tipo_entidad": "1",
            "nombre_tipo_entidad": "Establecimientos Bancarios",
            "codigo_entidad": "7",
            "nombre_entidad": "Bancolombia",
            "fecha_corte": "2026-11-27T00:00:00.000",
            "tipo_de_persona": "Natural",
            "sexo": "Masculino",
            "tama_o_de_empresa": "No aplica",
            "tipo_de_cr_dito": "Consumo",
            "tipo_de_garant_a": "Sin garantía",
            "producto_de_cr_dito": "Libre inversión",
            "plazo_de_cr_dito": "Más de 3 años y hasta 5 años",
            "tasa_efectiva_promedio_ponderada": "18.45",
            "montos_desembolsados": "1450000000",
            "numero_de_creditos_desembolsados": "42",
        }
        schema = detect_schema_from_sample(sample_row)

        assert schema.fecha_corte == "fecha_corte"
        assert schema.nombre_entidad == "nombre_entidad"
        assert schema.rate_field == "tasa_efectiva_promedio_ponderada"
        assert schema.amount_field == "montos_desembolsados"
        assert schema.credit_count_field == "numero_de_creditos_desembolsados"
        assert schema.producto_credito == "producto_de_cr_dito"

    def test_raises_if_required_columns_missing(self) -> None:
        with pytest.raises(SchemaDetectionError):
            detect_schema_from_sample({"foo": "bar"})