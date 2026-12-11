from pathlib import Path
import os
import urllib.error
import urllib.request
import json
import uuid
from datetime import datetime
from decimal import Decimal
from django.core.exceptions import PermissionDenied
from django.core import signing
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.hashers import identify_hasher
from django.conf import settings
from django.db import transaction as db_transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from .models import (
    CustomUser, Medication, MedicationBatch, Pharmacy, PharmacySection,
    ROLE_PERMISSIONS,
    SalesTransaction, SalesTransactionItem, StockAuditLedger,
)
from .tenancy import get_current_pharmacy_id, pharmacy_context


def json_body_decode(body):
    try:
        if isinstance(body, bytes):
            return json.loads(body.decode("utf-8"))
        return json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _resolve_pharmacy_id(request, payload=None):
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return None

    user_pharmacy_id = getattr(user, "pharmacy_id", None)
    request_pharmacy_id = getattr(request, "pharmacy_id", get_current_pharmacy_id())
    if user_pharmacy_id:
        if request_pharmacy_id is not None and request_pharmacy_id != user_pharmacy_id:
            return None
        if hasattr(request, "pharmacy_id") and request_pharmacy_id is None:
            return None
        authorized_pharmacy_id = user_pharmacy_id
    elif user.is_superuser:
        authorized_pharmacy_id = request_pharmacy_id
    else:
        return None

    requested_pharmacy_id = None
    if payload and payload.get("pharmacy_id") is not None:
        requested_pharmacy_id = payload.get("pharmacy_id")
    if requested_pharmacy_id is None:
        requested_pharmacy_id = (
            request.GET.get("pharmacy_id")
            or request.headers.get("X-Pharmacy-ID")
        )
    try:
        authorized_pharmacy_id = int(authorized_pharmacy_id)
        if requested_pharmacy_id is not None:
            requested_pharmacy_id = int(requested_pharmacy_id)
    except (TypeError, ValueError):
        return None
    if requested_pharmacy_id is not None and requested_pharmacy_id != authorized_pharmacy_id:
        return None
    return authorized_pharmacy_id if authorized_pharmacy_id > 0 else None


def _parse_ts(ts_str):
    if not ts_str:
        return None
    dt = parse_datetime(str(ts_str).strip())
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.utc)
    return dt


def _serialize_val(val):
    if val is None:
        return None
    if hasattr(val, "isoformat"):
        return val.isoformat()
    if isinstance(val, Decimal):
        return str(val)
    return str(val) if type(val).__name__ == "UUID" else val


MED_SKIP = {"id", "uuid", "pharmacy", "section", "supplier"}
BATCH_SKIP = {"id", "uuid", "pharmacy", "medication", "supplier"}
TX_SKIP = {"id", "uuid", "pharmacy", "pharmacist"}
SYNC_CAPABILITY_SALT = "app.offline-capabilities.v1"


