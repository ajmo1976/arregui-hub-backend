import base64
import io
import json
import logging
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Tuple

import requests
from pypdf import PdfReader, PdfWriter
from sqlalchemy.orm import joinedload
from sqlmodel import Session, select

from ..core.config import settings
from ..models.currency_models import ExchangeRate
from ..models.inventory_models import Product, Provider, ProviderProductAlias
from ..models.system_models import SystemParameter
from ..schemas.inventory_schemas import ParsedInvoiceItem, ParsedInvoiceResponse, ParsedPaymentResponse

logger = logging.getLogger(__name__)

GEMINI_MODELS = [
    "gemini-flash-latest",
    "gemini-3-flash-preview",
    "gemini-2.5-flash-lite",
]

# For digital PDFs whose text was already extracted cleanly by pypdf (no OCR needed),
# flash-lite is 4-5x faster on large multi-page tables while keeping high JSON accuracy.
FAST_TEXT_MODELS = [
    "gemini-2.5-flash-lite",
    "gemini-flash-latest",
]

PDF_CHUNK_SIZE = 3
BUYER_RUC_NORMALIZED = "J002067012"
BUYER_NAME_TOKENS = ("inversiones arregui", "arregui c a", "arregui ca")

EXPENSE_CATEGORIES = [
    "Honorarios Profesionales",
    "Contabilidad",
    "Sistemas / TI",
    "RRHH / Cestaticket",
    "Salud Ocupacional",
    "Mantenimiento",
    "Decoración / Mobiliario",
    "Servicios Básicos",
    "Impuestos / Tasas",
    "Otros Gastos",
]


def normalize_text(value: Optional[str]) -> str:
    if not value:
        return ""
    nfkd = unicodedata.normalize("NFKD", value)
    ascii_str = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-zA-Z0-9\s]", " ", ascii_str).lower()
    return re.sub(r"\s+", " ", cleaned).strip()


def normalize_ruc(value: Optional[str]) -> str:
    if not value:
        return ""
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def normalize_code(value: Optional[str]) -> str:
    if not value:
        return ""
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def parse_number(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return default
    s = re.sub(r"[^\d.,\-]", "", s)
    if not s:
        return default
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts[-1]) <= 2:
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return default


def detect_units_per_pack(description: str, ai_units: Any = None) -> int:
    try:
        if ai_units is not None and int(ai_units) > 1:
            return int(ai_units)
    except (ValueError, TypeError):
        pass
    if not description:
        return 1
    m = re.search(
        r"(?:x|\*|/)\s*(\d{1,3})\s*(?:un|und|unid|pza|pzas|u|bot|lat|pq|paq|bol)\b",
        description,
        re.IGNORECASE,
    )
    if m:
        val = int(m.group(1))
        if 1 < val <= 500:
            return val
    return 1


def is_buyer_entity(name: Optional[str], ruc: Optional[str]) -> bool:
    norm_ruc = normalize_ruc(ruc)
    if norm_ruc and norm_ruc == BUYER_RUC_NORMALIZED:
        return True
    norm_name = normalize_text(name)
    if norm_name and any(tok in norm_name for tok in BUYER_NAME_TOKENS):
        return True
    return False


def _split_pdf_chunks(
    pdf_bytes: bytes,
    page_from: Optional[int] = None,
    page_to: Optional[int] = None,
) -> Tuple[List[Tuple[bytes, Optional[str], str]], int, str]:
    """
    Splits a PDF into chunks for fast parallel processing.
    For each chunk, returns (chunk_pdf_bytes, extracted_text_or_none, page_label).
    If the chunk has clean digital text (>= 80 chars/page), extracted_text is populated
    so Gemini can parse it directly as text (5-10x faster and more accurate than vision).
    """
    reader = PdfReader(io.BytesIO(pdf_bytes))
    total_pages = len(reader.pages)
    if total_pages == 0:
        return [(pdf_bytes, None, "1")], 0, ""

    start_idx = max(0, (page_from - 1)) if page_from else 0
    end_idx = min(total_pages, page_to) if page_to else total_pages
    if start_idx >= end_idx:
        start_idx = 0
        end_idx = total_pages

    num_selected = end_idx - start_idx
    page_range_str = f"{start_idx + 1}-{end_idx}" if num_selected > 1 else f"{start_idx + 1}"

    # Use 2-page chunks when PDF has > 4 pages so parallel workers stay fast & avoid output truncation
    chunk_size = 2 if num_selected > 4 else PDF_CHUNK_SIZE

    chunks: List[Tuple[bytes, Optional[str], str]] = []
    for chunk_start in range(start_idx, end_idx, chunk_size):
        chunk_end = min(chunk_start + chunk_size, end_idx)
        writer = PdfWriter()
        page_texts: List[str] = []
        total_chars = 0
        for p_idx in range(chunk_start, chunk_end):
            page = reader.pages[p_idx]
            writer.add_page(page)
            try:
                txt = (page.extract_text() or "").strip()
            except Exception:
                txt = ""
            total_chars += len(txt)
            page_texts.append(f"=== PÁGINA {p_idx + 1} ===\n{txt}")

        buf = io.BytesIO()
        writer.write(buf)
        pages_in_chunk = chunk_end - chunk_start
        label = f"{chunk_start + 1}-{chunk_end}" if pages_in_chunk > 1 else f"{chunk_start + 1}"
        # Use fast text mode when PDF contains genuine digital text
        extracted_text = "\n\n".join(page_texts) if (total_chars / max(1, pages_in_chunk)) >= 80 else None
        chunks.append((buf.getvalue(), extracted_text, label))

    return chunks, total_pages, page_range_str


