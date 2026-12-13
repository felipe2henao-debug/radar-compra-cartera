"""Backend ligero en FastAPI para el Radar de Compra de Cartera y Arbitraje de Tasas (Colombia).

Principios de diseño:
- Privacidad por diseño: el texto de extractos y archivos PDF se procesan estrictamente
  en memoria volátil (RAM) sin escritura a disco ni registro de contenido en logs.
- Cero aritmética en el LLM: toda simulación se delega al grafo LangGraph -> MCP -> calculator.py.
- Trazabilidad SFC: cada respuesta expone `fecha_corte` oficial y descargo regulatorio.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import duckdb
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src.agents.graph import run_radar_pipeline
from src.agents.schemas import ManualCreditInput, RadarPipelineOutput
from src.mcp_server.server import (
    SFC_OFFICIAL_DISCLAIMER,
    BestMarketRatesResponse,
    query_best_market_rates,
    resolve_db_path,
)

load_dotenv()

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
MAX_PDF_BYTES = 5 * 1024 * 1024  # 5 MB en memoria

app = FastAPI(
    title="Radar de Compra de Cartera y Arbitraje de Tasas (Colombia)",
    description=(
        "Herramienta open-source con datos oficiales de la Superintendencia Financiera de "
        "Colombia (SFC), motor financiero determinista, servidor MCP y agentes LangGraph."
    ),
    version="0.1.0",
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Contratos de entrada/salida de endpoints HTTP
# ---------------------------------------------------------------------------


class HealthResponse(BaseModel):
    status: str
    db_available: bool
    db_max_fecha_corte: str | None
    db_total_rows: int
    llm_configured: bool
    disclaimer: str = SFC_OFFICIAL_DISCLAIMER


class ManualAnalyzeRequest(ManualCreditInput):
    """Payload JSON para simulación directa desde formulario manual."""

    use_llm: bool = Field(
        default=True,
        description="Si existe GOOGLE_API_KEY, redacta diagnóstico y carta con Gemini; si no, usa plantilla determinista.",
    )


class StatementAnalyzeRequest(BaseModel):
    """Payload JSON para pegar el texto de un extracto (anonimizado en RAM)."""

    raw_statement_text: str = Field(..., min_length=20, max_length=40_000)
    use_llm: bool = Field(default=True)


# ---------------------------------------------------------------------------
# Rutas Web y API
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
def serve_frontend() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Frontend no encontrado en app/static/index.html")
    return FileResponse(str(index_path))


@app.get("/api/health", response_model=HealthResponse)
def health_check() -> HealthResponse:
    """Informa estado de DuckDB, fecha de corte SFC más reciente y disponibilidad de LLM."""
    db_path = resolve_db_path()
    llm_ready = bool(os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY"))

    if not db_path.exists():
        return HealthResponse(
            status="degraded",
            db_available=False,
            db_max_fecha_corte=None,
            db_total_rows=0,
            llm_configured=llm_ready,
        )

    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        row = conn.execute(
            "SELECT COUNT(*), MAX(fecha_corte) FROM sfc_tasas_credito"
        ).fetchone()
        total_rows = int(row[0]) if row and row[0] is not None else 0
        max_date = row[1].isoformat() if row and row[1] is not None else None
    finally:
        conn.close()

    return HealthResponse(
        status="ok",
        db_available=True,
        db_max_fecha_corte=max_date,
        db_total_rows=total_rows,
        llm_configured=llm_ready,
    )


@app.get("/api/rates", response_model=BestMarketRatesResponse)
def get_market_rates_endpoint(
    credit_category: str = Query(default="libre_inversion"),
    remaining_months: int | None = Query(default=None, ge=1, le=480),
    only_fixed_rate: bool = Query(default=True),
    exclude_entity: str | None = Query(default=None),
    top_n: int = Query(default=5, ge=1, le=15),
) -> BestMarketRatesResponse:
    """Consulta el ranking vigente de mejores tasas oficiales SFC en DuckDB."""
    try:
        return query_best_market_rates(
            credit_category=credit_category,
            remaining_months=remaining_months,
            only_fixed_rate=only_fixed_rate,
            exclude_entity=exclude_entity,
            top_n=top_n,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/analyze/manual", response_model=RadarPipelineOutput)
def analyze_manual_credit(payload: ManualAnalyzeRequest) -> RadarPipelineOutput:
    """Ejecuta el grafo LangGraph de 4 nodos desde los datos ingresados en el formulario."""
    manual_data = ManualCreditInput.model_validate(payload.model_dump(exclude={"use_llm"}))
    try:
        return run_radar_pipeline(
            manual_input=manual_data,
            use_llm=payload.use_llm,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/analyze/statement", response_model=RadarPipelineOutput)
def analyze_statement_text(payload: StatementAnalyzeRequest) -> RadarPipelineOutput:
    """Anonimiza PII en memoria volátil y ejecuta el grafo LangGraph sobre un extracto pegado."""
    try:
        return run_radar_pipeline(
            raw_statement_text=payload.raw_statement_text,
            use_llm=payload.use_llm,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/analyze/pdf", response_model=RadarPipelineOutput)
async def analyze_statement_pdf(
    file: UploadFile = File(...),
    use_llm: bool = Form(default=True),
) -> RadarPipelineOutput:
    """Lee un extracto PDF exclusivamente en memoria (RAM), redacta PII y ejecuta el pipeline."""
    filename = (file.filename or "").lower()
    if not filename.endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Solo se admiten archivos con extensión .pdf.")

    pdf_bytes = await file.read()
    await file.close()

    if not pdf_bytes:
        raise HTTPException(status_code=400, detail="El archivo PDF está vacío.")
    if len(pdf_bytes) > MAX_PDF_BYTES:
        raise HTTPException(
            status_code=413,
            detail="El archivo PDF supera el límite máximo permitido de 5 MB.",
        )

    try:
        result = run_radar_pipeline(
            raw_pdf_bytes=pdf_bytes,
            use_llm=use_llm,
        )
        return result
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        # Limpieza explícita en memoria volátil
        del pdf_bytes