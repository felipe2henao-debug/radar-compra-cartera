"""Servidor Model Context Protocol (FastMCP) conectado a DuckDB y al motor financiero.

Expone 3 herramientas auditables y deterministas:
1. `get_best_market_rates`: Ranking oficial SFC (ponderado por monto desembolsado) en el último corte,
   con filtros de representatividad estadística (volumen mínimo de créditos y control anti-outliers).
2. `get_entity_rate_history`: Evolución histórica de tasas de una entidad vs. promedio y líder real.
3. `simulate_portfolio_buyout`: Simulación determinista A vs. B vs. C (opcionalmente auto-alimentada con
   la mejor tasa representativa vigente de la SFC).

Reglas no negociables:
- Conexiones read-only a DuckDB (sin escritura ni almacenamiento de datos del usuario).
- Reporte obligatorio de `fecha_corte` oficial de la SFC y descargo regulatorio.
- Cero aritmética aproximada: tasas M.V., spreads en bps y simulaciones usan `src/finance/calculator.py`.
"""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal

import duckdb
from fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict

from src.finance.calculator import (
    BuyoutSimulationInput,
    BuyoutSimulationResult,
    calculate_spread_bps,
    ea_to_mv_decimal,
    simulate_portfolio_buyout as compute_buyout_deterministic,
)
from src.ingestion.sfc_loader import DEFAULT_DB_PATH

SFC_OFFICIAL_DISCLAIMER = (
    "Las tasas reportadas corresponden a promedios ponderados históricos publicados por la "
    "Superintendencia Financiera de Colombia (SFC) en datos.gov.co (dataset qzsc-9esp) para "
    "la fecha_corte indicada. Son exclusivamente informativas y de referencia; la tasa final "
    "ofrecida depende del estudio de riesgo, perfil crediticio y políticas vigentes de cada entidad."
)

OUTLIER_MARKET_RATIO_FLOOR = 0.50

CreditCategory = Literal[
    "libre_inversion",
    "tarjeta_credito",
    "vivienda_pesos",
    "vivienda_vis_pesos",
    "vivienda_no_vis_pesos",
    "vivienda_uvr",
    "libranza",
    "vehiculo",
    "credito_rotativo",
]


@dataclass(frozen=True)
class CategoryRule:
    """Regla SQL segura (lista blanca) para mapear categorías ciudadanas a taxonomía SFC."""

    canonical_name: str
    description: str
    currency_reference: Literal["COP", "UVR"]
    default_min_credits: int
    where_sql: str


