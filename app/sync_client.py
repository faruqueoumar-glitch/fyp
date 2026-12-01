import json
from decimal import Decimal
from urllib.error import URLError
from urllib.request import Request, urlopen

from django.contrib.auth import get_user_model
from django.db import transaction as db_transaction
from django.utils.dateparse import parse_datetime

from .models import SalesTransaction
from .tenancy import pharmacy_context

User = get_user_model()


def _post_json(url: str, payload: dict, timeout: int = 12) -> dict:
    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def save_cloud_login_bundle(bundle: dict) -> User:
    """Save cloud-authenticated user + password hash + SalesTransaction records into local db.sqlite3."""
    user_info = bundle["user"]
    pharmacy_id = bundle.get("pharmacy_id")
    tx_list = bundle.get("transactions", [])

    ctx = pharmacy_context(pharmacy_id) if pharmacy_id else pharmacy_context()
    with ctx, db_transaction.atomic():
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
        # Assign already-hashed password directly; never call set_password() on a hash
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
) -> dict:
    """Manual Sync button action: push unsynced local SalesTransaction rows, then pull cloud updates."""
    base = cloud_base_url.rstrip("/")
    try:
        with pharmacy_context(pharmacy_id):
            unsynced_qs = SalesTransaction.objects.filter(pharmacy_id=pharmacy_id, is_synced=False)
            tx_rows = [
                {
                    "uuid": str(tx.uuid),
                    "transaction_ref": tx.transaction_ref,
                    "total_amount_naira": str(tx.total_amount_naira),
                    "payment_method": tx.payment_method,
                    "buyer_type": tx.buyer_type,
                    "updated_at": tx.updated_at.isoformat() if tx.updated_at else None,
                }
                for tx in unsynced_qs
            ]

        batch_size = 50
        acked_uuids = []
        for idx in range(0, len(tx_rows), batch_size):
            batch = tx_rows[idx : idx + batch_size]
            push_resp = _post_json(
                f"{base}/api/sync/push/",
                {
                    "device_id": device_id,
                    "pharmacy_id": pharmacy_id,
                    "tables": {"salestransaction": batch},
                },
            )
            batch_acked = push_resp.get("acked_uuids") or [row["uuid"] for row in batch]
            acked_uuids.extend(batch_acked)

        with pharmacy_context(pharmacy_id):
            if acked_uuids:
                SalesTransaction.objects.filter(
                    pharmacy_id=pharmacy_id,
                    uuid__in=acked_uuids,
                ).update(is_synced=True)

        query = f"?last_sync_timestamp={last_sync_timestamp}" if last_sync_timestamp else ""
        with urlopen(f"{base}/api/sync/pull/{query}", timeout=12) as resp:
            pull_resp = json.loads(resp.read().decode("utf-8"))

        pulled_txs = pull_resp.get("records", {}).get("salestransaction", [])
        with pharmacy_context(pharmacy_id), db_transaction.atomic():
            for row in pulled_txs:
                row_uuid = row.get("uuid")
                if not row_uuid:
                    continue
                parsed_updated = parse_datetime(row["updated_at"]) if row.get("updated_at") else None
                defaults = {
                    "pharmacy_id": pharmacy_id,
                    "total_amount_naira": Decimal(str(row.get("total_amount_naira", "0.00"))),
                    "payment_method": row.get("payment_method", "CASH"),
                    "is_synced": True,
                }
                if parsed_updated:
                    defaults["updated_at"] = parsed_updated
                SalesTransaction.objects.update_or_create(uuid=row_uuid, defaults=defaults)

        return {
            "status": "ok",
            "pushed": len(tx_rows),
            "pulled": len(pulled_txs),
            "server_timestamp": pull_resp.get("server_timestamp"),
        }
    except URLError as exc:
        return {"status": "offline", "error": str(exc)}

