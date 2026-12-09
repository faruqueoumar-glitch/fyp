import json
import uuid
from datetime import datetime
from decimal import Decimal
from django.core.exceptions import PermissionDenied
from django.core import signing
from django.contrib.auth import authenticate, get_user_model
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
        acked = {"medication": [], "medicationbatch": [], "salestransaction": []}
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

        return JsonResponse({
            "status": "ok",
            "audit_entries_created": len(audit_entries),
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
    Authenticates a cloud account online and returns user profile + password hash
    + that user's SalesTransaction records so local db.sqlite3 can support offline login.
    """

    def post(self, request, *args, **kwargs):
        try:
            payload = json_body_decode(request.body)
        except Exception:
            return JsonResponse({"error": "Invalid JSON"}, status=400)

        username = (payload.get("username") or "").strip()
        password = payload.get("password") or ""

        user = authenticate(request, username=username, password=password)
        if user is None:
            return JsonResponse({"error": "Invalid credentials"}, status=401)

        from .models import SalesTransaction

        pharmacy_id = getattr(user, "pharmacy_id", None)
        qs = SalesTransaction.objects.filter(pharmacist=user)
        if pharmacy_id:
            qs = qs.filter(pharmacy_id=pharmacy_id)

        transactions = [
            {
                "uuid": str(getattr(tx, "uuid", tx.pk)),
                "transaction_ref": tx.transaction_ref,
                "total_amount_naira": str(tx.total_amount_naira),
                "payment_method": tx.payment_method,
                "buyer_type": getattr(tx, "buyer_type", "END_USER"),
                "updated_at": tx.updated_at.isoformat() if getattr(tx, "updated_at", None) else None,
            }
            for tx in qs.order_by("-created_at")
        ]

        return JsonResponse({
            "status": "ok",
            "pharmacy_id": pharmacy_id,
            "user": {
                "username": user.username,
                "email": user.email,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "password_hash": user.password,  # Pre-hashed Django string; serve over HTTPS only
                "is_active": user.is_active,
            },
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

        username = (payload.get("username") or "").strip()
        password_hash = (payload.get("password_hash") or "").strip()
        email = (payload.get("email") or "").strip()
        first_name = (payload.get("first_name") or "").strip()
        last_name = (payload.get("last_name") or "").strip()

        if not username or not password_hash:
            return JsonResponse({"error": "username and password_hash are required"}, status=400)

        pharmacy_id = None
        with pharmacy_context():
            pharmacy_id = pharmacy_context.get_current_pharmacy_id()
        pharmacy_id = pharmacy_id or payload.get("pharmacy_id")
        if not pharmacy_id:
            return JsonResponse({"error": "No pharmacy context"}, status=400)

        User = get_user_model()
        with pharmacy_context(pharmacy_id):
            user, created = User.objects.get_or_create(
                username=username,
                defaults={
                    "email": email,
                    "first_name": first_name,
                    "last_name": last_name,
                    "pharmacy_id": pharmacy_id,
                    "password": password_hash,
                },
            )
            if not created:
                user.password = password_hash
                if email:
                    user.email = email
                if first_name:
                    user.first_name = first_name
                if last_name:
                    user.last_name = last_name
                user.save(update_fields=["password", "email", "first_name", "last_name"])

        return JsonResponse({
            "status": "ok",
            "created": created,
            "username": user.username,
            "pharmacy_id": pharmacy_id,
        })
