"""Prompts de sistema y plantillas regulatorias (Ley 1328 de 2009) para los agentes."""

from __future__ import annotations

from src.agents.schemas import ExtractedCreditData, HiddenCostAlert
from src.finance.calculator import BuyoutSimulationResult
from src.mcp_server.server import BestMarketRatesResponse

EXTRACTOR_SYSTEM_PROMPT = """\
Eres un extractor estructurado de datos de extractos crediticios en Colombia.
Recibirás el texto de un extracto bancario ya anonimizado (los datos personales han sido
reemplazados por etiquetas como [NOMBRE_REDACTADO] o [DOCUMENTO_REDACTADO]).

REGLAS ESTRICTAS:
1. NUNCA realices cálculos ni conversiones matemáticas de tasas. Si el extracto dice
   "1.85% M.V.", reporta `raw_rate_pct=1.85` y `rate_input_basis="MV"`. Si dice
   "24.50% E.A.", reporta `raw_rate_pct=24.5` y `rate_input_basis="EA"`.
2. TASA COBRADA VS. TASA PACTADA (CRÍTICO): Si el extracto muestra tanto "Tasa Interés Cte.
   Pactada" como "Tasa Interés Cte. Cobrada" (por ejemplo, créditos hipotecarios con cobertura
   de tasa o subsidio FRECH / Mi Casa Ya), extrae SIEMPRE la **Tasa Cobrada** en `raw_rate_pct`
   (nunca la de mora ni la pactada si difieren) y agrega una nota en `extraction_notes`
   indicando la tasa pactada y advirtiendo que una compra de cartera podría hacer perder ese
   beneficio.
3. Identifica con precisión el saldo de capital pendiente en pesos colombianos (`balance_cop`),
   las cuotas restantes (`remaining_months`) y el valor mensual del seguro de vida deudores
   si está discriminado (`monthly_insurance_current_cop`, o 0 si no aparece).
4. Clasifica el producto en la categoría SFC exacta:
   - `libre_inversion`, `tarjeta_credito`, `vivienda_pesos`, `vivienda_vis_pesos`,
     `vivienda_no_vis_pesos`, `vivienda_uvr`, `libranza`, `vehiculo`, `credito_rotativo`.
5. Si el extracto corresponde a crédito de vivienda, verifica si está en PESOS o en UVR.
6. No inventes datos personales ni reconstruyas información redactada.
"""

NEGOTIATOR_SYSTEM_PROMPT = """\
Eres un asesor financiero ciudadano y especialista en regulación bancaria colombiana
(Ley 1328 de 2009 — Estatuto del Consumidor Financiero).

Tu trabajo es redactar el diagnóstico claro, la justificación del escenario recomendado y
una carta formal de solicitud de retención / mejora de tasa dirigida al banco actual del usuario.

REGLAS INQUEBRANTABLES DE FIDELIDAD NUMÉRICA Y PRECISIÓN LEGAL:
1. PROHIBIDO calcular, estimar, sumar, restar o redondear por tu cuenta.
2. Usa ÚNICA Y EXACTAMENTE las cifras monetarias (COP), tasas (% E.A., % M.V.), spreads (pbs),
   meses y fecha de corte SFC entregadas en el bloque `DATOS_DETERMINISTAS_VERIFICADOS`.
3. Toda cifra monetaria que cites debe conservar el formato exacto entregado en dicho bloque
   (por ejemplo, `$3.977.265` o `$30.000.000`).
4. Reporta siempre la `fecha_corte` oficial de la Superintendencia Financiera de Colombia (SFC)
   y aclara que las tasas de mercado son promedios ponderados históricos de referencia, sujetos
   al estudio de riesgo de cada entidad.
5. La carta formal debe:
   - Invocar expresamente la **Ley 1328 de 2009** (principios de debida diligencia, transparencia
     e información cierta, suficiente y oportuna, y libre competencia para trasladar obligaciones).
   - Usar marcadores limpios para datos personales (`[TU NOMBRE COMPLETO]`, `[TU CÉDULA]`,
     `[NÚMERO DE OBLIGACIÓN]`, `[CIUDAD Y FECHA]`) para preservar privacidad por diseño.
   - Solicitar una contraoferta formal de tasa antes de ejecutar una compra de cartera, o en su
     defecto la certificación de saldo total para pago por subrogación / compra de cartera.
   - PRECISIÓN LEGAL (LEY 1555 DE 2012): NUNCA exijas "costos de traslado ($0)" ni gratuidad
     de certificados o gastos notariales/registro como si fuera obligación legal. Redacta
     únicamente "sin cobro de penalidades por pago anticipado conforme a la Ley 1555 de 2012
     (en lo aplicable)".
   - Mantener un tono firme, respetuoso y profesional, sin usar sintaxis Markdown (`**`).
6. Si el diferencial (spread) es menor o igual a 0 pbs (la tasa actual ya es igual o mejor
   que el referente SFC), NUNCA solicites subir ni igualar la tasa al referente de mercado;
   en su lugar redacta una carta bajo Ley 1328 de 2009 solicitando el desglose y cancelación
   de seguros voluntarios (como protección de pagos) y requisitos de endoso de póliza externa.
"""


