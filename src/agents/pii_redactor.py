"""Redactor de PII en memoria volátil para extractos bancarios colombianos.

Reglas de privacidad por diseño:
- Nunca escribe texto crudo ni redactado en disco ni en logs.
- Procesa archivos PDF exclusivamente desde `io.BytesIO` en memoria RAM.
- Redacta nombres (en línea y multilínea), cédulas, NIT, cuentas, obligaciones, tarjetas,
  códigos de barras de recaudo, correos, teléfonos y direcciones sin alterar saldos ni tasas.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass

from pypdf import PdfReader


@dataclass(frozen=True)
class RedactionResult:
    """Resultado en memoria de la anonimización de un texto o extracto bancario."""

    redacted_text: str
    redactions_by_type: dict[str, int]
    total_redactions: int


_EMAIL_PATTERN = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
    re.IGNORECASE,
)

# Códigos de barras GS1-128 en extractos colombianos (contienen número de obligación y valor)
_BARCODE_PATTERN = re.compile(r"\(415\)\d[\d()\.\-\s]{12,80}")

# Números de tarjeta completos (13-19 dígitos) o enmascarados (**** 1234 / XXXX-5678)
_CARD_FULL_PATTERN = re.compile(r"(?<!\$)\b(?:\d{4}[\s-]){3}\d{1,7}\b")
_CARD_MASKED_PATTERN = re.compile(
    r"(?:\*{4,}|\bX{4,})[\s-]*(?:\*{4,}|X{4,})?[\s-]*\d{4}\b",
    re.IGNORECASE,
)

# Etiquetas típicas de extractos colombianos seguidas del número de obligación/cuenta
_ACCOUNT_LABELED_PATTERN = re.compile(
    r"(\b(?:obligaci[oó]n|no\.?\s+del\s+cr[eé]dito|extracto\s+cr[eé]dito(?:\s+hipotecario)?|"
    r"cr[eé]dito|cuenta|producto|pagar[eé]|contrato|referencia\s+de\s+pago)"
    r"\s*(?:n[o°º]\.?|n\.|#|n[uú]mero)?\s*[:\|\-]?\s*)"
    r"((?=(?:[A-Z0-9\-\*]*\d){6})[A-Z0-9\-\*]{6,26})",
    re.IGNORECASE,
)

# Números largos de obligación aislados tipo Davivienda (12-18 dígitos con guion verificador)
_LONG_LOAN_ID_PATTERN = re.compile(r"(?<!\$)\b\d{12,18}-\d\b")

# Cédula de ciudadanía, cédula de extranjería o NIT en Colombia
_DOC_ID_PATTERN = re.compile(
    r"(\b(?:c\.?\s*c\.?|c\.?\s*e\.?|c[eé]dula(?:\s+de\s+ciudadan[ií]a)?|nit|"
    r"documento(?:\s+de\s+identidad|\s+no\.?)?|identificaci[oó]n)\s*(?:n[o°º]\.?|n\.|#)?\s*[:\|\-]?\s*)"
    r"(\d{1,3}(?:[.,]\d{3}){1,3}(?:-\d)?|\d{6,12}(?:-\d)?)",
    re.IGNORECASE,
)

# Teléfonos celulares (3XX...) y fijos colombianos (60X...) con o sin +57
_PHONE_PATTERN = re.compile(
    r"(?<![\d\$])(?:\+57[\s-]?|\b57[\s-]?)?(?:3\d{2}|60[1-8])[\s-]?\d{3}[\s-]?\d{4}\b"
)

# Nombres en la misma línea tras encabezados comunes
_NAME_LABELED_PATTERN = re.compile(
    r"((?i:\b(?:titular|cliente|deudor|nombre(?:\s+completo)?|se[ñn]or(?:\(a\))?|"
    r"estimad[oa](?:\(a\))?|apreciad[oa](?:\(a\))?\s+cliente|apreciad[oa](?:\(a\))?))"
    r"[ \t]*[:\|\-][ \t]*)"
    r"([A-ZÁÉÍÓÚÑ][A-Za-zÁÉÍÓÚÑáéíóúñ]+"
    r"(?:[ \t]+(?:(?:de|del|la|las|los|y)[ \t]+)?[A-ZÁÉÍÓÚÑ][A-Za-zÁÉÍÓÚÑáéíóúñ]+){1,4})"
)

# Nombres en la línea siguiente tras "Apreciado Cliente" o "Cliente:" (formato Davivienda/otros)
_NAME_MULTILINE_PATTERN = re.compile(
    r"((?i:\b(?:apreciad[oa]\s+cliente|titular|cliente))[ \t]*[:\-]?[ \t]*\n[ \t\|]*)"
    r"([A-ZÁÉÍÓÚÑ]{2,}(?:[ \t]+[A-ZÁÉÍÓÚÑ]{2,}){1,4})"
)

# Direcciones físicas colombianas
_ADDRESS_PATTERN = re.compile(
    r"\b(?:calle|cll?\.?|carrera|cra\.?|kr\.?|avenida|av\.?|transversal|tv\.?|"
    r"diagonal|dg\.?|autopista)\s+\d+[A-Za-z]?(?:\s+(?:bis|norte|sur|este|oeste))?"
    r"\s*(?:#|no\.?|n[uú]mero)\s*\d+[A-Za-z]?\s*[-–]\s*\d+"
    r"(?:[\s,]+(?:apto\.?|apartamento|torre|int\.?|interior|casa|bloque|piso|of\.?)\s*[A-Za-z0-9-]+)*",
    re.IGNORECASE,
)


def _sub_and_count(
    pattern: re.Pattern[str],
    replacement: str,
    text: str,
) -> tuple[str, int]:
    return pattern.subn(replacement, text)


def redact_pii_in_memory(raw_text: str) -> RedactionResult:
    """Redacta PII en memoria volátil conservando saldos, tasas y plazos del extracto."""
    if not raw_text:
        return RedactionResult(redacted_text="", redactions_by_type={}, total_redactions=0)

    text = raw_text
    counts: dict[str, int] = {}

    steps: list[tuple[str, re.Pattern[str], str]] = [
        ("email", _EMAIL_PATTERN, "[EMAIL_REDACTADO]"),
        ("codigo_barras", _BARCODE_PATTERN, "[CODIGO_BARRAS_REDACTADO]"),
        ("tarjeta", _CARD_FULL_PATTERN, "[TARJETA_REDACTADA]"),
        ("tarjeta_enmascarada", _CARD_MASKED_PATTERN, "[TARJETA_REDACTADA]"),
        ("documento_id", _DOC_ID_PATTERN, r"\1[DOCUMENTO_REDACTADO]"),
        ("cuenta_obligacion", _ACCOUNT_LABELED_PATTERN, r"\1[CUENTA_REDACTADA]"),
        ("obligacion_larga", _LONG_LOAN_ID_PATTERN, "[CUENTA_REDACTADA]"),
        ("telefono", _PHONE_PATTERN, "[TELEFONO_REDACTADO]"),
        ("direccion", _ADDRESS_PATTERN, "[DIRECCION_REDACTADA]"),
        ("nombre_titular", _NAME_LABELED_PATTERN, r"\1[NOMBRE_REDACTADO]"),
        ("nombre_multilinea", _NAME_MULTILINE_PATTERN, r"\1[NOMBRE_REDACTADO]"),
    ]

    for key, pattern, repl in steps:
        text, n = _sub_and_count(pattern, repl, text)
        if n > 0:
            counts[key] = n

    return RedactionResult(
        redacted_text=text,
        redactions_by_type=counts,
        total_redactions=sum(counts.values()),
    )


def extract_redacted_text_from_pdf_bytes(
    pdf_bytes: bytes,
    max_pages: int = 10,
) -> RedactionResult:
    """Extrae texto de un PDF bancario en memoria (`BytesIO`) y redacta PII de inmediato."""
    if not pdf_bytes:
        raise ValueError("El archivo PDF está vacío.")

    reader = PdfReader(io.BytesIO(pdf_bytes))
    raw_chunks: list[str] = []
    for page in reader.pages[:max_pages]:
        extracted = page.extract_text() or ""
        if extracted.strip():
            raw_chunks.append(extracted)

    combined = "\n".join(raw_chunks)
    result = redact_pii_in_memory(combined)
    del combined
    del raw_chunks
    return result