def _authenticate_sync_request(request):
    if request.user.is_authenticated:
        return True

    authorization = request.headers.get("Authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return False

    try:
        claims = signing.loads(
            token.strip(),
            salt=SYNC_CAPABILITY_SALT,
            max_age=getattr(settings, "SYNC_CAPABILITY_TOKEN_MAX_AGE_SECONDS", 18 * 60 * 60),
        )
        user_id = int(claims["user_id"])
        pharmacy_id = int(claims["pharmacy_id"])
        expires_at = int(claims["expires_at"])
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        return False

    if expires_at <= int(timezone.now().timestamp()) or pharmacy_id <= 0:
        return False

    user = CustomUser._base_manager.filter(pk=user_id, is_active=True).first()
    if not user or claims.get("role") != user.role:
        return False
    if user.pharmacy_id and user.pharmacy_id != pharmacy_id:
        return False
    if not user.pharmacy_id and not user.is_superuser:
        return False

    request.user = user
    request.pharmacy_id = pharmacy_id
    return True



USER_SYNC_ROLES = {choice[0] for choice in getattr(CustomUser, "ROLE_CHOICES", [])} or {
    "ADMIN", "PHARMACIST", "CASHIER", "TECHNICIAN"
}


def _is_valid_django_password_hash(value):
    if not isinstance(value, str):
        return False
    val = value.strip()
    if not val or val.startswith("!"):
        return False
    try:
        identify_hasher(val)
    except (TypeError, ValueError):
        return False
    return True


def _serialize_pharmacy(pharmacy):
    return {
        "shop_name": pharmacy.shop_name,
        "email": pharmacy.email,
        "address": pharmacy.address,
        "physical_address": pharmacy.physical_address,
        "branch_code": pharmacy.branch_code,
        "phone_number": pharmacy.phone_number,
        "contact_phone": pharmacy.contact_phone,
        "pcn_license_no": pharmacy.pcn_license_no,
        "pcn_license_number": pharmacy.pcn_license_number,
        "authenticity_statement": pharmacy.authenticity_statement,
        "logo_data": pharmacy.logo_data,
        "is_active": bool(pharmacy.is_active),
        "activation_status": pharmacy.activation_status,
    }


def _upsert_pharmacy(pharmacy_id, pharmacy_data, audit_entries=None):
    if not isinstance(pharmacy_data, dict) or not pharmacy_data:
        return False
    pharmacy = Pharmacy.objects.filter(pk=pharmacy_id).first()
    if not pharmacy:
        return False

    updatable = [
        "shop_name", "address", "physical_address", "phone_number",
        "contact_phone", "pcn_license_no", "pcn_license_number",
        "authenticity_statement", "logo_data",
    ]
    changed = []
    for field in updatable:
        val = pharmacy_data.get(field)
        if val is not None and str(val).strip() != "":
            if getattr(pharmacy, field) != val:
                setattr(pharmacy, field, val)
                changed.append(field)

    new_email = str(pharmacy_data.get("email") or "").strip().lower()
    if new_email and new_email != (pharmacy.email or "").lower():
        if not Pharmacy.objects.exclude(pk=pharmacy.pk).filter(email__iexact=new_email).exists():
            pharmacy.email = new_email
            changed.append("email")

    new_code = str(pharmacy_data.get("branch_code") or "").strip()
    if new_code and new_code != (pharmacy.branch_code or ""):
        if not Pharmacy.objects.exclude(pk=pharmacy.pk).filter(branch_code=new_code).exists():
            pharmacy.branch_code = new_code
            changed.append("branch_code")

    new_status = str(pharmacy_data.get("activation_status") or "").strip().upper()
    if new_status in {"DEMO", "PENDING", "ACTIVE", "REJECTED"}:
        if new_status == "ACTIVE" or pharmacy.activation_status != "ACTIVE":
            if pharmacy.activation_status != new_status:
                pharmacy.activation_status = new_status
                changed.append("activation_status")

    if "is_active" in pharmacy_data and pharmacy_data["is_active"] is not None:
        new_active = bool(pharmacy_data["is_active"])
        if pharmacy.is_active != new_active:
            pharmacy.is_active = new_active
            changed.append("is_active")

    if changed:
        pharmacy.save(update_fields=changed)
        if audit_entries is not None:
            audit_entries.append({
                "action_type": "SYNC_PHARMACY",
                "entity_pk": str(pharmacy.pk),
            })
    return bool(changed)


def _serialize_user(user):
    return {
        "uuid": str(user.uuid),
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "role": user.role,
        "pha_user_id": user.pha_user_id,
        "phone_number": user.phone_number,
        "license_number": user.license_number,
        "job_title": user.job_title,
        "avatar_data": user.avatar_data,
        "device_id": user.device_id,
        "is_active": bool(user.is_active),
        "password_hash": user.password,
    }


def _upsert_branch_user(rec, pharmacy_id, device_id="", audit_entries=None):
    if get_current_pharmacy_id() == pharmacy_id:
        return _upsert_branch_user_impl(rec, pharmacy_id, device_id, audit_entries)
    with pharmacy_context(pharmacy_id):
        return _upsert_branch_user_impl(rec, pharmacy_id, device_id, audit_entries)


def _upsert_branch_user_impl(rec, pharmacy_id, device_id="", audit_entries=None):
    if not isinstance(rec, dict):
        return None
    # Security guardrail: never allow sync to create or modify superusers/staff
    if rec.get("is_superuser") or rec.get("is_staff"):
        return None

    email = str(rec.get("email") or "").strip().lower()
    if not email or "@" not in email:
        return None

    existing = CustomUser._base_manager.filter(email__iexact=email).first()
    if existing:
        if existing.is_superuser:
            return None
        if existing.pharmacy_id and existing.pharmacy_id != pharmacy_id:
            return None
        if existing.email != email:
            existing.email = email

    if not existing and rec.get("uuid"):
        try:
            uid_obj = uuid.UUID(str(rec["uuid"]))
            existing = CustomUser._base_manager.filter(uuid=uid_obj, pharmacy_id=pharmacy_id).first()
        except (ValueError, TypeError, AttributeError):
            pass

    role = str(rec.get("role") or "PHARMACIST").strip().upper()
    if role not in USER_SYNC_ROLES:
        role = "PHARMACIST"

    password_hash = str(rec.get("password_hash") or rec.get("password") or "").strip()
    has_valid_hash = _is_valid_django_password_hash(password_hash)

    if existing:
        existing.pharmacy_id = pharmacy_id
        if rec.get("first_name") is not None:
            existing.first_name = str(rec["first_name"]).strip()
        if rec.get("last_name") is not None:
            existing.last_name = str(rec["last_name"]).strip()
        if rec.get("role"):
            existing.role = role
        for extra_field in ("phone_number", "license_number", "job_title", "avatar_data"):
            if rec.get(extra_field) is not None:
                setattr(existing, extra_field, rec[extra_field])
        if "is_active" in rec and rec["is_active"] is not None:
            existing.is_active = bool(rec["is_active"])
        if has_valid_hash:
            existing.password = password_hash
        existing.is_superuser = False
        existing.is_staff = False
        existing.save()
        user_obj = existing
    else:
        create_kwargs = {
            "email": email,
            "pharmacy_id": pharmacy_id,
            "first_name": str(rec.get("first_name") or "").strip(),
            "last_name": str(rec.get("last_name") or "").strip(),
            "role": role,
            "phone_number": str(rec.get("phone_number") or "").strip(),
            "license_number": str(rec.get("license_number") or "").strip(),
            "job_title": str(rec.get("job_title") or "").strip(),
            "avatar_data": rec.get("avatar_data") or "",
            "device_id": str(rec.get("device_id") or device_id or "").strip(),
            "is_active": bool(rec.get("is_active", True)),
            "is_staff": False,
            "is_superuser": False,
        }
        if rec.get("uuid"):
            try:
                create_kwargs["uuid"] = uuid.UUID(str(rec["uuid"]))
            except (ValueError, TypeError, AttributeError):
                pass
        pha_id = str(rec.get("pha_user_id") or "").strip()
        if pha_id and not CustomUser._base_manager.filter(pha_user_id=pha_id).exists():
            create_kwargs["pha_user_id"] = pha_id

        user_obj = CustomUser(**create_kwargs)
        if has_valid_hash:
            user_obj.password = password_hash
        else:
            user_obj.set_unusable_password()
        user_obj.save()

    if audit_entries is not None:
        audit_entries.append({
            "action_type": "SYNC_USER",
            "entity_pk": str(user_obj.uuid),
        })
    return user_obj.email


class JsonSyncView(View):
    def http_method_not_allowed(self, request, *args, **kwargs):
        return JsonResponse({"error": "Method not allowed"}, status=405)


@method_decorator(csrf_exempt, name="dispatch")
class SyncPushView(JsonSyncView):
    """POST /api/sync/push/"""

    def post(self, request, *args, **kwargs):
        if not _authenticate_sync_request(request):
            return JsonResponse({"error": "Authentication required"}, status=401)

        payload = json_body_decode(request.body)
        if not isinstance(payload, dict):
            return JsonResponse({"error": "Invalid JSON"}, status=400)

        device_id = payload.get("device_id", "")
        tables = payload.get("tables", {})
        if not device_id:
            return JsonResponse({"error": "device_id required"}, status=400)

        pharmacy_id = _resolve_pharmacy_id(request, payload)
        if not pharmacy_id:
            return JsonResponse({"error": "No pharmacy context"}, status=400)

        sync_outbox = payload.get("sync_outbox", [])
        if not isinstance(sync_outbox, list):
            sync_outbox = []
        if sync_outbox:
            from .offline_chain import verify_and_alert
            verification = verify_and_alert(sync_outbox, pharmacy_id, request)
            if not verification["valid"]:
                return JsonResponse({
                    "status": "integrity_error",
                    "error": verification["error"],
                }, status=409)

        audit_entries = []
        acked = {"medication": [], "medicationbatch": [], "salestransaction": [], "users": []}
        pharmacy_synced = False
        acked_idempotency_keys = []
        replayed_idempotency_keys = []
        quarantine_idempotency_keys = []
        conflict_variance_keys = []
        replayed_transaction_refs = []

        with pharmacy_context(pharmacy_id), db_transaction.atomic():
            for event in sorted(
                (
                    event for event in sync_outbox
                    if isinstance(event, dict)
                ),
                key=lambda event: (
                    int(event.get("sequence_number") or 0),
                    str(event.get("timestamp_utc") or ""),
                ),
            ):
                key = str(event.get("idempotency_key") or "")
                if not key:
                    raise ValueError("Outbox event idempotency_key is required")
                event_type = str(event.get("event_type") or "")
                result = self._process_outbox_event(
                    event,
                    pharmacy_id,
                    device_id,
                    request,
                    audit_entries,
                )
                if isinstance(result, dict) and result.get("replayed"):
                    replayed_idempotency_keys.append(key)
                    if result.get("transaction_ref"):
                        replayed_transaction_refs.append(result["transaction_ref"])
                if isinstance(result, dict) and result.get("quarantined"):
                    quarantine_idempotency_keys.append(key)
                else:
                    acked_idempotency_keys.append(key)
                if isinstance(result, dict) and result.get("variance"):
                    conflict_variance_keys.append(key)

            for rec in tables.get("medication", []):
                uid = self._sync_medication(rec, pharmacy_id, device_id, audit_entries)
                if uid:
                    acked["medication"].append(uid)

            for rec in tables.get("medicationbatch", []):
                uid = self._sync_medication_batch(rec, pharmacy_id, device_id, audit_entries)
                if uid:
                    acked["medicationbatch"].append(uid)

            for rec in tables.get("salestransaction", []):
                uid = self._sync_sales_transaction(rec, pharmacy_id, device_id, audit_entries)
                if uid:
                    acked["salestransaction"].append(uid)

            for rec in tables.get("salestransactionitem", []) + tables.get("salesttransactionitem", []):
                self._sync_sales_transaction_item(rec, pharmacy_id, device_id, audit_entries)

            for rec in tables.get("stockauditedger", []):
                audit_entries.append({
                    "action_type": "SYNC_AUDIT_LEDGER",
                    "affected_entity": "StockAuditLedger",
                    "entity_pk": rec.get("transaction_id", "unknown"),
                    "user_identity": device_id,
                    "reason": f"Audit record received from device {device_id}",
                })

            pharmacy_payload = payload.get("pharmacy") or payload.get("branch_settings")
            if isinstance(pharmacy_payload, dict):
                pharmacy_synced = _upsert_pharmacy(pharmacy_id, pharmacy_payload, audit_entries)

            users_payload = payload.get("users")
            if not isinstance(users_payload, list):
                users_payload = tables.get("users", []) if isinstance(tables, dict) else []
            for user_rec in users_payload:
                synced_email = _upsert_branch_user(user_rec, pharmacy_id, device_id, audit_entries)
                if synced_email:
                    acked["users"].append(synced_email)

        return JsonResponse({
            "status": "ok",
            "audit_entries_created": len(audit_entries),
            "pharmacy_synced": pharmacy_synced,
            "users_synced": len(acked["users"]),
            "acked": acked,
            "acked_uuids": acked["salestransaction"],
            "acked_idempotency_keys": acked_idempotency_keys,
            "replayed_idempotency_keys": replayed_idempotency_keys,
            "replayed_transaction_refs": replayed_transaction_refs,
            "quarantine_idempotency_keys": quarantine_idempotency_keys,
            "conflict_variance_keys": conflict_variance_keys,
            "device_id": device_id,
            "pharmacy_id": pharmacy_id,
            "server_timestamp": timezone.now().isoformat(),
        })

    def _quarantine_post_revocation_event(
        self,
        event,
        pharmacy_id,
        request,
        permission_name,
        idempotency_key,
    ):
        user = request.user
        if user.is_authenticated and user.has_permission(permission_name):
            return None

        event_timestamp = _parse_ts(event.get("timestamp_utc"))
        revoked_before_event = not (
            user.is_authenticated and user.has_permission(permission_name)
        )
        if event_timestamp:
            role_changes = StockAuditLedger.objects.filter(
                pharmacy_id=pharmacy_id,
                affected_entity="User",
                entity_pk=str(user.pk),
                action_type__in=("ROLE_CHANGE", "USER_UPDATE"),
                timestamp__lte=event_timestamp,
            ).order_by("-timestamp", "-id")
            for change in role_changes:
                try:
                    after_data = json.loads(change.after_data or "{}")
                    role = str(after_data.get("new_role") or after_data.get("role") or "")
                    if role:
                        if role == "ADMIN":
                            return None
                        if role == "PHARMACIST" and permission_name == "dispense_stock":
                            return None
                except (json.JSONDecodeError, TypeError):
                    pass

        if not revoked_before_event:
            return None

        message = (
            f"Outbox event {idempotency_key} quarantined: "
            f"{user.email} lacks '{permission_name}' permission for event timestamp "
            f"{event.get('timestamp_utc')}"
        )
        ledger = StockAuditLedger.objects.create(
            pharmacy_id=pharmacy_id,
            transaction_id=f"QUARANTINE-{idempotency_key}",
            device_id=str(event.get("device_id") or ""),
            user_identity=user.email if user.is_authenticated else "offline-sync",
            action_type="POST_REVOCATION_QUARANTINE",
            affected_entity="OfflineOutbox",
            entity_pk=idempotency_key,
            before_data="{}",
            after_data=json.dumps({
                "idempotency_key": idempotency_key,
                "event_type": event.get("event_type"),
                "event_timestamp_utc": event.get("timestamp_utc"),
                "user_id": user.pk,
                "required_permission": permission_name,
                "quarantined": True,
            }),
            reason=message,
        )

        try:
            from notifications.notification_services import NotificationService
            admins = CustomUser._base_manager.filter(
                pharmacy_id=pharmacy_id,
                is_active=True,
            ).filter(role="ADMIN") | CustomUser._base_manager.filter(
                pharmacy_id=pharmacy_id,
                is_active=True,
                is_superuser=True,
            )
            NotificationService.send_bulk_notification(
                recipients=admins,
                actor=user if user.is_authenticated else None,
                title="URGENT: Offline event quarantined",
                message=message,
                target_obj=ledger,
                category="system_alert",
            )
        except Exception:
            pass
        return message

    def _process_outbox_event(self, event, pharmacy_id, device_id, request, audit_entries):
        event_type = str(event.get("event_type") or "")
        idempotency_key = str(event.get("idempotency_key") or "")
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}

        if event_type == "OFFLINE_POS_SALE":
            sale_uuid = str(payload.get("uuid") or payload.get("client_idempotency_key") or idempotency_key)
            try:
                sale_uuid_obj = uuid.UUID(sale_uuid)
            except (ValueError, TypeError, AttributeError):
                return {"replayed": False, "quarantined": False, "variance": False}

            existing = SalesTransaction.objects.filter(uuid=sale_uuid_obj, pharmacy_id=pharmacy_id).first()
            if existing:
                return {
                    "replayed": True,
                    "quarantined": False,
                    "variance": False,
                    "transaction_ref": existing.transaction_ref,
                }

            quarantine = self._quarantine_post_revocation_event(
                event,
                pharmacy_id,
                request,
                "dispense_stock",
                idempotency_key,
            )
            if quarantine:
                return {
                    "replayed": False,
                    "quarantined": True,
                    "variance": False,
                    "message": quarantine,
                }

            items = payload.get("items") if isinstance(payload.get("items"), list) else []
            if not items:
                raise ValueError("Offline POS sale payload has no items")

            regulated = [
                item for item in items
                if str(item.get("drug_schedule") or item.get("schedule") or "").upper() in ("POM", "CONTROLLED")
            ]
            patient_info = str(payload.get("patient_info") or "").strip()
            patient_id = str(payload.get("patient_id_or_phone") or "").strip()
            prescriber_name = str(payload.get("prescriber_name") or "").strip()
            prescriber_reg_no = str(payload.get("prescriber_reg_no") or "").strip()
            if regulated and (
                not patient_info or not patient_id or not prescriber_name or not prescriber_reg_no
            ):
                raise ValueError("Controlled offline sale missing PCN compliance fields")

            pharmacist = request.user if request.user.is_authenticated else None
            payment_method = str(payload.get("payment_method") or "CASH").strip()
            if payment_method == "POS":
                payment_method = "POS_CARD"
            if payment_method not in dict(SalesTransaction.PAYMENT_METHODS):
                payment_method = "CASH"
            buyer_type = str(payload.get("buyer_type") or "RETAIL").strip().upper()
            if buyer_type not in ("RETAIL", "WHOLESALE"):
                buyer_type = "RETAIL"

            sales_tx = SalesTransaction.objects.create(
                uuid=sale_uuid_obj,
                pharmacy_id=pharmacy_id,
                pharmacist=pharmacist,
                transaction_ref=str(payload.get("transaction_ref") or f"SALE-{timezone.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"),
                patient_info=patient_info,
                patient_id_or_phone=patient_id,
                prescriber_name=prescriber_name,
                prescriber_reg_no=prescriber_reg_no,
                health_facility=str(payload.get("health_facility") or "").strip(),
                payment_method=payment_method,
                buyer_type=buyer_type,
                notes=str(payload.get("notes") or "").strip(),
                is_synced=True,
                device_id=device_id,
                total_amount_naira=Decimal("0"),
                discount_amount_naira=Decimal("0"),
            )

            total_amount = Decimal("0")
            total_discount = Decimal("0")
            today = timezone.now().date()
            sale_has_variance = False

            for item in items:
                medication_uuid = str(item.get("medication_uuid") or "")
                medication = Medication.objects.filter(uuid=medication_uuid, pharmacy_id=pharmacy_id).first()
                if not medication:
                    raise ValueError("Offline sale medication is not authorized for this pharmacy")

                requested = int(item.get("quantity_sold") or 0)
                if requested <= 0:
                    raise ValueError("Offline sale quantity must be positive")

                active_batches = list(
                    MedicationBatch.objects.select_for_update().filter(
                        pharmacy_id=pharmacy_id,
                        medication=medication,
                        quantity__gt=0,
                        expiry_date__gt=today,
                    ).order_by("expiry_date", "id")
                )
                available = sum(batch.quantity for batch in active_batches)
                negative_variance = max(0, requested - available)

                remaining = requested
                batch_details = []
                before_stock = medication.current_stock
                for batch in active_batches:
                    if remaining <= 0:
                        break
                    deducted = min(batch.quantity, remaining)
                    batch.quantity -= deducted
                    batch.save(update_fields=["quantity", "updated_at"])
                    remaining -= deducted
                    batch_details.append({
                        "batch_number": batch.batch_number,
                        "expiry_date": str(batch.expiry_date),
                        "deducted_qty": deducted,
                    })
                if negative_variance:
                    sale_has_variance = True
                    variance_batch = active_batches[-1] if active_batches else None
                    if variance_batch:
                        variance_batch.quantity = 0
                        variance_batch.save(update_fields=["quantity", "updated_at"])

                pack_quantity = int(item.get("pack_quantity") or 1)
                if pack_quantity <= 0:
                    raise ValueError("Offline sale pack quantity must be positive")
                pack_tier = str(item.get("pack_tier") or "UNIT").upper()
                if pack_tier not in ("UNIT", "SACHET", "CARTON"):
                    pack_tier = "UNIT"
                pack_price = Decimal(str(item.get("pack_price_naira") or item.get("pack_price") or "0"))
                unit_price = Decimal(str(item.get("unit_price") or item.get("unit_price_naira") or "0"))
                subtotal = pack_price * pack_quantity if pack_price > 0 else unit_price * requested
                discount = Decimal(str(item.get("discount_amount_naira") or item.get("discount_saved") or "0"))
                total_amount += subtotal
                total_discount += discount

                item_uuid = str(item.get("uuid") or uuid.uuid4())
                try:
                    item_uuid_obj = uuid.UUID(item_uuid)
                except (ValueError, TypeError, AttributeError):
                    item_uuid_obj = uuid.uuid4()

                SalesTransactionItem.objects.update_or_create(
                    uuid=item_uuid_obj,
                    defaults={
                        "pharmacy": sales_tx.pharmacy,
                        "sales_transaction": sales_tx,
                        "medication": medication,
                        "buyer_type": buyer_type,
                        "pack_tier": pack_tier,
                        "pack_quantity": pack_quantity,
                        "pack_price_naira": pack_price,
                        "retail_unit_price_naira": Decimal(
                            str(item.get("retail_unit_price_naira") or item.get("retail_unit_price") or "0")
                        ),
                        "discount_amount_naira": discount,
                        "quantity_sold": requested,
                        "unit_price_naira": unit_price,
                        "subtotal_naira": subtotal,
                        "device_id": device_id,
                    },
                )

                after_stock = medication.current_stock
                StockAuditLedger.objects.create(
                    pharmacy_id=pharmacy_id,
                    transaction_id=f"OUTBOX-{idempotency_key}-{medication.pk}",
                    device_id=device_id,
                    user_identity=request.user.email if request.user.is_authenticated else "offline-sync",
                    action_type="DISPENSE_FEFO",
                    affected_entity="Medication",
                    entity_pk=str(medication.pk),
                    before_data=json.dumps({"stock": before_stock}),
                    after_data=json.dumps({
                        "stock": after_stock,
                        "dispensed_qty": requested,
                        "batches": batch_details,
                        "buyer_type": buyer_type,
                        "outbox_idempotency_key": idempotency_key,
                        "offline_sale_uuid": str(sale_uuid_obj),
                    }),
                    reason=f"Offline POS sale synced: {sales_tx.transaction_ref}",
                )
                if negative_variance:
                    variance_ledger = StockAuditLedger.objects.create(
                        pharmacy_id=pharmacy_id,
                        transaction_id=f"VARIANCE-{idempotency_key}-{medication.pk}",
                        device_id=device_id,
                        user_identity=request.user.email if request.user.is_authenticated else "offline-sync",
                        action_type="CONCURRENT_OFFLINE_VARIANCE",
                        affected_entity="Medication",
                        entity_pk=str(medication.pk),
                        before_data=json.dumps({
                            "available_stock": available,
                            "requested": requested,
                        }),
                        after_data=json.dumps({
                            "negative_variance": negative_variance,
                            "recorded_sale": sales_tx.transaction_ref,
                            "batch_number": batch_details[-1]["batch_number"] if batch_details else None,
                        }),
                        reason=(
                            f"URGENT concurrent offline variance: sale {sales_tx.transaction_ref} "
                            f"requested {requested} units with {available} available "
                            f"(negative variance {negative_variance})."
                        ),
                    )
                    try:
                        from notifications.notification_services import NotificationService
                        admins = CustomUser._base_manager.filter(
                            pharmacy_id=pharmacy_id,
                            is_active=True,
                            role="ADMIN",
                        ) | CustomUser._base_manager.filter(
                            pharmacy_id=pharmacy_id,
                            is_active=True,
                            is_superuser=True,
                        )
                        NotificationService.send_bulk_notification(
                            recipients=admins,
                            actor=request.user if request.user.is_authenticated else None,
                            title="URGENT: Concurrent offline stock variance",
                            message=variance_ledger.reason,
                            target_obj=variance_ledger,
                            category="system_alert",
                        )
                    except Exception:
                        pass

            sales_tx.total_amount_naira = total_amount
            sales_tx.discount_amount_naira = total_discount
            sales_tx.save(update_fields=[
                "total_amount_naira",
                "discount_amount_naira",
                "is_synced",
                "device_id",
                "updated_at",
            ])
            return {
                "replayed": False,
                "quarantined": False,
                "variance": sale_has_variance,
                "transaction_ref": sales_tx.transaction_ref,
            }

        if event_type == "CONTROLLED_REGISTER_ENTRY":
            sale_key = str(payload.get("sale_idempotency_key") or "")
            if sale_key:
                existing = SalesTransaction.objects.filter(uuid=sale_key, pharmacy_id=pharmacy_id).first()
                return {
                    "replayed": bool(existing),
                    "quarantined": False,
                    "variance": False,
                    "transaction_ref": existing.transaction_ref if existing else None,
                }
            return {"replayed": True, "quarantined": False, "variance": False}

        if event_type == "STOCK_ADJUSTMENT":
            transaction_id = f"OUTBOX-ADJUST-{idempotency_key}"
            existing = StockAuditLedger.objects.filter(
                pharmacy_id=pharmacy_id,
                transaction_id=transaction_id,
            ).first()
            if existing:
                return {"replayed": True, "quarantined": False, "variance": False}

            quarantine = self._quarantine_post_revocation_event(
                event,
                pharmacy_id,
                request,
                "record_stock_adjustment",
                idempotency_key,
            )
            if quarantine:
                return {
                    "replayed": False,
                    "quarantined": True,
                    "variance": False,
                    "message": quarantine,
                }

            medication_id = int(payload.get("medication_id") or 0)
            medication = Medication.objects.filter(id=medication_id, pharmacy_id=pharmacy_id).first()
            if not medication:
                raise ValueError("Stock adjustment medication is not authorized for this pharmacy")

            with db_transaction.atomic():
                medication = Medication.objects.select_for_update().get(
                    id=medication.id,
                    pharmacy_id=pharmacy_id,
                )
                actual_count = int(payload.get("actual_physical_count") or 0)
                if actual_count < 0:
                    raise ValueError("Stock adjustment physical count cannot be negative")
                current = medication.current_stock
                diff = actual_count - current
                today = timezone.now().date()
                if diff != 0:
                    latest_batch = MedicationBatch.objects.select_for_update().filter(
                        pharmacy_id=pharmacy_id,
                        medication=medication,
                        expiry_date__gt=today,
                    ).order_by("expiry_date", "id").last()
                    if latest_batch:
                        latest_batch.quantity = max(0, latest_batch.quantity + diff)
                        latest_batch.save(update_fields=["quantity", "updated_at"])

                StockAuditLedger.objects.create(
                    pharmacy_id=pharmacy_id,
                    transaction_id=transaction_id,
                    device_id=device_id,
                    user_identity=request.user.email if request.user.is_authenticated else "offline-sync",
                    action_type="STOCK_ADJUSTMENT",
                    affected_entity="Medication",
                    entity_pk=str(medication.pk),
                    before_data=json.dumps({"system_stock": current}),
                    after_data=json.dumps({
                        "adjusted_stock": actual_count,
                        "variance": diff,
                        "reason": str(payload.get("reason") or ""),
                        "outbox_idempotency_key": idempotency_key,
                    }),
                    reason=f"Offline stock adjustment synced: {payload.get('reason') or ''}",
                )
            return {
                "replayed": False,
                "quarantined": False,
                "variance": False,
            }

        return {"replayed": False, "quarantined": False, "variance": False}

    def _sync_medication(self, rec, pharmacy_id, device_id, audit_entries):
        uid = rec.get("uuid")
        if not uid:
            return None
        allowed = {f.name for f in Medication._meta.fields if f.name not in MED_SKIP}
        defaults = {"pharmacy_id": pharmacy_id}
        for k, v in rec.items():
            if k in allowed and v is not None:
                defaults[k] = _parse_ts(v) if k == "updated_at" else v
        if "last_sync_device" in allowed:
            defaults["last_sync_device"] = device_id
        Medication.objects.update_or_create(uuid=uid, defaults=defaults)
        audit_entries.append({"action_type": "SYNC_MEDICATION", "entity_pk": uid})
        return str(uid)

    def _sync_medication_batch(self, rec, pharmacy_id, device_id, audit_entries):
        uid = rec.get("uuid")
        if not uid:
            return None
        med = None
        if rec.get("medication_uuid"):
            med = Medication.objects.filter(uuid=rec["medication_uuid"], pharmacy_id=pharmacy_id).first()
        if not med and rec.get("medication_id"):
            med = Medication.objects.filter(pk=rec["medication_id"], pharmacy_id=pharmacy_id).first()
        if not med:
            return None

        allowed = {f.name for f in MedicationBatch._meta.fields if f.name not in BATCH_SKIP}
        defaults = {"pharmacy_id": pharmacy_id, "medication": med}
        for k, v in rec.items():
            if k not in allowed or v is None:
                continue
            if k in ("manufacture_date", "expiry_date") and isinstance(v, str):
                defaults[k] = parse_date(v[:10]) or v
            elif k in ("received_date", "updated_at") and isinstance(v, str):
                defaults[k] = _parse_ts(v) or timezone.now()
            else:
                defaults[k] = v
        if "last_sync_device" in allowed:
            defaults["last_sync_device"] = device_id
        MedicationBatch.objects.update_or_create(uuid=uid, defaults=defaults)
        audit_entries.append({"action_type": "SYNC_BATCH", "entity_pk": uid})
        return str(uid)

    def _sync_sales_transaction(self, rec, pharmacy_id, device_id, audit_entries):
        uid = rec.get("uuid")
        if not uid:
            return None
        allowed = {f.name for f in SalesTransaction._meta.fields if f.name not in TX_SKIP}
        defaults = {"pharmacy_id": pharmacy_id}
        for k, v in rec.items():
            if k not in allowed or v is None:
                continue
            if k == "updated_at" and isinstance(v, str):
                defaults[k] = _parse_ts(v) or timezone.now()
            elif k == "total_amount_naira":
                defaults[k] = Decimal(str(v))
            else:
                defaults[k] = v
        if "is_synced" in allowed:
            defaults["is_synced"] = True
        if "last_sync_device" in allowed:
            defaults["last_sync_device"] = device_id
        defaults.setdefault("transaction_ref", f"SYNC-{str(uid)[:6].upper()}")
        SalesTransaction.objects.update_or_create(uuid=uid, defaults=defaults)
        audit_entries.append({"action_type": "SYNC_SALES_TRANSACTION", "entity_pk": uid})
        return str(uid)

    def _sync_sales_transaction_item(self, rec, pharmacy_id, device_id, audit_entries):
        uid = rec.get("uuid")
        if not uid:
            return
        defaults = {
            "medication_id": rec.get("medication_id"),
            "quantity_sold": rec.get("quantity_sold"),
            "unit_price_naira": rec.get("unit_price_naira"),
            "subtotal_naira": rec.get("subtotal_naira", 0),
        }
        SalesTransactionItem.objects.update_or_create(uuid=uid, defaults=defaults)


