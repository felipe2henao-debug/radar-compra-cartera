# Radar de Compra de Cartera y Arbitraje de Tasas (Colombia)

[![CI — Tests & Numeric Fidelity Evals](https://github.com/felipe2henao-debug/radar-compra-cartera/actions/workflows/ci.yml/badge.svg)](https://github.com/felipe2henao-debug/radar-compra-cartera/actions/workflows/ci.yml)
[![Update SFC Rates (DuckDB Weekly)](https://github.com/felipe2henao-debug/radar-compra-cartera/actions/workflows/update_sfc_rates.yml/badge.svg)](https://github.com/felipe2henao-debug/radar-compra-cartera/actions/workflows/update_sfc_rates.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)
![License: MIT](https://img.shields.io/badge/license-MIT-emerald.svg)

[![Live Demo — Render](https://img.shields.io/badge/demo%20en%20vivo-radar--compra--cartera--co.onrender.com-10b981?style=for-the-badge)](https://radar-compra-cartera-co.onrender.com/)

> **Pruébalo ahora sin instalar nada:** [https://radar-compra-cartera-co.onrender.com/](https://radar-compra-cartera-co.onrender.com/)
> *(Alojado en plan gratuito; si estuvo inactivo, la primera carga puede tardar ~30 segundos en despertar).*

![Tarjeta de Ahorro — Radar de Compra de Cartera Colombia](app/static/og-card.png)

Proyecto **open-source** diseñado para el ciudadano en Colombia que permite comparar su crédito actual (*libre inversión, tarjeta de crédito, vivienda en pesos/UVR, libranza, vehículo o rotativo*) frente a las mejores tasas reales reportadas oficialmente ante la **Superintendencia Financiera de Colombia (SFC)**.

En segundos entrega:
1. **Arbitraje real de mercado:** cuánto dinero en intereses estás perdiendo frente a los bancos con mejores tasas vigentes (`fecha_corte` oficial SFC).
2. **Simulación exacta A vs. B vs. C:** mantener deuda actual (**A**) vs. compra de cartera manteniendo plazo para bajar cuota (**B**) vs. compra de cartera manteniendo cuota para reducir plazo (**C**), incluyendo **VPN del ahorro**, costos de traslado y diferencial de seguro de vida deudores.
3. **Kit de negociación ciudadano:** tarjeta visual compartible descargable en **PNG**, alertas de letra pequeña / costos ocultos y **carta formal de retención / mejora de tasa** enmarcada en la **Ley 1328 de 2009**.

---

## Principios de ingeniería no negociables

- **Cero aritmética en el LLM:** toda conversión de tasas (`E.A.`, `M.V.`, `N.A.M.V.`), tabla de amortización francesa, punto de equilibrio y VPN se ejecuta en Python determinista (`Decimal` + `ROUND_HALF_UP`) en `src/finance/calculator.py`.
- **Evaluaciones automáticas de fidelidad numérica:** `tests/evals/test_numeric_fidelity.py` audita cada cifra (`COP`, `%`, `pbs`, meses y `fecha_corte`) generada por el nodo negociador contra el motor determinista.
- **Privacidad por diseño:** el texto de extractos y los PDFs se procesan en memoria volátil (`io.BytesIO`), redactando nombres, cédulas, NIT, cuentas, tarjetas, correos, teléfonos y direcciones antes de invocar cualquier LLM. No se guarda ningún dato del usuario.
- **Datos 100% reales y trazables:** fuente oficial `datos.gov.co` (API Socrata `qzsc-9esp`), con agregación *server-side* ponderada por monto desembolsado, separación estricta **Pesos (`FS`) vs. UVR (`VUVR`)** y filtros de representatividad estadística anti-outliers.

---

## Arquitectura del sistema

```mermaid
flowchart LR
    subgraph DATA["1. Datos Oficiales (Semanal via GitHub Actions)"]
        SFC["datos.gov.co (SFC)<br/>API Socrata qzsc-9esp"]
        LOADER["src/ingestion/sfc_loader.py<br/>Inspección $limit=1 + SoQL Ponderado"]
        DB[("data/tasas_sfc.duckdb<br/>&lt; 2 MB · Read-Only")]
        SFC --> LOADER --> DB
    end

    subgraph CORE["2. Herramientas Deterministas & MCP"]
        CALC["src/finance/calculator.py<br/>Decimal · E.A./M.V. · Escenarios A/B/C · VPN"]
        MCP["src/mcp_server/server.py<br/>FastMCP (3 Tools)<br/>Anti-outliers + COP vs UVR"]
        DB --> MCP
        CALC --> MCP
    end

    subgraph AGENTS["3. Orquestación LangGraph (4 Nodos)"]
        PII["src/agents/pii_redactor.py<br/>Redacción PII en RAM"]
        N1["1. extractor_node<br/>Normalización determinista E.A."]
        N2["2. market_analyst_node<br/>Cliente FastMCP"]
        N3["3. financial_simulator_node<br/>Motor Determinista"]
        N4["4. negotiator_node<br/>Diagnóstico + Tarjeta + Carta Ley 1328"]
        PII --> N1 --> N2 --> N3 --> N4
        MCP <--> N2
        CALC --> N3
    end

    subgraph WEB["4. App Ciudadana & Calidad"]
        API["app/main.py<br/>FastAPI (RAM-only)"]
        UI["app/static/<br/>HTML5 + Tailwind + JS<br/>Tarjeta PNG + Copiar Carta"]
        EVALS["tests/evals/<br/>Auditor Cero Alucinación"]
        UI <--> API <--> PII
        N4 --> API
        N4 -.-> EVALS
    end
    ```

---

## Instalación y ejecución rápida (local o GitHub Codespaces)

```bash
# 1. Clonar repositorio
git clone https://github.com/felipe2henao-debug/radar-compra-cartera.git
cd radar-compra-cartera

# 2. Crear entorno virtual e instalar todo el stack
python3 -m venv .venv
source .venv/bin/activate  # En Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e ".[all]"

# 3. (Opcional) Actualizar tasas SFC más recientes en DuckDB
python -m src.ingestion.sfc_loader --dataset recent

# 4. Ejecutar la aplicación web (FastAPI + Frontend nativo)
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Abre en tu navegador: **`http://localhost:8000`** (en GitHub Codespaces, haz clic en la notificación de puerto `8000` o en la pestaña **Ports**).

### Habilitar Gemini IA (opcional)
El proyecto funciona al 100% sin llaves externas mediante plantillas deterministas. Si deseas activar la extracción y redacción asistida por Gemini (`langchain-google-genai`), crea un archivo `.env` basado en `.env.example`:

```env
GOOGLE_API_KEY=tu_api_key_de_google_ai_studio
GEMINI_MODEL=gemini-2.5-flash
```

---

## Uso del servidor MCP (`fastmcp`)

Puedes conectar este repositorio como servidor **Model Context Protocol** desde clientes compatibles (Claude Desktop, Cursor, agentes LangGraph):

```bash
# Transporte stdio (por defecto)
python -m src.mcp_server.server

# Transporte HTTP Streamable
python -m src.mcp_server.server --transport streamable-http --port 8001
```

Herramientas expuestas:
- `get_best_market_rates`: ranking ponderado por monto en el último corte SFC (con filtros anti-outliers y separación Pesos/UVR).
- `get_entity_rate_history`: evolución histórica semanal de una entidad vs. promedio y líder de mercado.
- `simulate_portfolio_buyout`: simulación exacta A vs. B vs. C alimentada automáticamente con la mejor tasa SFC vigente.

---

## Pruebas unitarias y evaluaciones de fidelidad numérica

```bash
# Suite completa: motor financiero + MCP + LangGraph + FastAPI + Evals numéricos
pytest --cov=src --cov-report=term-missing

# (Opcional) Auditar fidelidad numérica contra Gemini en vivo
GOOGLE_API_KEY="tu_key" RUN_LIVE_LLM_EVALS=1 pytest tests/evals/test_numeric_fidelity.py -k live_gemini -v
```

---

## Estructura del repositorio

```text
├── .github/workflows/
│   ├── ci.yml                        # Pruebas y evals en cada push/PR
│   └── update_sfc_rates.yml          # Actualización semanal automática de DuckDB
├── app/
│   ├── main.py                       # Backend FastAPI (procesamiento en RAM)
│   └── static/
│       ├── index.html                # Frontend nativo HTML5 + Tailwind CSS
│       └── app.js                    # Calculadora, tarjeta PNG (Canvas) y carta
├── data/
│   └── tasas_sfc.duckdb              # Base analítica oficial SFC (~1.6 MB)
├── src/
│   ├── ingestion/sfc_loader.py       # Ingesta incremental SoQL -> DuckDB
│   ├── finance/calculator.py         # Motor financiero determinista (Decimal)
│   ├── mcp_server/server.py          # Servidor FastMCP (3 tools)
│   └── agents/                       # Redactor PII, schemas, prompts y LangGraph
└── tests/
    ├── test_calculator.py
    ├── test_mcp_server.py
    ├── test_agents.py
    ├── test_api.py
    └── evals/test_numeric_fidelity.py
```

---

## Descargo de responsabilidad

Las tasas de interés mostradas corresponden a **promedios ponderados históricos reportados por las entidades vigiladas a la Superintendencia Financiera de Colombia (SFC)** en `datos.gov.co` (dataset `qzsc-9esp`). Esta herramienta es de carácter informativo y educativo; no constituye asesoría financiera personalizada ni garantiza aprobación de crédito. La tasa final ofrecida depende del estudio de riesgo, perfil crediticio y políticas vigentes de cada entidad financiera.

Licencia **MIT**.