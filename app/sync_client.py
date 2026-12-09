import json
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction as db_transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from .models import Medication, MedicationBatch, SalesTransaction
from .sync_lock import DATABASE_WRITE_LOCK
from .tenancy import pharmacy_context

User = get_user_model()

CLOUD_REQUEST_TIMEOUT_SECONDS = 5
MED_SKIP = {"id", "uuid", "pharmacy", "section", "supplier"}
BATCH_SKIP = {"id", "uuid", "pharmacy", "medication", "supplier"}
TX_SKIP = {"id", "uuid", "pharmacy", "pharmacist"}


def _decode_json_response(response) -> dict:
    body = response.read().decode("utf-8", errors="replace")
    status = getattr(response, "status", None) or getattr(response, "code", "unknown")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        preview = body[:200] or "<empty body>"
        raise RuntimeError(
            f"Cloud sync returned invalid JSON (HTTP {status}): {preview}"
        ) from exc
    if not isinstance(payload, dict):
        preview = body[:200] or "<empty body>"
        raise RuntimeError(
            f"Cloud sync returned invalid JSON (HTTP {status}): {preview}"
        )
    return payload


def _request_json(url_or_request, timeout: float) -> dict:
    try:
        with urlopen(url_or_request, timeout=timeout) as response:
            return _decode_json_response(response)
    except HTTPError as exc:
        _decode_json_response(exc)
        raise


def _serialize_val(val):
    if val is None:
        return None
    if hasattr(val, "isoformat"):
        return val.isoformat()
    if isinstance(val, Decimal):
        return str(val)
    return str(val) if type(val).__name__ == "UUID" else val


def _post_json(
    url: str,
    payload: dict,
    timeout: float = CLOUD_REQUEST_TIMEOUT_SECONDS,
    headers: dict | None = None,
) -> dict:
    request_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if headers:
        request_headers.update(headers)
    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=request_headers,
        method="POST",
    )
    return _request_json(req, timeout)


def _sync_auth_headers(capability_token: str | None = None) -> dict:
    token = capability_token or getattr(settings, "SYNC_CAPABILITY_TOKEN", "")
    return {"Authorization": f"Bearer {token}"} if token else {}


def save_cloud_login_bundle(bundle: dict) -> User:
    """Save cloud-authenticated user + password hash + SalesTransaction records into local db.sqlite3."""
    user_info = bundle["user"]
    pharmacy_id = bundle.get("pharmacy_id")
    tx_list = bundle.get("transactions", [])

    ctx = pharmacy_context(pharmacy_id) if pharmacy_id else pharmacy_context()
    with DATABASE_WRITE_LOCK, ctx, db_transaction.atomic():
        defaults = {
            "email": user_info.get("email", ""),
            "first_name": user_info.get("first_name", ""),
            "last_name": user_info.get("last_name", ""),
            "is_active": user_info.get("is_active", True),
        }
        if pharmacy_id:
            defaults["pharmacy_id"] = pharmacy_id

        local_user, _ = User.objects.update_or_create(
            username=user_info["username"],
            defaults=defaults,
        )
        if user_info.get("password_hash"):
            local_user.password = user_info["password_hash"]
            local_user.save(update_fields=["password"])

        for tx in tx_list:
            tx_uuid = tx.get("uuid")
            if not tx_uuid:
                continue
            parsed_updated = parse_datetime(tx["updated_at"]) if tx.get("updated_at") else None
            tx_defaults = {
                "pharmacist": local_user,
                "total_amount_naira": Decimal(str(tx.get("total_amount_naira", "0.00"))),
                "payment_method": tx.get("payment_method", "CASH"),
                "buyer_type": tx.get("buyer_type", "END_USER"),
            }
            if pharmacy_id:
                tx_defaults["pharmacy_id"] = pharmacy_id
            if parsed_updated:
                tx_defaults["updated_at"] = parsed_updated

            lookup = {"uuid": tx_uuid} if hasattr(SalesTransaction, "uuid") else {"transaction_ref": tx["transaction_ref"]}
            SalesTransaction.objects.update_or_create(**lookup, defaults=tx_defaults)

    return local_user


def link_offline_user_to_cloud(cloud_base_url: str, user: User) -> dict:
    """Push an offline-created user's Django password hash over HTTPS to link/register on cloud."""
    endpoint = f"{cloud_base_url.rstrip('/')}/api/auth/link-offline-account/"
    payload = {
        "username": user.username,
        "password_hash": user.password,
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "pharmacy_id": getattr(user, "pharmacy_id", None),
    }
    return _post_json(endpoint, payload)