@method_decorator(csrf_exempt, name="dispatch")
class SyncPullView(JsonSyncView):
    """GET /api/sync/pull/?pharmacy_id=<id>&last_sync_timestamp=<iso>"""

    def get(self, request, *args, **kwargs):
        if not _authenticate_sync_request(request):
            return JsonResponse({"error": "Authentication required"}, status=401)

        pharmacy_id = _resolve_pharmacy_id(request)
        if not pharmacy_id:
            return JsonResponse({"error": "No authorized pharmacy context"}, status=403)

        since = _parse_ts(request.GET.get("last_sync_timestamp", ""))
        records = {
            "medication": [],
            "medicationbatch": [],
            "pharmacysection": [],
            "salestransaction": [],
            "stockauditedger": [],
        }

        with pharmacy_context(pharmacy_id):
            med_fields = ["uuid"] + [f.name for f in Medication._meta.fields if f.name not in MED_SKIP]
            med_qs = Medication.objects.filter(pharmacy_id=pharmacy_id)
            if since:
                med_qs = med_qs.filter(updated_at__gt=since)
            for row in med_qs.values(*med_fields):
                records["medication"].append({k: _serialize_val(v) for k, v in row.items()})

            batch_fields = ["uuid", "medication__uuid"] + [
                f.name for f in MedicationBatch._meta.fields if f.name not in BATCH_SKIP
            ]
            batch_qs = MedicationBatch.objects.filter(pharmacy_id=pharmacy_id).select_related("medication")
            if since:
                batch_qs = batch_qs.filter(updated_at__gt=since)
            for row in batch_qs.values(*batch_fields):
                item = {k: _serialize_val(v) for k, v in row.items() if k != "medication__uuid"}
                item["medication_uuid"] = str(row["medication__uuid"]) if row.get("medication__uuid") else None
                records["medicationbatch"].append(item)

            section_qs = PharmacySection.objects.filter(pharmacy_id=pharmacy_id)
            if since:
                section_qs = section_qs.filter(created_at__gt=since)
            for row in section_qs.values("uuid", "name", "code", "description", "created_at"):
                records["pharmacysection"].append(
                    {k: _serialize_val(v) for k, v in row.items()}
                )

            tx_fields = ["uuid"] + [f.name for f in SalesTransaction._meta.fields if f.name not in TX_SKIP]
            tx_qs = SalesTransaction.objects.filter(pharmacy_id=pharmacy_id)
            if since:
                tx_qs = tx_qs.filter(updated_at__gt=since)
            for row in tx_qs.values(*tx_fields):
                records["salestransaction"].append({k: _serialize_val(v) for k, v in row.items()})

            audit_qs = StockAuditLedger.objects.filter(pharmacy_id=pharmacy_id)
            if since:
                audit_qs = audit_qs.filter(timestamp__gt=since)
            for a in audit_qs.values("transaction_id", "action_type", "affected_entity", "entity_pk", "timestamp", "user_identity")[:200]:
                records["stockauditedger"].append({k: _serialize_val(v) for k, v in a.items()})

            pharmacy = Pharmacy.objects.get(pk=pharmacy_id)
            pharmacy_data = _serialize_pharmacy(pharmacy)
            branch_settings = {
                "shop_name": pharmacy.shop_name,
                "branch_code": pharmacy.branch_code,
                "address": pharmacy.address,
                "phone_number": pharmacy.phone_number,
                "contact_phone": pharmacy.contact_phone,
                "pcn_license_no": pharmacy.pcn_license_no,
                "pcn_license_number": pharmacy.pcn_license_number,
                "authenticity_statement": pharmacy.authenticity_statement,
                "logo_data": pharmacy.logo_data,
            }
            branch_users = [
                _serialize_user(u)
                for u in CustomUser._base_manager.filter(
                    pharmacy_id=pharmacy_id,
                    is_superuser=False,
                ).order_by("id")
            ]
            records["users"] = branch_users

        issued_at = int(timezone.now().timestamp())
        capabilities = sorted({
            permission
            for permissions in ROLE_PERMISSIONS.values()
            for permission in permissions
            if request.user.has_permission(permission)
        })
        capability_payload = {
            "version": 1,
            "user_id": request.user.pk,
            "pharmacy_id": pharmacy_id,
            "role": request.user.role,
            "is_admin": bool(request.user.is_admin),
            "is_superuser": bool(request.user.is_superuser),
            "dispense_stock": "dispense_stock" in capabilities,
            "capabilities": capabilities,
            "issued_at": issued_at,
            "expires_at": issued_at + 18 * 60 * 60,
        }
        capability_token = signing.dumps(
            capability_payload,
            salt="app.offline-capabilities.v1",
        )

        response = JsonResponse({
            "records": records,
            "pharmacy": pharmacy_data,
            "users": branch_users,
            "branch_settings": branch_settings,
            "capability_payload": capability_payload,
            "capability_token": capability_token,
            "capability_token_expires_at": issued_at + 18 * 60 * 60,
            "pharmacy_id": pharmacy_id,
            "server_timestamp": timezone.now().isoformat(),
        })
        response["Cache-Control"] = "no-store"
        return response