CATEGORY_RULES: dict[str, CategoryRule] = {
    "libre_inversion": CategoryRule(
        canonical_name="libre_inversion",
        description="Crédito de consumo de libre inversión (Persona Natural, COP)",
        currency_reference="COP",
        default_min_credits=10,
        where_sql=(
            "tipo_de_persona ILIKE '%Natural%' "
            "AND tipo_credito = 'Consumo' "
            "AND producto_credito ILIKE 'Libre inversi%n' "
            "AND COALESCE(tipo_tasa, '') NOT IN ('VUVR', 'CECUVR')"
        ),
    ),
    "tarjeta_credito": CategoryRule(
        canonical_name="tarjeta_credito",
        description="Tarjeta de crédito consumo (Persona Natural, COP; excluye empresarial)",
        currency_reference="COP",
        default_min_credits=10,
        where_sql=(
            "tipo_de_persona ILIKE '%Natural%' "
            "AND tipo_credito = 'Consumo' "
            "AND producto_credito ILIKE 'Tarjeta de cr%dito%' "
            "AND producto_credito NOT ILIKE '%empresarial%' "
            "AND COALESCE(tipo_tasa, '') NOT IN ('VUVR', 'CECUVR')"
        ),
    ),
    "vivienda_pesos": CategoryRule(
        canonical_name="vivienda_pesos",
        description="Crédito hipotecario y leasing habitacional en pesos (Persona Natural, COP)",
        currency_reference="COP",
        default_min_credits=5,
        where_sql=(
            "tipo_de_persona ILIKE '%Natural%' "
            "AND tipo_credito = 'Vivienda' "
            "AND producto_credito ILIKE '%pesos%' "
            "AND producto_credito NOT ILIKE '%uvr%' "
            "AND COALESCE(tipo_tasa, '') NOT IN ('VUVR', 'CECUVR')"
        ),
    ),
    "vivienda_vis_pesos": CategoryRule(
        canonical_name="vivienda_vis_pesos",
        description="Adquisición de vivienda VIS en pesos (Persona Natural, COP)",
        currency_reference="COP",
        default_min_credits=5,
        where_sql=(
            "tipo_de_persona ILIKE '%Natural%' "
            "AND tipo_credito = 'Vivienda' "
            "AND producto_credito ILIKE '%vis%' "
            "AND producto_credito NOT ILIKE '%no vis%' "
            "AND producto_credito ILIKE '%pesos%' "
            "AND producto_credito NOT ILIKE '%uvr%' "
            "AND COALESCE(tipo_tasa, '') NOT IN ('VUVR', 'CECUVR')"
        ),
    ),
    "vivienda_no_vis_pesos": CategoryRule(
        canonical_name="vivienda_no_vis_pesos",
        description="Adquisición de vivienda No VIS en pesos (Persona Natural, COP)",
        currency_reference="COP",
        default_min_credits=5,
        where_sql=(
            "tipo_de_persona ILIKE '%Natural%' "
            "AND tipo_credito = 'Vivienda' "
            "AND producto_credito ILIKE '%no vis%' "
            "AND producto_credito ILIKE '%pesos%' "
            "AND producto_credito NOT ILIKE '%uvr%' "
            "AND COALESCE(tipo_tasa, '') NOT IN ('VUVR', 'CECUVR')"
        ),
    ),
    "vivienda_uvr": CategoryRule(
        canonical_name="vivienda_uvr",
        description="Crédito de vivienda indexado a UVR (tasa real sobre UVR + IPC)",
        currency_reference="UVR",
        default_min_credits=5,
        where_sql=(
            "tipo_de_persona ILIKE '%Natural%' "
            "AND tipo_credito = 'Vivienda' "
            "AND (producto_credito ILIKE '%uvr%' OR COALESCE(tipo_tasa, '') IN ('VUVR', 'CECUVR'))"
        ),
    ),
    "libranza": CategoryRule(
        canonical_name="libranza",
        description="Crédito de consumo por libranza (Persona Natural, COP)",
        currency_reference="COP",
        default_min_credits=10,
        where_sql=(
            "tipo_de_persona ILIKE '%Natural%' "
            "AND tipo_credito = 'Consumo' "
            "AND producto_credito ILIKE '%libranza%' "
            "AND COALESCE(tipo_tasa, '') NOT IN ('VUVR', 'CECUVR')"
        ),
    ),
    "vehiculo": CategoryRule(
        canonical_name="vehiculo",
        description="Crédito de consumo para vehículo (Persona Natural, COP)",
        currency_reference="COP",
        default_min_credits=10,
        where_sql=(
            "tipo_de_persona ILIKE '%Natural%' "
            "AND tipo_credito = 'Consumo' "
            "AND producto_credito ILIKE 'Veh%culo%' "
            "AND COALESCE(tipo_tasa, '') NOT IN ('VUVR', 'CECUVR')"
        ),
    ),
    "credito_rotativo": CategoryRule(
        canonical_name="credito_rotativo",
        description="Crédito rotativo de consumo (Persona Natural, COP)",
        currency_reference="COP",
        default_min_credits=10,
        where_sql=(
            "tipo_de_persona ILIKE '%Natural%' "
            "AND tipo_credito = 'Consumo' "
            "AND producto_credito ILIKE 'Cr%dito rotativo%' "
            "AND COALESCE(tipo_tasa, '') NOT IN ('VUVR', 'CECUVR')"
        ),
    ),
}

CATEGORY_ALIASES: dict[str, str] = {
    "libre inversion": "libre_inversion",
    "libre inversión": "libre_inversion",
    "consumo": "libre_inversion",
    "tarjeta": "tarjeta_credito",
    "tarjeta de credito": "tarjeta_credito",
    "tarjeta de crédito": "tarjeta_credito",
    "tc": "tarjeta_credito",
    "vivienda": "vivienda_pesos",
    "hipotecario": "vivienda_pesos",
    "hipoteca": "vivienda_pesos",
    "vivienda vis": "vivienda_vis_pesos",
    "vis": "vivienda_vis_pesos",
    "vivienda no vis": "vivienda_no_vis_pesos",
    "no vis": "vivienda_no_vis_pesos",
    "uvr": "vivienda_uvr",
    "vehículo": "vehiculo",
    "carro": "vehiculo",
    "rotativo": "credito_rotativo",
}


# ---------------------------------------------------------------------------
# Modelos de respuesta estructurados (Pydantic v2)
# ---------------------------------------------------------------------------


class EntityRateRank(BaseModel):
    """Registro de una entidad en el ranking oficial de mejores tasas SFC."""

    model_config = ConfigDict(frozen=True)

    rank: int
    nombre_entidad: str
    tasa_efectiva_promedio_pct: float
    tasa_mensual_vencida_pct: float
    monto_desembolsado_cop: float
    numero_creditos: int
    tipos_tasa: list[str]
    productos_incluidos: list[str]


class MarketSummary(BaseModel):
    """Resumen agregado del mercado representativo para el segmento consultado."""

    model_config = ConfigDict(frozen=True)

    best_entity: str
    best_rate_ea_pct: float
    market_weighted_avg_ea_pct: float
    median_entity_rate_ea_pct: float
    total_entities_evaluated: int
    total_disbursed_cop: float


class BestMarketRatesResponse(BaseModel):
    """Salida estructurada de `get_best_market_rates`."""

    model_config = ConfigDict(frozen=True)

    fecha_corte: str
    dataset_fuente: str = "SFC / datos.gov.co (qzsc-9esp)"
    categoria_consultada: str
    descripcion_segmento: str
    moneda_referencia: Literal["COP", "UVR"]
    solo_tasa_fija_aplicado: bool
    min_creditos_aplicado: int
    filtro_outliers_aplicado: bool
    entidades_excluidas_baja_muestra_o_atipicas: int
    plazo_solicitado_meses: int | None
    plazo_bucket_sfc: str | None
    plazo_fallback_usado: bool
    market_summary: MarketSummary | None
    top_entities: list[EntityRateRank]
    warning: str | None = None
    disclaimer: str = SFC_OFFICIAL_DISCLAIMER


