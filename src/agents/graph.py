"""Grafo multi-agente en LangGraph (4 nodos) para el Radar de Compra de Cartera.

Flujo estricto:
    START -> extractor_node -> market_analyst_node (MCP) -> financial_simulator_node
          -> negotiator_node -> END
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import re
from pathlib import Path
from typing import Any

from fastmcp import Client
from langgraph.graph import END, START, StateGraph

from src.agents.pii_redactor import extract_redacted_text_from_pdf_bytes, redact_pii_in_memory
from src.agents.prompts import (
    EXTRACTOR_SYSTEM_PROMPT,
    NEGOTIATOR_SYSTEM_PROMPT,
    build_hidden_cost_checklist,
    build_verified_facts_block,
    format_cop,
    format_pct,
)
from src.agents.schemas import (
    ExtractedCreditData,
    ManualCreditInput,
    NegotiationPackage,
    NegotiatorNarrativeDraft,
    RadarAgentState,
    RadarPipelineOutput,
    RawStatementExtractionDraft,
    RetentionLetter,
    ShareableSavingsCard,
)
from src.finance.calculator import (
    BuyoutSimulationInput,
    BuyoutSimulationResult,
    mv_decimal_to_ea_pct,
    namv_to_ea_pct,
    simulate_portfolio_buyout as compute_buyout_deterministic,
)
from src.mcp_server.server import (
    SFC_OFFICIAL_DISCLAIMER,
    BestMarketRatesResponse,
    CreditCategory,
    EntityRateHistoryResponse,
    mcp,
)


def _run_coro_sync(coro: Any) -> Any:
    """Ejecuta una corrutina aunque ya exista un event loop activo (p. ej. FastAPI)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _extract_mcp_payload(result: Any) -> dict[str, Any]:
    """Decodifica el diccionario JSON devuelto por `fastmcp.Client.call_tool`."""
    if hasattr(result, "data") and isinstance(result.data, dict):
        return result.data
    if hasattr(result, "structured_content") and isinstance(result.structured_content, dict):
        return result.structured_content
    content = result.content if hasattr(result, "content") else result
    if isinstance(content, list) and content:
        text = getattr(content[0], "text", None)
        if isinstance(text, str):
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
    raise RuntimeError(f"No se pudo decodificar la respuesta MCP: {result!r}")


async def _call_mcp_tool_async(
    tool_name: str,
    arguments: dict[str, Any],
    db_path: str | None = None,
) -> dict[str, Any]:
    previous_env = os.environ.get("RADAR_DB_PATH")
    if db_path:
        os.environ["RADAR_DB_PATH"] = db_path
    try:
        async with Client(mcp) as client:
            raw_res = await client.call_tool(tool_name, arguments)
            return _extract_mcp_payload(raw_res)
    finally:
        if db_path:
            if previous_env is None:
                os.environ.pop("RADAR_DB_PATH", None)
            else:
                os.environ["RADAR_DB_PATH"] = previous_env


def _normalize_rate_to_ea_pct(rate_value: float, basis: str) -> float:
    """Convierte determinísticamente la tasa a E.A. (%) usando `src/finance/calculator.py`."""
    if basis == "EA":
        return round(rate_value, 4)
    if basis == "MV":
        return round(mv_decimal_to_ea_pct(rate_value / 100.0), 4)
    if basis == "NAMV":
        return round(namv_to_ea_pct(rate_value), 4)
    raise ValueError(f"Base de tasa no soportada: {basis}")


def _parse_colombian_number(raw: str) -> float:
    """Convierte montos escritos en formato colombiano (`30.000.000,50`) o anglosajón (`92,052,974.18`)."""
    cleaned = raw.strip().replace(" ", "")
    if "." in cleaned and "," in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif cleaned.count(".") > 1:
        cleaned = cleaned.replace(".", "")
    elif cleaned.count(",") > 1:
        cleaned = cleaned.replace(",", "")
    elif "." in cleaned:
        parts = cleaned.split(".")
        if len(parts[-1]) == 3 and len(parts[0]) <= 3:
            cleaned = "".join(parts)
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts[-1]) == 3 and len(parts[0]) <= 3:
            cleaned = "".join(parts)
        else:
            cleaned = cleaned.replace(",", ".")
    return float(cleaned)


def _normalize_ocr_glyphs(text: str) -> str:
    """Normaliza caracteres Unicode que algunos PDFs bancarios usan (ej. Ε.Α griego -> E.A)."""
    return (
        text.replace("\u0395", "E")
        .replace("\u0391", "A")
        .replace("\u039d", "N")
        .replace("\u0399", "I")
        .replace("\u03a4", "T")
        .replace("\xa0", " ")
    )