@method_decorator(csrf_exempt, name="dispatch")
class SyncStatusView(View):
    """GET /api/sync/status/"""

    def get(self, request, *args, **kwargs):
        pharmacy_id = _resolve_pharmacy_id(request)
        if not pharmacy_id:
            return JsonResponse({"status": "Local Offline", "last_sync_timestamp": None})

        last_entry = StockAuditLedger.objects.filter(pharmacy_id=pharmacy_id).order_by("-timestamp").first()
        last_ts = last_entry.timestamp if last_entry else None
        return JsonResponse({
            "status": "Synced",
            "last_sync_timestamp": last_ts.isoformat() if last_ts else None,
            "last_action": last_entry.action_type if last_entry else None,
            "pharmacy_id": pharmacy_id,
        })

@method_decorator(csrf_exempt, name="dispatch")
class OfflineLoginSyncView(View):
    """POST /api/auth/offline-login-sync/
    Authenticates a cloud account online (by email or username) and returns user profile,
    password hash, pharmacy details, and capability token so local SQLite can support offline login.
    """

    def post(self, request, *args, **kwargs):
        try:
            payload = json_body_decode(request.body)
        except Exception:
            return JsonResponse({"error": "Invalid JSON"}, status=400)

        identifier = (payload.get("email") or payload.get("username") or "").strip().lower()
        password = payload.get("password") or ""

        user = authenticate(request, email=identifier, password=password)
        if user is None:
            user = authenticate(request, username=identifier, password=password)
        if user is None:
            return JsonResponse({"error": "Invalid credentials"}, status=401)

        pharmacy_id = getattr(user, "pharmacy_id", None)
        pharmacy_obj = Pharmacy.objects.filter(pk=pharmacy_id).first() if pharmacy_id else None
        qs = SalesTransaction.objects.filter(pharmacist=user)
        if pharmacy_id:
            qs = qs.filter(pharmacy_id=pharmacy_id)

        transactions = [
            {
                "uuid": str(getattr(tx, "uuid", tx.pk)),
                "transaction_ref": tx.transaction_ref,
                "total_amount_naira": str(tx.total_amount_naira),
                "payment_method": tx.payment_method,
                "buyer_type": getattr(tx, "buyer_type", "RETAIL"),
                "updated_at": tx.updated_at.isoformat() if getattr(tx, "updated_at", None) else None,
            }
            for tx in qs.order_by("-created_at")
        ]

        capability_token = ""
        if pharmacy_id:
            issued_at = int(timezone.now().timestamp())
            capability_token = signing.dumps(
                {
                    "version": 1,
                    "user_id": user.pk,
                    "pharmacy_id": pharmacy_id,
                    "role": user.role,
                    "is_admin": bool(user.is_admin),
                    "is_superuser": bool(user.is_superuser),
                    "issued_at": issued_at,
                    "expires_at": issued_at + 18 * 60 * 60,
                },
                salt=SYNC_CAPABILITY_SALT,
            )

        user_payload = _serialize_user(user)
        user_payload["username"] = user.email

        return JsonResponse({
            "status": "ok",
            "pharmacy_id": pharmacy_id,
            "pharmacy": _serialize_pharmacy(pharmacy_obj) if pharmacy_obj else None,
            "capability_token": capability_token,
            "user": user_payload,
            "transactions": transactions,
        })