def sync_transactions_with_cloud(
    cloud_base_url: str,
    device_id: str,
    pharmacy_id: int,
    last_sync_timestamp: str = "",
    capability_token: str | None = None,
) -> dict:
    """Bidirectional sync: push local Medication/Batch/Sales changes, then pull cloud updates."""
    base = cloud_base_url.rstrip("/")
    auth_headers = _sync_auth_headers(capability_token)
    try:
        with pharmacy_context(pharmacy_id):
            med_fields = ["uuid"] + [f.name for f in Medication._meta.fields if f.name not in MED_SKIP]
            med_rows = [
                {k: _serialize_val(v) for k, v in row.items()}
                for row in Medication.objects.filter(pharmacy_id=pharmacy_id).values(*med_fields)
            ]

            batch_fields = ["uuid", "medication__uuid"] + [
                f.name for f in MedicationBatch._meta.fields if f.name not in BATCH_SKIP
            ]
            batch_rows = []
            for row in MedicationBatch.objects.filter(pharmacy_id=pharmacy_id).select_related("medication").values(*batch_fields):
                item = {k: _serialize_val(v) for k, v in row.items() if k != "medication__uuid"}
                item["medication_uuid"] = str(row["medication__uuid"]) if row.get("medication__uuid") else None
                batch_rows.append(item)

            tx_fields = ["uuid"] + [f.name for f in SalesTransaction._meta.fields if f.name not in TX_SKIP]
            unsynced_qs = SalesTransaction.objects.filter(pharmacy_id=pharmacy_id, is_synced=False)
            tx_rows = [
                {k: _serialize_val(v) for k, v in row.items()}
                for row in unsynced_qs.values(*tx_fields)
            ]

        push_resp = _post_json(
            f"{base}/api/sync/push/",
            {
                "device_id": device_id,
                "pharmacy_id": pharmacy_id,
                "tables": {
                    "medication": med_rows,
                    "medicationbatch": batch_rows,
                    "salestransaction": tx_rows,
                },
            },
            headers=auth_headers,
        )
        acked_tx_uuids = push_resp.get("acked_uuids") or [row["uuid"] for row in tx_rows]

        if acked_tx_uuids:
            if not DATABASE_WRITE_LOCK.acquire(blocking=False):
                return {
                    "status": "busy",
                    "error": "Local database is in use by sign-in; sync will retry.",
                }
            try:
                with pharmacy_context(pharmacy_id):
                    SalesTransaction.objects.filter(
                        pharmacy_id=pharmacy_id,
                        uuid__in=acked_tx_uuids,
                    ).update(is_synced=True)
            finally:
                DATABASE_WRITE_LOCK.release()

        params = {"pharmacy_id": pharmacy_id}
        if last_sync_timestamp:
            params["last_sync_timestamp"] = last_sync_timestamp
        pull_request = Request(
            f"{base}/api/sync/pull/?{urlencode(params)}",
            headers={"Accept": "application/json", **auth_headers},
        )
        pull_resp = _request_json(pull_request, CLOUD_REQUEST_TIMEOUT_SECONDS)

        records = pull_resp.get("records", {})
        pulled_meds = records.get("medication", [])
        pulled_batches = records.get("medicationbatch", [])
        pulled_txs = records.get("salestransaction", [])

        allowed_med = {f.name for f in Medication._meta.fields if f.name not in MED_SKIP}
        allowed_batch = {f.name for f in MedicationBatch._meta.fields if f.name not in BATCH_SKIP}
        allowed_tx = {f.name for f in SalesTransaction._meta.fields if f.name not in TX_SKIP}

        if not DATABASE_WRITE_LOCK.acquire(blocking=False):
            return {
                "status": "busy",
                "error": "Local database is in use by sign-in; sync will retry.",
            }
        try:
            with pharmacy_context(pharmacy_id), db_transaction.atomic():
                for row in pulled_meds:
                    uid = row.get("uuid")
                    if not uid:
                        continue
                    defaults = {"pharmacy_id": pharmacy_id}
                    for k, v in row.items():
                        if k not in allowed_med or v is None:
                            continue
                        defaults[k] = parse_datetime(v) if k == "updated_at" and isinstance(v, str) else v
                    Medication.objects.update_or_create(uuid=uid, defaults=defaults)

                for row in pulled_batches:
                    uid = row.get("uuid")
                    if not uid:
                        continue
                    med = Medication.objects.filter(uuid=row.get("medication_uuid"), pharmacy_id=pharmacy_id).first()
                    if not med:
                        continue
                    defaults = {"pharmacy_id": pharmacy_id, "medication": med}
                    for k, v in row.items():
                        if k not in allowed_batch or v is None:
                            continue
                        if k in ("manufacture_date", "expiry_date") and isinstance(v, str):
                            defaults[k] = parse_date(v[:10]) or v
                        elif k in ("received_date", "updated_at") and isinstance(v, str):
                            defaults[k] = parse_datetime(v) or timezone.now()
                        else:
                            defaults[k] = v
                    MedicationBatch.objects.update_or_create(uuid=uid, defaults=defaults)

                for row in pulled_txs:
                    uid = row.get("uuid")
                    if not uid:
                        continue
                    defaults = {"pharmacy_id": pharmacy_id}
                    for k, v in row.items():
                        if k not in allowed_tx or v is None:
                            continue
                        if k == "updated_at" and isinstance(v, str):
                            defaults[k] = parse_datetime(v) or timezone.now()
                        elif k == "total_amount_naira":
                            defaults[k] = Decimal(str(v))
                        else:
                            defaults[k] = v
                    if "is_synced" in allowed_tx:
                        defaults["is_synced"] = True
                    SalesTransaction.objects.update_or_create(uuid=uid, defaults=defaults)
        finally:
            DATABASE_WRITE_LOCK.release()

        pushed_total = len(med_rows) + len(batch_rows) + len(tx_rows)
        pulled_total = len(pulled_meds) + len(pulled_batches) + len(pulled_txs)
        return {
            "status": "ok",
            "pushed": pushed_total,
            "pulled": pulled_total,
            "server_timestamp": pull_resp.get("server_timestamp"),
        }
    except (URLError, TimeoutError) as exc:
        return {"status": "offline", "error": str(exc)}