def _split_primary_statement_section(text: str) -> tuple[str, int]:
    """Si un PDF agrupa múltiples extractos (p. ej. H.01 y H.02), aísla el primero."""
    markers = list(
        re.finditer(
            r"(?:^|\n)\s*VIGILADO\s+SUPERINTENDENCIA\s+FINANCIERA\b|"
            r"(?:^|\n)\s*H\.0[2-9]\b",
            text,
            re.IGNORECASE,
        )
    )
    distinct_starts: list[int] = []
    for m in markers:
        pos = m.start()
        if pos > 600 and (not distinct_starts or pos - distinct_starts[-1] > 300):
            distinct_starts.append(pos)

    if distinct_starts:
        return text[: distinct_starts[0]], len(distinct_starts) + 1
    return text, 1


def _extract_balance_cop(section: str) -> float | None:
    """Extrae el saldo actual soportando formatos en línea y tablas verticales (Davivienda)."""
    inline_patterns = (
        r"(?:saldo\s+(?:de\s+capital|total|actual|insoluto|pendiente)|capital\s+pendiente|"
        r"deuda\s+total)\s*[:\|\-]?\s*(?:cop|\$)?\s*([\d.,]+)",
        r"saldo\s+a\s*:[^\n\$]{0,30}\$\s*([\d.,]+)",
    )
    for pat in inline_patterns:
        match = re.search(pat, section, re.IGNORECASE)
        if match:
            val = _parse_colombian_number(match.group(1))
            if val > 0:
                return val

    block_match = re.search(
        r"nuevo\s+saldo\s+de\s+su\s+cr[eé]dito(?P<block>.*?)(?:\bnotas\s*:|\Z)",
        section,
        re.IGNORECASE | re.DOTALL,
    )
    if block_match:
        block = block_match.group("block")
        money_tokens = re.findall(
            r"\$\s*([\d]{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
            block,
        )
        parsed_values = [_parse_colombian_number(tok) for tok in money_tokens]
        positive_values = [v for v in parsed_values if v > 0]
        if positive_values:
            return positive_values[-1]

    fallback_match = re.search(
        r"saldo\s+anterior\s*:[^\n\$]{0,40}\$\s*([\d.,]+)",
        section,
        re.IGNORECASE,
    )
    if fallback_match:
        val = _parse_colombian_number(fallback_match.group(1))
        if val > 0:
            return val

    return None


def _extract_rate_and_basis(section: str) -> tuple[float, str, list[str]] | None:
    """Extrae la tasa vigente (priorizando tasa cobrada sobre pactada) y su periodicidad."""
    notes: list[str] = []

    def _norm_basis(raw_basis: str | None) -> str:
        if not raw_basis:
            return "EA"
        cleaned = re.sub(r"[^A-Z]", "", raw_basis.upper())
        if cleaned in {"MV", "MENSUALVENCIDA", "MENSUALVENCIDO", "MESVENCIDO"}:
            return "MV"
        if cleaned in {"NAMV", "NOMINALANUALMESVENCIDO"}:
            return "NAMV"
        return "EA"

    unit_pat = (
        r"(e\.?\s*a\.?|efectiv[ao]\s+anual|m\.?\s*v\.?|mes\s+vencido|"
        r"n\.?\s*a\.?\s*m\.?\s*v\.?)?"
    )

    cobrada = re.search(
        r"tasa\s+inter[eé]s\s+cte\.?\s*cobrada(?:\s+periodo)?\s*[:\-]?\s*"
        r"(\d{1,2}(?:[.,]\d{1,4})?)\s*%?\s*" + unit_pat,
        section,
        re.IGNORECASE,
    )
    pactada = re.search(
        r"tasa\s+inter[eé]s\s+cte\.?\s*pactada\s*[:\-]?\s*"
        r"(\d{1,2}(?:[.,]\d{1,4})?)\s*%?\s*" + unit_pat,
        section,
        re.IGNORECASE,
    )

    if cobrada:
        val = float(cobrada.group(1).replace(",", "."))
        basis = _norm_basis(cobrada.group(2))
        if pactada:
            pactada_val = float(pactada.group(1).replace(",", "."))
            if abs(pactada_val - val) >= 0.5:
                notes.append(
                    f"Se detectó tasa cobrada ({val:.2f}% E.A.) distinta de la tasa pactada "
                    f"({pactada_val:.2f}% E.A.), lo que sugiere una cobertura/subsidio de tasa "
                    "activo. Verifica antes de hacer compra de cartera si perderías ese beneficio."
                )
        return val, basis, notes

    if pactada:
        val = float(pactada.group(1).replace(",", "."))
        return val, _norm_basis(pactada.group(2)), notes

    generic = re.search(
        r"tasa(?:\s+de\s+inter[eé]s|\s+efectiva|\s+vigente|\s+actual|"
        r"\s+inter[eé]s\s+cte\.?(?:\s+inicial)?(?:\s+cobrada)?)?\s*[:\-]?\s*"
        r"(\d{1,2}(?:[.,]\d{1,4})?)\s*(?:%|\s+efectiv[ao]\s+anual)\s*" + unit_pat,
        section,
        re.IGNORECASE,
    )
    if generic:
        snippet = generic.group(0).lower()
        if "mora" not in snippet and "seguro" not in snippet:
            val = float(generic.group(1).replace(",", "."))
            basis_token = generic.group(2) or ("EA" if "efectiv" in snippet else None)
            return val, _norm_basis(basis_token), notes

    for m in re.finditer(
        r"(\d{1,2}(?:[.,]\d{1,4})?)\s*(?:%\s*(e\.?\s*a\.?|m\.?\s*v\.?|n\.?\s*a\.?\s*m\.?\s*v\.?)|"
        r"(efectiv[ao]\s+anual))",
        section,
        re.IGNORECASE,
    ):
        context_before = section[max(0, m.start() - 45) : m.start()].lower()
        if "mora" in context_before:
            continue
        val = float(m.group(1).replace(",", "."))
        basis = _norm_basis(m.group(2) or m.group(3))
        return val, basis, notes

    return None