class EntityHistoryPoint(BaseModel):
    """Punto semanal/corte en la evolución histórica de una entidad frente al mercado."""

    model_config = ConfigDict(frozen=True)

    fecha_corte: str
    entity_rate_ea_pct: float
    market_weighted_avg_ea_pct: float
    market_best_rate_ea_pct: float
    spread_vs_market_avg_bps: float
    spread_vs_best_bps: float
    monto_desembolsado_cop: float
    numero_creditos: int


class EntityTrendSummary(BaseModel):
    """Resumen direccional de tendencia para la entidad consultada."""

    model_config = ConfigDict(frozen=True)

    latest_fecha_corte: str
    oldest_fecha_corte: str
    latest_entity_rate_ea_pct: float
    oldest_entity_rate_ea_pct: float
    change_bps: float
    direction: Literal["bajando", "subiendo", "estable", "sin_tendencia"]
    latest_spread_vs_best_bps: float


class EntityRateHistoryResponse(BaseModel):
    """Salida estructurada de `get_entity_rate_history`."""

    model_config = ConfigDict(frozen=True)

    fecha_corte_mas_reciente: str | None
    dataset_fuente: str = "SFC / datos.gov.co (qzsc-9esp)"
    entidad_solicitada: str
    entidad_encontrada: str | None
    entidades_coincidentes: list[str]
    categoria_consultada: str
    moneda_referencia: Literal["COP", "UVR"]
    plazo_bucket_sfc: str | None
    plazo_fallback_usado: bool
    history: list[EntityHistoryPoint]
    trend_summary: EntityTrendSummary | None
    warning: str | None = None
    disclaimer: str = SFC_OFFICIAL_DISCLAIMER


class McpBuyoutSimulationResponse(BaseModel):
    """Salida de `simulate_portfolio_buyout` con trazabilidad SFC y descargo."""

    model_config = ConfigDict(frozen=True)

    fecha_corte_referencia: str | None
    target_rate_source: str
    target_entity_reference: str | None
    categoria_referencia: str | None
    simulation: BuyoutSimulationResult
    disclaimer: str = SFC_OFFICIAL_DISCLAIMER


# ---------------------------------------------------------------------------
# Utilidades de resolución de DB, categorías y plazos SFC
# ---------------------------------------------------------------------------


def resolve_db_path(db_path: Path | str | None = None) -> Path:
    """Resuelve la ruta de DuckDB priorizando parámetro explícito y luego `RADAR_DB_PATH`."""
    if db_path is not None:
        return Path(db_path)
    env_path = os.getenv("RADAR_DB_PATH")
    return Path(env_path) if env_path else DEFAULT_DB_PATH


def _open_readonly_connection(db_path: Path | str | None = None) -> duckdb.DuckDBPyConnection:
    resolved = resolve_db_path(db_path)
    if not resolved.exists():
        raise FileNotFoundError(
            f"No existe la base de datos DuckDB en '{resolved}'. "
            "Ejecuta primero: python -m src.ingestion.sfc_loader --dataset recent"
        )
    return duckdb.connect(str(resolved), read_only=True)


def normalize_credit_category(category: str) -> CategoryRule:
    """Resuelve alias ciudadanos a una regla SQL de lista blanca."""
    cleaned = " ".join(category.strip().lower().split())
    if cleaned in CATEGORY_RULES:
        return CATEGORY_RULES[cleaned]
    if cleaned in CATEGORY_ALIASES:
        return CATEGORY_RULES[CATEGORY_ALIASES[cleaned]]

    valid = ", ".join(sorted(CATEGORY_RULES.keys()))
    raise ValueError(f"Categoría de crédito no soportada: '{category}'. Opciones válidas: {valid}")


def map_months_to_sfc_term_bucket(remaining_months: int | None) -> str | None:
    """Mapea un plazo en meses al rango oficial `plazo_credito` observado en la SFC."""
    if remaining_months is None:
        return None
    if remaining_months <= 1:
        return "Hasta 30 días"
    if remaining_months <= 12:
        return "Entre 31 días y 1 año"
    if remaining_months <= 36:
        return "Más de 1 año y hasta 3 años"
    if remaining_months <= 60:
        return "Más de 3 años y hasta 5 años"
    if remaining_months <= 84:
        return "Más de 5 años y hasta 7 años"
    if remaining_months <= 120:
        return "Más de 7 años y hasta 10 años"
    return "Más de 10 años"


