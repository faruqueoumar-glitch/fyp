import faulthandler
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
import json
import sqlite3
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))
sys.path.insert(0, str(BASE_DIR / "src"))

DATA_DIR = Path(
    os.environ.get("PHARMAAUDIT_DATA_DIR")
    or (
        Path(os.environ["LOCALAPPDATA"]) / "PharmaAuditOS"
        if os.name == "nt" and os.environ.get("LOCALAPPDATA")
        else Path(os.environ["APPDATA"]) / "PharmaAuditOS"
        if os.name == "nt"
        else Path.home() / ".local" / "share" / "PharmaAuditOS"
    )
)
DATA_DIR.mkdir(parents=True, exist_ok=True)
(DATA_DIR / "webview2").mkdir(parents=True, exist_ok=True)

_HANG_LOG_PATH = DATA_DIR / "desktop_hang.log"
_HANG_LOG_FILE = _HANG_LOG_PATH.open("a", encoding="utf-8", buffering=1)
_DESKTOP_LOGGER = logging.getLogger("pharmaaudit.desktop")
_DESKTOP_LOGGER.setLevel(logging.INFO)
_DESKTOP_LOGGER.propagate = False
_DESKTOP_LOGGER.addHandler(logging.FileHandler(_HANG_LOG_PATH, encoding="utf-8"))
faulthandler.enable(file=_HANG_LOG_FILE, all_threads=True)
faulthandler.dump_traceback_later(8, repeat=True, file=_HANG_LOG_FILE)

DOWNLOADS_DIR = Path.home() / "Downloads"
DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

os.environ["PHARMAAUDIT_STANDALONE"] = "1"
os.environ["PHARMAAUDIT_DATA_DIR"] = str(DATA_DIR)
os.environ.setdefault("DATABASE_URL", f"sqlite:///{DATA_DIR / 'db.sqlite3'}")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "src.settings.dev")

import django
django.setup()

from django.core.management import call_command
from django.core.wsgi import get_wsgi_application
from waitress import serve
import webview

HOST = "0.0.0.0"
PORT = 8765
LOCAL_URL = f"http://127.0.0.1:{PORT}"