def _extract_remaining_months(section: str) -> tuple[int, bool]:
    """Extrae cuotas/meses pendientes soportando etiquetas en línea y multilínea."""
    patterns = (
        r"(?:no\.?\s*cuotas\s+pdtes\.?\s*(?:pago\s+total)?)\s*[:\|\-]?\s*(\d{1,3})",
        r"(?:plazo\s+restante|cuotas\s+(?:restantes|pendientes|por\s+pagar)|meses\s+restantes)"
        r"\s*[:\|\-]?\s*(\d{1,3})",
        r"(\d{1,3})\s*(?:cuotas|meses)\s+(?:restantes|pendientes)",
    )
    for pat in patterns:
        match = re.search(pat, section, re.IGNORECASE)
        if match:
            months = int(match.group(1))
            if 1 <= months <= 480:
                return months, True
    return 36, False


def _extract_monthly_insurance(section: str) -> float:
    """Extrae el valor mensual del seguro de vida deudores si figura en el periodo."""
    match = re.search(
        r"(?:seguro\s+de\s+vida(?:\s+(?:deudores|e\s+itp))?)\s*[:\|\-]?\s*(?:cop|\$)?\s*"
        r"([\d]{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
        section,
        re.IGNORECASE,
    )
    if match:
        val = _parse_colombian_number(match.group(1))
        if val >= 1000:
            return val
    return 0.0


def _deterministic_extract_from_statement(redacted_text: str) -> RawStatementExtractionDraft:
    """Extractor determinista robusto para extractos colombianos cuando no hay LLM configurado."""
    normalized = _normalize_ocr_glyphs(redacted_text)
    section, obligations_detected = _split_primary_statement_section(normalized)
    lowered = section.lower()

    category: CreditCategory = "libre_inversion"
    if "tarjeta de cr" in lowered or "cupo total" in lowered:
        category = "tarjeta_credito"
    elif "hipotec" in lowered or "vivienda" in lowered or "leasing habitacional" in lowered:
        if "cuota fija $" in lowered or "pesos" in lowered:
            if "no vis" in lowered:
                category = "vivienda_no_vis_pesos"
            elif re.search(r"\bvis\b", lowered):
                category = "vivienda_vis_pesos"
            else:
                category = "vivienda_pesos"
        elif "uvr" in lowered:
            category = "vivienda_uvr"
        else:
            category = "vivienda_pesos"
    elif "libranza" in lowered:
        category = "libranza"
    elif "vehículo" in lowered or "vehiculo" in lowered:
        category = "vehiculo"
    elif "rotativo" in lowered:
        category = "credito_rotativo"

    balance_cop = _extract_balance_cop(section)
    if balance_cop is None:
        raise ValueError(
            "No se pudo identificar el saldo de capital en el extracto sin LLM. "
            "Ingresa los datos manualmente o configura GOOGLE_API_KEY."
        )

    rate_info = _extract_rate_and_basis(section)
    if rate_info is None:
        raise ValueError(
            "No se pudo identificar la tasa de interés en el extracto sin LLM. "
            "Ingresa los datos manualmente o configura GOOGLE_API_KEY."
        )
    raw_rate_pct, basis, rate_notes = rate_info

    remaining_months, found_term = _extract_remaining_months(section)
    insurance_cop = _extract_monthly_insurance(section)

    known_entities = (
        "Bancolombia",
        "Banco Davivienda",
        "Davivienda",
        "Banco de Bogotá",
        "Banco de Occidente",
        "BBVA Colombia",
        "BBVA",
        "AV Villas",
        "Banco Popular",
        "Scotiabank Colpatria",
        "Banco Caja Social",
        "Bancoomeva",
        "Banco Falabella",
        "Banco Pichincha",
        "Fondo Nacional del Ahorro",
        "Banco Agrario",
        "Banagrario",
        "Itaú",
        "Lulo Bank",
        "Nu Colombia",
    )
    detected_entity: str | None = None
    for ent in known_entities:
        if ent.lower() in lowered:
            detected_entity = "Banco Davivienda" if ent == "Davivienda" else ent
            break

    notes = [
        "Extracción ejecutada por parser determinista sobre extracto redactado en memoria.",
        *rate_notes,
    ]
    if obligations_detected > 1:
        notes.append(
            f"Se detectaron {obligations_detected} créditos dentro del mismo archivo; "
            "se analizó automáticamente la primera obligación. Para evaluar las demás, "
            "usa el formulario manual o pega solo la página del crédito adicional."
        )
    if not found_term:
        notes.append("No se detectó plazo restante explícito; se asumieron 36 meses por defecto.")

    return RawStatementExtractionDraft(
        credit_category=category,
        balance_cop=balance_cop,
        raw_rate_pct=raw_rate_pct,
        rate_input_basis=basis,  # type: ignore[arg-type]
        remaining_months=remaining_months,
        current_entity=detected_entity,
        monthly_insurance_current_cop=insurance_cop,
        extraction_notes=notes,
    )


