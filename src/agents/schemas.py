"""Contratos estrictos Pydantic v2 para el estado y salidas del grafo LangGraph."""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from src.finance.calculator import BuyoutSimulationResult
from src.mcp_server.server import (
    BestMarketRatesResponse,
    CreditCategory,
    EntityRateHistoryResponse,
    SFC_OFFICIAL_DISCLAIMER,
)


class ManualCreditInput(BaseModel):
    """Entrada directa cuando el usuario diligencia el formulario manual."""

    model_config = ConfigDict(frozen=True)

    credit_category: CreditCategory = "libre_inversion"
    balance_cop: float = Field(..., gt=0, description="Saldo actual de capital en COP.")
    current_rate_pct: float = Field(
        ...,
        ge=0,
        le=200,
        description="Valor numérico de la tasa actual (según `rate_input_basis`).",
    )
    rate_input_basis: Literal["EA", "MV", "NAMV"] = Field(
        default="EA",
        description="Base de la tasa entregada: E.A., M.V. o N.A.M.V.",
    )
    remaining_months: int = Field(..., ge=1, le=480, description="Meses restantes.")
    current_entity: str | None = Field(
        default=None,
        description="Nombre del banco/entidad actual (opcional, para historial y carta).",
    )
    transfer_costs_cop: float = Field(default=0.0, ge=0)
    monthly_insurance_current_cop: float = Field(default=0.0, ge=0)
    monthly_insurance_target_cop: float = Field(default=0.0, ge=0)
    discount_rate_ea_pct: float = Field(default=10.0, ge=0, le=100)
    only_fixed_rate: bool = Field(default=True)
    target_rate_ea_pct_override: float | None = Field(
        default=None,
        ge=0,
        le=200,
        description="Opcional: tasa específica ofrecida por otro banco si el usuario ya tiene cotización.",
    )


class RawStatementExtractionDraft(BaseModel):
    """Salida estructurada que llena el LLM al leer un extracto redactado (sin aritmética)."""

    model_config = ConfigDict(frozen=True)

    credit_category: CreditCategory = Field(
        description="Categoría SFC más cercana del producto identificado en el extracto."
    )
    balance_cop: float = Field(..., gt=0, description="Saldo de capital pendiente en COP.")
    raw_rate_pct: float = Field(
        ...,
        ge=0,
        le=200,
        description="Tasa tal como figura en el extracto (sin convertir unidades).",
    )
    rate_input_basis: Literal["EA", "MV", "NAMV"] = Field(
        description="Periodicidad exacta de `raw_rate_pct` en el extracto: EA, MV o NAMV."
    )
    remaining_months: int = Field(
        ...,
        ge=1,
        le=480,
        description="Cuotas o meses pendientes por pagar.",
    )
    current_entity: str | None = Field(
        default=None,
        description="Nombre de la entidad financiera emisora del extracto si es visible.",
    )
    monthly_insurance_current_cop: float = Field(
        default=0.0,
        ge=0,
        description="Valor mensual del seguro de vida deudores si aparece en el extracto.",
    )
    extraction_notes: list[str] = Field(
        default_factory=list,
        description="Observaciones breves sobre supuestos o campos inferidos del extracto.",
    )


class ExtractedCreditData(BaseModel):
    """Parámetros normalizados y verificados tras `extractor_node` (tasa ya en E.A. determinista)."""

    model_config = ConfigDict(frozen=True)

    credit_category: CreditCategory
    balance_cop: float = Field(..., gt=0)
    current_rate_ea_pct: float = Field(..., ge=0, le=200)
    original_rate_input_pct: float
    rate_input_basis: Literal["EA", "MV", "NAMV"]
    remaining_months: int = Field(..., ge=1, le=480)
    current_entity: str | None = None
    transfer_costs_cop: float = Field(default=0.0, ge=0)
    monthly_insurance_current_cop: float = Field(default=0.0, ge=0)
    monthly_insurance_target_cop: float = Field(default=0.0, ge=0)
    discount_rate_ea_pct: float = Field(default=10.0, ge=0, le=100)
    only_fixed_rate: bool = True
    target_rate_ea_pct_override: float | None = None
    extraction_source: Literal["manual", "statement_text", "statement_pdf"] = "manual"
    extraction_notes: list[str] = Field(default_factory=list)