def _build_prompt(providers_ctx: str, products_ctx: str, mode: str = "inventory", chunk_note: str = "") -> str:
    categories_str = ", ".join(EXPENSE_CATEGORIES)
    catalog_section = (
        f"\nPRODUCTOS REGISTRADOS EN CATÁLOGO (id|sku|nombre|unidad|exento):\n{products_ctx}\n"
        if mode != "expense"
        else "\n(Modo Factura de Gasto / Servicio: NO hace falta emparejar productos del catálogo; deja matched_product_id=null.)\n"
    )

    return f"""Eres un experto contable venezolano especializado en lectura y extracción estructurada de facturas fiscales (hoja carta, forma libre, tickets térmicos SENIAT), facturas de servicios/honorarios, notas de entrega y controles de entrega para el sistema ArreguiHub.
{chunk_note}
Debes analizar las imágenes/PDF adjuntas y devolver ÚNICAMENTE un JSON válido siguiendo estrictamente las reglas y el esquema indicado.

REGLAS CRÍTICAS:
1. PROVEEDOR EMISOR vs COMPRADOR:
   - La empresa compradora es "INVERSIONES ARREGUI C.A." (RIF J-00206701-2). NUNCA devuelvas a Inversiones Arregui, su RIF ni su dirección como proveedor.
   - Extrae el nombre/razón social (`provider_name`), el RIF (`provider_ruc`, ej. J-00327444-5, V-06979528-1, J-40249463-7, J-50235467-0) y la dirección fiscal completa (`provider_address`) del PROVEEDOR EMISOR impresa en el membrete/encabezado de la factura (sino null).
2. TIPO DE DOCUMENTO, CATEGORÍA Y ENCABEZADO:
   - `document_type`: `"Nota de Entrega"` si es Control de Entrega / Nota de Entrega / Guía de Despacho; de lo contrario `"Factura"`.
   - `suggested_purchase_type`: `"Gasto / Servicio"` si es una factura de honorarios, asesoría legal, contabilidad, sistemas, cestaticket/nómina, laboratorio clínico/salud, decoración, mobiliario, servicios básicos o mantenimiento; `"Inventario"` si son insumos de cocina/alimentos/desechables para stock.
   - `suggested_expense_category`: si es gasto/servicio, elige exactamente una de: [{categories_str}]; si es inventario, null.
   - `invoice_date`: formato YYYY-MM-DD (ej. "05/10/2.026" -> "2026-10-05", "18/09/2026" -> "2026-09-18", "27-11-2026" -> "2026-11-27"). Nota: en Venezuela es DD/MM/YYYY.
   - `invoice_number`: número de factura o documento (ej. "000046250", "4443297", "1686", "32124").
   - `control_number`: número de control fiscal (ej. "00-08138363", "00-001415", "00-033584") si existe, sino null.
3. MONEDA, TASA BCV Y FORMA DE PAGO (MUY IMPORTANTE EN VENEZUELA):
   - `currency`: `"VES"` si los precios de las líneas están en Bolívares (`Bs.`, `Bs`, `VES`), o `"USD"` si los precios de las líneas están en dólares (`USD`, `$`). IMPORTANTE: si los precios de la tabla están en Bs. y solo hay una nota al pie diciendo "equivale a US$54.00 a tasa BCV 848,55", mantén `currency: "VES"`, coloca `detected_exchange_rate: 848.55` y `extracted_usd_equivalent: 54.00`.
   - `detected_exchange_rate`: tasa de cambio / BCV impresa en la factura (ej. "Tasa Ref.: 919,82" -> 919.82; "BCV de Bs. 848,55" -> 848.55), sino null.
   - `is_cash_payment`: `true` si indica pago inmediato / contado (`Contado`, `Suiche 7B`, `TARJ. DEBITO`, `Tarjeta`, `Efectivo`, `Pago Móvil`); `false` si indica crédito (ej. `Pagadero a 15 días`) o no lo especifica.
   - `suggested_payment_method`: `"Tarjeta"` (si dice Tarj. Débito / Suiche 7B / Punto), `"Efectivo"`, `"Transferencia"` o null.
4. LÍNEAS DE PRODUCTOS / CONCEPTOS:
   - Extrae TODAS las líneas de productos o conceptos facturados (en facturas de servicio como honorarios o laboratorio, aunque sea 1 sola descripción larga sin cantidad impresa, usa `quantity: 1` y el monto en `unit_cost` y `line_net_total`).
   - IGNORA filas de resumen como "Sub total", "TOTAL VERDURA", "TOTAL GENERAL", "DESCUENTOS .....", "Base Imponible", "IVA", "Total Factura".
   - Convierte comas decimales venezolanas (`479.248,00` -> `479248.00`, `52.706,69` -> `52706.69`, `2,035` -> `2.035`).
   - EXENTO DE IVA: Si una línea indica `(E)`, `E`, `EXENTO`, `No sujeto a IVA`, `Fondos en Mandato`, o es Nota de Entrega sin IVA -> `is_exempt: true` y `tax_percentage: 0`. Si indica `(G)`, `G`, `G 16.00%` o está en la Base Imponible -> `is_exempt: false` y `tax_percentage: 16` (o la alícuota impresa).
   - DESCUENTOS POR LÍNEA, "OTRO MARGEN" Y "PRECIO LIQ. UNITARIO":
     * TABLAS DE DISTRIBUIDORES CON COLUMNAS `Precio Unitario | Cant. | Importe | Otro Margen | Dctos. | Neto | Precio Liq. Unitario` (ej. Alimentos Polar): Si una fila tiene `Otro Margen` (ej. `6,00 %`) o `Dctos.`, DEBES tomar `Precio Liq. Unitario` (ej. `37,68`) como `unit_cost` y la columna `Neto` (ej. `37,68`) como `line_net_total`, NUNCA el `Precio Unitario` bruto (`40,08`). Registra el porcentaje de descuento/margen en `discount_percentage`.
     * TICKETS DE TIENDA CON `Descuento=5.268,28` o `Dcto=40.00%` debajo de cada producto: SIEMPRE verifica contra la línea de `DESCUENTOS` y la `Base Imponible` impresa en la factura para NO descontar dos veces:
       - Si el descuento en monto (`Descuento=5.268,28`) SÍ se suma dentro de la línea `DESCUENTOS (-9.096,72)` al pie del ticket, entonces el precio impreso en la línea es bruto y debes restar ese descuento (`17.560,91 - 5.268,28 = 12.292,63`).
       - Si una línea muestra `Dcto=40.00%` pero ese descuento NO está sumado en la línea `DESCUENTOS` del pie (porque el precio impreso `3.992,93` YA viene neto con el descuento aplicado y al sumarlo cuadra exacto con `Base Imponible = 77.925,23`), NO vuelvas a restar ese porcentaje: usa el monto impreso (`3.992,93`) directamente.
     * VALIDACIÓN OBLIGATORIA DE SUMAS Y DÍGITOS (REGLA DE ORO): Antes de devolver el JSON, suma los `line_net_total` de las líneas exentas y verifica que cuadren EXACTAMENTE con `Exento IVA (0%)`, suma los `line_net_total` de las líneas gravadas y verifica que cuadren EXACTAMENTE con `Base Imponible / Sujeto a IVA`, y verifica que el total sume `Subtotal sin impuestos`. Si hay cualquier diferencia (aunque sea 1 o 2 dólares/bolívares, ej. confundir un dígito `6` con `8` como `26,20` vs `28,20`, o leer precio bruto en vez de `Precio Liq. Unitario`), RELEE cuidadosamente cada línea de la imagen hasta que la suma cuadre al céntimo.
   - En Controles de Entrega agrupados por rubros/días, rellena `section_category` y `delivery_date` (YYYY-MM-DD) sin fusionar filas.
5. DESGLOSE FISCAL Y RETENCIONES (EN LA MONEDA `currency` DE LA FACTURA):
   - `extracted_exempt`: total exento / no sujeto a IVA (ej. `1001160.00` en Cestaticket, `45821.70` en Analizar).
   - `extracted_taxable`: base imponible gravada (ej. `45052.20` en Cestaticket, `77925.23` en Azalea Azul, `479248.00` en Vendittelli).
   - `extracted_discount`: descuento total impreso como número POSITIVO (ej. `9096.72` si dice `-9.096,72`).
   - `extracted_tax`: monto total de IVA (ej. `7208.35`, `12468.04`, `76679.68`).
   - `extracted_islr_retention`: monto de Retención ISLR como número POSITIVO (ej. `2252.61` si dice `Menos: Retención I.S.L.R. -2.252,61`), sino 0.
   - `extracted_iva_retention`: monto de Retención IVA como número POSITIVO si existe, sino 0.
   - `extracted_total`: Total Factura antes de retenciones (ej. `1053420.55`).
   - `extracted_net_to_pay`: Monto Neto a Pagar después de retenciones (ej. `1051167.94`; si no hay retenciones, igual a `extracted_total`).
6. EMPAREJAMIENTO CON BASE DE DATOS:
   - Solo devuelve un `matched_provider_id` o `matched_product_id` que exista EXACTAMENTE en las listas si corresponde realmente; si no existe, devuelve `null`. NUNCA inventes IDs.

PROVEEDORES REGISTRADOS (id|rif|nombre):
{providers_ctx}
{catalog_section}
ESQUEMA JSON ESTRICTO DE SALIDA:
{{
  "document_type": "Factura | Nota de Entrega",
  "suggested_purchase_type": "Inventario | Gasto / Servicio",
  "suggested_expense_category": "string o null",
  "invoice_date": "YYYY-MM-DD o null",
  "invoice_number": "string o null",
  "control_number": "string o null",
  "currency": "USD o VES",
  "detected_exchange_rate": float o null,
  "extracted_usd_equivalent": float o null,
  "provider_name": "string o null",
  "provider_ruc": "string o null",
  "provider_address": "string o null",
  "matched_provider_id": int o null,
  "provider_match_confidence": "high | medium | unmatched",
  "extracted_subtotal": float o null,
  "extracted_exempt": float o null,
  "extracted_taxable": float o null,
  "extracted_discount": float o null,
  "extracted_tax": float o null,
  "extracted_islr_retention": float o null,
  "extracted_iva_retention": float o null,
  "extracted_total": float o null,
  "extracted_net_to_pay": float o null,
  "is_cash_payment": bool,
  "suggested_payment_method": "Tarjeta | Transferencia | Efectivo | Cheque | null",
  "items": [
    {{
      "provider_code": "string o null",
      "raw_description": "string",
      "section_category": "string o null",
      "delivery_date": "YYYY-MM-DD o null",
      "raw_uom": "string o null",
      "units_per_pack": int,
      "quantity": float,
      "unit_cost": float,
      "discount_percentage": float,
      "discount_amount": float,
      "tax_percentage": float,
      "is_exempt": bool,
      "line_net_total": float,
      "matched_product_id": int o null,
      "match_confidence": "high | medium | unmatched"
    }}
  ],
  "warnings": ["observaciones si algún campo estaba borroso o cortado"]
}}
"""