def _build_deterministic_negotiation_draft(
    credit: ExtractedCreditData,
    market: BestMarketRatesResponse,
    simulation: BuyoutSimulationResult,
    target_entity: str,
) -> NegotiatorNarrativeDraft:
    rec = simulation.recommended_scenario
    current_entity = (
        credit.current_entity.strip() if credit.current_entity else "[NOMBRE DE TU ENTIDAD ACTUAL]"
    )
    a = simulation.scenario_a
    b = simulation.scenario_b
    c = simulation.scenario_c
    cb = simulation.comparison_b_vs_a
    cc = simulation.comparison_c_vs_a

    if rec == "A":
        diagnosis = (
            f"Con base en el corte oficial de la SFC ({market.fecha_corte}), tu tasa actual de "
            f"{format_pct(a.rate_ea_pct)} E.A. frente a la tasa referente de "
            f"{format_pct(b.rate_ea_pct)} E.A. ({target_entity}) no genera un ahorro neto positivo "
            f"tras descontar costos de traslado ({format_cop(credit.transfer_costs_cop)}) y "
            f"seguros. En Escenario B el resultado neto sería {format_cop(cb.net_savings_cop)}."
        )
        rationale = (
            "Se recomienda el Escenario A (mantener el crédito actual) porque el diferencial de "
            f"{simulation.rate_spread_bps:.0f} pbs no compensa los costos totales de traslado. "
            "Aun así, puedes usar estos datos oficiales para solicitar una revisión preventiva de tasa."
        )
    elif rec == "C":
        diagnosis = (
            f"Con tu tasa actual de {format_pct(a.rate_ea_pct)} E.A. sobre un saldo de "
            f"{format_cop(simulation.balance_cop)} a {simulation.remaining_months} meses, estás "
            f"asumiendo un sobrecosto de {simulation.rate_spread_bps:.0f} pbs frente a la tasa "
            f"referente reportada ante la SFC por {target_entity} "
            f"({format_pct(b.rate_ea_pct)} E.A., corte {market.fecha_corte}). "
            f"Con el Escenario C puedes ahorrar {format_cop(cc.net_savings_cop)} netos y "
            f"terminar tu deuda {cc.months_saved} meses antes."
        )
        rationale = (
            f"El Escenario C es la opción más rentable porque mantiene tu cuota mensual actual de "
            f"{format_cop(a.monthly_total_payment_cop)}, reduce el plazo de {a.term_months} a "
            f"{c.term_months} meses y genera un ahorro neto de {format_cop(cc.net_savings_cop)} "
            f"(VPN de {format_cop(cc.npv_savings_cop)}), superando al Escenario B "
            f"(ahorro neto de {format_cop(cb.net_savings_cop)} con rebaja de cuota de "
            f"{format_cop(cb.monthly_payment_reduction_cop)}/mes)."
        )
    else:
        diagnosis = (
            f"Frente a la tasa referente de {format_pct(b.rate_ea_pct)} E.A. reportada por "
            f"{target_entity} ante la SFC (corte {market.fecha_corte}), tu crédito actual al "
            f"{format_pct(a.rate_ea_pct)} E.A. tiene un margen de mejora de "
            f"{simulation.rate_spread_bps:.0f} pbs. El Escenario B genera un ahorro neto de "
            f"{format_cop(cb.net_savings_cop)} y baja tu cuota mensual en "
            f"{format_cop(cb.monthly_payment_reduction_cop)}."
        )
        rationale = (
            f"El Escenario B es el más conveniente: mantiene tus {b.term_months} meses restantes, "
            f"reduce la cuota mensual de {format_cop(a.monthly_total_payment_cop)} a "
            f"{format_cop(b.monthly_total_payment_cop)} y entrega un VPN positivo de "
            f"{format_cop(cb.npv_savings_cop)}."
        )

    if simulation.rate_spread_bps <= 0:
        subject = (
            f"Solicitud de optimización de seguros y endoso de pólizas — Referencia SFC ({market.fecha_corte})"
        )
        letter_body = f"""\
[CIUDAD Y FECHA]

Señores:
{current_entity}
Área de Atención al Consumidor Financiero / Gerencia de Cartera

Asunto: {subject}

Respetados señores,

En mi calidad de titular de la obligación [NÚMERO DE OBLIGACIÓN] (saldo aproximado de capital de {format_cop(simulation.balance_cop)}, plazo restante de {simulation.remaining_months} meses y tasa vigente de {format_pct(a.rate_ea_pct)} E.A.), presento respetuosamente esta solicitud formal amparado en los principios de debida diligencia, transparencia e información cierta, suficiente y oportuna consagrados en la Ley 1328 de 2009 (Régimen de Protección al Consumidor Financiero).

Tras revisar los reportes oficiales de tasas de colocación publicados por la Superintendencia Financiera de Colombia (SFC) con fecha de corte {market.fecha_corte} para el segmento de {market.descripcion_segmento} (donde entidades referentes como {target_entity} reportan promedios ponderados de {format_pct(b.rate_ea_pct)} E.A., es decir, {abs(simulation.rate_spread_bps):.0f} puntos básicos por encima de mi tasa actual), confirmo mi interés en mantener mi crédito en {current_entity} y optimizar los costos asociados a mi cuota mensual.

Por lo anterior, solicito respetuosamente que en un plazo no mayor a diez (10) días hábiles me informen por escrito:

1. El desglose completo de todos los cargos y seguros incluidos en mi cuota mensual, identificando expresamente cuáles son obligatorios y cuáles son voluntarios (como seguros de protección de pagos o asistencias), junto con el procedimiento inmediato para cancelar cualquier seguro voluntario no exigido contractualmente.
2. Los requisitos y condiciones mínimas de cobertura para ejercer mi derecho de endoso de póliza externa de seguro de vida deudores (y de incendio y terremoto si aplica) expedida por una aseguradora vigilada por la SFC.
3. Confirmación del canal y procedimiento para realizar abonos extraordinarios a capital (eligiendo reducir plazo o cuota) sin cobro de penalidad conforme a la Ley 1555 de 2012 (en lo aplicable).

(Nota: Las tasas SFC aquí citadas corresponden a promedios ponderados históricos de referencia con corte {market.fecha_corte}).

Agradezco su pronta gestión y respuesta al correo electrónico [TU CORREO ELECTRÓNICO].

Atentamente,

[TU NOMBRE COMPLETO]
C.C. [TU CÉDULA]
Teléfono: [TU TELÉFONO]
"""
    else:
        subject = (
            f"Solicitud de revisión de tasa / retención de cartera — Referencia SFC ({market.fecha_corte})"
        )
        letter_body = f"""\
[CIUDAD Y FECHA]

Señores:
{current_entity}
Área de Retención / Gerencia de Cartera / Atención al Consumidor Financiero

Asunto: {subject}

Respetados señores,

En mi calidad de titular de la obligación [NÚMERO DE OBLIGACIÓN] (saldo aproximado de capital de {format_cop(simulation.balance_cop)}, plazo restante de {simulation.remaining_months} meses y tasa vigente de {format_pct(a.rate_ea_pct)} E.A.), presento respetuosamente esta solicitud formal de mejora de tasa de interés, amparado en los principios de debida diligencia, transparencia e información cierta, suficiente y oportuna consagrados en la Ley 1328 de 2009 (Régimen de Protección al Consumidor Financiero).

De acuerdo con los reportes oficiales de tasas de interés de colocación publicados por la Superintendencia Financiera de Colombia (SFC) con fecha de corte {market.fecha_corte}, para el segmento de {market.descripcion_segmento} existen entidades vigiladas como {target_entity} reportando tasas promedio ponderadas de referencia de {format_pct(b.rate_ea_pct)} E.A. (un diferencial de {simulation.rate_spread_bps:.0f} puntos básicos frente a mi tasa actual).

Antes de iniciar un trámite de compra de cartera con otra entidad vigilada, deseo manifestar mi interés en continuar siendo cliente de {current_entity} siempre que podamos acordar condiciones competitivas. Por lo anterior, solicito respetuosamente que en un plazo no mayor a diez (10) días hábiles me informen por escrito:

1. Si es viable realizar una reducción / rediferenciación de tasa de mi crédito actual hacia un nivel competitivo cercano a {format_pct(b.rate_ea_pct)} E.A., detallando la nueva cuota mensual total (discriminando capital, intereses y seguro de vida deudores).
2. En caso de no ser posible mejorar las condiciones actuales, remitirme la certificación oficial de saldo total para pago por compra de cartera / subrogación, indicando el procedimiento vigente y sin cobro de penalidades por pago anticipado conforme a la Ley 1555 de 2012 (en lo aplicable).

(Nota: Las tasas SFC aquí citadas corresponden a promedios ponderados históricos de referencia y se utilizan como parámetro objetivo de mercado sujeto a evaluación de riesgo).

Agradezco su pronta gestión y respuesta al correo electrónico [TU CORREO ELECTRÓNICO].

Atentamente,

[TU NOMBRE COMPLETO]
C.C. [TU CÉDULA]
Teléfono: [TU TELÉFONO]
"""

    return NegotiatorNarrativeDraft(
        executive_diagnosis=diagnosis,
        scenario_recommendation_rationale=rationale,
        retention_letter_subject=subject,
        retention_letter_body_markdown=letter_body,
    )


