import logging
import os

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

MODEL_NAME = "gemini-3.6-flash"
REQUEST_TIMEOUT_MS = 6000
api_key = os.environ.get("GEMINI_API_KEY")
client = (
    genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS),
    )
    if api_key
    else None
)


class CartInteractionResult(BaseModel):
    has_warning: bool
    severity: str
    summary: str


class SupplierInvoiceItem(BaseModel):
    name: str = Field(description="Medication name as printed")
    sku: str = Field(default="", description="SKU or product code, empty if absent")
    batch_number: str = Field(default="", description="Batch number, empty if absent")
    expiry_date: str = Field(default="", description="Expiry date in YYYY-MM-DD format, empty if absent")
    quantity: int = Field(default=0, description="Quantity, or 0 if not legible")
    cost_price: float = Field(default=0, description="Unit cost, or 0 if not legible")


class SupplierInvoiceResult(BaseModel):
    items: list[SupplierInvoiceItem]


NO_INTERACTION_WARNING = {
    "has_warning": False,
    "severity": "none",
    "summary": "",
}


def _parsed_model(response, model_type):
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, model_type):
        return parsed
    if isinstance(parsed, dict):
        return model_type.model_validate(parsed)
    text = getattr(response, "text", None)
    if text:
        return model_type.model_validate_json(text)
    raise ValueError("Gemini returned no structured response.")


def check_cart_interactions(medication_names: list[str]) -> dict:
    names = [
        name.strip()[:200]
        for name in medication_names
        if isinstance(name, str) and name.strip()
    ]
    if len(names) < 2:
        return NO_INTERACTION_WARNING.copy()
    if client is None:
        return {
            **NO_INTERACTION_WARNING,
            "summary": "AI interaction check is not configured.",
        }

    try:
        response = client.models.generate_content(
            model=MODEL_NAME,
            contents=(
                "Check the following medication names for clinically meaningful "
                "interactions. Return a warning only when there is a known "
                "potential interaction. Be conservative, concise, and tell the "
                "pharmacist to verify with an authoritative reference. Do not "
                "make a diagnosis or infer dose details. Medications: "
                + ", ".join(names[:20])
            ),
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=CartInteractionResult,
            ),
        )
        result = _parsed_model(response, CartInteractionResult)
        severity = result.severity.lower().strip()
        if severity not in {"none", "low", "moderate", "high", "unknown"}:
            severity = "unknown"
        return {
            "has_warning": bool(result.has_warning),
            "severity": severity,
            "summary": result.summary.strip()[:1000],
        }
    except Exception as exc:
        logger.warning(
            "Gemini cart interaction check unavailable (%s)",
            type(exc).__name__,
        )
        return {
            **NO_INTERACTION_WARNING,
            "summary": "AI interaction check is temporarily unavailable; verify interactions using an authoritative reference.",
        }


def parse_supplier_invoice(image_bytes: bytes, mime_type: str) -> list[dict]:
    if not image_bytes or client is None:
        if client is None:
            logger.info("Gemini invoice extraction is not configured.")
        return []

    try:
        response = client.models.generate_content(
            model=MODEL_NAME,
            contents=[
                (
                    "Extract medication line items from this supplier invoice. "
                    "Do not guess unreadable or missing values: use an empty "
                    "string for missing text and 0 for missing numeric values. "
                    "Use YYYY-MM-DD for expiry_date."
                ),
                types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=SupplierInvoiceResult,
            ),
        )
        result = _parsed_model(response, SupplierInvoiceResult)
        return [item.model_dump() for item in result.items]
    except Exception as exc:
        logger.warning(
            "Gemini invoice extraction unavailable (%s)",
            type(exc).__name__,
        )
        return []