def _call_gemini_vision(prompt: str, files: List[Tuple[bytes, str]]) -> Dict[str, Any]:
    if not settings.GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY no está configurada en el servidor.")

    parts: List[Dict[str, Any]] = [{"text": prompt}]
    for file_bytes, mime_type in files:
        parts.append({
            "inline_data": {
                "mime_type": mime_type,
                "data": base64.b64encode(file_bytes).decode("utf-8"),
            }
        })

    def _make_payload(disable_thinking: bool) -> Dict[str, Any]:
        gen_cfg: Dict[str, Any] = {
            "temperature": 0.0,
            "maxOutputTokens": 32768,
            "response_mime_type": "application/json",
        }
        if disable_thinking:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
        return {
            "contents": [{"parts": parts}],
            "generationConfig": gen_cfg,
        }

    last_error = None
    is_text_only = not bool(files)
    model_list = FAST_TEXT_MODELS if is_text_only else GEMINI_MODELS
    for model_name in model_list:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={settings.GEMINI_API_KEY}"
        try:
            mode_lbl = f"{len(files)} file(s)" if files else "text-only"
            logger.info(f"Calling Gemini model={model_name} ({mode_lbl})")
            # Disable thinking ONLY for fast digital-PDF text extraction; keep reasoning enabled
            # for vision/photo OCR so Gemini verifies tiny digits and column math accurately.
            resp = requests.post(url, json=_make_payload(disable_thinking=is_text_only), timeout=90)
            if is_text_only and resp.status_code == 400 and "thinking" in resp.text.lower():
                # Retry cleanly if a fallback model doesn't support thinkingConfig
                resp = requests.post(url, json=_make_payload(disable_thinking=False), timeout=90)
            if resp.status_code == 402:
                raise RuntimeError("Los créditos de Gemini API están agotados (HTTP 402). Recarga saldo en Google AI Studio o actualiza GEMINI_API_KEY en backend/.env.")
            if resp.status_code in (404, 429, 503):
                last_error = f"HTTP {resp.status_code} ({model_name}): {resp.text[:300]}"
                logger.warning(f"Gemini fallback triggered: {last_error}")
                continue
            resp.raise_for_status()
            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError("Gemini no devolvió candidatos para el archivo enviado.")
            raw_text = candidates[0]["content"]["parts"][0]["text"].strip()
            if "```" in raw_text:
                for chunk in raw_text.split("```"):
                    cleaned = chunk.strip()
                    if cleaned.startswith("json"):
                        cleaned = cleaned[4:].strip()
                    if cleaned.startswith("{") and cleaned.endswith("}"):
                        raw_text = cleaned
                        break
            return json.loads(raw_text)
        except RuntimeError:
            raise
        except requests.exceptions.HTTPError as e:
            last_error = f"HTTP {e.response.status_code}: {e.response.text[:300]}"
            logger.error(f"Gemini HTTP error ({model_name}): {last_error}")
        except json.JSONDecodeError as e:
            last_error = f"Respuesta JSON inválida de IA: {e}"
            logger.error(last_error)
        except Exception as e:
            last_error = str(e)
            logger.error(f"Gemini error ({model_name}): {last_error}")

    raise RuntimeError(f"No se pudo procesar el documento con IA: {last_error}")