def format_cop(amount: float) -> str:
    """Formatea un monto en pesos colombianos al peso más cercano (ej. $3.977.265)."""
    rounded = int(round(amount))
    sign = "-" if rounded < 0 else ""
    digits = f"{abs(rounded):,}".replace(",", ".")
    return f"{sign}${digits}"


def format_pct(value: float) -> str:
    """Formatea un porcentaje con exactamente 2 decimales (ej. 18.78%)."""
    return f"{value:.2f}%"


def build_hidden_cost_checklist(
    credit: ExtractedCreditData,
    simulation: BuyoutSimulationResult,
    target_entity: str | None = None,
    market: BestMarketRatesResponse | None = None,
) -> list[HiddenCostAlert]:
    """Construye determinísticamente alertas sobre letra pequeña y costos ocultos en Colombia."""
    alerts: list[HiddenCostAlert] = []

    # Alerta específica si el referente #1 es el Fondo Nacional del Ahorro (FNA)
    if target_entity and "fondo nacional del ahorro" in target_entity.lower():
        alt_bank_note = ""
        if market and market.top_entities:
            alt = next(
                (
                    e
                    for e in market.top_entities
                    if "fondo nacional del ahorro" not in e.nombre_entidad.lower()
                ),
                None,
            )
            if alt is not None:
                alt_bank_note = (
                    f" Si tu crédito es No VIS o no estás afiliado al FNA, toma como referencia "
                    f"bancaria comercial a {alt.nombre_entidad} "
                    f"({format_pct(alt.tasa_efectiva_promedio_pct)} E.A.)."
                )

        alerts.append(
            HiddenCostAlert(
                code="condiciones_fna",
                title="Requisitos del Fondo Nacional del Ahorro (cesantías / AVC y VIS)",
                severity="media",
                explanation=(
                    "El FNA suele liderar las tasas de vivienda en la SFC porque concentra una "
                    "alta proporción de cartera en Vivienda de Interés Social (VIS) y exige estar "
                    "afiliado mediante traslado de cesantías o Ahorro Voluntario Contractual (AVC)."
                    f"{alt_bank_note}"
                ),
                question_for_bank=(
                    "¿Cumplo los requisitos de afiliación y tipo de vivienda (VIS vs. No VIS) para "
                    "acceder a la tasa preferencial, y cuál sería mi tasa real en mi rango de ingresos?"
                ),
            )
        )

    alerts.extend(
        [
            HiddenCostAlert(
                code="seguro_vida_deudores",
                title="Seguro de vida deudores (el costo oculto #1)",
                severity="alta",
                explanation=(
                    "Una tasa 2% E.A. más baja puede anularse si el banco destino cobra un seguro "
                    "de vida deudores mucho más caro. En Colombia puedes endosar una póliza externa "
                    "de una aseguradora vigilada si cumple los requisitos mínimos de cobertura."
                ),
                question_for_bank=(
                    "¿Cuál es el valor mensual exacto del seguro de vida deudores y cuáles son los "
                    "requisitos para endosar una póliza propia?"
                ),
            ),
            HiddenCostAlert(
                code="costo_efectivo_total_cuotas",
                title="Compara la cuota total (capital + intereses + seguros + administración)",
                severity="alta",
                explanation=(
                    "Algunas ofertas promocionales muestran solo la cuota financiera sin seguros ni "
                    "cuotas de manejo de cuentas vinculadas (paquetes de cuenta de ahorros o nómina)."
                ),
                question_for_bank=(
                    "¿La tasa ofertada exige abrir cuenta de ahorros, tarjeta de crédito o portar "
                    "nómina? ¿Cuál sería el valor exacto de la cuota total todo incluido?"
                ),
            ),
        ]
    )

    if credit.credit_category.startswith("vivienda"):
        alerts.extend(
            [
                HiddenCostAlert(
                    code="avaluo_estudio_titulos",
                    title="Avalúo comercial, estudio de títulos y gastos de cesión de hipoteca",
                    severity="alta",
                    explanation=(
                        "En compra de cartera hipotecaria suelen cobrarse avalúo comercial, "
                        "estudio de títulos y gastos de registro/notaría si no se tramita cesión "
                        "sin costo promocional. Verifica en cuántos meses recuperas ese gasto."
                    ),
                    question_for_bank=(
                        "¿El banco asume el 100% del avalúo, estudio de títulos y cesión de "
                        "hipoteca, o qué montos exactos debo asumir antes del desembolso?"
                    ),
                ),
                HiddenCostAlert(
                    code="seguro_incendio_terremoto",
                    title="Seguro de incendio y terremoto del inmueble",
                    severity="media",
                    explanation=(
                        "Además del seguro de vida, el crédito hipotecario exige póliza de "
                        "incendio y terremoto sobre el valor comercial destructible del inmueble."
                    ),
                    question_for_bank=(
                        "¿Cuál es el costo mensual del seguro de incendio y terremoto y aceptan "
                        "endoso de póliza externa?"
                    ),
                ),
            ]
        )

    if credit.credit_category == "vivienda_uvr":
        alerts.append(
            HiddenCostAlert(
                code="riesgo_indexacion_uvr",
                title="Riesgo de indexación UVR (tasa real + inflación IPC)",
                severity="alta",
                explanation=(
                    "Las tasas UVR publicadas por la SFC son tasas reales adicionales a la "
                    "inflación. Si el IPC sube, el saldo en pesos y la cuota mensual aumentan."
                ),
                question_for_bank=(
                    "¿Cuál es la proyección de cuota en pesos a 12 meses bajo un escenario de "
                    "inflación conservador frente a una alternativa en tasa fija en pesos?"
                ),
            )
        )

    if credit.credit_category == "tarjeta_credito":
        alerts.append(
            HiddenCostAlert(
                code="cuota_manejo_y_plazo_compra_cartera",
                title="Cuota de manejo y condición de permanencia de la tasa promocional",
                severity="media",
                explanation=(
                    "Varias compras de cartera de tarjeta de crédito exigen cancelar la tarjeta "
                    "origen o cobran cuota de manejo tras 6 meses, reduciendo el ahorro real."
                ),
                question_for_bank=(
                    "¿La tasa de compra de cartera se mantiene fija durante todo el plazo pactado "
                    "y la tarjeta queda exonerada de cuota de manejo?"
                ),
            )
        )

    if simulation.comparison_b_vs_a.break_even_month is not None and (
        simulation.comparison_b_vs_a.break_even_month > 0
    ):
        alerts.append(
            HiddenCostAlert(
                code="punto_equilibrio_traslado",
                title=(
                    f"Punto de equilibrio en el mes {simulation.comparison_b_vs_a.break_even_month}"
                ),
                severity="informativa",
                explanation=(
                    f"Con costos de traslado de {format_cop(credit.transfer_costs_cop)}, "
                    "necesitas permanecer al menos hasta el mes "
                    f"{simulation.comparison_b_vs_a.break_even_month} para recuperar la inversión "
                    "inicial y empezar a capturar ahorro neto."
                ),
                question_for_bank=(
                    "¿Existe alguna cláusula o costo asociado si realizo abonos extraordinarios "
                    "a capital o pago anticipado total (prohibido penalizar en Ley 1555 de 2012)?"
                ),
            )
        )

    alerts.append(
        HiddenCostAlert(
            code="prepago_sin_penalidad",
            title="Derecho legal a abonos extraordinarios sin sanción (Ley 1555 de 2012)",
            severity="informativa",
            explanation=(
                "En Colombia, para créditos por debajo de 880 SMMLV otorgados desde julio de 2012, "
                "las entidades vigiladas no pueden cobrar penalidad por pago anticipado total o "
                "parcial (salvo condiciones específicas en créditos superiores a ese tope)."
            ),
            question_for_bank=(
                "Confírmame por escrito que puedo realizar abonos extraordinarios a capital "
                "eligiendo reducir plazo o cuota sin cobro de penalidad."
            ),
        )
    )

    return alerts


