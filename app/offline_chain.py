import hashlib
import json
from decimal import Decimal
from django.utils import timezone


class OfflineChainIntegrityError(Exception):
    pass


def canonical_json(payload):
    def normalize(value):
        if isinstance(value, Decimal):
            return str(value)
        if hasattr(value, "isoformat"):
            try:
                return value.isoformat()
            except Exception:
                pass
        if isinstance(value, dict):
            return {str(key): normalize(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [normalize(item) for item in value]
        return value

    return json.dumps(
        normalize(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def calculate_chain_hash(prev_hash, payload):
    combined = f"{prev_hash}{canonical_json(payload)}"
    return hashlib.sha256(combined.encode("utf-8")).hexdigest()


def verify_outbox_chain(entries, pharmacy_id=None):
    if not isinstance(entries, list):
        raise OfflineChainIntegrityError("sync_outbox must be a list")

    prev_hash = "0" * 64
    expected_sequence = 1
    for entry in entries:
        if not isinstance(entry, dict):
            raise OfflineChainIntegrityError("Outbox entry must be an object")

        sequence = entry.get("sequence_number")
        if not isinstance(sequence, int) or sequence != expected_sequence:
            raise OfflineChainIntegrityError(
                f"Sequence gap: expected {expected_sequence}, found {sequence}"
            )
        if pharmacy_id is not None and str(entry.get("pharmacy_id")) != str(pharmacy_id):
            raise OfflineChainIntegrityError("Outbox pharmacy_id mismatch")

        if entry.get("prev_hash") != prev_hash:
            raise OfflineChainIntegrityError("Outbox prev_hash mismatch")

        payload = entry.get("payload", {})
        computed = calculate_chain_hash(prev_hash, payload)
        if entry.get("curr_hash") != computed:
            raise OfflineChainIntegrityError("Outbox curr_hash mismatch")

        prev_hash = computed
        expected_sequence += 1
    return True


def verify_and_alert(entries, pharmacy_id, request=None):
    try:
        verify_outbox_chain(entries, pharmacy_id)
        return {"valid": True, "error": None}
    except OfflineChainIntegrityError as exc:
        from .models import StockAuditLedger
        from notifications.notification_services import NotificationService

        pharmacy_id_int = int(pharmacy_id)
        from .tenancy import pharmacy_context
        with pharmacy_context(pharmacy_id_int):
            log = StockAuditLedger.objects.create(
                user_identity=(
                    request.user.email
                    if request and getattr(request, "user", None)
                    and request.user.is_authenticated
                    else "offline-sync-verifier"
                ),
                action_type="CONFIG_CHANGE",
                affected_entity="OfflineOutbox",
                entity_pk="sync_outbox",
                before_data="{}",
                after_data=json.dumps({
                    "tamper_detected": True,
                    "error": str(exc),
                    "timestamp_utc": timezone.now().isoformat(),
                    "pharmacy_id": pharmacy_id_int,
                }, sort_keys=True),
                reason=f"TAMPER ALERT: {exc}",
            )

            try:
                if request and getattr(request, "user", None):
                    from django.contrib.auth import get_user_model
                    from django.db.models import Q
                    User = get_user_model()
                    admins = User._base_manager.filter(
                        pharmacy_id=pharmacy_id_int,
                        is_active=True,
                    ).filter(
                        Q(role="ADMIN") | Q(is_superuser=True)
                    )
                    NotificationService.send_bulk_notification(
                        recipients=admins,
                        actor=request.user,
                        title="Offline outbox tamper alert",
                        message=str(exc),
                        target_obj=log,
                        category="system_alert",
                    )
            except Exception:
                pass

        return {"valid": False, "error": str(exc)}