def _resolve_cutoff_date(conn: duckdb.DuckDBPyConnection, cutoff_date: str | None) -> date:
    if cutoff_date:
        parsed = date.fromisoformat(cutoff_date[:10])
        exists = conn.execute(
            "SELECT 1 FROM sfc_tasas_credito WHERE fecha_corte = ? LIMIT 1",
            [parsed],
        ).fetchone()
        if not exists:
            available = conn.execute(
                "SELECT DISTINCT fecha_corte FROM sfc_tasas_credito ORDER BY 1 DESC LIMIT 5"
            ).fetchall()
            dates_str = [str(row[0]) for row in available]
            raise ValueError(
                f"No hay datos para fecha_corte='{cutoff_date}'. Cortes recientes: {dates_str}"
            )
        return parsed

    row = conn.execute("SELECT MAX(fecha_corte) FROM sfc_tasas_credito").fetchone()
    if not row or row[0] is None:
        raise RuntimeError("La tabla sfc_tasas_credito está vacía en DuckDB.")
    return row[0]


def _compute_weighted_avg(rows: list[tuple[Any, ...]]) -> float:
    rates = [float(r[1]) for r in rows]
    amounts = [float(r[2] or 0.0) for r in rows]
    total_disbursed = sum(amounts)
    if total_disbursed > 0:
        return sum(r * a for r, a in zip(rates, amounts, strict=True)) / total_disbursed
    return sum(rates) / len(rates)


# ---------------------------------------------------------------------------
# Servicios deterministas de consulta y simulación (reutilizables en Fase 3 y 5)
# ---------------------------------------------------------------------------


