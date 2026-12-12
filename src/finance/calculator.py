"""Motor financiero determinista para compra de cartera y arbitraje de tasas (Colombia).

Regla de arquitectura:
    Ningún LLM realiza cálculos aritméticos. Toda conversión de tasas (E.A. <-> M.V.),
    amortización francesa, ahorro en intereses, punto de equilibrio y VPN se ejecuta
    exclusivamente en este módulo.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, getcontext
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# Precisión alta para potencias fraccionarias (1/12) y descuentos de VPN.
getcontext().prec = 28

CENT = Decimal("0.01")
HUNDRED = Decimal("100")
ONE = Decimal("1")
ZERO = Decimal("0")
TWELVE = Decimal("12")
ONE_TWELFTH = ONE / TWELVE


def _q2(value: Decimal) -> Decimal:
    """Redondea un valor monetario a 2 decimales con estándar bancario ROUND_HALF_UP."""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _to_float(value: Decimal, decimals: int = 2) -> float:
    quant = Decimal("1") if decimals == 0 else Decimal(f"1e-{decimals}")
    return float(value.quantize(quant, rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------------------
# Modelos de entrada y salida (Pydantic v2)
# ---------------------------------------------------------------------------


class AmortizationRow(BaseModel):
    """Fila individual de la tabla de amortización francesa."""

    model_config = ConfigDict(frozen=True)

    month: int = Field(..., ge=1)
    beginning_balance_cop: float
    financial_payment_cop: float
    insurance_cop: float
    total_payment_cop: float
    interest_cop: float
    principal_cop: float
    ending_balance_cop: float


class BuyoutSimulationInput(BaseModel):
    """Parámetros de entrada para simular una compra de cartera."""

    model_config = ConfigDict(frozen=True)

    balance_cop: float = Field(..., gt=0, description="Saldo actual de capital en COP.")
    current_rate_ea_pct: float = Field(
        ...,
        ge=0,
        le=200,
        description="Tasa efectiva anual actual en porcentaje (ej. 28.5 para 28.5% E.A.).",
    )
    target_rate_ea_pct: float = Field(
        ...,
        ge=0,
        le=200,
        description="Tasa efectiva anual ofrecida/mercado en porcentaje (ej. 15.2).",
    )
    remaining_months: int = Field(
        ...,
        ge=1,
        le=480,
        description="Plazo restante del crédito actual en meses.",
    )
    transfer_costs_cop: float = Field(
        default=0.0,
        ge=0,
        description="Costos únicos de traslado (avalúo, estudio de crédito, gastos legales).",
    )
    monthly_insurance_current_cop: float = Field(
        default=0.0,
        ge=0,
        description="Seguro de vida deudores / cargos fijos mensuales del banco actual.",
    )
    monthly_insurance_target_cop: float = Field(
        default=0.0,
        ge=0,
        description="Seguro de vida deudores / cargos fijos mensuales estimados en el banco destino.",
    )
    discount_rate_ea_pct: float = Field(
        default=10.0,
        ge=0,
        le=100,
        description="Tasa de oportunidad E.A. (%) para calcular el VPN del ahorro (ej. tasa CDT).",
    )
    include_schedules: bool = Field(
        default=False,
        description="Si es True, incluye la tabla de amortización mes a mes en cada escenario.",
    )


class ScenarioMetrics(BaseModel):
    """Resultados financieros exactos de un escenario de crédito."""

    model_config = ConfigDict(frozen=True)

    scenario_id: Literal["A", "B", "C"]
    label: str
    viable: bool = True
    inviability_reason: str | None = None
    rate_ea_pct: float
    rate_mv_pct: float
    term_months: int
    monthly_financial_payment_cop: float
    monthly_insurance_cop: float
    monthly_total_payment_cop: float
    final_month_total_payment_cop: float
    total_interest_cop: float
    total_insurance_cop: float
    total_paid_cop: float
    schedule: list[AmortizationRow] = Field(default_factory=list)


class ScenarioComparison(BaseModel):
    """Comparativa de ahorros frente al Escenario A (deuda actual)."""

    model_config = ConfigDict(frozen=True)

    monthly_payment_reduction_cop: float
    months_saved: int
    gross_interest_savings_cop: float
    insurance_delta_savings_cop: float
    gross_total_savings_cop: float
    transfer_costs_cop: float
    net_savings_cop: float
    npv_savings_cop: float
    break_even_month: int | None
    is_financially_beneficial: bool


class BuyoutSimulationResult(BaseModel):
    """Resultado completo y determinista de la simulación A vs. B vs. C."""

    model_config = ConfigDict(frozen=True)

    balance_cop: float
    remaining_months: int
    rate_spread_ea_pct: float
    rate_spread_bps: float
    discount_rate_ea_pct: float
    scenario_a: ScenarioMetrics
    scenario_b: ScenarioMetrics
    scenario_c: ScenarioMetrics
    comparison_b_vs_a: ScenarioComparison
    comparison_c_vs_a: ScenarioComparison
    recommended_scenario: Literal["A", "B", "C"]


# ---------------------------------------------------------------------------
# Funciones financieras puras y deterministas
# ---------------------------------------------------------------------------


def ea_to_mv_decimal(rate_ea_pct: float | Decimal) -> Decimal:
    """Convierte tasa Efectiva Anual (%) a tasa periódica Mensual Vencida en decimal.

    Fórmula estándar SFC:
        i_MV = (1 + i_EA)^(1/12) - 1
    """
    ea_pct = Decimal(str(rate_ea_pct))
    if ea_pct < ZERO:
        raise ValueError("La tasa E.A. no puede ser negativa.")
    if ea_pct == ZERO:
        return ZERO
    ea_dec = ea_pct / HUNDRED
    return (ONE + ea_dec) ** ONE_TWELFTH - ONE


def mv_decimal_to_ea_pct(rate_mv_decimal: float | Decimal) -> float:
    """Convierte tasa periódica Mensual Vencida (decimal) a Efectiva Anual (%)."""
    mv_dec = Decimal(str(rate_mv_decimal))
    if mv_dec < ZERO:
        raise ValueError("La tasa M.V. no puede ser negativa.")
    if mv_dec == ZERO:
        return 0.0
    ea_dec = (ONE + mv_dec) ** TWELVE - ONE
    return _to_float(ea_dec * HUNDRED, decimals=6)


def namv_to_ea_pct(rate_namv_pct: float | Decimal) -> float:
    """Convierte Nominal Anual Mes Vencido (%) a Efectiva Anual (%)."""
    namv_pct = Decimal(str(rate_namv_pct))
    if namv_pct < ZERO:
        raise ValueError("La tasa N.A.M.V. no puede ser negativa.")
    mv_dec = (namv_pct / HUNDRED) / TWELVE
    return mv_decimal_to_ea_pct(mv_dec)


def calculate_spread_bps(current_rate_ea_pct: float, target_rate_ea_pct: float) -> float:
    """Calcula el spread entre tasa actual y tasa objetivo en puntos básicos (1% = 100 bps)."""
    diff = Decimal(str(current_rate_ea_pct)) - Decimal(str(target_rate_ea_pct))
    return _to_float(diff * HUNDRED, decimals=2)


def calculate_french_payment(
    principal_cop: Decimal,
    rate_mv_decimal: Decimal,
    months: int,
) -> Decimal:
    """Calcula la cuota fija mensual (capital + intereses) bajo amortización francesa."""
    if principal_cop <= ZERO:
        raise ValueError("El capital debe ser mayor a cero.")
    if months < 1:
        raise ValueError("El plazo debe ser al menos 1 mes.")
    if rate_mv_decimal < ZERO:
        raise ValueError("La tasa mensual no puede ser negativa.")

    if rate_mv_decimal == ZERO:
        return _q2(principal_cop / Decimal(months))

    growth = (ONE + rate_mv_decimal) ** months
    raw_payment = principal_cop * (rate_mv_decimal * growth) / (growth - ONE)
    return _q2(raw_payment)


def build_fixed_term_schedule(
    principal_cop: Decimal,
    rate_mv_decimal: Decimal,
    months: int,
    monthly_insurance_cop: Decimal = ZERO,
) -> list[AmortizationRow]:
    """Construye la tabla de amortización francesa a plazo fijo ajustando el residuo final."""
    fixed_payment = calculate_french_payment(principal_cop, rate_mv_decimal, months)
    balance = _q2(principal_cop)
    insurance = _q2(monthly_insurance_cop)
    rows: list[AmortizationRow] = []

    for month in range(1, months + 1):
        interest = _q2(balance * rate_mv_decimal)
        if month == months:
            principal_paid = balance
            fin_payment = _q2(principal_paid + interest)
            ending_balance = ZERO
        else:
            fin_payment = fixed_payment
            principal_paid = _q2(fin_payment - interest)
            if principal_paid >= balance:
                principal_paid = balance
                fin_payment = _q2(principal_paid + interest)
                ending_balance = ZERO
            else:
                ending_balance = _q2(balance - principal_paid)

        total_payment = _q2(fin_payment + insurance)
        rows.append(
            AmortizationRow(
                month=month,
                beginning_balance_cop=float(balance),
                financial_payment_cop=float(fin_payment),
                insurance_cop=float(insurance),
                total_payment_cop=float(total_payment),
                interest_cop=float(interest),
                principal_cop=float(principal_paid),
                ending_balance_cop=float(ending_balance),
            )
        )
        balance = ending_balance
        if balance == ZERO:
            break

    return rows


def build_fixed_payment_schedule(
    principal_cop: Decimal,
    rate_mv_decimal: Decimal,
    target_total_monthly_payment_cop: Decimal,
    monthly_insurance_cop: Decimal = ZERO,
    max_months: int = 600,
) -> tuple[bool, str | None, list[AmortizationRow]]:
    """Construye tabla manteniendo la cuota total mensual objetivo para reducir el plazo."""
    balance = _q2(principal_cop)
    insurance = _q2(monthly_insurance_cop)
    available_fin_payment = _q2(target_total_monthly_payment_cop - insurance)

    if available_fin_payment <= ZERO:
        return (
            False,
            "El seguro mensual del banco destino consume o supera la cuota actual.",
            [],
        )

    first_month_interest = _q2(balance * rate_mv_decimal)
    if available_fin_payment <= first_month_interest:
        return (
            False,
            "La cuota actual no alcanza a cubrir los intereses mensuales de la nueva tasa.",
            [],
        )

    rows: list[AmortizationRow] = []
    for month in range(1, max_months + 1):
        interest = _q2(balance * rate_mv_decimal)
        full_payoff = _q2(balance + interest)

        if full_payoff <= available_fin_payment:
            principal_paid = balance
            fin_payment = full_payoff
            ending_balance = ZERO
        else:
            fin_payment = available_fin_payment
            principal_paid = _q2(fin_payment - interest)
            ending_balance = _q2(balance - principal_paid)

        total_payment = _q2(fin_payment + insurance)
        rows.append(
            AmortizationRow(
                month=month,
                beginning_balance_cop=float(balance),
                financial_payment_cop=float(fin_payment),
                insurance_cop=float(insurance),
                total_payment_cop=float(total_payment),
                interest_cop=float(interest),
                principal_cop=float(principal_paid),
                ending_balance_cop=float(ending_balance),
            )
        )
        balance = ending_balance
        if balance == ZERO:
            return True, None, rows

    return (
        False,
        f"El crédito excede el límite de {max_months} meses bajo la cuota objetivo.",
        [],
    )


def calculate_cashflow_savings_npv(
    baseline_payments: list[Decimal],
    target_payments: list[Decimal],
    discount_rate_mv_decimal: Decimal,
    transfer_costs_cop: Decimal,
) -> Decimal:
    """Calcula el Valor Presente Neto (VPN) de la diferencia mensual de flujos de caja.

    VPN = -CostosTraslado + sum_{t=1..T} ((Pago_A[t] - Pago_Nuevo[t]) / (1 + i_desc)^t)
    """
    horizon = max(len(baseline_payments), len(target_payments))
    npv = -transfer_costs_cop

    for idx in range(horizon):
        month = idx + 1
        p_base = baseline_payments[idx] if idx < len(baseline_payments) else ZERO
        p_target = target_payments[idx] if idx < len(target_payments) else ZERO
        monthly_delta = p_base - p_target
        if discount_rate_mv_decimal == ZERO:
            npv += monthly_delta
        else:
            discount_factor = (ONE + discount_rate_mv_decimal) ** month
            npv += monthly_delta / discount_factor

    return _q2(npv)


def calculate_break_even_month(
    baseline_payments: list[Decimal],
    target_payments: list[Decimal],
    transfer_costs_cop: Decimal,
) -> int | None:
    """Determina en qué mes el ahorro acumulado iguala o supera los costos de traslado."""
    horizon = max(len(baseline_payments), len(target_payments))
    cumulative = ZERO

    if transfer_costs_cop == ZERO:
        total_delta = sum(
            (baseline_payments[i] if i < len(baseline_payments) else ZERO)
            - (target_payments[i] if i < len(target_payments) else ZERO)
            for i in range(horizon)
        )
        return 0 if total_delta > ZERO else None

    for idx in range(horizon):
        p_base = baseline_payments[idx] if idx < len(baseline_payments) else ZERO
        p_target = target_payments[idx] if idx < len(target_payments) else ZERO
        cumulative += p_base - p_target
        if cumulative >= transfer_costs_cop:
            return idx + 1

    return None


def _summarize_scenario(
    scenario_id: Literal["A", "B", "C"],
    label: str,
    rate_ea_pct: float,
    rate_mv_decimal: Decimal,
    schedule: list[AmortizationRow],
    monthly_insurance_cop: Decimal,
    include_schedules: bool,
) -> ScenarioMetrics:
    total_interest = _q2(sum((Decimal(str(r.interest_cop)) for r in schedule), ZERO))
    total_insurance = _q2(sum((Decimal(str(r.insurance_cop)) for r in schedule), ZERO))
    total_paid = _q2(sum((Decimal(str(r.total_payment_cop)) for r in schedule), ZERO))

    first = schedule[0]
    last = schedule[-1]

    return ScenarioMetrics(
        scenario_id=scenario_id,
        label=label,
        viable=True,
        rate_ea_pct=_to_float(Decimal(str(rate_ea_pct)), decimals=4),
        rate_mv_pct=_to_float(rate_mv_decimal * HUNDRED, decimals=4),
        term_months=len(schedule),
        monthly_financial_payment_cop=first.financial_payment_cop,
        monthly_insurance_cop=float(_q2(monthly_insurance_cop)),
        monthly_total_payment_cop=first.total_payment_cop,
        final_month_total_payment_cop=last.total_payment_cop,
        total_interest_cop=float(total_interest),
        total_insurance_cop=float(total_insurance),
        total_paid_cop=float(total_paid),
        schedule=schedule if include_schedules else [],
    )


def _compare_against_baseline(
    baseline_metrics: ScenarioMetrics,
    baseline_schedule: list[AmortizationRow],
    candidate_metrics: ScenarioMetrics,
    candidate_schedule: list[AmortizationRow],
    transfer_costs_cop: Decimal,
    discount_rate_mv_decimal: Decimal,
) -> ScenarioComparison:
    if not candidate_metrics.viable or not candidate_schedule:
        return ScenarioComparison(
            monthly_payment_reduction_cop=0.0,
            months_saved=0,
            gross_interest_savings_cop=0.0,
            insurance_delta_savings_cop=0.0,
            gross_total_savings_cop=0.0,
            transfer_costs_cop=float(_q2(transfer_costs_cop)),
            net_savings_cop=float(-_q2(transfer_costs_cop)),
            npv_savings_cop=float(-_q2(transfer_costs_cop)),
            break_even_month=None,
            is_financially_beneficial=False,
        )

    base_payments = [Decimal(str(r.total_payment_cop)) for r in baseline_schedule]
    cand_payments = [Decimal(str(r.total_payment_cop)) for r in candidate_schedule]

    monthly_reduction = _q2(
        Decimal(str(baseline_metrics.monthly_total_payment_cop))
        - Decimal(str(candidate_metrics.monthly_total_payment_cop))
    )
    months_saved = baseline_metrics.term_months - candidate_metrics.term_months

    gross_interest_savings = _q2(
        Decimal(str(baseline_metrics.total_interest_cop))
        - Decimal(str(candidate_metrics.total_interest_cop))
    )
    insurance_delta_savings = _q2(
        Decimal(str(baseline_metrics.total_insurance_cop))
        - Decimal(str(candidate_metrics.total_insurance_cop))
    )
    gross_total_savings = _q2(gross_interest_savings + insurance_delta_savings)
    net_savings = _q2(gross_total_savings - transfer_costs_cop)

    npv_savings = calculate_cashflow_savings_npv(
        baseline_payments=base_payments,
        target_payments=cand_payments,
        discount_rate_mv_decimal=discount_rate_mv_decimal,
        transfer_costs_cop=transfer_costs_cop,
    )
    break_even = calculate_break_even_month(
        baseline_payments=base_payments,
        target_payments=cand_payments,
        transfer_costs_cop=transfer_costs_cop,
    )

    is_beneficial = net_savings > ZERO and npv_savings > ZERO

    return ScenarioComparison(
        monthly_payment_reduction_cop=float(monthly_reduction),
        months_saved=months_saved,
        gross_interest_savings_cop=float(gross_interest_savings),
        insurance_delta_savings_cop=float(insurance_delta_savings),
        gross_total_savings_cop=float(gross_total_savings),
        transfer_costs_cop=float(_q2(transfer_costs_cop)),
        net_savings_cop=float(net_savings),
        npv_savings_cop=float(npv_savings),
        break_even_month=break_even,
        is_financially_beneficial=is_beneficial,
    )


def simulate_portfolio_buyout(params: BuyoutSimulationInput) -> BuyoutSimulationResult:
    """Ejecuta la simulación determinista completa: Escenario A vs. B vs. C."""
    principal = _q2(Decimal(str(params.balance_cop)))
    transfer_costs = _q2(Decimal(str(params.transfer_costs_cop)))
    ins_current = _q2(Decimal(str(params.monthly_insurance_current_cop)))
    ins_target = _q2(Decimal(str(params.monthly_insurance_target_cop)))

    mv_current = ea_to_mv_decimal(params.current_rate_ea_pct)
    mv_target = ea_to_mv_decimal(params.target_rate_ea_pct)
    mv_discount = ea_to_mv_decimal(params.discount_rate_ea_pct)

    # Escenario A: Mantener deuda actual
    schedule_a = build_fixed_term_schedule(
        principal_cop=principal,
        rate_mv_decimal=mv_current,
        months=params.remaining_months,
        monthly_insurance_cop=ins_current,
    )
    scenario_a = _summarize_scenario(
        scenario_id="A",
        label="Mantener deuda actual",
        rate_ea_pct=params.current_rate_ea_pct,
        rate_mv_decimal=mv_current,
        schedule=schedule_a,
        monthly_insurance_cop=ins_current,
        include_schedules=params.include_schedules,
    )

    # Escenario B: Compra de cartera manteniendo plazo (baja cuota mensual)
    schedule_b = build_fixed_term_schedule(
        principal_cop=principal,
        rate_mv_decimal=mv_target,
        months=params.remaining_months,
        monthly_insurance_cop=ins_target,
    )
    scenario_b = _summarize_scenario(
        scenario_id="B",
        label="Compra de cartera manteniendo plazo (reduce cuota)",
        rate_ea_pct=params.target_rate_ea_pct,
        rate_mv_decimal=mv_target,
        schedule=schedule_b,
        monthly_insurance_cop=ins_target,
        include_schedules=params.include_schedules,
    )

    # Escenario C: Compra de cartera manteniendo cuota actual (reduce plazo)
    viable_c, reason_c, schedule_c = build_fixed_payment_schedule(
        principal_cop=principal,
        rate_mv_decimal=mv_target,
        target_total_monthly_payment_cop=Decimal(str(scenario_a.monthly_total_payment_cop)),
        monthly_insurance_cop=ins_target,
        max_months=max(params.remaining_months * 2, 600),
    )
    if viable_c and schedule_c:
        scenario_c = _summarize_scenario(
            scenario_id="C",
            label="Compra de cartera manteniendo cuota (reduce plazo)",
            rate_ea_pct=params.target_rate_ea_pct,
            rate_mv_decimal=mv_target,
            schedule=schedule_c,
            monthly_insurance_cop=ins_target,
            include_schedules=params.include_schedules,
        )
    else:
        scenario_c = ScenarioMetrics(
            scenario_id="C",
            label="Compra de cartera manteniendo cuota (reduce plazo)",
            viable=False,
            inviability_reason=reason_c,
            rate_ea_pct=_to_float(Decimal(str(params.target_rate_ea_pct)), decimals=4),
            rate_mv_pct=_to_float(mv_target * HUNDRED, decimals=4),
            term_months=0,
            monthly_financial_payment_cop=0.0,
            monthly_insurance_cop=float(ins_target),
            monthly_total_payment_cop=0.0,
            final_month_total_payment_cop=0.0,
            total_interest_cop=0.0,
            total_insurance_cop=0.0,
            total_paid_cop=0.0,
            schedule=[],
        )

    comp_b = _compare_against_baseline(
        baseline_metrics=scenario_a,
        baseline_schedule=schedule_a,
        candidate_metrics=scenario_b,
        candidate_schedule=schedule_b,
        transfer_costs_cop=transfer_costs,
        discount_rate_mv_decimal=mv_discount,
    )
    comp_c = _compare_against_baseline(
        baseline_metrics=scenario_a,
        baseline_schedule=schedule_a,
        candidate_metrics=scenario_c,
        candidate_schedule=schedule_c,
        transfer_costs_cop=transfer_costs,
        discount_rate_mv_decimal=mv_discount,
    )

    # Recomendación determinista basada en ahorro neto y VPN
    if comp_c.is_financially_beneficial and comp_c.net_savings_cop >= comp_b.net_savings_cop:
        recommended: Literal["A", "B", "C"] = "C"
    elif comp_b.is_financially_beneficial:
        recommended = "B"
    else:
        recommended = "A"

    rate_spread_ea = _to_float(
        Decimal(str(params.current_rate_ea_pct)) - Decimal(str(params.target_rate_ea_pct)),
        decimals=4,
    )

    return BuyoutSimulationResult(
        balance_cop=float(principal),
        remaining_months=params.remaining_months,
        rate_spread_ea_pct=rate_spread_ea,
        rate_spread_bps=calculate_spread_bps(
            params.current_rate_ea_pct,
            params.target_rate_ea_pct,
        ),
        discount_rate_ea_pct=params.discount_rate_ea_pct,
        scenario_a=scenario_a,
        scenario_b=scenario_b,
        scenario_c=scenario_c,
        comparison_b_vs_a=comp_b,
        comparison_c_vs_a=comp_c,
        recommended_scenario=recommended,
    )