class DesktopNativeVault:
    """Persistent Windows SQLite vault for the PharmaAuditNativeBridge."""

    def __init__(self, data_dir: Path):
        self.path = data_dir / "vault.sqlite3"
        self.lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS entries (
                    id TEXT PRIMARY KEY,
                    pharmacy_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_entries_pharmacy "
                "ON entries(pharmacy_id)"
            )

    def _connect(self):
        connection = sqlite3.connect(str(self.path), timeout=30)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    @staticmethod
    def _normalize_pharmacy_id(pharmacy_id):
        try:
            value = int(pharmacy_id)
        except (TypeError, ValueError):
            return None
        return str(value) if value > 0 else None

    @staticmethod
    def _json_encode(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    @staticmethod
    def _json_decode(value):
        if value is None:
            return None
        return json.loads(value)

    def get_active_pharmacy_id(self):
        with self.lock, self._connect() as connection:
            row = connection.execute(
                "SELECT value FROM metadata WHERE key = ?",
                ("active_pharmacy_id",),
            ).fetchone()
        return self._normalize_pharmacy_id(row[0]) if row else None

    def set_active_pharmacy_id(self, pharmacy_id):
        tenant_id = self._normalize_pharmacy_id(pharmacy_id)
        with self.lock, self._connect() as connection:
            if tenant_id:
                connection.execute(
                    "INSERT INTO metadata(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    ("active_pharmacy_id", tenant_id),
                )
            else:
                connection.execute(
                    "DELETE FROM metadata WHERE key = ?",
                    ("active_pharmacy_id",),
                )
        return tenant_id

    def get_snapshot(self, pharmacy_id, key):
        tenant_id = self._normalize_pharmacy_id(pharmacy_id)
        if not tenant_id or tenant_id != self.get_active_pharmacy_id():
            return None
        with self.lock, self._connect() as connection:
            row = connection.execute(
                "SELECT value FROM entries WHERE id = ?",
                (f"{tenant_id}:{key}",),
            ).fetchone()
        return self._json_decode(row[0]) if row else None

    def put_snapshot(self, pharmacy_id, key, value):
        tenant_id = self._normalize_pharmacy_id(pharmacy_id)
        if not tenant_id or tenant_id != self.get_active_pharmacy_id():
            raise PermissionError("Refusing to write outside the active pharmacy")
        if not isinstance(key, str) or not key:
            raise ValueError("Snapshot key is required")
        with self.lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO entries(id, pharmacy_id, key, value, updated_at) "
                "VALUES(?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "pharmacy_id=excluded.pharmacy_id, key=excluded.key, "
                "value=excluded.value, updated_at=excluded.updated_at",
                (
                    f"{tenant_id}:{key}",
                    tenant_id,
                    key,
                    self._json_encode(value),
                    int(time.time()),
                ),
            )
        return True

    def clear_tenant(self, pharmacy_id):
        tenant_id = self._normalize_pharmacy_id(pharmacy_id)
        if not tenant_id:
            return
        with self.lock, self._connect() as connection:
            connection.execute(
                "DELETE FROM entries WHERE pharmacy_id = ?",
                (tenant_id,),
            )
            if self.get_active_pharmacy_id() == tenant_id:
                connection.execute(
                    "DELETE FROM metadata WHERE key = ?",
                    ("active_pharmacy_id",),
                )

    def get_pending_sales_count(self, pharmacy_id):
        tenant_id = self._normalize_pharmacy_id(pharmacy_id)
        if not tenant_id or tenant_id != self.get_active_pharmacy_id():
            return 0
        outbox = self.get_snapshot(tenant_id, "sync_outbox")
        if not isinstance(outbox, list):
            outbox = self.get_snapshot(tenant_id, "outbox")
        return len(outbox) if isinstance(outbox, list) else 0

    def commit_offline_sale(self, pharmacy_id, sale, batch_updates):
        tenant_id = self._normalize_pharmacy_id(pharmacy_id)
        if not tenant_id or tenant_id != self.get_active_pharmacy_id():
            raise PermissionError("Refusing to commit outside the active pharmacy")
        if not isinstance(sale, dict) or not isinstance(batch_updates, list):
            raise ValueError("Offline sale data is incomplete")
        idempotency_key = str(sale.get("client_idempotency_key") or "")
        if not idempotency_key:
            raise ValueError("Offline sale idempotency key is required")

        with self.lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            active_row = connection.execute(
                "SELECT value FROM metadata WHERE key = ?",
                ("active_pharmacy_id",),
            ).fetchone()
            if not active_row or active_row[0] != tenant_id:
                connection.rollback()
                raise PermissionError("Active pharmacy changed before sale commit")

            entry_id = f"{tenant_id}:MedicationBatch"
            batch_row = connection.execute(
                "SELECT value FROM entries WHERE id = ?",
                (entry_id,),
            ).fetchone()
            outbox_row = connection.execute(
                "SELECT value FROM entries WHERE id = ?",
                (f"{tenant_id}:sync_outbox",),
            ).fetchone()
            batch_rows = self._json_decode(batch_row[0]) if batch_row else None
            outbox = self._json_decode(outbox_row[0]) if outbox_row else []
            if not isinstance(batch_rows, list):
                connection.rollback()
                raise ValueError("Offline medication batches are unavailable")
            if not isinstance(outbox, list):
                outbox = []
            if any(
                str(entry.get("client_idempotency_key") or entry.get("idempotency_key") or "")
                == idempotency_key
                for entry in outbox
                if isinstance(entry, dict)
            ):
                connection.commit()
                return sale

            today = datetime.now().strftime("%Y-%m-%d")
            updated_batches = [dict(row) for row in batch_rows]
            for update in batch_updates:
                if not isinstance(update, dict):
                    connection.rollback()
                    raise ValueError("Invalid batch update")
                row = next(
                    (
                        item for item in updated_batches
                        if str(item.get("uuid") or "") == str(update.get("uuid") or "")
                    ),
                    None,
                )
                if not row:
                    connection.rollback()
                    raise ValueError("Offline batch not found")
                expiry = str(row.get("expiry_date") or "")
                if expiry <= today:
                    connection.rollback()
                    raise ValueError("Offline batch is expired")
                expected = int(update.get("expected_quantity") or 0)
                quantity = int(update.get("quantity") or 0)
                if int(row.get("quantity") or row.get("available_quantity") or 0) != expected:
                    connection.rollback()
                    raise ValueError("Offline stock changed before sale commit")
                if quantity < 0:
                    connection.rollback()
                    raise ValueError("Offline stock cannot become negative")
                row["quantity"] = quantity
                row["available_quantity"] = quantity

            outbox.append(sale)
            connection.execute(
                "INSERT INTO entries(id, pharmacy_id, key, value, updated_at) "
                "VALUES(?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (
                    entry_id,
                    tenant_id,
                    "MedicationBatch",
                    self._json_encode(updated_batches),
                    int(time.time()),
                ),
            )
            connection.execute(
                "INSERT INTO entries(id, pharmacy_id, key, value, updated_at) "
                "VALUES(?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (
                    f"{tenant_id}:sync_outbox",
                    tenant_id,
                    "sync_outbox",
                    self._json_encode(outbox),
                    int(time.time()),
                ),
            )
            connection.execute(
                "INSERT INTO entries(id, pharmacy_id, key, value, updated_at) "
                "VALUES(?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (
                    f"{tenant_id}:pos_cart",
                    tenant_id,
                    "pos_cart",
                    "{}",
                    int(time.time()),
                ),
            )
            connection.commit()
        return sale