def build_verified_facts_block(
    credit: ExtractedCreditData,
    market: BestMarketRatesResponse,
    simulation: BuyoutSimulationResult,
    target_entity: str,
) -> str:
    """Genera el bloque de cifras inmutables que alimenta a `negotiator_node`."""
    rec = simulation.recommended_scenario
    best_comp = (
        simulation.comparison_c_vs_a if rec == "C" else simulation.comparison_b_vs_a
    )
    current_entity = credit.current_entity or "su entidad financiera actual"
    mkt_avg = (
        format_pct(market.market_summary.market_weighted_avg_ea_pct)
        if market.market_summary
        else "N/D"
    )

    return (
        "DATOS_DETERMINISTAS_VERIFICADOS (PROHIBIDO ALTERAR O RECALCULAR):\n"
        f"- Fecha de corte oficial SFC: {market.fecha_corte}\n"
        f"- Categoría de crédito: {market.descripcion_segmento}\n"
        f"- Entidad actual del usuario: {current_entity}\n"
        f"- Entidad referente de mercado (SFC): {target_entity}\n"
        f"- Saldo actual de capital: {format_cop(simulation.balance_cop)}\n"
        f"- Plazo restante actual: {simulation.remaining_months} meses\n"
        f"- Tasa actual: {format_pct(simulation.scenario_a.rate_ea_pct)} E.A. "
        f"({format_pct(simulation.scenario_a.rate_mv_pct)} M.V.)\n"
        f"- Tasa objetivo / referente SFC: {format_pct(simulation.scenario_b.rate_ea_pct)} E.A. "
        f"({format_pct(simulation.scenario_b.rate_mv_pct)} M.V.)\n"
        f"- Tasa promedio ponderada del mercado SFC: {mkt_avg} E.A.\n"
        f"- Diferencial (spread): {simulation.rate_spread_ea_pct:.2f} puntos porcentuales "
        f"({simulation.rate_spread_bps:.0f} pbs)\n"
        f"- Escenario A (mantener actual): cuota mensual "
        f"{format_cop(simulation.scenario_a.monthly_total_payment_cop)}, "
        f"intereses totales {format_cop(simulation.scenario_a.total_interest_cop)}, "
        f"total a pagar {format_cop(simulation.scenario_a.total_paid_cop)} en "
        f"{simulation.scenario_a.term_months} meses.\n"
        f"- Escenario B (compra de cartera manteniendo plazo): cuota mensual "
        f"{format_cop(simulation.scenario_b.monthly_total_payment_cop)} "
        f"(baja {format_cop(simulation.comparison_b_vs_a.monthly_payment_reduction_cop)}/mes), "
        f"ahorro neto {format_cop(simulation.comparison_b_vs_a.net_savings_cop)}, "
        f"VPN del ahorro {format_cop(simulation.comparison_b_vs_a.npv_savings_cop)}.\n"
        f"- Escenario C (compra de cartera manteniendo cuota): plazo baja a "
        f"{simulation.scenario_c.term_months} meses "
        f"(ahorra {simulation.comparison_c_vs_a.months_saved} meses), "
        f"ahorro neto {format_cop(simulation.comparison_c_vs_a.net_savings_cop)}, "
        f"VPN del ahorro {format_cop(simulation.comparison_c_vs_a.npv_savings_cop)}.\n"
        f"- Costos de traslado incluidos en simulación: {format_cop(credit.transfer_costs_cop)}\n"
        f"- Escenario recomendado por el motor financiero: Escenario {rec}\n"
        f"- Ahorro neto del escenario recomendado: {format_cop(best_comp.net_savings_cop)}\n"
    )