@method_decorator(csrf_exempt, name="dispatch")
class LinkOfflineAccountView(View):
    """POST /api/auth/link-offline-account/
    Links/creates an offline-created account on the cloud over HTTPS (using Django password_hash,
    never plaintext) so the user can sign in online and use online password reset later.
    """

    def post(self, request, *args, **kwargs):
        try:
            payload = json_body_decode(request.body)
        except Exception:
            return JsonResponse({"error": "Invalid JSON"}, status=400)

        email = (payload.get("email") or payload.get("username") or "").strip().lower()
        password_hash = (payload.get("password_hash") or "").strip()
        if not email or "@" not in email or not _is_valid_django_password_hash(password_hash):
            return JsonResponse({"error": "Valid email and password_hash are required"}, status=400)

        pharmacy_id = _resolve_pharmacy_id(request, payload)
        if not pharmacy_id:
            return JsonResponse({"error": "No authorized pharmacy context"}, status=401)

        existed = CustomUser._base_manager.filter(email__iexact=email).exists()
        synced_email = _upsert_branch_user(
            {
                "email": email,
                "password_hash": password_hash,
                "first_name": payload.get("first_name") or "",
                "last_name": payload.get("last_name") or "",
                "role": payload.get("role") or "PHARMACIST",
                "phone_number": payload.get("phone_number") or "",
                "license_number": payload.get("license_number") or "",
                "job_title": payload.get("job_title") or "",
                "is_active": True,
            },
            pharmacy_id=pharmacy_id,
            device_id=str(payload.get("device_id") or "offline-link"),
        )
        if not synced_email:
            return JsonResponse({"error": "Account could not be linked"}, status=403)

        return JsonResponse({
            "status": "ok",
            "created": not existed,
            "email": synced_email,
            "username": synced_email,
            "pharmacy_id": pharmacy_id,
        })


def _cloud_http_json(url, method="GET", payload=None, bearer_token="", timeout=12):
    headers = {"Accept": "application/json"}
    data = None
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return resp.status, json.loads(raw) if raw else {}