def _build_default_llm() -> Any | None:
    """Instancia ChatGoogleGenerativeAI si hay API key configurada; si no, retorna None."""
    api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
    if not api_key:
        return None

    from langchain_google_genai import ChatGoogleGenerativeAI

    model_name = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
    return ChatGoogleGenerativeAI(
        model=model_name,
        google_api_key=api_key,
        temperature=0.0,
    )


def build_radar_graph(
    llm: Any | None = None,
    use_llm: bool = True,
) -> Any:
    """Construye y compila el grafo LangGraph de 4 nodos."""
    resolved_llm = llm if llm is not None else (_build_default_llm() if use_llm else None)

    def extractor_node(state: RadarAgentState) -> dict[str, Any]:
        trace = [*state.get("node_trace", []), "extractor_node"]

        manual = state.get("manual_input")
        if manual is not None:
            ea_rate = _normalize_rate_to_ea_pct(manual.current_rate_pct, manual.rate_input_basis)
            notes: list[str] = []
            if manual.rate_input_basis != "EA":
                notes.append(
                    f"Tasa convertida determinísticamente de {manual.current_rate_pct}% "
                    f"{manual.rate_input_basis} a {ea_rate:.4f}% E.A."
                )
            extracted = ExtractedCreditData(
                credit_category=manual.credit_category,
                balance_cop=manual.balance_cop,
                current_rate_ea_pct=ea_rate,
                original_rate_input_pct=manual.current_rate_pct,
                rate_input_basis=manual.rate_input_basis,
                remaining_months=manual.remaining_months,
                current_entity=manual.current_entity,
                transfer_costs_cop=manual.transfer_costs_cop,
                monthly_insurance_current_cop=manual.monthly_insurance_current_cop,
                monthly_insurance_target_cop=manual.monthly_insurance_target_cop,
                discount_rate_ea_pct=manual.discount_rate_ea_pct,
                only_fixed_rate=manual.only_fixed_rate,
                target_rate_ea_pct_override=manual.target_rate_ea_pct_override,
                extraction_source="manual",
                extraction_notes=notes,
            )
            return {
                "redacted_statement_text": None,
                "pii_redactions_count": 0,
                "pii_redactions_by_type": {},
                "extracted_credit": extracted,
                "node_trace": trace,
            }

        raw_pdf = state.get("raw_pdf_bytes")
        raw_text = state.get("raw_statement_text")

        if raw_pdf:
            redaction = extract_redacted_text_from_pdf_bytes(raw_pdf)
            source_type: Any = "statement_pdf"
        elif raw_text:
            redaction = redact_pii_in_memory(raw_text)
            source_type = "statement_text"
        else:
            raise ValueError(
                "Debes proporcionar `manual_input`, `raw_statement_text` o `raw_pdf_bytes`."
            )

        if resolved_llm is not None:
            structured_extractor = resolved_llm.with_structured_output(RawStatementExtractionDraft)
            draft: RawStatementExtractionDraft = structured_extractor.invoke(
                [
                    ("system", EXTRACTOR_SYSTEM_PROMPT),
                    ("human", f"EXTRACTO ANONIMIZADO:\n\n{redaction.redacted_text}"),
                ]
            )
        else:
            draft = _deterministic_extract_from_statement(redaction.redacted_text)

        ea_rate = _normalize_rate_to_ea_pct(draft.raw_rate_pct, draft.rate_input_basis)
        notes = list(draft.extraction_notes)
        if draft.rate_input_basis != "EA":
            notes.append(
                f"Tasa convertida determinísticamente de {draft.raw_rate_pct}% "
                f"{draft.rate_input_basis} a {ea_rate:.4f}% E.A."
            )

        extracted = ExtractedCreditData(
            credit_category=draft.credit_category,
            balance_cop=draft.balance_cop,
            current_rate_ea_pct=ea_rate,
            original_rate_input_pct=draft.raw_rate_pct,
            rate_input_basis=draft.rate_input_basis,
            remaining_months=draft.remaining_months,
            current_entity=draft.current_entity,
            monthly_insurance_current_cop=draft.monthly_insurance_current_cop,
            monthly_insurance_target_cop=draft.monthly_insurance_current_cop,
            extraction_source=source_type,
            extraction_notes=notes,
        )

        return {
            "redacted_statement_text": redaction.redacted_text,
            "pii_redactions_count": redaction.total_redactions,
            "pii_redactions_by_type": redaction.redactions_by_type,
            "extracted_credit": extracted,
            "node_trace": trace,
        }

    def market_analyst_node(state: RadarAgentState) -> dict[str, Any]:
        trace = [*state.get("node_trace", []), "market_analyst_node"]
        credit = state["extracted_credit"]
        db_path = state.get("db_path")

        rates_payload = _run_coro_sync(
            _call_mcp_tool_async(
                "get_best_market_rates",
                {
                    "credit_category": credit.credit_category,
                    "remaining_months": credit.remaining_months,
                    "only_fixed_rate": credit.only_fixed_rate,
                    "exclude_entity": credit.current_entity,
                    "top_n": 5,
                },
                db_path=db_path,
            )
        )
        market_rates = BestMarketRatesResponse.model_validate(rates_payload)

        if not market_rates.market_summary and credit.current_entity:
            rates_payload = _run_coro_sync(
                _call_mcp_tool_async(
                    "get_best_market_rates",
                    {
                        "credit_category": credit.credit_category,
                        "remaining_months": credit.remaining_months,
                        "only_fixed_rate": credit.only_fixed_rate,
                        "top_n": 5,
                    },
                    db_path=db_path,
                )
            )
            market_rates = BestMarketRatesResponse.model_validate(rates_payload)

        entity_history: EntityRateHistoryResponse | None = None
        if credit.current_entity:
            hist_payload = _run_coro_sync(
                _call_mcp_tool_async(
                    "get_entity_rate_history",
                    {
                        "entity_name": credit.current_entity,
                        "credit_category": credit.credit_category,
                        "remaining_months": credit.remaining_months,
                        "limit_cutoffs": 12,
                    },
                    db_path=db_path,
                )
            )
            entity_history = EntityRateHistoryResponse.model_validate(hist_payload)

        if credit.target_rate_ea_pct_override is not None:
            target_rate = credit.target_rate_ea_pct_override
            target_entity = "Oferta personalizada ingresada por el usuario"
            target_source = (
                f"Cotización ingresada por el usuario (referencia mercado SFC corte "
                f"{market_rates.fecha_corte})"
            )
        elif market_rates.market_summary is not None:
            target_rate = market_rates.market_summary.best_rate_ea_pct
            target_entity = market_rates.market_summary.best_entity
            target_source = (
                f"Mejor tasa representativa SFC ({market_rates.categoria_consultada}) - "
                f"{target_entity} (corte {market_rates.fecha_corte})"
            )
        else:
            raise ValueError(
                f"No hay tasas SFC disponibles para '{credit.credit_category}' "
                f"en el corte {market_rates.fecha_corte}."
            )

        return {
            "market_rates": market_rates,
            "entity_history": entity_history,
            "target_rate_ea_pct": target_rate,
            "target_entity_reference": target_entity,
            "target_rate_source": target_source,
            "node_trace": trace,
        }

    def financial_simulator_node(state: RadarAgentState) -> dict[str, Any]:
        trace = [*state.get("node_trace", []), "financial_simulator_node"]
        credit = state["extracted_credit"]
        target_rate = state["target_rate_ea_pct"]

        sim_input = BuyoutSimulationInput(
            balance_cop=credit.balance_cop,
            current_rate_ea_pct=credit.current_rate_ea_pct,
            target_rate_ea_pct=target_rate,
            remaining_months=credit.remaining_months,
            transfer_costs_cop=credit.transfer_costs_cop,
            monthly_insurance_current_cop=credit.monthly_insurance_current_cop,
            monthly_insurance_target_cop=credit.monthly_insurance_target_cop,
            discount_rate_ea_pct=credit.discount_rate_ea_pct,
            include_schedules=False,
        )
        simulation = compute_buyout_deterministic(sim_input)

        return {
            "simulation": simulation,
            "node_trace": trace,
        }

    def negotiator_node(state: RadarAgentState) -> dict[str, Any]:
        trace = [*state.get("node_trace", []), "negotiator_node"]
        credit = state["extracted_credit"]
        market = state["market_rates"]
        simulation = state["simulation"]
        target_entity = state["target_entity_reference"]

        checklist = build_hidden_cost_checklist(credit, simulation, target_entity=target_entity, market=market)
        facts_block = build_verified_facts_block(credit, market, simulation, target_entity)

        if resolved_llm is not None:
            structured_negotiator = resolved_llm.with_structured_output(NegotiatorNarrativeDraft)
            draft: NegotiatorNarrativeDraft = structured_negotiator.invoke(
                [
                    ("system", NEGOTIATOR_SYSTEM_PROMPT),
                    ("human", facts_block),
                ]
            )
            generation_mode: Any = "llm_structured"
        else:
            draft = _build_deterministic_negotiation_draft(
                credit=credit,
                market=market,
                simulation=simulation,
                target_entity=target_entity,
            )
            generation_mode = "deterministic_template"

        rec = simulation.recommended_scenario
        best_comp = (
            simulation.comparison_c_vs_a if rec == "C" else simulation.comparison_b_vs_a
        )
        if rec == "C":
            headline = (
                f"Ahorro potencial neto: {format_cop(best_comp.net_savings_cop)} "
                f"y {best_comp.months_saved} meses menos"
            )
        elif rec == "B":
            headline = (
                f"Ahorro potencial neto: {format_cop(best_comp.net_savings_cop)} "
                f"(-{format_cop(best_comp.monthly_payment_reduction_cop)}/mes)"
            )
        else:
            headline = "Tu tasa actual ya es competitiva frente al mercado SFC"

        card = ShareableSavingsCard(
            headline=headline,
            recommended_scenario=rec,
            credit_category_label=market.descripcion_segmento,
            current_rate_ea_pct=simulation.scenario_a.rate_ea_pct,
            target_rate_ea_pct=simulation.scenario_b.rate_ea_pct,
            target_entity=target_entity,
            rate_spread_bps=simulation.rate_spread_bps,
            net_savings_cop=best_comp.net_savings_cop,
            npv_savings_cop=best_comp.npv_savings_cop,
            monthly_payment_reduction_cop=simulation.comparison_b_vs_a.monthly_payment_reduction_cop,
            months_saved=simulation.comparison_c_vs_a.months_saved,
            fecha_corte_sfc=market.fecha_corte,
            disclaimer_short=(
                f"Datos oficiales SFC (corte {market.fecha_corte}). Tasas de referencia sujetas "
                "a estudio de riesgo."
            ),
        )

        letter = RetentionLetter(
            subject=draft.retention_letter_subject,
            recipient_entity=credit.current_entity or "Entidad Financiera Actual",
            body_markdown=draft.retention_letter_body_markdown,
        )

        negotiation = NegotiationPackage(
            executive_diagnosis=draft.executive_diagnosis,
            scenario_recommendation_rationale=draft.scenario_recommendation_rationale,
            hidden_cost_checklist=checklist,
            shareable_card=card,
            retention_letter=letter,
            fecha_corte_sfc=market.fecha_corte,
            official_disclaimer=SFC_OFFICIAL_DISCLAIMER,
            generation_mode=generation_mode,
        )

        return {
            "negotiation": negotiation,
            "node_trace": trace,
        }

    builder = StateGraph(RadarAgentState)
    builder.add_node("extractor_node", extractor_node)
    builder.add_node("market_analyst_node", market_analyst_node)
    builder.add_node("financial_simulator_node", financial_simulator_node)
    builder.add_node("negotiator_node", negotiator_node)

    builder.add_edge(START, "extractor_node")
    builder.add_edge("extractor_node", "market_analyst_node")
    builder.add_edge("market_analyst_node", "financial_simulator_node")
    builder.add_edge("financial_simulator_node", "negotiator_node")
    builder.add_edge("negotiator_node", END)

    return builder.compile()