def _match_provider(
    provider_name: Optional[str],
    provider_ruc: Optional[str],
    ai_provider_id: Any,
    ai_confidence: Optional[str],
    providers: List[Provider],
) -> Tuple[Optional[Provider], str]:
    if is_buyer_entity(provider_name, provider_ruc):
        return None, "unmatched"

    providers_by_id = {p.id: p for p in providers}
    norm_ruc = normalize_ruc(provider_ruc)

    if norm_ruc:
        for p in providers:
            if p.ruc and normalize_ruc(p.ruc) == norm_ruc:
                return p, "exact"

    norm_name = normalize_text(provider_name)
    if norm_name:
        best_p = None
        best_score = 0.0
        for p in providers:
            p_norm = normalize_text(p.name)
            if not p_norm:
                continue
            if p_norm == norm_name or norm_name in p_norm or p_norm in norm_name:
                return p, "high"
            score = SequenceMatcher(None, norm_name, p_norm).ratio()
            if score > best_score:
                best_score = score
                best_p = p
        if best_p and best_score >= 0.80:
            return best_p, "high"

    try:
        if ai_provider_id is not None and int(ai_provider_id) in providers_by_id:
            conf = ai_confidence if ai_confidence in ("high", "medium") else "medium"
            return providers_by_id[int(ai_provider_id)], conf
    except (ValueError, TypeError):
        pass

    return None, "unmatched"