DESKTOP_BRIDGE_JS = """
(function() {
  if (window.__paDesktopBridgeBound) return;
  window.__paDesktopBridgeBound = true;

  if (!window.PharmaAuditNativeBridge && window.pywebview && window.pywebview.api) {
    window.PharmaAuditNativeBridge = {
      getActivePharmacyId: function() { return window.pywebview.api.native_get_active_pharmacy_id(); },
      setActivePharmacyId: function(pharmacyId) { return window.pywebview.api.native_set_active_pharmacy_id(pharmacyId); },
      getSnapshot: function(pharmacyId, key) { return window.pywebview.api.native_get_snapshot(pharmacyId, key); },
      putSnapshot: function(pharmacyId, key, value) { return window.pywebview.api.native_put_snapshot(pharmacyId, key, value); },
      clearTenant: function(pharmacyId) { return window.pywebview.api.native_clear_tenant(pharmacyId); },
      getPendingSalesCount: function(pharmacyId) { return window.pywebview.api.native_get_pending_sales_count(pharmacyId); },
      commitOfflineSale: function(pharmacyId, sale, batchUpdates) {
        return window.pywebview.api.native_commit_offline_sale(pharmacyId, sale, batchUpdates);
      }
    };
  }

  document.addEventListener('keydown', function(e) {
    if (e.altKey && e.key === 'ArrowLeft') window.history.back();
    if (e.altKey && e.key === 'ArrowRight') window.history.forward();
  });

  function showToast(msg, isError) {
    var existing = document.getElementById('__pa_toast');
    if (existing) existing.remove();
    var el = document.createElement('div');
    el.id = '__pa_toast';
    el.textContent = msg;
    el.style.cssText = 'position:fixed;bottom:20px;right:20px;z-index:999999;background:' + (isError ? '#b91c1c' : '#0f172a') + ';color:#fff;padding:12px 18px;border-radius:12px;font-family:sans-serif;font-size:13px;font-weight:600;box-shadow:0 10px 25px rgba(0,0,0,0.3);';
    document.body.appendChild(el);
    setTimeout(function() { if (el.parentNode) el.remove(); }, 5000);
  }
  window.__paShowToast = showToast;

  document.addEventListener('click', function(e) {
    var link = e.target.closest('a[href]');
    if (!link) return;
    var href = (link.getAttribute('href') || '').trim();
    if (!href || href.startsWith('#') || href.startsWith('javascript:')) return;
    try {
      var parsed = new URL(href, window.location.origin);
      if (parsed.origin !== window.location.origin || link.getAttribute('target') === '_blank') {
        e.preventDefault();
        e.stopPropagation();
        if (window.pywebview && window.pywebview.api && window.pywebview.api.open_external_url) {
          window.pywebview.api.open_external_url(parsed.toString());
        } else {
          window.open(parsed.toString(), '_blank', 'noopener,noreferrer');
        }
      }
    } catch (_) {}
  }, true);

  // Intercept CSV / report export links so they save directly to ~/Downloads without triggering PyQt6's broken setPath()
  document.addEventListener('click', function(e) {
    var link = e.target.closest('a[href]');
    if (!link) return;
    var href = link.getAttribute('href') || '';
    if (href.indexOf('export=csv') !== -1 || href.indexOf('/reports/export') !== -1) {
      e.preventDefault();
      e.stopPropagation();
      var fullUrl = new URL(href, window.location.origin).toString();
      showToast('Exporting CSV report...');
      fetch(fullUrl, { credentials: 'same-origin' })
        .then(function(resp) {
          if (!resp.ok) throw new Error('HTTP ' + resp.status);
          var disp = resp.headers.get('Content-Disposition') || '';
          var match = disp.match(/filename="?([^";]+)"?/i);
          var fname = match ? match[1] : ('pharma_report_' + Date.now() + '.csv');
          return resp.text().then(function(text) { return { fname: fname, text: text }; });
        })
        .then(function(data) {
          if (window.pywebview && window.pywebview.api && window.pywebview.api.save_csv_file) {
            return window.pywebview.api.save_csv_file(data.fname, data.text);
          }
        })
        .then(function(savedPath) {
          if (savedPath) showToast('Saved CSV: ' + savedPath);
        })
        .catch(function(err) {
          showToast('CSV Export failed: ' + err.message, true);
        });
    }
  }, true);

  // Override window.print() so Print Receipt & Print ID Card open an auto-printing sheet in the system browser
  window.print = function() {
    if (window.pywebview && window.pywebview.api && window.pywebview.api.print_current_page) {
      showToast('Preparing printable document...');
      var html = document.documentElement.outerHTML;
      var baseUrl = window.location.origin;
      window.pywebview.api.print_current_page(html, baseUrl).then(function(savedPath) {
        if (savedPath) {
          showToast('Opened print dialog: ' + savedPath);
        }
      }).catch(function(err) {
        showToast('Print error: ' + err, true);
      });
    }
  };
})();
"""