@method_decorator(csrf_exempt, name="dispatch")
class CloudBridgeSyncView(JsonSyncView):
    """POST /api/sync/cloud-bridge/
    Bridges local SQLite with PythonAnywhere:
    1. Auto-registers offline-created Pharmacy & Users on PythonAnywhere if no token exists yet.
    2. Pushes local Pharmacy, Users, Medications, Batches, and SalesTransactions UP.
    3. Pulls cloud Pharmacy, Users, Medications, Batches, and SalesTransactions DOWN.
    """

    def post(self, request, *args, **kwargs):
        if not _authenticate_sync_request(request):
            return JsonResponse({"error": "Authentication required"}, status=401)

        payload = json_body_decode(request.body)
        cloud_url = (
            str(payload.get("cloud_url") or "").strip()
            or getattr(settings, "CLOUD_SYNC_URL", "")
            or os.getenv("CLOUD_SYNC_URL", "")
        ).strip().rstrip("/")
        if not cloud_url:
            return JsonResponse({
                "status": "local_only",
                "message": "No CLOUD_SYNC_URL configured; running in local standalone mode.",
            })

        pharmacy_id = _resolve_pharmacy_id(request, payload)
        if not pharmacy_id:
            return JsonResponse({"error": "No pharmacy context"}, status=400)

        device_id = str(payload.get("device_id") or "local-bridge").strip()
        local_pharmacy = Pharmacy.objects.get(pk=pharmacy_id)
        saved_token, saved_cloud_pid = _load_saved_cloud_token(local_pharmacy)

        bearer_token = (
            str(payload.get("cloud_token") or "").strip()
            or saved_token
            or getattr(settings, "CLOUD_SYNC_TOKEN", "")
            or os.getenv("CLOUD_SYNC_TOKEN", "")
        ).strip()
        cloud_pharmacy_id = int(payload.get("cloud_pharmacy_id") or saved_cloud_pid or pharmacy_id)

        try:
            cloud_email = str(payload.get("cloud_email") or "").strip()
            cloud_password = str(payload.get("cloud_password") or "")
            if not bearer_token and cloud_email and cloud_password:
                _, auth_data = _cloud_http_json(
                    f"{cloud_url}/api/auth/offline-login-sync/",
                    method="POST",
                    payload={"email": cloud_email, "password": cloud_password},
                )
                bearer_token = str(auth_data.get("capability_token") or "")
                if auth_data.get("pharmacy_id"):
                    cloud_pharmacy_id = int(auth_data["pharmacy_id"])
                if bearer_token:
                    _save_cloud_token(local_pharmacy, bearer_token, cloud_pharmacy_id)

            if not bearer_token:
                bearer_token, boot_pid = bootstrap_offline_account_to_cloud(local_pharmacy, cloud_url)
                if boot_pid:
                    cloud_pharmacy_id = int(boot_pid)

            with pharmacy_context(pharmacy_id):
                local_pharmacy = Pharmacy.objects.get(pk=pharmacy_id)
                local_users = [
                    _serialize_user(u)
                    for u in CustomUser._base_manager.filter(
                        pharmacy_id=pharmacy_id,
                        is_superuser=False,
                    )
                ]
                med_fields = ["uuid"] + [f.name for f in Medication._meta.fields if f.name not in MED_SKIP]
                local_meds = [
                    {k: _serialize_val(v) for k, v in row.items()}
                    for row in Medication.objects.filter(pharmacy_id=pharmacy_id).values(*med_fields)
                ]
                batch_fields = ["uuid", "medication__uuid"] + [
                    f.name for f in MedicationBatch._meta.fields if f.name not in BATCH_SKIP
                ]
                local_batches = []
                for row in MedicationBatch.objects.filter(pharmacy_id=pharmacy_id).select_related("medication").values(*batch_fields):
                    item = {k: _serialize_val(v) for k, v in row.items() if k != "medication__uuid"}
                    item["medication_uuid"] = str(row["medication__uuid"]) if row.get("medication__uuid") else None
                    local_batches.append(item)

                tx_fields = ["uuid"] + [f.name for f in SalesTransaction._meta.fields if f.name not in TX_SKIP]
                local_txs = [
                    {k: _serialize_val(v) for k, v in row.items()}
                    for row in SalesTransaction.objects.filter(pharmacy_id=pharmacy_id).values(*tx_fields)
                ]

            push_body = {
                "device_id": device_id,
                "pharmacy_id": cloud_pharmacy_id,
                "pharmacy": _serialize_pharmacy(local_pharmacy),
                "users": local_users,
                "tables": {
                    "medication": local_meds,
                    "medicationbatch": local_batches,
                    "salestransaction": local_txs,
                },
            }
            _, push_res = _cloud_http_json(
                f"{cloud_url}/api/sync/push/",
                method="POST",
                payload=push_body,
                bearer_token=bearer_token,
            )

            _, pull_res = _cloud_http_json(
                f"{cloud_url}/api/sync/pull/?pharmacy_id={cloud_pharmacy_id}",
                method="GET",
                bearer_token=bearer_token,
            )

            pulled_users = 0
            records = pull_res.get("records") or {}
            with pharmacy_context(pharmacy_id), db_transaction.atomic():
                if isinstance(pull_res.get("pharmacy"), dict):
                    _upsert_pharmacy(pharmacy_id, pull_res["pharmacy"])
                for u_rec in (pull_res.get("users") or records.get("users") or []):
                    if _upsert_branch_user(u_rec, pharmacy_id, device_id):
                        pulled_users += 1
                _apply_cloud_records_to_local(pharmacy_id, records, device_id)

            return JsonResponse({
                "status": "ok",
                "cloud_url": cloud_url,
                "users_pushed": push_res.get("users_synced", len(local_users)),
                "users_pulled": pulled_users,
                "sales_pushed": len(local_txs),
                "server_timestamp": timezone.now().isoformat(),
            })
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")
            return JsonResponse(
                {"status": "cloud_error", "error": f"Cloud HTTP {exc.code}: {err_body[:200]}"},
                status=exc.code if exc.code in (401, 403) else 502,
            )
        except Exception as exc:
            return JsonResponse(
                {"status": "offline", "error": f"Cloud server unreachable: {exc}"},
                status=503,
            )


# --- Bidirectional Offline <-> Cloud Account Bootstrap Helpers ---
def _token_store_path():
    return Path(settings.BASE_DIR) / ".cloud_sync_tokens.json"


def _save_cloud_token(pharmacy, token, cloud_pid=None):
    if not pharmacy or not token:
        return
    p = _token_store_path()
    try:
        store = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:
        store = {}
    key = (pharmacy.branch_code or pharmacy.email or str(pharmacy.id)).strip().lower()
    existing = store.get(key) or {}
    store[key] = {
        "capability_token": token,
        "cloud_pharmacy_id": cloud_pid if cloud_pid is not None else existing.get("cloud_pharmacy_id"),
    }
    p.write_text(json.dumps(store, indent=2), encoding="utf-8")


def _load_saved_cloud_token(pharmacy):
    if not pharmacy:
        return "", None
    p = _token_store_path()
    if not p.exists():
        return "", None
    try:
        store = json.loads(p.read_text(encoding="utf-8"))
        key = (pharmacy.branch_code or pharmacy.email or str(pharmacy.id)).strip().lower()
        entry = store.get(key) or {}
        return entry.get("capability_token", ""), entry.get("cloud_pharmacy_id")
    except Exception:
        return "", None


def bootstrap_offline_account_to_cloud(pharmacy, cloud_url):
    """Registers an offline-created Pharmacy + Users on PythonAnywhere and returns (token, cloud_pharmacy_id)."""
    if not pharmacy or not cloud_url:
        return "", None
    users_payload = [
        _serialize_user(u)
        for u in CustomUser._base_manager.filter(pharmacy_id=pharmacy.id, is_superuser=False)
    ]
    payload = {
        "pharmacy": _serialize_pharmacy(pharmacy),
        "users": users_payload,
    }
    _, resp = _cloud_http_json(
        f"{cloud_url.rstrip('/')}/api/sync/bootstrap-branch/",
        method="POST",
        payload=payload,
    )
    token = str(resp.get("capability_token") or "")
    cloud_pid = resp.get("pharmacy_id")
    if token:
        _save_cloud_token(pharmacy, token, cloud_pid)
    return token, cloud_pid


def _apply_cloud_records_to_local(pharmacy_id, records, device_id="cloud-pull"):
    helper = SyncPushView()
    with pharmacy_context(pharmacy_id):
        for m in records.get("medication") or []:
            if m.get("uuid"):
                Medication._base_manager.filter(uuid=m["uuid"]).exclude(pharmacy_id=pharmacy_id).update(pharmacy_id=pharmacy_id)
            helper._sync_medication(m, pharmacy_id, device_id, [])
        for b in records.get("medicationbatch") or []:
            if b.get("uuid"):
                MedicationBatch._base_manager.filter(uuid=b["uuid"]).exclude(pharmacy_id=pharmacy_id).update(pharmacy_id=pharmacy_id)
            helper._sync_medication_batch(b, pharmacy_id, device_id, [])
        for tx in records.get("salestransaction") or []:
            if tx.get("uuid"):
                SalesTransaction._base_manager.filter(uuid=tx["uuid"]).exclude(pharmacy_id=pharmacy_id).update(pharmacy_id=pharmacy_id)
            helper._sync_sales_transaction(tx, pharmacy_id, device_id, [])


def pull_cloud_account_to_local(cloud_url, email, password):
    """Authenticates against PythonAnywhere and pulls Pharmacy, Users (with password hash), Stock, and Sales into local SQLite."""
    if not cloud_url or not email or not password:
        return None
    _, auth = _cloud_http_json(
        f"{cloud_url.rstrip('/')}/api/auth/offline-login-sync/",
        method="POST",
        payload={"email": email, "password": password},
    )
    token = str(auth.get("capability_token") or "")
    cloud_pid = auth.get("pharmacy_id")
    user_data = auth.get("user") or {}
    if not cloud_pid or not token:
        return None

    _, data = _cloud_http_json(
        f"{cloud_url.rstrip('/')}/api/sync/pull/?pharmacy_id={cloud_pid}",
        method="GET",
        bearer_token=token,
    )
    p_info = data.get("pharmacy") or auth.get("pharmacy") or {}
    records = data.get("records") or {}
    users_list = data.get("users") or records.get("users") or ([user_data] if user_data else [])

    pharmacy = None
    if p_info.get("branch_code"):
        pharmacy = Pharmacy.objects.filter(branch_code=p_info["branch_code"]).first()
    if not pharmacy and p_info.get("email"):
        pharmacy = Pharmacy.objects.filter(email__iexact=p_info["email"]).first()
    if not pharmacy:
        pharmacy = Pharmacy.objects.create(
            shop_name=p_info.get("shop_name") or "Synced Pharmacy",
            email=p_info.get("email") or email,
            branch_code=p_info.get("branch_code") or f"BR-{cloud_pid}",
        )

    _upsert_pharmacy(pharmacy.id, p_info)
    for u in users_list:
        _upsert_branch_user(u, pharmacy.id, "cloud-pull")

    _apply_cloud_records_to_local(pharmacy.id, records, "cloud-pull")
    _save_cloud_token(pharmacy, token, cloud_pid)
    return CustomUser._base_manager.filter(email__iexact=email).first()