def query_best_market_rates(
    credit_category: str = "libre_inversion",
    remaining_months: int | None = None,
    only_fixed_rate: bool = False,
    exclude_entity: str | None = None,
    top_n: int = 5,
    cutoff_date: str | None = None,
    min_credits: int | None = None,
    filter_statistical_outliers: bool = True,
    db_path: Path | str | None = None,
) -> BestMarketRatesResponse:
    """Consulta las mejores tasas ponderadas por monto en el corte oficial de la SFC.

    Aplica controles de representatividad estadística para evitar distorsiones por entidades
    con 1-6 desembolsos o tasas subsidiadas/empleados fuera de mercado.
    """
    if top_n < 1 or top_n > 30:
        raise ValueError("`top_n` debe estar entre 1 y 30.")

    rule = normalize_credit_category(credit_category)
    term_bucket = map_months_to_sfc_term_bucket(remaining_months)
    apply_fixed = only_fixed_rate and rule.currency_reference == "COP"
    effective_min_credits = (
        rule.default_min_credits if min_credits is None else max(1, min_credits)
    )

    conn = _open_readonly_connection(db_path)
    try:
        effective_cutoff = _resolve_cutoff_date(conn, cutoff_date)

        def _fetch_ranked(use_term_filter: bool) -> list[tuple[Any, ...]]:
            clauses = [
                "fecha_corte = ?",
                rule.where_sql,
                "tasa_efectiva_promedio_pct > 0",
            ]
            params: list[Any] = [effective_cutoff]

            if apply_fixed:
                clauses.append("tipo_tasa = 'FS'")
            if use_term_filter and term_bucket is not None:
                clauses.append("plazo_credito = ?")
                params.append(term_bucket)
            if exclude_entity and exclude_entity.strip():
                clauses.append("nombre_entidad NOT ILIKE ?")
                params.append(f"%{exclude_entity.strip()}%")

            where_clause = " AND ".join(clauses)
            sql = f"""
                WITH entidad_agg AS (
                    SELECT
                        nombre_entidad,
                        CASE
                            WHEN SUM(COALESCE(monto_desembolsado_cop, 0)) > 0 THEN
                                SUM(tasa_efectiva_promedio_pct * COALESCE(monto_desembolsado_cop, 0))
                                / SUM(COALESCE(monto_desembolsado_cop, 0))
                            ELSE AVG(tasa_efectiva_promedio_pct)
                        END AS tasa_ponderada_pct,
                        SUM(COALESCE(monto_desembolsado_cop, 0)) AS monto_total_cop,
                        SUM(COALESCE(numero_creditos, 0)) AS creditos_total,
                        LIST(DISTINCT tipo_tasa) FILTER (WHERE tipo_tasa IS NOT NULL) AS tipos_tasa,
                        LIST(DISTINCT producto_credito) FILTER (WHERE producto_credito IS NOT NULL) AS productos
                    FROM sfc_tasas_credito
                    WHERE {where_clause}
                    GROUP BY nombre_entidad
                )
                SELECT
                    nombre_entidad,
                    tasa_ponderada_pct,
                    monto_total_cop,
                    creditos_total,
                    tipos_tasa,
                    productos
                FROM entidad_agg
                WHERE tasa_ponderada_pct > 0
                ORDER BY tasa_ponderada_pct ASC, monto_total_cop DESC
            """
            return conn.execute(sql, params).fetchall()

        plazo_fallback_usado = False
        raw_rows = _fetch_ranked(use_term_filter=term_bucket is not None)
        if not raw_rows and term_bucket is not None:
            plazo_fallback_usado = True
            raw_rows = _fetch_ranked(use_term_filter=False)

        if not raw_rows:
            return BestMarketRatesResponse(
                fecha_corte=effective_cutoff.isoformat(),
                categoria_consultada=rule.canonical_name,
                descripcion_segmento=rule.description,
                moneda_referencia=rule.currency_reference,
                solo_tasa_fija_aplicado=apply_fixed,
                min_creditos_aplicado=effective_min_credits,
                filtro_outliers_aplicado=filter_statistical_outliers,
                entidades_excluidas_baja_muestra_o_atipicas=0,
                plazo_solicitado_meses=remaining_months,
                plazo_bucket_sfc=term_bucket,
                plazo_fallback_usado=plazo_fallback_usado,
                market_summary=None,
                top_entities=[],
                warning=(
                    "No se encontraron entidades con desembolsos reportados para estos filtros "
                    f"en el corte {effective_cutoff.isoformat()}."
                ),
            )

        # Filtro de representatividad (volumen mínimo + anti-outliers relativos al mercado)
        raw_market_avg = _compute_weighted_avg(raw_rows)
        outlier_floor = (
            raw_market_avg * OUTLIER_MARKET_RATIO_FLOOR
            if filter_statistical_outliers and len(raw_rows) >= 3
            else 0.0
        )

        filtered_rows = [
            row
            for row in raw_rows
            if int(row[3] or 0) >= effective_min_credits and float(row[1]) >= outlier_floor
        ]

        representativeness_relaxed = False
        if filtered_rows:
            rows = filtered_rows
            excluded_count = len(raw_rows) - len(filtered_rows)
            applied_min_credits = effective_min_credits
        else:
            rows = raw_rows
            excluded_count = 0
            applied_min_credits = 1
            representativeness_relaxed = True

        rates_all = [float(r[1]) for r in rows]
        amounts_all = [float(r[2] or 0.0) for r in rows]
        total_disbursed = sum(amounts_all)
        market_weighted_avg = _compute_weighted_avg(rows)

        mid = len(rates_all) // 2
        median_rate = (
            rates_all[mid]
            if len(rates_all) % 2 == 1
            else (rates_all[mid - 1] + rates_all[mid]) / 2.0
        )

        ranked_entities: list[EntityRateRank] = []
        for idx, row in enumerate(rows[:top_n], start=1):
            rate_ea = round(float(row[1]), 4)
            rate_mv_pct = round(float(ea_to_mv_decimal(rate_ea) * 100), 4)
            ranked_entities.append(
                EntityRateRank(
                    rank=idx,
                    nombre_entidad=str(row[0]),
                    tasa_efectiva_promedio_pct=rate_ea,
                    tasa_mensual_vencida_pct=rate_mv_pct,
                    monto_desembolsado_cop=round(float(row[2] or 0.0), 2),
                    numero_creditos=int(row[3] or 0),
                    tipos_tasa=sorted(str(t) for t in (row[4] or [])),
                    productos_incluidos=sorted(str(p) for p in (row[5] or [])),
                )
            )

        summary = MarketSummary(
            best_entity=ranked_entities[0].nombre_entidad,
            best_rate_ea_pct=ranked_entities[0].tasa_efectiva_promedio_pct,
            market_weighted_avg_ea_pct=round(market_weighted_avg, 4),
            median_entity_rate_ea_pct=round(median_rate, 4),
            total_entities_evaluated=len(rows),
            total_disbursed_cop=round(total_disbursed, 2),
        )

        warnings: list[str] = []
        if rule.currency_reference == "UVR":
            warnings.append(
                "Las tasas UVR reportadas por la SFC son tasas reales adicionales a la inflación (IPC). "
                "No las compares directamente contra tasas fijas en pesos sin sumar la inflación esperada."
            )
        if plazo_fallback_usado and term_bucket:
            warnings.append(
                f"No hubo desembolsos en el rango exacto '{term_bucket}'; "
                "se consolidaron todos los plazos disponibles para la categoría."
            )
        if representativeness_relaxed:
            warnings.append(
                "Ninguna entidad alcanzó el volumen mínimo por defecto; se muestran todas las "
                "entidades disponibles sin filtro de volumen."
            )

        return BestMarketRatesResponse(
            fecha_corte=effective_cutoff.isoformat(),
            categoria_consultada=rule.canonical_name,
            descripcion_segmento=rule.description,
            moneda_referencia=rule.currency_reference,
            solo_tasa_fija_aplicado=apply_fixed,
            min_creditos_aplicado=applied_min_credits,
            filtro_outliers_aplicado=filter_statistical_outliers and not representativeness_relaxed,
            entidades_excluidas_baja_muestra_o_atipicas=excluded_count,
            plazo_solicitado_meses=remaining_months,
            plazo_bucket_sfc=None if plazo_fallback_usado else term_bucket,
            plazo_fallback_usado=plazo_fallback_usado,
            market_summary=summary,
            top_entities=ranked_entities,
            warning=" ".join(warnings) if warnings else None,
        )
    finally:
        conn.close()