class HiddenCostAlert(BaseModel):
    """Alerta accionable sobre costos ocultos o letra pequeña en compra de cartera."""

    model_config = ConfigDict(frozen=True)

    code: str
    title: str
    severity: Literal["alta", "media", "informativa"]
    explanation: str
    question_for_bank: str


class ShareableSavingsCard(BaseModel):
    """Datos exactos para renderizar la tarjeta visual compartible (100% deterministas)."""

    model_config = ConfigDict(frozen=True)

    headline: str
    recommended_scenario: Literal["A", "B", "C"]
    credit_category_label: str
    current_rate_ea_pct: float
    target_rate_ea_pct: float
    target_entity: str
    rate_spread_bps: float
    net_savings_cop: float
    npv_savings_cop: float
    monthly_payment_reduction_cop: float
    months_saved: int
    fecha_corte_sfc: str
    disclaimer_short: str


class RetentionLetter(BaseModel):
    """Carta formal de solicitud de retención / mejora de tasa (Ley 1328 de 2009)."""

    model_config = ConfigDict(frozen=True)

    subject: str
    recipient_entity: str
    legal_basis: str = "Ley 1328 de 2009 (Régimen de Protección al Consumidor Financiero)"
    body_markdown: str


class NegotiatorNarrativeDraft(BaseModel):
    """Borrador narrativo que produce el LLM en `negotiator_node` citando cifras inmutables."""

    model_config = ConfigDict(frozen=True)

    executive_diagnosis: str = Field(
        ...,
        min_length=40,
        description="Diagnóstico ciudadano claro explicando cuánto dinero se está perdiendo o ahorrando.",
    )
    scenario_recommendation_rationale: str = Field(
        ...,
        min_length=30,
        description="Explicación concreta de por qué conviene el escenario recomendado (A, B o C).",
    )
    retention_letter_subject: str = Field(..., min_length=10)
    retention_letter_body_markdown: str = Field(
        ...,
        min_length=120,
        description="Carta formal lista para enviar al banco actual invocando la Ley 1328 de 2009.",
    )


class NegotiationPackage(BaseModel):
    """Entregable ciudadano final producido por `negotiator_node`."""

    model_config = ConfigDict(frozen=True)

    executive_diagnosis: str
    scenario_recommendation_rationale: str
    hidden_cost_checklist: list[HiddenCostAlert]
    shareable_card: ShareableSavingsCard
    retention_letter: RetentionLetter
    fecha_corte_sfc: str
    official_disclaimer: str = SFC_OFFICIAL_DISCLAIMER
    generation_mode: Literal["llm_structured", "deterministic_template"]


class RadarPipelineOutput(BaseModel):
    """Respuesta completa del pipeline multi-agente lista para API FastAPI y Evals."""

    model_config = ConfigDict(frozen=True)

    pii_redactions_count: int
    pii_redactions_by_type: dict[str, int]
    extracted_credit: ExtractedCreditData
    market_rates: BestMarketRatesResponse
    entity_history: EntityRateHistoryResponse | None
    simulation: BuyoutSimulationResult
    target_rate_source: str
    target_entity_reference: str
    negotiation: NegotiationPackage


class RadarAgentState(TypedDict, total=False):
    """Estado compartido del grafo LangGraph de 4 nodos."""

    # Inputs originales (en memoria volátil; nunca se persisten)
    manual_input: ManualCreditInput | None
    raw_statement_text: str | None
    raw_pdf_bytes: bytes | None
    db_path: str | None

    # Salida del paso de privacidad en memoria
    redacted_statement_text: str | None
    pii_redactions_count: int
    pii_redactions_by_type: dict[str, int]

    # Nodo 1: extractor_node
    extracted_credit: ExtractedCreditData

    # Nodo 2: market_analyst_node (consume servidor MCP)
    market_rates: BestMarketRatesResponse
    entity_history: EntityRateHistoryResponse | None
    target_rate_ea_pct: float
    target_entity_reference: str
    target_rate_source: str

    # Nodo 3: financial_simulator_node (motor determinista)
    simulation: BuyoutSimulationResult

    # Nodo 4: negotiator_node
    negotiation: NegotiationPackage

    # Metadatos internos de ejecución
    errors: list[str]
    node_trace: list[str]
    raw_llm_context: dict[str, Any]