def _open_file(path: Path) -> None:
    try:
        if os.name == "nt":
            os.startfile(str(path))
        else:
            subprocess.Popen(["xdg-open", str(path)], start_new_session=True)
    except Exception:
        pass


SYNC_CONFIG_PATH = DATA_DIR / "sync_config.json"


def _read_sync_config() -> dict:
    import json
    default_cfg = {"mode": "manual", "interval_seconds": 180}
    if not SYNC_CONFIG_PATH.exists():
        return default_cfg
    try:
        data = json.loads(SYNC_CONFIG_PATH.read_text(encoding="utf-8"))
        mode = data.get("mode") if data.get("mode") in ("manual", "auto") else "manual"
        interval = int(data.get("interval_seconds", 180))
        return {"mode": mode, "interval_seconds": max(30, interval)}
    except Exception:
        return default_cfg


def _write_sync_config(mode: str, interval_seconds: int = 180) -> dict:
    import json
    cfg = {
        "mode": mode if mode in ("manual", "auto") else "manual",
        "interval_seconds": max(30, int(interval_seconds)),
    }
    SYNC_CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg


class DesktopAPI:
    def open_external_url(self, url: str) -> bool:
        if not url:
            return False
        webbrowser.open(url, new=2)
        return True

    def __init__(self):
        self.window = None
        self._auto_sync_stop = None
        self._auto_sync_thread = None
        self.native_vault = DesktopNativeVault(DATA_DIR)
        self._start_background_sync()

    def native_get_active_pharmacy_id(self):
        return self.native_vault.get_active_pharmacy_id()

    def native_set_active_pharmacy_id(self, pharmacy_id):
        return self.native_vault.set_active_pharmacy_id(pharmacy_id)

    def native_get_snapshot(self, pharmacy_id, key):
        return self.native_vault.get_snapshot(pharmacy_id, key)

    def native_put_snapshot(self, pharmacy_id, key, value):
        return self.native_vault.put_snapshot(pharmacy_id, key, value)

    def native_clear_tenant(self, pharmacy_id):
        return self.native_vault.clear_tenant(pharmacy_id)

    def native_get_pending_sales_count(self, pharmacy_id):
        return self.native_vault.get_pending_sales_count(pharmacy_id)

    def native_commit_offline_sale(self, pharmacy_id, sale, batch_updates):
        return self.native_vault.commit_offline_sale(
            pharmacy_id,
            sale,
            batch_updates,
        )

    def save_csv_file(self, filename: str, content: str) -> str:
        safe_name = os.path.basename(filename or f"pharma_export_{int(time.time())}.csv")
        target = DOWNLOADS_DIR / safe_name
        target.write_text(content, encoding="utf-8-sig")
        _open_file(target)
        return str(target)

    def print_current_page(self, html: str, base_url: str) -> str:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        html_path = DOWNLOADS_DIR / f"PharmaAuditOS_Receipt_{ts}.html"
        inject = f'<base href="{base_url}/"><script>window.addEventListener("load", function(){{ setTimeout(function(){{ window.print(); }}, 350); }});</script>'
        if "<head>" in html:
            final_html = html.replace("<head>", "<head>" + inject, 1)
        else:
            final_html = inject + html
        html_path.write_text(final_html, encoding="utf-8")

        if os.name == "nt":
            try:
                import win32print
                import win32api

                printer_name = win32print.GetDefaultPrinter()
                if printer_name:
                    win32api.ShellExecute(
                        0,
                        "print",
                        str(html_path),
                        None,
                        None,
                        0,
                    )
                    return str(html_path)
            except Exception:
                pass
        _open_file(html_path)
        return str(html_path)

    def _start_background_sync(self):
        if self._auto_sync_thread and self._auto_sync_thread.is_alive():
            return
        self._auto_sync_stop = threading.Event()

        def worker():
            backoff = 15
            while not self._auto_sync_stop.wait(backoff):
                try:
                    with urllib.request.urlopen(
                        f"{LOCAL_URL}/healthz/?_={int(time.time())}",
                        timeout=3,
                    ) as response:
                        if response.status >= 500:
                            continue
                    config = _read_sync_config()
                    if config.get("mode") != "auto":
                        backoff = 15
                        continue
                    pharmacy_id = self.native_vault.get_active_pharmacy_id()
                    if not pharmacy_id:
                        backoff = 15
                        continue
                    self.sync_now(
                        "https://pharmaauditos.pythonanywhere.com",
                        "desktop-local",
                        int(pharmacy_id),
                        "",
                    )
                    backoff = 15
                except Exception as error:
                    _DESKTOP_LOGGER.warning("Desktop background sync failed: %s", error)
                    backoff = min(backoff * 2, 240)

        self._auto_sync_thread = threading.Thread(
            target=worker,
            name="PharmaAuditDesktopSync",
            daemon=True,
        )
        self._auto_sync_thread.start()

    def sync_now(self, cloud_base_url: str, device_id: str, pharmacy_id: int, last_sync_timestamp: str = "") -> dict:
        from urllib.error import HTTPError
        from django.contrib.auth import get_user_model
        from app.models import SalesTransaction
        from app.sync_client import sync_transactions_with_cloud

        pid = int(pharmacy_id or 0)
        if pid <= 0:
            tx = SalesTransaction.objects.exclude(pharmacy_id__isnull=True).values_list("pharmacy_id", flat=True).first()
            if tx:
                pid = int(tx)
            else:
                User = get_user_model()
                u = User.objects.exclude(pharmacy_id__isnull=True).values_list("pharmacy_id", flat=True).first() if hasattr(User, "pharmacy_id") else None
                if u:
                    pid = int(u)
        if pid <= 0:
            return {"status": "error", "error": "No pharmacy account found locally yet. Sign in or create a pharmacy account first."}
        try:
            return sync_transactions_with_cloud(
                cloud_base_url=cloud_base_url,
                device_id=device_id,
                pharmacy_id=pid,
                last_sync_timestamp=last_sync_timestamp,
            )
        except HTTPError as exc:
            return {"status": "error", "error": f"Cloud sync server returned HTTP {exc.code} ({exc.reason})."}