def query_entity_rate_history(
    entity_name: str,
    credit_category: str = "libre_inversion",
    remaining_months: int | None = None,
    limit_cutoffs: int = 12,
    min_credits_benchmark: int | None = None,
    db_path: Path | str | None = None,
) -> EntityRateHistoryResponse:
    """Consulta la evolución histórica por `fecha_corte` de una entidad frente al mercado."""
    if not entity_name or not entity_name.strip():
        raise ValueError("Debes proporcionar `entity_name` (ej. 'Bancolombia', 'Davivienda').")
    if limit_cutoffs < 1 or limit_cutoffs > 104:
        raise ValueError("`limit_cutoffs` debe estar entre 1 y 104.")

    rule = normalize_credit_category(credit_category)
    term_bucket = map_months_to_sfc_term_bucket(remaining_months)
    cleaned_entity = entity_name.strip()
    effective_min_credits = (
        rule.default_min_credits
        if min_credits_benchmark is None
        else max(1, min_credits_benchmark)
    )

    conn = _open_readonly_connection(db_path)
    try:
        matched_rows = conn.execute(
            f"""
            SELECT nombre_entidad, SUM(COALESCE(monto_desembolsado_cop, 0)) AS vol
            FROM sfc_tasas_credito
            WHERE {rule.where_sql}
              AND nombre_entidad ILIKE ?
              AND tasa_efectiva_promedio_pct > 0
            GROUP BY nombre_entidad
            ORDER BY vol DESC, nombre_entidad ASC
            """,
            [f"%{cleaned_entity}%"],
        ).fetchall()

        if not matched_rows:
            latest_row = conn.execute("SELECT MAX(fecha_corte) FROM sfc_tasas_credito").fetchone()
            latest_str = latest_row[0].isoformat() if latest_row and latest_row[0] else None
            return EntityRateHistoryResponse(
                fecha_corte_mas_reciente=latest_str,
                entidad_solicitada=cleaned_entity,
                entidad_encontrada=None,
                entidades_coincidentes=[],
                categoria_consultada=rule.canonical_name,
                moneda_referencia=rule.currency_reference,
                plazo_bucket_sfc=term_bucket,
                plazo_fallback_usado=False,
                history=[],
                trend_summary=None,
                warning=(
                    f"No se encontró ninguna entidad coincidente con '{cleaned_entity}' "
                    f"en la categoría '{rule.canonical_name}'."
                ),
            )

        canonical_entity = str(matched_rows[0][0])
        matched_names = [str(r[0]) for r in matched_rows]

        def _fetch_history(use_term_filter: bool) -> list[tuple[Any, ...]]:
            clauses = [rule.where_sql, "tasa_efectiva_promedio_pct > 0"]
            params: list[Any] = []
            if use_term_filter and term_bucket is not None:
                clauses.append("plazo_credito = ?")
                params.append(term_bucket)

            where_clause = " AND ".join(clauses)
            params.extend(
                [
                    effective_min_credits,
                    OUTLIER_MARKET_RATIO_FLOOR,
                    canonical_entity,
                    limit_cutoffs,
                ]
            )

            sql = f"""
                WITH per_entity_cutoff AS (
                    SELECT
                        fecha_corte,
                        nombre_entidad,
                        CASE
                            WHEN SUM(COALESCE(monto_desembolsado_cop, 0)) > 0 THEN
                                SUM(tasa_efectiva_promedio_pct * COALESCE(monto_desembolsado_cop, 0))
                                / SUM(COALESCE(monto_desembolsado_cop, 0))
                            ELSE AVG(tasa_efectiva_promedio_pct)
                        END AS entity_rate_pct,
                        SUM(COALESCE(monto_desembolsado_cop, 0)) AS monto_total_cop,
                        SUM(COALESCE(numero_creditos, 0)) AS creditos_total
                    FROM sfc_tasas_credito
                    WHERE {where_clause}
                    GROUP BY fecha_corte, nombre_entidad
                ),
                market_avg_cutoff AS (
                    SELECT
                        fecha_corte,
                        CASE
                            WHEN SUM(monto_total_cop) > 0 THEN
                                SUM(entity_rate_pct * monto_total_cop) / SUM(monto_total_cop)
                            ELSE AVG(entity_rate_pct)
                        END AS market_avg_pct
                    FROM per_entity_cutoff
                    GROUP BY fecha_corte
                ),
                market_cutoff AS (
                    SELECT
                        p.fecha_corte,
                        m.market_avg_pct,
                        COALESCE(
                            MIN(p.entity_rate_pct) FILTER (
                                WHERE p.creditos_total >= ?
                                  AND p.entity_rate_pct >= m.market_avg_pct * ?
                            ),
                            MIN(p.entity_rate_pct)
                        ) AS market_best_pct
                    FROM per_entity_cutoff p
                    JOIN market_avg_cutoff m ON m.fecha_corte = p.fecha_corte
                    GROUP BY p.fecha_corte, m.market_avg_pct
                )
                SELECT
                    e.fecha_corte,
                    e.entity_rate_pct,
                    m.market_avg_pct,
                    m.market_best_pct,
                    e.monto_total_cop,
                    e.creditos_total
                FROM per_entity_cutoff e
                JOIN market_cutoff m ON m.fecha_corte = e.fecha_corte
                WHERE e.nombre_entidad = ?
                ORDER BY e.fecha_corte DESC
                LIMIT ?
            """
            return conn.execute(sql, params).fetchall()

        plazo_fallback_usado = False
        rows_desc = _fetch_history(use_term_filter=term_bucket is not None)
        if not rows_desc and term_bucket is not None:
            plazo_fallback_usado = True
            rows_desc = _fetch_history(use_term_filter=False)

        rows_asc = list(reversed(rows_desc))
        history_points: list[EntityHistoryPoint] = []
        for row in rows_asc:
            ent_rate = round(float(row[1]), 4)
            mkt_avg = round(float(row[2]), 4)
            mkt_best = round(float(row[3]), 4)
            history_points.append(
                EntityHistoryPoint(
                    fecha_corte=row[0].isoformat(),
                    entity_rate_ea_pct=ent_rate,
                    market_weighted_avg_ea_pct=mkt_avg,
                    market_best_rate_ea_pct=mkt_best,
                    spread_vs_market_avg_bps=calculate_spread_bps(ent_rate, mkt_avg),
                    spread_vs_best_bps=calculate_spread_bps(ent_rate, mkt_best),
                    monto_desembolsado_cop=round(float(row[4] or 0.0), 2),
                    numero_creditos=int(row[5] or 0),
                )
            )

        trend: EntityTrendSummary | None = None
        if history_points:
            oldest = history_points[0]
            latest = history_points[-1]
            change_bps = calculate_spread_bps(latest.entity_rate_ea_pct, oldest.entity_rate_ea_pct)
            if len(history_points) < 2:
                direction: Literal["bajando", "subiendo", "estable", "sin_tendencia"] = (
                    "sin_tendencia"
                )
            elif change_bps <= -15.0:
                direction = "bajando"
            elif change_bps >= 15.0:
                direction = "subiendo"
            else:
                direction = "estable"

            trend = EntityTrendSummary(
                latest_fecha_corte=latest.fecha_corte,
                oldest_fecha_corte=oldest.fecha_corte,
                latest_entity_rate_ea_pct=latest.entity_rate_ea_pct,
                oldest_entity_rate_ea_pct=oldest.entity_rate_ea_pct,
                change_bps=change_bps,
                direction=direction,
                latest_spread_vs_best_bps=latest.spread_vs_best_bps,
            )

        warning_msg = (
            f"Sin registros en el rango exacto '{term_bucket}'; se consolidaron todos los plazos."
            if plazo_fallback_usado and term_bucket
            else None
        )

        return EntityRateHistoryResponse(
            fecha_corte_mas_reciente=history_points[-1].fecha_corte if history_points else None,
            entidad_solicitada=cleaned_entity,
            entidad_encontrada=canonical_entity,
            entidades_coincidentes=matched_names,
            categoria_consultada=rule.canonical_name,
            moneda_referencia=rule.currency_reference,
            plazo_bucket_sfc=None if plazo_fallback_usado else term_bucket,
            plazo_fallback_usado=plazo_fallback_usado,
            history=history_points,
            trend_summary=trend,
            warning=warning_msg,
        )
    finally:
        conn.close()