@method_decorator(csrf_exempt, name="dispatch")
class BootstrapBranchSyncView(View):
    """Cloud endpoint: creates or verifies an offline-registered Pharmacy + Users in cloud DB and returns a sync token."""
    def post(self, request):
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
        except Exception:
            return JsonResponse({"error": "Invalid JSON"}, status=400)

        p_info = body.get("pharmacy") or {}
        users = body.get("users") or []
        branch_code = (p_info.get("branch_code") or "").strip()
        p_email = (p_info.get("email") or "").strip()

        if not branch_code and not p_email:
            return JsonResponse({"error": "branch_code or email required"}, status=400)

        pharmacy = None
        if branch_code:
            pharmacy = Pharmacy.objects.filter(branch_code=branch_code).first()
        if not pharmacy and p_email:
            pharmacy = Pharmacy.objects.filter(email__iexact=p_email).first()

        if pharmacy:
            matched_user = None
            for u_rec in users:
                u_email = (u_rec.get("email") or "").strip()
                u_hash = u_rec.get("password_hash") or ""
                existing = CustomUser._base_manager.filter(pharmacy_id=pharmacy.id, email__iexact=u_email).first()
                if existing and u_hash and existing.password == u_hash:
                    matched_user = existing
                    break
            if not matched_user:
                return JsonResponse({"error": "Branch already exists in cloud with different credentials."}, status=403)
            _upsert_pharmacy(pharmacy.id, p_info)
            for u_rec in users:
                _upsert_branch_user(u_rec, pharmacy.id, "offline-bootstrap")
            user = matched_user
        else:
            pharmacy = Pharmacy.objects.create(
                shop_name=p_info.get("shop_name") or "Synced Pharmacy",
                email=p_email or (users[0].get("email") if users else ""),
                branch_code=branch_code or f"BR-{Pharmacy.objects.count() + 1}",
            )
            _upsert_pharmacy(pharmacy.id, p_info)
            for u_rec in users:
                _upsert_branch_user(u_rec, pharmacy.id, "offline-bootstrap")
            user = CustomUser._base_manager.filter(pharmacy_id=pharmacy.id).first()

        if not user:
            return JsonResponse({"error": "No user provided for branch"}, status=400)

        issued_at = int(timezone.now().timestamp())
        token = signing.dumps(
            {
                "version": 1,
                "user_id": user.pk,
                "pharmacy_id": pharmacy.id,
                "role": user.role,
                "is_admin": bool(user.is_admin),
                "is_superuser": bool(user.is_superuser),
                "issued_at": issued_at,
                "expires_at": issued_at + 18 * 60 * 60,
            },
            salt=SYNC_CAPABILITY_SALT,
        )
        return JsonResponse({
            "status": "ok",
            "pharmacy_id": pharmacy.id,
            "capability_token": token,
        })


FOUNDER_SYNC_SALT = "pharmaaudit-founder-sync"


def _serialize_full_branch_bundle(pharm):
    with pharmacy_context(pharm.id):
        users = [
            _serialize_user(u)
            for u in CustomUser._base_manager.filter(pharmacy_id=pharm.id, is_superuser=False)
        ]
        med_fields = ["uuid"] + [f.name for f in Medication._meta.fields if f.name not in MED_SKIP]
        meds = [
            {k: _serialize_val(v) for k, v in row.items()}
            for row in Medication.objects.filter(pharmacy_id=pharm.id).values(*med_fields)
        ]
        batch_fields = ["uuid", "medication__uuid"] + [
            f.name for f in MedicationBatch._meta.fields if f.name not in BATCH_SKIP
        ]
        batches = []
        for row in MedicationBatch.objects.filter(pharmacy_id=pharm.id).select_related("medication").values(*batch_fields):
            item = {k: _serialize_val(v) for k, v in row.items() if k != "medication__uuid"}
            item["medication_uuid"] = str(row["medication__uuid"]) if row.get("medication__uuid") else None
            batches.append(item)

        tx_fields = ["uuid"] + [f.name for f in SalesTransaction._meta.fields if f.name not in TX_SKIP]
        txs = [
            {k: _serialize_val(v) for k, v in row.items()}
            for row in SalesTransaction.objects.filter(pharmacy_id=pharm.id).values(*tx_fields)
        ]

    return {
        "pharmacy": _serialize_pharmacy(pharm),
        "users": users,
        "medication": meds,
        "medicationbatch": batches,
        "salestransaction": txs,
    }


def _ingest_full_branch_bundle(bundle, device_id="founder-sync"):
    from django.db import IntegrityError

    p_info = bundle.get("pharmacy") or {}
    branch_code = str(p_info.get("branch_code") or "").strip()
    p_email = str(p_info.get("email") or "").strip().lower()
    p_uuid_raw = str(p_info.get("uuid") or "").strip()
    if not branch_code and not p_email and not p_uuid_raw:
        return None

    pharm = None
    if p_uuid_raw:
        try:
            pharm = Pharmacy._base_manager.filter(uuid=uuid.UUID(p_uuid_raw)).first()
        except Exception:
            pass
    if not pharm and branch_code:
        pharm = Pharmacy._base_manager.filter(branch_code=branch_code).first()
    if not pharm and p_email:
        pharm = Pharmacy._base_manager.filter(email__iexact=p_email).first()

    if not pharm:
        safe_email = p_email or f"branch-{Pharmacy._base_manager.count() + 1}@pharmaaudit.local"
        if Pharmacy._base_manager.filter(email__iexact=safe_email).exists():
            local_part, _, domain_part = safe_email.partition("@")
            safe_email = f"{local_part}+{Pharmacy._base_manager.count() + 1}@{domain_part or 'pharmaaudit.local'}"
        safe_code = branch_code or None
        if safe_code and Pharmacy._base_manager.filter(branch_code=safe_code).exists():
            safe_code = None
        with db_transaction.atomic():
            pharm = Pharmacy.objects.create(
                shop_name=p_info.get("shop_name") or "Synced Pharmacy",
                email=safe_email,
                branch_code=safe_code,
            )

    try:
        with db_transaction.atomic():
            _upsert_pharmacy(pharm.id, p_info)
    except IntegrityError:
        pass

    with pharmacy_context(pharm.id):
        for u_rec in bundle.get("users") or []:
            if not isinstance(u_rec, dict):
                continue
            if u_rec.get("is_superuser") or u_rec.get("is_staff"):
                continue
            u_email = str(u_rec.get("email") or "").strip().lower()
            if not u_email or "@" not in u_email:
                continue

            existing_u = CustomUser._base_manager.filter(email__iexact=u_email).first()
            if not existing_u and u_rec.get("uuid"):
                try:
                    existing_u = CustomUser._base_manager.filter(uuid=uuid.UUID(str(u_rec["uuid"]))).first()
                except Exception:
                    pass
            u_pha_id = str(u_rec.get("pha_user_id") or "").strip()
            if not existing_u and u_pha_id:
                existing_u = CustomUser._base_manager.filter(pha_user_id=u_pha_id).first()

            role = str(u_rec.get("role") or "PHARMACIST").strip().upper()
            if role not in USER_SYNC_ROLES:
                role = "PHARMACIST"
            pwd_hash = str(u_rec.get("password_hash") or u_rec.get("password") or "").strip()
            valid_hash = _is_valid_django_password_hash(pwd_hash)

            try:
                with db_transaction.atomic():
                    if existing_u:
                        if existing_u.is_superuser:
                            continue
                        existing_u.pharmacy_id = pharm.id
                        if u_rec.get("first_name") is not None:
                            existing_u.first_name = str(u_rec["first_name"]).strip()
                        if u_rec.get("last_name") is not None:
                            existing_u.last_name = str(u_rec["last_name"]).strip()
                        if u_rec.get("role"):
                            existing_u.role = role
                        for f_name in ("phone_number", "license_number", "job_title", "avatar_data"):
                            if u_rec.get(f_name) is not None:
                                setattr(existing_u, f_name, u_rec[f_name])
                        if "is_active" in u_rec and u_rec["is_active"] is not None:
                            existing_u.is_active = bool(u_rec["is_active"])
                        if valid_hash:
                            existing_u.password = pwd_hash
                        existing_u.is_superuser = False
                        existing_u.is_staff = False
                        existing_u.save()
                    else:
                        ck = {
                            "email": u_email,
                            "pharmacy_id": pharm.id,
                            "first_name": str(u_rec.get("first_name") or "").strip(),
                            "last_name": str(u_rec.get("last_name") or "").strip(),
                            "role": role,
                            "phone_number": str(u_rec.get("phone_number") or "").strip(),
                            "license_number": str(u_rec.get("license_number") or "").strip(),
                            "job_title": str(u_rec.get("job_title") or "").strip(),
                            "avatar_data": u_rec.get("avatar_data") or "",
                            "device_id": str(u_rec.get("device_id") or device_id or "")[:64],
                            "is_active": bool(u_rec.get("is_active", True)),
                            "is_superuser": False,
                            "is_staff": False,
                        }
                        if u_pha_id and not CustomUser._base_manager.filter(pha_user_id=u_pha_id).exists():
                            ck["pha_user_id"] = u_pha_id
                        if u_rec.get("uuid"):
                            try:
                                uid_val = uuid.UUID(str(u_rec["uuid"]))
                                if not CustomUser._base_manager.filter(uuid=uid_val).exists():
                                    ck["uuid"] = uid_val
                            except Exception:
                                pass
                        new_u = CustomUser(**ck)
                        if valid_hash:
                            new_u.password = pwd_hash
                        else:
                            new_u.set_unusable_password()
                        new_u.save()
            except IntegrityError:
                pass

        helper = SyncPushView()
        for m in bundle.get("medication") or []:
            try:
                with db_transaction.atomic():
                    if m.get("uuid"):
                        Medication._base_manager.filter(uuid=m["uuid"]).exclude(pharmacy_id=pharm.id).update(pharmacy_id=pharm.id)
                    helper._sync_medication(m, pharm.id, device_id, [])
            except Exception:
                pass
        for b in bundle.get("medicationbatch") or []:
            try:
                with db_transaction.atomic():
                    if b.get("uuid"):
                        MedicationBatch._base_manager.filter(uuid=b["uuid"]).exclude(pharmacy_id=pharm.id).update(pharmacy_id=pharm.id)
                    helper._sync_medication_batch(b, pharm.id, device_id, [])
            except Exception:
                pass
        for tx in bundle.get("salestransaction") or []:
            try:
                with db_transaction.atomic():
                    if tx.get("uuid"):
                        SalesTransaction._base_manager.filter(uuid=tx["uuid"]).exclude(pharmacy_id=pharm.id).update(pharmacy_id=pharm.id)
                    helper._sync_sale(tx, pharm.id, device_id, [])
            except Exception:
                pass

    return pharm