def parse_invoice_files(
    files: List[Tuple[bytes, str]],
    session: Session,
    invoice_image_url: Optional[str] = None,
    page_from: Optional[int] = None,
    page_to: Optional[int] = None,
    mode: str = "inventory",
) -> ParsedInvoiceResponse:
    providers = session.exec(select(Provider).where(Provider.is_active == True).order_by(Provider.name)).all()
    products = (
        session.exec(
            select(Product)
            .where(Product.is_active == True)
            .options(joinedload(Product.unit))
            .order_by(Product.name)
        ).all()
        if mode != "expense"
        else []
    )
    latest_rate_obj = session.exec(
        select(ExchangeRate).order_by(ExchangeRate.rate_date.desc(), ExchangeRate.id.desc())
    ).first()
    bcv_rate = float(latest_rate_obj.rate_value) if latest_rate_obj and latest_rate_obj.rate_value else None

    providers_ctx = "\n".join(
        f"{p.id}|{p.ruc or ''}|{p.name}" for p in providers[:500]
    ) or "(Sin proveedores registrados)"

    products_ctx = "\n".join(
        f"{p.id}|{p.sku}|{p.name}|{p.unit.name if p.unit else ''}|{'EXENTO' if p.is_tax_exempt else 'IVA16'}"
        for p in products[:1500]
    ) or "(Sin productos registrados)"

    total_pdf_pages: Optional[int] = None
    parsed_page_range: Optional[str] = None
    raw_results: List[Dict[str, Any]] = []
    digital_pdf_text_combined = ""

    if len(files) == 1 and files[0][1] == "application/pdf":
        pdf_chunks, total_pdf_pages, parsed_page_range = _split_pdf_chunks(
            files[0][0], page_from=page_from, page_to=page_to
        )
        digital_pdf_text_combined = "\n".join(ch[1] for ch in pdf_chunks if ch[1])

        def _process_chunk(idx: int, chunk_tuple: Tuple[bytes, Optional[str], str]) -> Tuple[int, Dict[str, Any]]:
            chunk_bytes, extracted_text, page_lbl = chunk_tuple
            chunk_note = (
                f"\nNOTA: Este es el bloque {idx + 1} de {len(pdf_chunks)} (páginas {page_lbl}) de un documento PDF multipágina. Extrae TODAS las líneas de productos de estas páginas sin omitir ninguna.\n"
                if len(pdf_chunks) > 1
                else ""
            )
            prompt = _build_prompt(providers_ctx, products_ctx, mode=mode, chunk_note=chunk_note)
            if extracted_text:
                text_prompt = (
                    f"{prompt}\n\nCONTENIDO TEXTUAL EXTRAÍDO DEL PDF (páginas {page_lbl}):\n"
                    f"```\n{extracted_text}\n```\n"
                )
                return idx, _call_gemini_vision(text_prompt, [])
            return idx, _call_gemini_vision(prompt, [(chunk_bytes, "application/pdf")])

        if len(pdf_chunks) == 1:
            _, res0 = _process_chunk(0, pdf_chunks[0])
            raw_results.append(res0)
        else:
            ordered: Dict[int, Dict[str, Any]] = {}
            max_workers = min(5, len(pdf_chunks))
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [executor.submit(_process_chunk, idx, ch) for idx, ch in enumerate(pdf_chunks)]
                for fut in as_completed(futures):
                    c_idx, c_res = fut.result()
                    ordered[c_idx] = c_res
            raw_results = [ordered[i] for i in range(len(pdf_chunks))]
    else:
        prompt = _build_prompt(providers_ctx, products_ctx, mode=mode)
        raw_results.append(_call_gemini_vision(prompt, files))

    merged: Dict[str, Any] = dict(raw_results[0])
    merged_items: List[Dict[str, Any]] = list(raw_results[0].get("items") or [])
    merged_warnings: List[str] = [str(w) for w in (raw_results[0].get("warnings") or []) if w]

    for extra in raw_results[1:]:
        merged_items.extend(extra.get("items") or [])
        for w in (extra.get("warnings") or []):
            if w and str(w) not in merged_warnings:
                merged_warnings.append(str(w))
        for field in ("provider_name", "provider_ruc", "provider_address", "invoice_date", "invoice_number", "control_number"):
            if not merged.get(field) and extra.get(field):
                merged[field] = extra[field]
        for num_field in ("extracted_total", "extracted_subtotal", "extracted_net_to_pay"):
            if extra.get(num_field):
                merged[num_field] = extra[num_field]

    raw = merged
    warnings = merged_warnings

    doc_type = str(raw.get("document_type") or "Factura").strip()
    if doc_type.lower().startswith("nota") or "entrega" in doc_type.lower():
        doc_type = "Nota de Entrega"
    else:
        doc_type = "Factura"

    raw_provider_name = raw.get("provider_name")
    raw_provider_ruc = raw.get("provider_ruc")
    raw_provider_address = str(raw.get("provider_address")).strip() if raw.get("provider_address") else None
    if is_buyer_entity(raw_provider_name, raw_provider_ruc):
        raw_provider_name = None
        raw_provider_ruc = None
        raw_provider_address = None
        if doc_type == "Factura":
            warnings.append("No se pudo identificar el proveedor emisor en la imagen; selecciónalo manualmente.")
    elif raw_provider_address and "palos grandes" in normalize_text(raw_provider_address) and "naranjal" in normalize_text(raw_provider_address):
        # Guardrail: never accidentally assign buyer's fiscal address to supplier
        raw_provider_address = None

    matched_provider, provider_conf = _match_provider(
        raw_provider_name,
        raw_provider_ruc,
        raw.get("matched_provider_id"),
        raw.get("provider_match_confidence"),
        providers,
    )

    aliases_by_code: Dict[str, ProviderProductAlias] = {}
    aliases_by_desc: Dict[str, ProviderProductAlias] = {}
    if mode != "expense" and matched_provider and matched_provider.id:
        aliases = session.exec(
            select(ProviderProductAlias).where(
                ProviderProductAlias.provider_id == matched_provider.id,
                ProviderProductAlias.is_active == True,
            )
        ).all()
        for al in aliases:
            if al.provider_code:
                aliases_by_code[normalize_code(al.provider_code)] = al
            if al.normalized_description:
                aliases_by_desc[al.normalized_description] = al

    products_by_id = {p.id: p for p in products}
    products_by_sku = {normalize_code(p.sku): p for p in products if p.sku}
    products_by_barcode = {normalize_code(p.barcode): p for p in products if p.barcode}

    parsed_items: List[ParsedInvoiceItem] = []
    computed_exempt = 0.0
    computed_taxable = 0.0
    computed_tax_raw = 0.0

    for item_raw in merged_items:
        if not isinstance(item_raw, dict):
            continue
        raw_desc = str(item_raw.get("raw_description") or "").strip()
        if not raw_desc:
            continue
        norm_desc_check = normalize_text(raw_desc)
        if norm_desc_check in ("sub total", "subtotal", "total", "total general", "descuentos") or norm_desc_check.startswith("total "):
            continue

        provider_code = str(item_raw.get("provider_code")).strip() if item_raw.get("provider_code") else None
        section_category = str(item_raw.get("section_category")).strip() if item_raw.get("section_category") else None
        delivery_date = str(item_raw.get("delivery_date")).strip() if item_raw.get("delivery_date") else None
        raw_uom = str(item_raw.get("raw_uom")).strip() if item_raw.get("raw_uom") else None
        qty = parse_number(item_raw.get("quantity"), 1.0 if mode == "expense" else 0.0)
        if qty <= 0 and mode == "expense":
            qty = 1.0
        unit_cost = parse_number(item_raw.get("unit_cost"), 0.0)
        discount_pct = parse_number(item_raw.get("discount_percentage"), 0.0)
        discount_amt = abs(parse_number(item_raw.get("discount_amount"), 0.0))
        line_net_total = parse_number(item_raw.get("line_net_total"), 0.0)

        if qty <= 0 and line_net_total <= 0:
            continue

        default_tax = 0.0 if doc_type == "Nota de Entrega" else 16.0
        is_exempt = bool(item_raw.get("is_exempt", doc_type == "Nota de Entrega"))
        tax_pct = 0.0 if is_exempt else parse_number(item_raw.get("tax_percentage"), default_tax)
        if tax_pct == 0.0:
            is_exempt = True

        item_warning: Optional[str] = None
        if qty > 0 and line_net_total > 0:
            expected_from_unit = qty * unit_cost
            if unit_cost <= 0 or ((discount_pct > 0 or discount_amt > 0) and abs(expected_from_unit - line_net_total) > 0.02):
                unit_cost = round(line_net_total / qty, 4)
            elif abs(expected_from_unit - line_net_total) > max(0.08, line_net_total * 0.02):
                item_warning = (
                    f"Ajustado monto unitario según neto ({line_net_total:.2f} / {qty:g} = {line_net_total / qty:.2f})."
                )
                unit_cost = round(line_net_total / qty, 4)
        elif qty > 0 and unit_cost > 0 and line_net_total <= 0:
            line_net_total = round(max(0.0, qty * unit_cost - discount_amt), 2)
            if discount_amt > 0:
                unit_cost = round(line_net_total / qty, 4)

        units_per_pack = detect_units_per_pack(raw_desc, item_raw.get("units_per_pack"))
        suggested_pack_factor = 1.0

        matched_prod: Optional[Product] = None
        match_conf = "unmatched"
        match_reason: Optional[str] = None

        if mode != "expense":
            norm_pcode = normalize_code(provider_code)
            norm_desc = normalize_text(raw_desc)

            alias_hit = (aliases_by_code.get(norm_pcode) if norm_pcode else None) or (
                aliases_by_desc.get(norm_desc) if norm_desc else None
            )
            if alias_hit and alias_hit.product_id in products_by_id:
                matched_prod = products_by_id[alias_hit.product_id]
                match_conf = "exact"
                match_reason = "Aprendido de documentos anteriores de este proveedor"
                if alias_hit.pack_factor and alias_hit.pack_factor > 1:
                    suggested_pack_factor = float(alias_hit.pack_factor)

            if not matched_prod and norm_pcode:
                if norm_pcode in products_by_sku:
                    matched_prod = products_by_sku[norm_pcode]
                    match_conf = "exact"
                    match_reason = "Coincidencia exacta por SKU"
                elif norm_pcode in products_by_barcode:
                    matched_prod = products_by_barcode[norm_pcode]
                    match_conf = "exact"
                    match_reason = "Coincidencia exacta por código de barras"

            if not matched_prod:
                ai_pid = item_raw.get("matched_product_id")
                try:
                    if ai_pid is not None and int(ai_pid) in products_by_id:
                        matched_prod = products_by_id[int(ai_pid)]
                        raw_conf = str(item_raw.get("match_confidence") or "medium").lower()
                        match_conf = "high" if raw_conf == "high" else "medium"
                        match_reason = "Sugerido por IA según catálogo"
                except (ValueError, TypeError):
                    pass

            if matched_prod and doc_type == "Nota de Entrega":
                is_exempt = bool(matched_prod.is_tax_exempt)
                tax_pct = 0.0

        line_subtotal = round(qty * unit_cost, 2)
        if tax_pct == 0.0:
            computed_exempt += line_subtotal
        else:
            computed_taxable += line_subtotal
            computed_tax_raw += (qty * unit_cost) * (tax_pct / 100.0)

        parsed_items.append(
            ParsedInvoiceItem(
                provider_code=provider_code,
                raw_description=raw_desc,
                section_category=section_category,
                delivery_date=delivery_date,
                raw_uom=raw_uom,
                units_per_pack=units_per_pack,
                quantity=qty,
                unit_cost=round(unit_cost, 4),
                discount_percentage=discount_pct,
                discount_amount=round(discount_amt, 2),
                tax_percentage=tax_pct,
                is_exempt=is_exempt,
                line_net_total=round(line_net_total, 2),
                matched_product_id=matched_prod.id if matched_prod else None,
                matched_product_name=matched_prod.name if matched_prod else None,
                matched_product_sku=matched_prod.sku if matched_prod else None,
                matched_product_is_tax_exempt=bool(matched_prod.is_tax_exempt) if matched_prod else None,
                match_confidence=match_conf,
                match_reason=match_reason,
                suggested_pack_factor=suggested_pack_factor,
                warning=item_warning,
            )
        )

    extracted_subtotal = parse_number(raw.get("extracted_subtotal"), 0.0) or None
    extracted_exempt = parse_number(raw.get("extracted_exempt"), 0.0) or None
    extracted_taxable = parse_number(raw.get("extracted_taxable"), 0.0) or None
    extracted_discount = abs(parse_number(raw.get("extracted_discount"), 0.0)) or None
    extracted_tax = parse_number(raw.get("extracted_tax"), 0.0) or None
    extracted_islr = abs(parse_number(raw.get("extracted_islr_retention"), 0.0)) or None
    extracted_iva_ret = abs(parse_number(raw.get("extracted_iva_retention"), 0.0)) or None
    extracted_total = parse_number(raw.get("extracted_total"), 0.0) or None
    extracted_net_to_pay = parse_number(raw.get("extracted_net_to_pay"), 0.0) or extracted_total
    extracted_usd_equiv = parse_number(raw.get("extracted_usd_equivalent"), 0.0) or None

    computed_exempt = round(computed_exempt, 2)
    computed_taxable = round(computed_taxable, 2)
    computed_subtotal = round(computed_exempt + computed_taxable, 2)
    computed_tax = round(computed_tax_raw, 2)
    computed_total = round(computed_subtotal + computed_tax, 2)

    if len(raw_results) == 1 and computed_total > 0:
        if extracted_total and abs(extracted_total - computed_total) > 0.05:
            diff_total = round(computed_total - extracted_total, 2)
            sign = "+" if diff_total > 0 else ""
            sub_detail = (
                f" | Subtotal líneas: {computed_subtotal:.2f} vs factura: {extracted_subtotal:.2f}"
                if extracted_subtotal
                else ""
            )
            tax_detail = (
                f" | IVA líneas: {computed_tax:.2f} vs factura: {extracted_tax:.2f}"
                if extracted_tax is not None
                else ""
            )
            warnings.append(
                f"Diferencia detectada ({sign}{diff_total:.2f}): Total calculado ({computed_total:.2f}) vs Total factura ({extracted_total:.2f}){sub_detail}{tax_detail}. Revisa precios unitarios, descuentos o IVA por línea."
            )
        elif extracted_subtotal and abs(extracted_subtotal - computed_subtotal) > 0.05:
            diff_sub = round(computed_subtotal - extracted_subtotal, 2)
            sign = "+" if diff_sub > 0 else ""
            warnings.append(
                f"Diferencia en Subtotal ({sign}{diff_sub:.2f}): calculado {computed_subtotal:.2f} vs leído en factura {extracted_subtotal:.2f}."
            )

    currency = str(raw.get("currency") or "USD").strip().upper()
    if currency not in ("USD", "VES"):
        currency = "VES" if currency in ("BS", "BS.", "BSF", "BOLIVARES") else "USD"
    # Guardrail for digital PDFs with no Bolívares markers at all (e.g., USD delivery notes without '$' symbol)
    if currency == "VES" and digital_pdf_text_combined:
        has_ves_marker = bool(re.search(r"(\bbs\.?\b|bs\.?[sd]|bol[ií]var|\bves\b|\bved\b)", digital_pdf_text_combined, re.IGNORECASE))
        if not has_ves_marker:
            currency = "USD"

    detected_rate = parse_number(raw.get("detected_exchange_rate"), 0.0) or None
    if not detected_rate and currency == "VES" and extracted_total and extracted_usd_equiv and extracted_usd_equiv > 0:
        detected_rate = round(extracted_total / extracted_usd_equiv, 4)

    invoice_date_val = raw.get("invoice_date") or None
    invoice_num_val = str(raw.get("invoice_number")).strip() if raw.get("invoice_number") else None
    if not invoice_num_val and doc_type == "Nota de Entrega":
        ref_date = (invoice_date_val or date.today().isoformat()).replace("-", "")
        suffix = f"-P{parsed_page_range}" if parsed_page_range else ""
        invoice_num_val = f"NE-{ref_date}{suffix}"

    sug_type = str(raw.get("suggested_purchase_type") or ("Gasto / Servicio" if mode == "expense" else "Inventario")).strip()
    if "gasto" in sug_type.lower() or "servicio" in sug_type.lower():
        sug_type = "Gasto / Servicio"
    else:
        sug_type = "Inventario"

    sug_cat = raw.get("suggested_expense_category")
    if sug_cat and sug_cat not in EXPENSE_CATEGORIES:
        sug_cat = "Otros Gastos"

    return ParsedInvoiceResponse(
        document_type=doc_type,
        suggested_purchase_type=sug_type,
        suggested_expense_category=sug_cat,
        invoice_date=invoice_date_val,
        invoice_number=invoice_num_val,
        control_number=str(raw.get("control_number")).strip() if raw.get("control_number") else None,
        currency=currency,
        detected_exchange_rate=detected_rate,
        bcv_exchange_rate=bcv_rate,
        extracted_usd_equivalent=extracted_usd_equiv,
        provider_name=raw_provider_name,
        provider_ruc=raw_provider_ruc,
        provider_address=raw_provider_address,
        matched_provider_id=matched_provider.id if matched_provider else None,
        matched_provider_name=matched_provider.name if matched_provider else None,
        provider_match_confidence=provider_conf,
        extracted_subtotal=extracted_subtotal,
        extracted_exempt=extracted_exempt,
        extracted_taxable=extracted_taxable,
        extracted_discount=extracted_discount,
        extracted_tax=extracted_tax,
        extracted_islr_retention=extracted_islr,
        extracted_iva_retention=extracted_iva_ret,
        extracted_total=extracted_total,
        extracted_net_to_pay=extracted_net_to_pay,
        is_cash_payment=bool(raw.get("is_cash_payment", False)),
        suggested_payment_method=raw.get("suggested_payment_method") or None,
        invoice_image_url=invoice_image_url,
        total_pdf_pages=total_pdf_pages,
        parsed_page_range=parsed_page_range,
        items=parsed_items,
        warnings=warnings,
    )