def run_buyout_simulation_service(
    balance_cop: float,
    current_rate_ea_pct: float,
    remaining_months: int,
    target_rate_ea_pct: float | None = None,
    credit_category: str | None = None,
    exclude_entity: str | None = None,
    only_fixed_rate: bool = False,
    min_credits: int | None = None,
    transfer_costs_cop: float = 0.0,
    monthly_insurance_current_cop: float = 0.0,
    monthly_insurance_target_cop: float = 0.0,
    discount_rate_ea_pct: float = 10.0,
    include_schedules: bool = False,
    db_path: Path | str | None = None,
) -> McpBuyoutSimulationResponse:
    """Ejecuta la simulación determinista A vs. B vs. C con trazabilidad SFC."""
    fecha_corte_ref: str | None = None
    target_entity_ref: str | None = None
    resolved_category: str | None = None

    if target_rate_ea_pct is None:
        if not credit_category:
            raise ValueError(
                "Debes indicar `target_rate_ea_pct` o bien `credit_category` para tomar "
                "automáticamente la mejor tasa representativa vigente de la SFC."
            )
        market = query_best_market_rates(
            credit_category=credit_category,
            remaining_months=remaining_months,
            only_fixed_rate=only_fixed_rate,
            exclude_entity=exclude_entity,
            top_n=1,
            min_credits=min_credits,
            db_path=db_path,
        )
        if not market.market_summary:
            raise ValueError(
                f"No hay tasas SFC disponibles para '{credit_category}' en {market.fecha_corte}."
            )
        resolved_target_rate = market.market_summary.best_rate_ea_pct
        target_entity_ref = market.market_summary.best_entity
        fecha_corte_ref = market.fecha_corte
        resolved_category = market.categoria_consultada
        target_source = (
            f"Mejor tasa representativa SFC ({market.categoria_consultada}) - "
            f"{target_entity_ref} (corte {fecha_corte_ref})"
        )
    else:
        resolved_target_rate = target_rate_ea_pct
        resolved_category = (
            normalize_credit_category(credit_category).canonical_name if credit_category else None
        )
        target_source = "Tasa objetivo provista explícitamente"
        resolved_path = resolve_db_path(db_path)
        if resolved_path.exists():
            conn = _open_readonly_connection(resolved_path)
            try:
                row = conn.execute("SELECT MAX(fecha_corte) FROM sfc_tasas_credito").fetchone()
                if row and row[0] is not None:
                    fecha_corte_ref = row[0].isoformat()
            finally:
                conn.close()

    sim_input = BuyoutSimulationInput(
        balance_cop=balance_cop,
        current_rate_ea_pct=current_rate_ea_pct,
        target_rate_ea_pct=resolved_target_rate,
        remaining_months=remaining_months,
        transfer_costs_cop=transfer_costs_cop,
        monthly_insurance_current_cop=monthly_insurance_current_cop,
        monthly_insurance_target_cop=monthly_insurance_target_cop,
        discount_rate_ea_pct=discount_rate_ea_pct,
        include_schedules=include_schedules,
    )
    sim_result = compute_buyout_deterministic(sim_input)

    return McpBuyoutSimulationResponse(
        fecha_corte_referencia=fecha_corte_ref,
        target_rate_source=target_source,
        target_entity_reference=target_entity_ref,
        categoria_referencia=resolved_category,
        simulation=sim_result,
    )


