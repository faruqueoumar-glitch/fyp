(function (global) {
  "use strict";

  const DATABASE_NAME = "pharmaaudit-offline-vault";
  const DATABASE_VERSION = 1;
  const ENTRY_STORE = "entries";
  const META_STORE = "metadata";
  const ACTIVE_TENANT_KEY = "active_pharmacy_id";
  const NATIVE_BRIDGE_METHODS = [
    "getActivePharmacyId",
    "setActivePharmacyId",
    "getSnapshot",
    "putSnapshot",
    "clearTenant",
    "getPendingSalesCount",
  ];

  function normalizePharmacyId(value) {
    const id = Number(value);
    if (!Number.isSafeInteger(id) || id <= 0) {
      return null;
    }
    return String(id);
  }

  class StorageAdapter {
    async getActivePharmacyId() {
      throw new Error("getActivePharmacyId must be implemented");
    }

    async setActivePharmacyId() {
      throw new Error("setActivePharmacyId must be implemented");
    }

    async getSnapshot() {
      throw new Error("getSnapshot must be implemented");
    }

    async putSnapshot() {
      throw new Error("putSnapshot must be implemented");
    }

    async clearTenant() {
      throw new Error("clearTenant must be implemented");
    }

    async getPendingSalesCount() {
      throw new Error("getPendingSalesCount must be implemented");
    }

    async getPendingCount(pharmacyId) {
      return this.getPendingSalesCount(pharmacyId);
    }

    async activateTenant(pharmacyId) {
      const nextId = normalizePharmacyId(pharmacyId);
      const previousId = await this.getActivePharmacyId();
      if (previousId && previousId !== nextId) {
        await this.clearTenant(previousId);
      }
      await this.setActivePharmacyId(nextId);
      return nextId;
    }
  }

  class IndexedDBAdapter extends StorageAdapter {
    constructor() {
      super();
      if (!global.indexedDB) {
        throw new Error("IndexedDB is unavailable in this browser");
      }
      this.databasePromise = new Promise((resolve, reject) => {
        const request = global.indexedDB.open(DATABASE_NAME, DATABASE_VERSION);
        request.onupgradeneeded = () => {
          const database = request.result;
          if (!database.objectStoreNames.contains(ENTRY_STORE)) {
            const entries = database.createObjectStore(ENTRY_STORE, {
              keyPath: "id",
            });
            entries.createIndex("pharmacy_id", "pharmacy_id", { unique: false });
          }
          if (!database.objectStoreNames.contains(META_STORE)) {
            database.createObjectStore(META_STORE, { keyPath: "key" });
          }
        };
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error || new Error("Could not open offline storage"));
        request.onblocked = () => reject(new Error("Offline storage upgrade is blocked by another tab"));
      });
    }

    _entryId(pharmacyId, key) {
      const tenantId = normalizePharmacyId(pharmacyId);
      if (!tenantId || typeof key !== "string" || !key) {
        throw new Error("A valid pharmacy_id and snapshot key are required");
      }
      return `${tenantId}:${key}`;
    }

    async getActivePharmacyId() {
      const database = await this.databasePromise;
      return new Promise((resolve, reject) => {
        const request = database
          .transaction(META_STORE, "readonly")
          .objectStore(META_STORE)
          .get(ACTIVE_TENANT_KEY);
        request.onsuccess = () => resolve(normalizePharmacyId(request.result?.value));
        request.onerror = () => reject(request.error || new Error("Could not read active pharmacy"));
      });
    }

    async setActivePharmacyId(pharmacyId) {
      const tenantId = normalizePharmacyId(pharmacyId);
      const database = await this.databasePromise;
      return new Promise((resolve, reject) => {
        const transaction = database.transaction(META_STORE, "readwrite");
        const store = transaction.objectStore(META_STORE);
        if (tenantId) {
          store.put({ key: ACTIVE_TENANT_KEY, value: tenantId });
        } else {
          store.delete(ACTIVE_TENANT_KEY);
        }
        transaction.oncomplete = () => resolve();
        transaction.onerror = () => reject(transaction.error || new Error("Could not update active pharmacy"));
        transaction.onabort = () => reject(transaction.error || new Error("Active pharmacy update was aborted"));
      });
    }

    async getSnapshot(pharmacyId, key) {
      const tenantId = normalizePharmacyId(pharmacyId);
      if (!tenantId || tenantId !== (await this.getActivePharmacyId())) {
        return null;
      }
      const database = await this.databasePromise;
      return new Promise((resolve, reject) => {
        const request = database
          .transaction(ENTRY_STORE, "readonly")
          .objectStore(ENTRY_STORE)
          .get(this._entryId(tenantId, key));
        request.onsuccess = () => resolve(request.result ? request.result.value : null);
        request.onerror = () => reject(request.error || new Error("Could not read offline snapshot"));
      });
    }

    async putSnapshot(pharmacyId, key, value) {
      const tenantId = normalizePharmacyId(pharmacyId);
      if (!tenantId || tenantId !== (await this.getActivePharmacyId())) {
        throw new Error("Refusing to write a snapshot outside the active pharmacy");
      }
      const database = await this.databasePromise;
      return new Promise((resolve, reject) => {
        const transaction = database.transaction(ENTRY_STORE, "readwrite");
        transaction.objectStore(ENTRY_STORE).put({
          id: this._entryId(tenantId, key),
          pharmacy_id: tenantId,
          key,
          value,
          updated_at: Date.now(),
        });
        transaction.oncomplete = () => resolve();
        transaction.onerror = () => reject(transaction.error || new Error("Could not save offline snapshot"));
        transaction.onabort = () => reject(transaction.error || new Error("Offline snapshot write was aborted"));
      });
    }

    async clearTenant(pharmacyId) {
      const tenantId = normalizePharmacyId(pharmacyId);
      if (!tenantId) {
        return;
      }
      const database = await this.databasePromise;
      await new Promise((resolve, reject) => {
        const transaction = database.transaction(ENTRY_STORE, "readwrite");
        const cursorRequest = transaction
          .objectStore(ENTRY_STORE)
          .index("pharmacy_id")
          .openCursor(IDBKeyRange.only(tenantId));
        cursorRequest.onsuccess = () => {
          const cursor = cursorRequest.result;
          if (cursor) {
            cursor.delete();
            cursor.continue();
          }
        };
        cursorRequest.onerror = () => reject(cursorRequest.error || new Error("Could not clear pharmacy data"));
        transaction.oncomplete = () => resolve();
        transaction.onerror = () => reject(transaction.error || new Error("Could not clear pharmacy data"));
        transaction.onabort = () => reject(transaction.error || new Error("Pharmacy data removal was aborted"));
      });
    }

    async getPendingSalesCount(pharmacyId) {
      const tenantId = normalizePharmacyId(pharmacyId);
      if (!tenantId || tenantId !== (await this.getActivePharmacyId())) {
        return 0;
      }
      const database = await this.databasePromise;
      return new Promise((resolve, reject) => {
        let count = 0;
        const request = database
          .transaction(ENTRY_STORE, "readonly")
          .objectStore(ENTRY_STORE)
          .index("pharmacy_id")
          .openCursor(IDBKeyRange.only(tenantId));
        request.onsuccess = () => {
          const cursor = request.result;
          if (!cursor) {
            resolve(count);
            return;
          }
          if (cursor.value.key === "outbox" && Array.isArray(cursor.value.value)) {
            count += cursor.value.value.filter((entry) => {
              const entryType = [
                entry?.type,
                entry?.entity,
                entry?.model,
                entry?.record_type,
              ]
                .filter(Boolean)
                .join(" ")
                .toLowerCase();
              return (
                entryType.includes("sale") ||
                entryType.includes("transaction") ||
                Boolean(entry?.transaction_ref || entry?.sales_transaction_uuid)
              );
            }).length;
          }
          cursor.continue();
        };
        request.onerror = () => reject(request.error || new Error("Could not count pending sync items"));
      });
    }
  }

  class NativeSQLiteBridgeAdapter extends StorageAdapter {
    constructor(bridge) {
      super();
      if (!bridge || typeof bridge !== "object") {
        throw new Error("Native SQLite bridge must be an object");
      }
      const missingMethods = NATIVE_BRIDGE_METHODS.filter(
        (method) => typeof bridge[method] !== "function"
      );
      if (missingMethods.length) {
        throw new Error(
          `Native SQLite bridge is incomplete: ${missingMethods.join(", ")}`
        );
      }
      this.bridge = bridge;
    }

    async _call(method, ...args) {
      if (typeof this.bridge[method] !== "function") {
        throw new Error(`Native SQLite bridge does not implement ${method}`);
      }
      return this.bridge[method](...args);
    }

    async getActivePharmacyId() {
      return normalizePharmacyId(await this._call("getActivePharmacyId"));
    }

    async setActivePharmacyId(pharmacyId) {
      return this._call("setActivePharmacyId", normalizePharmacyId(pharmacyId));
    }

    async getSnapshot(pharmacyId, key) {
      const tenantId = normalizePharmacyId(pharmacyId);
      if (!tenantId || tenantId !== (await this.getActivePharmacyId())) {
        return null;
      }
      return this._call("getSnapshot", tenantId, key);
    }

    async putSnapshot(pharmacyId, key, value) {
      const tenantId = normalizePharmacyId(pharmacyId);
      if (!tenantId || tenantId !== (await this.getActivePharmacyId())) {
        throw new Error("Refusing to write a snapshot outside the active pharmacy");
      }
      return this._call("putSnapshot", tenantId, key, value);
    }

    async clearTenant(pharmacyId) {
      const tenantId = normalizePharmacyId(pharmacyId);
      if (tenantId) {
        await this._call("clearTenant", tenantId);
      }
    }

    async getPendingSalesCount(pharmacyId) {
      const tenantId = normalizePharmacyId(pharmacyId);
      if (!tenantId || tenantId !== (await this.getActivePharmacyId())) {
        return 0;
      }
      return Number(await this._call("getPendingSalesCount", tenantId)) || 0;
    }
  }

  function createStorageAdapter() {
    if (global.PharmaAuditNativeBridge) {
      return new NativeSQLiteBridgeAdapter(global.PharmaAuditNativeBridge);
    }
    return new IndexedDBAdapter();
  }

  global.PharmaAuditStorage = Object.freeze({
    StorageAdapter,
    IndexedDBAdapter,
    NativeSQLiteBridgeAdapter,
    createStorageAdapter,
    normalizePharmacyId,
  });
})(window);