def run_radar_pipeline(
    manual_input: ManualCreditInput | None = None,
    raw_statement_text: str | None = None,
    raw_pdf_bytes: bytes | None = None,
    db_path: Path | str | None = None,
    llm: Any | None = None,
    use_llm: bool = True,
) -> RadarPipelineOutput:
    """Ejecuta el grafo LangGraph de punta a punta y devuelve un contrato Pydantic auditado."""
    graph = build_radar_graph(llm=llm, use_llm=use_llm)
    initial_state: RadarAgentState = {
        "manual_input": manual_input,
        "raw_statement_text": raw_statement_text,
        "raw_pdf_bytes": raw_pdf_bytes,
        "db_path": str(db_path) if db_path is not None else None,
        "node_trace": [],
        "errors": [],
    }
    final_state = graph.invoke(initial_state)

    return RadarPipelineOutput(
        pii_redactions_count=final_state.get("pii_redactions_count", 0),
        pii_redactions_by_type=final_state.get("pii_redactions_by_type", {}),
        extracted_credit=final_state["extracted_credit"],
        market_rates=final_state["market_rates"],
        entity_history=final_state.get("entity_history"),
        simulation=final_state["simulation"],
        target_rate_source=final_state["target_rate_source"],
        target_entity_reference=final_state["target_entity_reference"],
        negotiation=final_state["negotiation"],
    )