def start_server():
    try:
        call_command("migrate", interactive=False)
        os.environ["PHARMAAUDIT_DB_READY"] = "1"
        application = get_wsgi_application()
        serve(application, host=HOST, port=PORT, threads=6)
    except Exception:
        _DESKTOP_LOGGER.exception("Desktop web server stopped unexpectedly")
        raise


def wait_for_server(url: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if resp.status < 500:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


def on_loaded(window):
    try:
        window.evaluate_js(DESKTOP_BRIDGE_JS)
    except Exception:
        _DESKTOP_LOGGER.exception("Failed to inject the desktop WebView bridge")


def schedule_on_loaded(window):
    timer = threading.Timer(0.4, on_loaded, args=(window,))
    timer.daemon = True
    timer.start()


if __name__ == "__main__":
    import socket as _sock
    _SINGLE_INSTANCE_LOCK = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
    try:
        _SINGLE_INSTANCE_LOCK.bind(("127.0.0.1", 48765))
    except OSError:
        webbrowser.open(LOCAL_URL)
        sys.exit(0)

    server_thread = threading.Thread(target=start_server, daemon=True)
    server_thread.start()
    wait_for_server(LOCAL_URL)

    webview.settings["ALLOW_DOWNLOADS"] = False
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = False

    api = DesktopAPI()
    try:
        win = webview.create_window(
            "PharmaAudit OS",
            LOCAL_URL,
            width=1280,
            height=820,
            min_size=(360, 640),
            js_api=api,
        )
        api.window = win
        win.events.loaded += lambda: schedule_on_loaded(win)
        if sys.platform.startswith("linux"):
            webview.start(gui="qt", storage_path=str(DATA_DIR / "webview2"))
        else:
            webview.start(storage_path=str(DATA_DIR / "webview2"))
    except Exception:
        _DESKTOP_LOGGER.exception("Desktop WebView failed to start; opening the local app in a browser")
        webbrowser.open(LOCAL_URL)
        server_thread.join()