def _build_payment_prompt(banks_list: List[str], methods_list: List[str]) -> str:
    banks_str = ", ".join(banks_list) if banks_list else "Banesco, Mercantil, Provincial, Banco de Venezuela, BNC, Bancamiga, Exterior, Tesoro, Zelle, Binance"
    methods_str = ", ".join(methods_list) if methods_list else "Transferencia, Pago Móvil, Zelle, Tarjeta, Efectivo, Cheque"
    return f"""Eres un experto contable venezolano analizando un COMPROBANTE DE PAGO (captura de transferencia bancaria, Pago Móvil, Zelle, Binance, punto de venta / Suiche 7B, recibo bancario o PDF).

REGLAS ESTRICTAS:
1. MONTO Y MONEDA:
   - Extrae el monto exacto pagado o transferido como número flotante estándar (punto decimal).
   - Detecta la moneda exacta del comprobante: "VES" si es en Bolívares (Bs, Bs.S, Bs.D, VED, VES) o "USD" si es en Dólares ($, USD, US$, Zelle, USDT).
2. FECHA DEL PAGO:
   - Devuelve `payment_date` en formato ISO `YYYY-MM-DD`. (En Venezuela las fechas suelen venir como DD/MM/YYYY o DD-MM-YYYY).
3. REFERENCIA / CONFIRMACIÓN:
   - Extrae el número de referencia, operación, confirmación o comprobante exactamente como aparece (`reference_number`).
4. MÉTODO DE PAGO Y BANCO:
   - Elige `payment_method` preferiblemente de esta lista: [{methods_str}].
   - Detecta el banco emisor o plataforma (`bank_name`). Si coincide con alguno de estos bancos registrados, úsalo exactamente: [{banks_str}].
5. OBSERVACIONES:
   - Resume brevemente (1 línea corta) beneficiario, cuenta/teléfono destino o concepto si aparecen en el comprobante.

Devuelve ÚNICAMENTE JSON válido con esta estructura exacta:
{{
  "amount": float o null,
  "currency": "VES" o "USD",
  "payment_date": "YYYY-MM-DD" o null,
  "payment_method": "string" o null,
  "bank_name": "string" o null,
  "reference_number": "string" o null,
  "observations": "string" o null,
  "warnings": ["avisos si algún campo estaba borroso o incompleto"]
}}
"""


