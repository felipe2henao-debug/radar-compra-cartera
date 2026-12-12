"""Cargador incremental optimizado de tasas oficiales de la SFC (datos.gov.co -> DuckDB).

Características:
- Inspección dinámica de esquema con `$limit=1` para tolerar cambios de columnas de la SFC.
- Agregación server-side en SoQL (tasa efectiva promedio ponderada por monto) para reducir
  ~1M filas crudas por corte a ~5K filas analíticas y mantener DuckDB liviano (<5 MB).
- Soporte nativo para `tipo_de_tasa` (fija en pesos vs. UVR) y `numero_de_creditos`.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb
import httpx

logger = logging.getLogger(__name__)

DATASETS: dict[str, str] = {
    "recent": "https://www.datos.gov.co/resource/qzsc-9esp.json",
    "historical": "https://www.datos.gov.co/resource/w9zh-vetq.json",
}

DATASET_IDS: dict[str, str] = {
    "recent": "qzsc-9esp",
    "historical": "w9zh-vetq",
}

DEFAULT_DB_PATH = Path("data/tasas_sfc.duckdb")
SOCRATA_PAGE_SIZE = 50_000
MAX_RETRIES = 4


class SchemaDetectionError(RuntimeError):
    """Error lanzado cuando el esquema de la SFC no contiene columnas mínimas requeridas."""


@dataclass(frozen=True)
class DetectedSchema:
    """Mapeo dinámico entre los campos reales de Socrata y el esquema canónico local."""

    raw_columns: tuple[str, ...]
    fecha_corte: str
    nombre_entidad: str
    rate_field: str
    amount_field: str | None
    credit_count_field: str | None
    tipo_entidad: str | None
    nombre_tipo_entidad: str | None
    codigo_entidad: str | None
    tipo_de_persona: str | None
    tipo_credito: str | None
    tipo_garantia: str | None
    producto_credito: str | None
    plazo_credito: str | None
    tipo_tasa: str | None


def _normalize_key(key: str) -> str:
    """Normaliza un nombre de columna a minúsculas ASCII para comparación tolerante."""
    decomposed = unicodedata.normalize("NFKD", key.strip().lower())
    ascii_only = decomposed.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "_", ascii_only).strip("_")


def _find_exact_or_fuzzy(
    raw_keys: list[str],
    exact_candidates: tuple[str, ...],
    required_tokens: tuple[str, ...] = (),
    excluded_tokens: tuple[str, ...] = (),
) -> str | None:
    """Busca una columna primero por coincidencia exacta/normalizada y luego por tokens."""
    norm_map = {_normalize_key(k): k for k in raw_keys}

    for candidate in exact_candidates:
        norm_candidate = _normalize_key(candidate)
        if norm_candidate in norm_map:
            return norm_map[norm_candidate]

    if required_tokens:
        for raw_key in raw_keys:
            norm = _normalize_key(raw_key)
            if all(tok in norm for tok in required_tokens) and not any(
                ex in norm for ex in excluded_tokens
            ):
                return raw_key

    return None


def detect_schema_from_sample(sample_row: dict[str, Any]) -> DetectedSchema:
    """Infiere el mapeo de columnas a partir de una fila de muestra (`$limit=1`)."""
    raw_keys = list(sample_row.keys())
    if not raw_keys:
        raise SchemaDetectionError("La respuesta de muestra ($limit=1) está vacía.")

    fecha_corte = _find_exact_or_fuzzy(
        raw_keys,
        exact_candidates=("fecha_corte",),
        required_tokens=("fecha", "corte"),
    )
    nombre_entidad = _find_exact_or_fuzzy(
        raw_keys,
        exact_candidates=("nombre_entidad",),
        required_tokens=("nombre", "entidad"),
        excluded_tokens=("tipo",),
    )

    # Detección dinámica de campo de tasa efectiva
    rate_field = (
        _find_exact_or_fuzzy(
            raw_keys,
            exact_candidates=(
                "tasa_efectiva_promedio_ponderada",
                "tasa_efectiva_promedio",
                "tasa_efectiva_promedio_ponderada_ea",
            ),
            required_tokens=("tasa", "efectiva"),
        )
        or _find_exact_or_fuzzy(
            raw_keys,
            exact_candidates=(),
            required_tokens=("tasa", "promedio"),
        )
        or _find_exact_or_fuzzy(
            raw_keys,
            exact_candidates=(),
            required_tokens=("tasa",),
            excluded_tokens=("tipo",),
        )
    )

    # Detección dinámica de campo de monto desembolsado
    amount_field = _find_exact_or_fuzzy(
        raw_keys,
        exact_candidates=(
            "montos_desembolsados",
            "monto_desembolsado",
            "valor_desembolsado",
        ),
        required_tokens=("monto",),
        excluded_tokens=("rango", "num", "nro", "cant", "credit"),
    ) or _find_exact_or_fuzzy(
        raw_keys,
        exact_candidates=(),
        required_tokens=("desembols",),
        excluded_tokens=("rango", "num", "nro", "cant", "credit", "tasa"),
    )

    # Detección dinámica de número de créditos desembolsados
    credit_count_field = _find_exact_or_fuzzy(
        raw_keys,
        exact_candidates=(
            "numero_de_creditos",
            "numero_de_cr_ditos",
            "numero_de_creditos_desembolsados",
            "numero_de_cr_ditos_desembolsados",
            "nro_creditos_desembolsados",
        ),
        required_tokens=("numero", "credit"),
        excluded_tokens=("monto", "valor", "tasa"),
    )

    missing = []
    if not fecha_corte:
        missing.append("fecha_corte")
    if not nombre_entidad:
        missing.append("nombre_entidad")
    if not rate_field:
        missing.append("tasa_efectiva")
    if missing:
        raise SchemaDetectionError(
            f"No se detectaron columnas obligatorias {missing} en el esquema: {raw_keys}"
        )

    return DetectedSchema(
        raw_columns=tuple(raw_keys),
        fecha_corte=fecha_corte,
        nombre_entidad=nombre_entidad,
        rate_field=rate_field,
        amount_field=amount_field,
        credit_count_field=credit_count_field,
        tipo_entidad=_find_exact_or_fuzzy(raw_keys, ("tipo_entidad",)),
        nombre_tipo_entidad=_find_exact_or_fuzzy(raw_keys, ("nombre_tipo_entidad",)),
        codigo_entidad=_find_exact_or_fuzzy(raw_keys, ("codigo_entidad", "c_digo_entidad")),
        tipo_de_persona=_find_exact_or_fuzzy(raw_keys, ("tipo_de_persona", "tipo_persona")),
        tipo_credito=_find_exact_or_fuzzy(
            raw_keys,
            ("tipo_de_cr_dito", "tipo_de_credito", "tipo_credito"),
            required_tokens=("tipo", "cr"),
        ),
        tipo_garantia=_find_exact_or_fuzzy(
            raw_keys,
            ("tipo_de_garant_a", "tipo_de_garantia", "tipo_garantia"),
            required_tokens=("garant",),
        ),
        producto_credito=_find_exact_or_fuzzy(
            raw_keys,
            ("producto_de_cr_dito", "producto_de_credito", "producto_credito"),
            required_tokens=("producto",),
        ),
        plazo_credito=_find_exact_or_fuzzy(
            raw_keys,
            ("plazo_de_cr_dito", "plazo_de_credito", "plazo_credito", "plazo"),
            required_tokens=("plazo",),
        ),
        tipo_tasa=_find_exact_or_fuzzy(
            raw_keys,
            ("tipo_de_tasa", "tipo_tasa"),
            required_tokens=("tipo", "tasa"),
        ),
    )


def _request_json_with_retry(
    client: httpx.Client,
    url: str,
    params: dict[str, Any],
) -> list[dict[str, Any]]:
    """Ejecuta GET contra la API Socrata con reintentos exponenciales ante 429/5xx."""
    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = client.get(url, params=params)
            if response.status_code in {429, 500, 502, 503, 504}:
                wait_seconds = 2 ** (attempt - 1)
                logger.warning(
                    "Socrata respondió HTTP %s (intento %s/%s). Reintentando en %ss...",
                    response.status_code,
                    attempt,
                    MAX_RETRIES,
                    wait_seconds,
                )
                time.sleep(wait_seconds)
                continue
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list):
                raise RuntimeError(f"Respuesta inesperada de Socrata: {type(payload).__name__}")
            return payload
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_error = exc
            wait_seconds = 2 ** (attempt - 1)
            logger.warning(
                "Error de red (%s) en intento %s/%s. Reintentando en %ss...",
                exc,
                attempt,
                MAX_RETRIES,
                wait_seconds,
            )
            time.sleep(wait_seconds)

    raise RuntimeError(f"Falló la consulta a {url} tras {MAX_RETRIES} intentos.") from last_error


def _parse_iso_date(raw_value: Any) -> date | None:
    """Convierte formatos de fecha Socrata (`YYYY-MM-DDTHH:MM:SS.000` o `YYYY-MM-DD`) a `date`."""
    if not raw_value:
        return None
    text = str(raw_value).strip()
    if len(text) >= 10:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            pass
    for fmt in ("%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def _parse_float(raw_value: Any) -> float | None:
    """Convierte números provenientes de Socrata (string con coma o punto) a float."""
    if raw_value is None:
        return None
    text = str(raw_value).strip().replace(",", ".")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_int(raw_value: Any) -> int | None:
    """Convierte conteos provenientes de Socrata a entero."""
    value = _parse_float(raw_value)
    return int(round(value)) if value is not None else None


def _clean_str(raw_value: Any) -> str | None:
    """Normaliza cadenas de texto eliminando espacios sobrantes."""
    if raw_value is None:
        return None
    cleaned = " ".join(str(raw_value).strip().split())
    return cleaned if cleaned else None


def init_duckdb(conn: duckdb.DuckDBPyConnection) -> None:
    """Crea tablas analíticas agregadas, metadatos de ingesta y vista de último corte."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sfc_tasas_credito (
            fecha_corte DATE NOT NULL,
            codigo_entidad VARCHAR,
            nombre_entidad VARCHAR NOT NULL,
            tipo_entidad VARCHAR,
            nombre_tipo_entidad VARCHAR,
            tipo_de_persona VARCHAR,
            tipo_credito VARCHAR,
            tipo_garantia VARCHAR,
            producto_credito VARCHAR,
            plazo_credito VARCHAR,
            tipo_tasa VARCHAR,
            tasa_efectiva_promedio_pct DOUBLE NOT NULL,
            monto_desembolsado_cop DOUBLE,
            numero_creditos BIGINT,
            registros_agregados BIGINT,
            dataset_id VARCHAR NOT NULL,
            ingested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        ALTER TABLE sfc_tasas_credito ADD COLUMN IF NOT EXISTS tipo_tasa VARCHAR;
        ALTER TABLE sfc_tasas_credito ADD COLUMN IF NOT EXISTS registros_agregados BIGINT;

        CREATE TABLE IF NOT EXISTS sfc_ingestion_log (
            dataset_id VARCHAR NOT NULL,
            fecha_corte DATE NOT NULL,
            rows_loaded BIGINT NOT NULL,
            rate_field_detected VARCHAR NOT NULL,
            amount_field_detected VARCHAR,
            credit_count_field_detected VARCHAR,
            loaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (dataset_id, fecha_corte)
        );

        ALTER TABLE sfc_ingestion_log
            ADD COLUMN IF NOT EXISTS credit_count_field_detected VARCHAR;

        CREATE OR REPLACE VIEW v_sfc_latest_rates AS
        SELECT *
        FROM sfc_tasas_credito
        WHERE fecha_corte = (SELECT MAX(fecha_corte) FROM sfc_tasas_credito);
        """
    )


def inspect_remote_schema(client: httpx.Client, dataset_url: str) -> DetectedSchema:
    """Consulta `$limit=1` en Socrata y devuelve el esquema detectado dinámicamente."""
    sample = _request_json_with_retry(client, dataset_url, params={"$limit": 1})
    if not sample:
        raise SchemaDetectionError(f"El dataset {dataset_url} no retornó registros en $limit=1.")
    return detect_schema_from_sample(sample[0])


def fetch_available_cutoffs(
    client: httpx.Client,
    dataset_url: str,
    fecha_col: str,
) -> list[tuple[date, str]]:
    """Lista las `fecha_corte` únicas disponibles en el endpoint Socrata ordenadas ascendentemente."""
    rows = _request_json_with_retry(
        client,
        dataset_url,
        params={
            "$select": fecha_col,
            "$group": fecha_col,
            "$order": f"{fecha_col} ASC",
            "$limit": 5000,
        },
    )
    cutoffs: list[tuple[date, str]] = []
    for row in rows:
        raw = row.get(fecha_col)
        parsed = _parse_iso_date(raw)
        if parsed and raw:
            cutoffs.append((parsed, str(raw)))
    return cutoffs


def fetch_cutoff_rows_aggregated(
    client: httpx.Client,
    dataset_url: str,
    schema: DetectedSchema,
    raw_cutoff: str,
    dataset_id: str,
) -> list[dict[str, Any]]:
    """Descarga un corte agregado directamente en Socrata con tasa ponderada por monto."""
    dim_specs: list[tuple[str, str | None]] = [
        ("fecha_corte", schema.fecha_corte),
        ("codigo_entidad", schema.codigo_entidad),
        ("nombre_entidad", schema.nombre_entidad),
        ("tipo_entidad", schema.tipo_entidad),
        ("nombre_tipo_entidad", schema.nombre_tipo_entidad),
        ("tipo_de_persona", schema.tipo_de_persona),
        ("tipo_credito", schema.tipo_credito),
        ("tipo_garantia", schema.tipo_garantia),
        ("producto_credito", schema.producto_credito),
        ("plazo_credito", schema.plazo_credito),
        ("tipo_tasa", schema.tipo_tasa),
    ]

    group_cols: list[str] = [col for _, col in dim_specs if col is not None]
    select_exprs: list[str] = list(group_cols)

    if schema.amount_field:
        select_exprs.append(
            f"sum({schema.rate_field} * {schema.amount_field}) AS weighted_rate_num"
        )
        select_exprs.append(f"sum({schema.amount_field}) AS monto_total")
    select_exprs.append(f"avg({schema.rate_field}) AS tasa_simple_avg")

    if schema.credit_count_field:
        select_exprs.append(f"sum({schema.credit_count_field}) AS total_creditos")
    select_exprs.append(f"count({schema.fecha_corte}) AS registros_agregados")

    where_clause = f"{schema.fecha_corte}='{raw_cutoff}' AND {schema.rate_field} IS NOT NULL"
    order_clause = ", ".join(group_cols)

    normalized_rows: list[dict[str, Any]] = []
    offset = 0

    while True:
        batch = _request_json_with_retry(
            client,
            dataset_url,
            params={
                "$select": ", ".join(select_exprs),
                "$where": where_clause,
                "$group": ", ".join(group_cols),
                "$order": order_clause,
                "$limit": SOCRATA_PAGE_SIZE,
                "$offset": offset,
            },
        )
        if not batch:
            break

        for row in batch:
            parsed_date = _parse_iso_date(row.get(schema.fecha_corte))
            entity_name = _clean_str(row.get(schema.nombre_entidad))
            if parsed_date is None or entity_name is None:
                continue

            monto_total = _parse_float(row.get("monto_total"))
            weighted_num = _parse_float(row.get("weighted_rate_num"))
            simple_avg = _parse_float(row.get("tasa_simple_avg"))

            if monto_total is not None and monto_total > 0 and weighted_num is not None:
                rate_val = round(weighted_num / monto_total, 6)
            elif simple_avg is not None:
                rate_val = round(simple_avg, 6)
            else:
                continue

            normalized_rows.append(
                {
                    "fecha_corte": parsed_date.isoformat(),
                    "codigo_entidad": _clean_str(row.get(schema.codigo_entidad))
                    if schema.codigo_entidad
                    else None,
                    "nombre_entidad": entity_name,
                    "tipo_entidad": _clean_str(row.get(schema.tipo_entidad))
                    if schema.tipo_entidad
                    else None,
                    "nombre_tipo_entidad": _clean_str(row.get(schema.nombre_tipo_entidad))
                    if schema.nombre_tipo_entidad
                    else None,
                    "tipo_de_persona": _clean_str(row.get(schema.tipo_de_persona))
                    if schema.tipo_de_persona
                    else None,
                    "tipo_credito": _clean_str(row.get(schema.tipo_credito))
                    if schema.tipo_credito
                    else None,
                    "tipo_garantia": _clean_str(row.get(schema.tipo_garantia))
                    if schema.tipo_garantia
                    else None,
                    "producto_credito": _clean_str(row.get(schema.producto_credito))
                    if schema.producto_credito
                    else None,
                    "plazo_credito": _clean_str(row.get(schema.plazo_credito))
                    if schema.plazo_credito
                    else None,
                    "tipo_tasa": _clean_str(row.get(schema.tipo_tasa))
                    if schema.tipo_tasa
                    else None,
                    "tasa_efectiva_promedio_pct": rate_val,
                    "monto_desembolsado_cop": monto_total,
                    "numero_creditos": _parse_int(row.get("total_creditos")),
                    "registros_agregados": _parse_int(row.get("registros_agregados")) or 1,
                    "dataset_id": dataset_id,
                }
            )

        if len(batch) < SOCRATA_PAGE_SIZE:
            break
        offset += SOCRATA_PAGE_SIZE

    return normalized_rows


def upsert_cutoff_to_duckdb(
    conn: duckdb.DuckDBPyConnection,
    cutoff_date: date,
    dataset_id: str,
    schema: DetectedSchema,
    rows: list[dict[str, Any]],
) -> int:
    """Reemplaza atómicamente los registros agregados de una `fecha_corte` en DuckDB."""
    if not rows:
        return 0

    with tempfile.TemporaryDirectory() as tmpdir:
        ndjson_path = Path(tmpdir) / f"{dataset_id}_{cutoff_date.isoformat()}.ndjson"
        with ndjson_path.open("w", encoding="utf-8") as fh:
            for item in rows:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")

        escaped_path = ndjson_path.as_posix().replace("'", "''")

        conn.execute("BEGIN TRANSACTION")
        try:
            conn.execute(
                """
                DELETE FROM sfc_tasas_credito
                WHERE dataset_id = ? AND fecha_corte = ?
                """,
                [dataset_id, cutoff_date],
            )
            conn.execute(
                f"""
                INSERT INTO sfc_tasas_credito (
                    fecha_corte,
                    codigo_entidad,
                    nombre_entidad,
                    tipo_entidad,
                    nombre_tipo_entidad,
                    tipo_de_persona,
                    tipo_credito,
                    tipo_garantia,
                    producto_credito,
                    plazo_credito,
                    tipo_tasa,
                    tasa_efectiva_promedio_pct,
                    monto_desembolsado_cop,
                    numero_creditos,
                    registros_agregados,
                    dataset_id,
                    ingested_at
                )
                SELECT
                    fecha_corte,
                    codigo_entidad,
                    nombre_entidad,
                    tipo_entidad,
                    nombre_tipo_entidad,
                    tipo_de_persona,
                    tipo_credito,
                    tipo_garantia,
                    producto_credito,
                    plazo_credito,
                    tipo_tasa,
                    tasa_efectiva_promedio_pct,
                    monto_desembolsado_cop,
                    numero_creditos,
                    registros_agregados,
                    dataset_id,
                    CURRENT_TIMESTAMP
                FROM read_json(
                    '{escaped_path}',
                    format = 'newline_delimited',
                    columns = {{
                        fecha_corte: 'DATE',
                        codigo_entidad: 'VARCHAR',
                        nombre_entidad: 'VARCHAR',
                        tipo_entidad: 'VARCHAR',
                        nombre_tipo_entidad: 'VARCHAR',
                        tipo_de_persona: 'VARCHAR',
                        tipo_credito: 'VARCHAR',
                        tipo_garantia: 'VARCHAR',
                        producto_credito: 'VARCHAR',
                        plazo_credito: 'VARCHAR',
                        tipo_tasa: 'VARCHAR',
                        tasa_efectiva_promedio_pct: 'DOUBLE',
                        monto_desembolsado_cop: 'DOUBLE',
                        numero_creditos: 'BIGINT',
                        registros_agregados: 'BIGINT',
                        dataset_id: 'VARCHAR'
                    }}
                )
                """
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO sfc_ingestion_log (
                    dataset_id,
                    fecha_corte,
                    rows_loaded,
                    rate_field_detected,
                    amount_field_detected,
                    credit_count_field_detected,
                    loaded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                [
                    dataset_id,
                    cutoff_date,
                    len(rows),
                    schema.rate_field,
                    schema.amount_field,
                    schema.credit_count_field,
                ],
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    return len(rows)


def run_incremental_load(
    dataset_name: str = "recent",
    db_path: Path = DEFAULT_DB_PATH,
    max_cutoffs: int | None = None,
    full_refresh: bool = False,
    inspect_only: bool = False,
) -> dict[str, Any]:
    """Ejecuta el pipeline incremental completo desde datos.gov.co hacia DuckDB."""
    if dataset_name not in DATASETS:
        raise ValueError(f"Dataset inválido: {dataset_name}. Usa: {list(DATASETS.keys())}")

    dataset_url = DATASETS[dataset_name]
    dataset_id = DATASET_IDS[dataset_name]

    headers: dict[str, str] = {"Accept": "application/json"}
    app_token = os.getenv("SOCRATA_APP_TOKEN")
    if app_token:
        headers["X-App-Token"] = app_token

    with httpx.Client(timeout=120.0, headers=headers, follow_redirects=True) as client:
        schema = inspect_remote_schema(client, dataset_url)
        logger.info(
            "Esquema detectado en %s -> tasa='%s', monto='%s', creditos='%s', tipo_tasa='%s'",
            dataset_id,
            schema.rate_field,
            schema.amount_field,
            schema.credit_count_field,
            schema.tipo_tasa,
        )

        if inspect_only:
            return {
                "dataset_id": dataset_id,
                "dataset_url": dataset_url,
                "detected_schema": schema.__dict__,
            }

        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = duckdb.connect(str(db_path))
        try:
            init_duckdb(conn)
            max_loaded_row = conn.execute(
                "SELECT MAX(fecha_corte) FROM sfc_tasas_credito WHERE dataset_id = ?",
                [dataset_id],
            ).fetchone()
            last_loaded_date: date | None = max_loaded_row[0] if max_loaded_row else None

            available_cutoffs = fetch_available_cutoffs(client, dataset_url, schema.fecha_corte)
            if not full_refresh and last_loaded_date is not None:
                pending = [(d, raw) for d, raw in available_cutoffs if d > last_loaded_date]
            else:
                pending = available_cutoffs

            if max_cutoffs is not None and max_cutoffs > 0:
                pending = pending[-max_cutoffs:]

            logger.info(
                "Cortes disponibles=%s | Último cargado=%s | Cortes pendientes=%s",
                len(available_cutoffs),
                last_loaded_date,
                len(pending),
            )

            total_rows = 0
            loaded_dates: list[str] = []
            for cutoff_date, raw_cutoff in pending:
                logger.info("Descargando corte agregado %s desde %s...", cutoff_date, dataset_id)
                rows = fetch_cutoff_rows_aggregated(
                    client,
                    dataset_url,
                    schema,
                    raw_cutoff,
                    dataset_id,
                )
                inserted = upsert_cutoff_to_duckdb(conn, cutoff_date, dataset_id, schema, rows)
                total_rows += inserted
                loaded_dates.append(cutoff_date.isoformat())
                logger.info("Corte %s cargado: %s filas agregadas.", cutoff_date, inserted)

            summary_row = conn.execute(
                """
                SELECT COUNT(*), MIN(fecha_corte), MAX(fecha_corte)
                FROM sfc_tasas_credito
                """
            ).fetchone()
            total_in_db = summary_row[0] if summary_row else 0
            min_date = summary_row[1].isoformat() if summary_row and summary_row[1] else None
            max_date = summary_row[2].isoformat() if summary_row and summary_row[2] else None

            return {
                "dataset_id": dataset_id,
                "db_path": str(db_path),
                "cutoffs_loaded": loaded_dates,
                "rows_inserted_this_run": total_rows,
                "total_rows_in_db": total_in_db,
                "db_min_fecha_corte": min_date,
                "db_max_fecha_corte": max_date,
                "rate_field_detected": schema.rate_field,
                "amount_field_detected": schema.amount_field,
                "credit_count_field_detected": schema.credit_count_field,
                "tipo_tasa_detected": schema.tipo_tasa,
            }
        finally:
            conn.close()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )
    parser = argparse.ArgumentParser(
        description="Carga incremental agregada de tasas activas SFC (datos.gov.co) a DuckDB."
    )
    parser.add_argument(
        "--dataset",
        choices=list(DATASETS.keys()),
        default="recent",
        help="Dataset Socrata a consultar ('recent' = qzsc-9esp, 'historical' = w9zh-vetq).",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Ruta del archivo DuckDB destino.",
    )
    parser.add_argument(
        "--max-cutoffs",
        type=int,
        default=None,
        help="Limita la carga a los últimos N cortes pendientes.",
    )
    parser.add_argument(
        "--full-refresh",
        action="store_true",
        help="Reprocesa todos los cortes disponibles aunque ya existan en DuckDB.",
    )
    parser.add_argument(
        "--inspect-only",
        action="store_true",
        help="Solo ejecuta $limit=1 e imprime el esquema detectado sin escribir en DuckDB.",
    )
    args = parser.parse_args()

    result = run_incremental_load(
        dataset_name=args.dataset,
        db_path=args.db_path,
        max_cutoffs=args.max_cutoffs,
        full_refresh=args.full_refresh,
        inspect_only=args.inspect_only,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()