# ---------------------------------------------------------------------------
# Definición del servidor FastMCP
# ---------------------------------------------------------------------------

mcp = FastMCP(
    name="radar-compra-cartera-co",
    instructions=(
        "Servidor oficial de datos de tasas SFC (Colombia) y motor financiero determinista "
        "para compra de cartera. Usa estas herramientas para consultar tasas reales vigentes "
        "y simular ahorros exactos; nunca realices aritmética financiera manualmente."
    ),
)


@mcp.tool(name="get_best_market_rates")
def get_best_market_rates(
    credit_category: str = "libre_inversion",
    remaining_months: int | None = None,
    only_fixed_rate: bool = False,
    exclude_entity: str | None = None,
    top_n: int = 5,
    cutoff_date: str | None = None,
    min_credits: int | None = None,
    filter_statistical_outliers: bool = True,
) -> dict[str, Any]:
    """Obtiene el ranking de las mejores tasas efectivas anuales (E.A.) representativas de la SFC.

    Excluye por defecto entidades con baja muestra (<10 créditos en consumo o <5 en vivienda)
    y tasas atípicas por debajo del 50% del promedio ponderado del mercado.
    """
    return query_best_market_rates(
        credit_category=credit_category,
        remaining_months=remaining_months,
        only_fixed_rate=only_fixed_rate,
        exclude_entity=exclude_entity,
        top_n=top_n,
        cutoff_date=cutoff_date,
        min_credits=min_credits,
        filter_statistical_outliers=filter_statistical_outliers,
    ).model_dump()


@mcp.tool(name="get_entity_rate_history")
def get_entity_rate_history(
    entity_name: str,
    credit_category: str = "libre_inversion",
    remaining_months: int | None = None,
    limit_cutoffs: int = 12,
) -> dict[str, Any]:
    """Consulta el historial de tasas E.A. de una entidad financiera frente al promedio y líder SFC."""
    return query_entity_rate_history(
        entity_name=entity_name,
        credit_category=credit_category,
        remaining_months=remaining_months,
        limit_cutoffs=limit_cutoffs,
    ).model_dump()


@mcp.tool(name="simulate_portfolio_buyout")
def simulate_portfolio_buyout(
    balance_cop: float,
    current_rate_ea_pct: float,
    remaining_months: int,
    target_rate_ea_pct: float | None = None,
    credit_category: str | None = None,
    exclude_entity: str | None = None,
    only_fixed_rate: bool = False,
    min_credits: int | None = None,
    transfer_costs_cop: float = 0.0,
    monthly_insurance_current_cop: float = 0.0,
    monthly_insurance_target_cop: float = 0.0,
    discount_rate_ea_pct: float = 10.0,
    include_schedules: bool = False,
) -> dict[str, Any]:
    """Simula determinísticamente Escenario A (actual) vs. B (bajar cuota) vs. C (bajar plazo).

    Si se omite `target_rate_ea_pct` y se entrega `credit_category`, toma automáticamente la
    mejor tasa representativa E.A. oficial de la SFC para ese segmento y plazo.
    """
    return run_buyout_simulation_service(
        balance_cop=balance_cop,
        current_rate_ea_pct=current_rate_ea_pct,
        remaining_months=remaining_months,
        target_rate_ea_pct=target_rate_ea_pct,
        credit_category=credit_category,
        exclude_entity=exclude_entity,
        only_fixed_rate=only_fixed_rate,
        min_credits=min_credits,
        transfer_costs_cop=transfer_costs_cop,
        monthly_insurance_current_cop=monthly_insurance_current_cop,
        monthly_insurance_target_cop=monthly_insurance_target_cop,
        discount_rate_ea_pct=discount_rate_ea_pct,
        include_schedules=include_schedules,
    ).model_dump()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ejecuta el servidor MCP del Radar de Compra de Cartera (Colombia)."
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http", "sse"),
        default="stdio",
        help="Transporte MCP (por defecto 'stdio' para clientes locales y LangGraph).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Host para transporte HTTP.")
    parser.add_argument("--port", type=int, default=8001, help="Puerto para transporte HTTP.")
    args = parser.parse_args()

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(transport=args.transport, host=args.host, port=args.port)


if __name__ == "__main__":
    main()