def parse_payment_proof_files(
    files: List[Tuple[bytes, str]],
    session: Session,
    proof_image_url: Optional[str] = None,
) -> ParsedPaymentResponse:
    """
    Analyzes a payment proof screenshot/photo/PDF using Gemini Vision and matches
    detected bank & payment method against system parameters.
    """
    banks_params = session.exec(
        select(SystemParameter).where(SystemParameter.category == "bank", SystemParameter.is_active == True)
    ).all()
    methods_params = session.exec(
        select(SystemParameter).where(SystemParameter.category == "payment_method", SystemParameter.is_active == True)
    ).all()

    bank_names = [b.name for b in banks_params]
    method_names = [m.name for m in methods_params]

    prompt = _build_payment_prompt(bank_names, method_names)
    raw = _call_gemini_vision(prompt, files)

    warnings: List[str] = list(raw.get("warnings") or [])
    amount = parse_number(raw.get("amount"), 0.0) if raw.get("amount") is not None else None
    if amount is not None and amount <= 0:
        amount = None

    cur_raw = str(raw.get("currency") or "VES").upper().strip()
    currency = "USD" if any(k in cur_raw for k in ("USD", "$", "ZELLE", "USDT")) else "VES"

    pay_date = raw.get("payment_date")
    if pay_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", str(pay_date).strip()):
        pay_date = None
    elif pay_date:
        pay_date = str(pay_date).strip()

    raw_bank = str(raw.get("bank_name")).strip() if raw.get("bank_name") else None
    matched_bank = None
    if raw_bank and bank_names:
        norm_raw = normalize_text(raw_bank)
        best_score = 0.0
        for bname in bank_names:
            nb = normalize_text(bname)
            if norm_raw == nb or norm_raw in nb or nb in norm_raw:
                matched_bank = bname
                best_score = 1.0
                break
            score = SequenceMatcher(None, norm_raw, nb).ratio()
            if score > best_score:
                best_score = score
                matched_bank = bname
        if best_score < 0.6:
            matched_bank = None

    raw_method = str(raw.get("payment_method")).strip() if raw.get("payment_method") else None
    matched_method = raw_method
    if raw_method and method_names:
        norm_m = normalize_text(raw_method)
        best_m = None
        best_s = 0.0
        for mname in method_names:
            nm = normalize_text(mname)
            if norm_m == nm or norm_m in nm or nm in norm_m:
                best_m = mname
                best_s = 1.0
                break
            score = SequenceMatcher(None, norm_m, nm).ratio()
            if score > best_s:
                best_s = score
                best_m = mname
        if best_m and best_s >= 0.55:
            matched_method = best_m

    ref = str(raw.get("reference_number")).strip() if raw.get("reference_number") else None
    obs = str(raw.get("observations")).strip() if raw.get("observations") else None

    return ParsedPaymentResponse(
        amount=round(amount, 2) if amount is not None else None,
        currency=currency,
        payment_date=pay_date,
        payment_method=matched_method,
        bank_name=raw_bank,
        matched_bank_name=matched_bank,
        reference_number=ref,
        observations=obs,
        proof_image_url=proof_image_url,
        warnings=warnings,
    )