@method_decorator(csrf_exempt, name="dispatch")
class FounderCloudBridgeSyncView(JsonSyncView):
    """POST /api/sync/founder-bridge/
    Founder superuser endpoint: syncs ALL branches, Verified Live statuses, staff credentials,
    inventory, and sales bidirectionally between local SQLite and PythonAnywhere.
    """

    def post(self, request, *args, **kwargs):
        if not request.user.is_authenticated or not request.user.is_superuser:
            return JsonResponse({"error": "Founder superuser authentication required"}, status=403)

        payload = json_body_decode(request.body)
        cloud_url = (
            str(payload.get("cloud_url") or "").strip()
            or getattr(settings, "CLOUD_SYNC_URL", "")
            or os.getenv("CLOUD_SYNC_URL", "")
        ).strip().rstrip("/")
        if not cloud_url:
            return JsonResponse({"status": "local_only", "message": "No CLOUD_SYNC_URL configured."})

        saved_founder_token = ""
        try:
            tp = _token_store_path()
            if tp.exists():
                store = json.loads(tp.read_text(encoding="utf-8"))
                saved_founder_token = (store.get("__founder__") or {}).get("capability_token", "")
        except Exception:
            pass

        founder_password = str(payload.get("founder_password") or "")
        founder_token = (
            "" if founder_password else saved_founder_token
        ) or signing.dumps(
            {
                "email": request.user.email,
                "password_hash": request.user.password,
                "ts": int(timezone.now().timestamp()),
            },
            salt=FOUNDER_SYNC_SALT,
        )

        local_bundles = [
            _serialize_full_branch_bundle(p)
            for p in Pharmacy._base_manager.all().order_by("id")
        ]
        req_body = {
            "founder_token": founder_token,
            "founder_password": founder_password,
            "founder_user": {
                "email": request.user.email,
                "first_name": request.user.first_name,
                "last_name": request.user.last_name,
                "password_hash": request.user.password,
                "pha_user_id": getattr(request.user, "pha_user_id", None) or "",
            },
            "branches": local_bundles,
        }

        try:
            _, cloud_res = _cloud_http_json(
                f"{cloud_url}/api/sync/founder-cloud/",
                method="POST",
                payload=req_body,
            )
            new_cloud_token = str(cloud_res.get("founder_cloud_token") or "").strip()
            if new_cloud_token:
                try:
                    tp = _token_store_path()
                    tp.parent.mkdir(parents=True, exist_ok=True)
                    store = json.loads(tp.read_text(encoding="utf-8")) if tp.exists() else {}
                    store["__founder__"] = {"capability_token": new_cloud_token}
                    tp.write_text(json.dumps(store, indent=2), encoding="utf-8")
                except Exception:
                    pass

            cloud_bundles = cloud_res.get("branches") or []
            for b in cloud_bundles:
                _ingest_full_branch_bundle(b, device_id="founder-cloud-pull")

            return JsonResponse({
                "status": "ok",
                "branches_pushed": len(local_bundles),
                "branches_pulled": len(cloud_bundles),
                "server_timestamp": timezone.now().isoformat(),
            })
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")
            if exc.code == 403:
                return JsonResponse(
                    {
                        "status": "auth_required",
                        "needs_password": True,
                        "error": "Enter your PythonAnywhere Founder password once to link sync.",
                    },
                    status=403,
                )
            detail = err_body
            try:
                parsed = json.loads(err_body)
                detail = parsed.get("error") or err_body
            except Exception:
                import re as _re
                m = _re.search(r"<title>(.*?)</title>", err_body, _re.S | _re.I)
                if m:
                    detail = m.group(1).strip()
            return JsonResponse(
                {"status": "cloud_error", "error": f"Cloud HTTP {exc.code}: {detail[:260]}"},
                status=502,
            )
        except Exception as exc:
            return JsonResponse(
                {"status": "offline", "error": f"Cloud server unreachable: {exc}"},
                status=503,
            )


@method_decorator(csrf_exempt, name="dispatch")
class FounderCloudSyncView(View):
    """POST /api/sync/founder-cloud/
    Cloud-side endpoint that auto-provisions the offline Founder superuser if none exists yet,
    ingests all branches from the Founder console, and returns all cloud branches.
    """

    def post(self, request):
        from django.db import IntegrityError

        try:
            try:
                body = json.loads(request.body.decode("utf-8") or "{}")
            except Exception:
                return JsonResponse({"error": "Invalid JSON"}, status=400)

            token = str(body.get("founder_token") or "").strip()
            f_password = str(body.get("founder_password") or "")
            f_user = body.get("founder_user") or {}
            f_email = str(f_user.get("email") or "").strip().lower()
            f_pha_id = str(f_user.get("pha_user_id") or "").strip()
            f_pwd_hash = str(f_user.get("password_hash") or "").strip()
            incoming_branches = body.get("branches") or []
            authorized = False
            matched_founder = None

            if token:
                try:
                    claims = signing.loads(token, salt=FOUNDER_SYNC_SALT, max_age=86400 * 365)
                    authorized = bool(claims.get("email"))
                except signing.BadSignature:
                    pass

            if not authorized and f_email:
                matched_founder = CustomUser._base_manager.filter(
                    email__iexact=f_email,
                    is_superuser=True,
                    is_active=True,
                ).first()

            if not authorized and not matched_founder and f_pha_id:
                matched_founder = CustomUser._base_manager.filter(
                    pha_user_id=f_pha_id,
                    is_superuser=True,
                    is_active=True,
                ).first()

            if not authorized and matched_founder:
                if f_password and matched_founder.check_password(f_password):
                    authorized = True
                elif f_pwd_hash and matched_founder.password == f_pwd_hash:
                    authorized = True
                elif f_pha_id and matched_founder.pha_user_id == f_pha_id:
                    authorized = True

            if not authorized and f_password:
                for su in CustomUser._base_manager.filter(is_superuser=True, is_active=True):
                    if su.check_password(f_password):
                        matched_founder = su
                        authorized = True
                        break

            if not authorized and f_email and f_pwd_hash:
                if not CustomUser._base_manager.filter(is_superuser=True).exists():
                    authorized = True

            if not authorized and incoming_branches:
                for b in incoming_branches:
                    for u_rec in b.get("users") or []:
                        u_email = str(u_rec.get("email") or "").strip()
                        u_hash = str(u_rec.get("password_hash") or "").strip()
                        if u_email and u_hash:
                            if CustomUser._base_manager.filter(email__iexact=u_email, password=u_hash).exists():
                                authorized = True
                                break
                    if authorized:
                        break

            if not authorized:
                return JsonResponse(
                    {"error": "Unauthorized founder sync request", "needs_password": True},
                    status=403,
                )

            for b in incoming_branches:
                _ingest_full_branch_bundle(b, device_id="founder-local-push")

            if f_email and not CustomUser._base_manager.filter(email__iexact=f_email).exists():
                first_pharm = Pharmacy._base_manager.order_by("id").first()
                su_kwargs = {
                    "email": f_email,
                    "first_name": str(f_user.get("first_name") or "Founder"),
                    "last_name": str(f_user.get("last_name") or ""),
                    "role": "ADMIN",
                    "is_superuser": True,
                    "is_staff": True,
                    "is_active": True,
                    "password": f_pwd_hash,
                }
                if f_pha_id and not CustomUser._base_manager.filter(pha_user_id=f_pha_id).exists():
                    su_kwargs["pha_user_id"] = f_pha_id
                try:
                    with db_transaction.atomic():
                        su = CustomUser(**su_kwargs)
                        su.save()
                        matched_founder = su
                except Exception:
                    if first_pharm is not None:
                        try:
                            with pharmacy_context(first_pharm.id):
                                with db_transaction.atomic():
                                    su_kwargs["pharmacy"] = first_pharm
                                    su = CustomUser(**su_kwargs)
                                    su.save()
                                    matched_founder = su
                        except IntegrityError:
                            pass

            all_cloud_bundles = [
                _serialize_full_branch_bundle(p)
                for p in Pharmacy._base_manager.all().order_by("id")
            ]
            cloud_token_email = (matched_founder.email if matched_founder else f_email) or "founder"
            issued_token = signing.dumps(
                {"email": cloud_token_email, "ts": int(timezone.now().timestamp())},
                salt=FOUNDER_SYNC_SALT,
            )
            return JsonResponse({
                "status": "ok",
                "founder_cloud_token": issued_token,
                "branches": all_cloud_bundles,
            })
        except Exception as exc:
            return JsonResponse(
                {"error": f"{type(exc).__name__}: {exc}"},
                status=500,
            )
