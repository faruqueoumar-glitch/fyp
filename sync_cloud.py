import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "src.settings.dev")
import django
django.setup()

from app.models import CustomUser, Medication, MedicationBatch, Pharmacy
from app.sync_views import SyncPushView, _upsert_branch_user, _upsert_pharmacy
from app.tenancy import pharmacy_context

if len(sys.argv) < 2:
    print("Usage: python sync_cloud.py <pythonanywhere-username-or-url> <email> <password>")
    sys.exit(1)

raw_url = sys.argv[1].strip().rstrip("/")
url = (
    raw_url
    if raw_url.startswith(("http://", "https://"))
    else (f"https://{raw_url}" if "." in raw_url else f"https://{raw_url}.pythonanywhere.com")
)
email = sys.argv[2].strip() if len(sys.argv) > 2 else ""
password = sys.argv[3] if len(sys.argv) > 3 else ""

print(f"Connecting to {url} as {email}...")
req = urllib.request.Request(
    f"{url}/api/auth/offline-login-sync/",
    data=json.dumps({"email": email, "password": password}).encode("utf-8"),
    headers={"Content-Type": "application/json"},
    method="POST",
)
try:
    auth = json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8"))
except urllib.error.HTTPError as e:
    print(f"Login failed ({e.code}): {e.read().decode('utf-8', errors='ignore')}")
    sys.exit(1)

token = auth.get("capability_token", "")
cloud_pid = auth.get("pharmacy_id")
user_data = auth.get("user") or {}

if not cloud_pid:
    u, _ = CustomUser._base_manager.update_or_create(
        email__iexact=email,
        defaults={
            "email": email,
            "first_name": user_data.get("first_name", ""),
            "last_name": user_data.get("last_name", ""),
            "password": user_data.get("password_hash", ""),
            "is_superuser": True,
            "is_staff": True,
            "is_active": True,
        },
    )
    print(f"Synced admin user {u.email} locally (no pharmacy assigned on cloud).")
else:
    pull_req = urllib.request.Request(
        f"{url}/api/sync/pull/?pharmacy_id={cloud_pid}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    data = json.loads(urllib.request.urlopen(pull_req, timeout=15).read().decode("utf-8"))
    p_info = data.get("pharmacy") or auth.get("pharmacy") or {}
    meds = data.get("records", {}).get("medication", [])
    batches = data.get("records", {}).get("medicationbatch", [])

    pharmacy = None
    if p_info.get("branch_code"):
        pharmacy = Pharmacy.objects.filter(branch_code=p_info["branch_code"]).first()
    if not pharmacy and p_info.get("email"):
        pharmacy = Pharmacy.objects.filter(email__iexact=p_info["email"]).first()
    if not pharmacy and meds:
        first_uuid = meds[0].get("uuid")
        if first_uuid:
            existing_med = Medication._base_manager.filter(uuid=first_uuid).select_related("pharmacy").first()
            if existing_med and existing_med.pharmacy_id:
                pharmacy = existing_med.pharmacy
    if not pharmacy:
        pharmacy = Pharmacy.objects.create(
            shop_name=p_info.get("shop_name") or "Synced Pharmacy",
            email=p_info.get("email") or email,
            branch_code=p_info.get("branch_code") or f"BR-{cloud_pid}",
        )

    _upsert_pharmacy(pharmacy.id, p_info)
    for u in data.get("users") or [user_data]:
        _upsert_branch_user(u, pharmacy.id, "local-django")

    helper = SyncPushView()
    with pharmacy_context(pharmacy.id):
        for m in meds:
            if m.get("uuid"):
                Medication._base_manager.filter(uuid=m["uuid"]).exclude(pharmacy_id=pharmacy.id).update(pharmacy_id=pharmacy.id)
            helper._sync_medication(m, pharmacy.id, "local-django", [])
        for b in batches:
            if b.get("uuid"):
                MedicationBatch._base_manager.filter(uuid=b["uuid"]).exclude(pharmacy_id=pharmacy.id).update(pharmacy_id=pharmacy.id)
            helper._sync_medication_batch(b, pharmacy.id, "local-django", [])

    print(f"Synced '{pharmacy.shop_name}' ({len(meds)} meds, {len(batches)} batches) into local SQLite!")

os.environ["CLOUD_SYNC_URL"] = url
os.environ["CLOUD_SYNC_TOKEN"] = token
print("Starting Django server at http://127.0.0.1:8000/ ...")
subprocess.run([sys.executable, "manage.py", "runserver"])

