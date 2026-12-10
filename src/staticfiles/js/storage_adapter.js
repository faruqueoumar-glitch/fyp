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
    "commitOfflineSale",
  ];

  function isLocalDjangoHost() {
    return ["localhost", "127.0.0.1", "::1"].includes(
      global.location?.hostname?.toLowerCase()
    );
  }

  function normalizePharmacyId(value) {
    const id = Number(value);
    if (!Number.isSafeInteger(id) || id <= 0) {
      return null;
    }
    return String(id);
  }

  function localDateString() {
    const now = new Date();
    return [
      now.getFullYear(),
      String(now.getMonth() + 1).padStart(2, "0"),
      String(now.getDate()).padStart(2, "0"),
    ].join("-");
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

    async commitOfflineSale() {
      throw new Error("commitOfflineSale must be implemented");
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
          if (
            (cursor.value.key === "sync_outbox" ||
              cursor.value.key === "outbox") &&
            Array.isArray(cursor.value.value)
          ) {
            count += cursor.value.value.length;
          }
          cursor.continue();
        };
        request.onerror = () => reject(request.error || new Error("Could not count pending sync items"));
      });
    }

    async commitOfflineSale(pharmacyId, sale, batchUpdates) {
      const tenantId = normalizePharmacyId(pharmacyId);
      if (!tenantId || tenantId !== (await this.getActivePharmacyId())) {
        throw new Error("Refusing to commit a sale outside the active pharmacy");
      }
      if (
        !sale ||
        sale.pharmacy_id !== tenantId ||
        typeof sale.client_idempotency_key !== "string" ||
        !sale.client_idempotency_key ||
        !Array.isArray(batchUpdates)
      ) {
        throw new Error("Offline sale data is incomplete");
      }

      const database = await this.databasePromise;
      return new Promise((resolve, reject) => {
        const transaction = database.transaction(
          [ENTRY_STORE, META_STORE],
          "readwrite"
        );
        const entries = transaction.objectStore(ENTRY_STORE);
        const activeTenantRequest = transaction
          .objectStore(META_STORE)
          .get(ACTIVE_TENANT_KEY);
        const batchesRequest = entries.get(this._entryId(tenantId, "MedicationBatch"));
        const outboxRequest = entries.get(this._entryId(tenantId, "sync_outbox"));
        let failure = null;
        let committedSale = null;

        const abortWith = (error) => {
          if (!failure) {
            failure = error;
            transaction.abort();
          }
        };

        const requests = [
          activeTenantRequest,
          batchesRequest,
          outboxRequest,
        ];
        let completed = 0;
        const applyCommit = () => {
          completed += 1;
          if (completed !== requests.length || failure) {
            return;
          }

          try {
            if (normalizePharmacyId(activeTenantRequest.result?.value) !== tenantId) {
              throw new Error("Active pharmacy changed before the sale could be saved");
            }

            const batchEntry = batchesRequest.result;
            const outboxEntry = outboxRequest.result;
            const batchRows = Array.isArray(batchEntry?.value)
              ? batchEntry.value
              : null;
            const outbox = Array.isArray(outboxEntry?.value)
              ? outboxEntry.value.slice()
              : [];
            if (!batchRows) {
              throw new Error("Offline medication batches are unavailable");
            }
            if (
              outbox.some(
                (entry) =>
                  entry?.client_idempotency_key === sale.client_idempotency_key
              )
            ) {
              throw new Error("This offline sale has already been saved");
            }

            const updatedRows = batchRows.map((row) => ({ ...row }));
            const today = localDateString();
            for (const update of batchUpdates) {
              const row = updatedRows.find(
                (batch) => String(batch.uuid) === String(update.uuid)
              );
              if (
                !row ||
                normalizePharmacyId(row.pharmacy_id) !== tenantId ||
                typeof row.expiry_date !== "string" ||
                row.expiry_date <= today ||
                Number(row.quantity) !== Number(update.expected_quantity) ||
                !Number.isSafeInteger(Number(update.quantity)) ||
                Number(update.quantity) < 0 ||
                Number(update.quantity) >= Number(update.expected_quantity)
              ) {
                throw new Error(
                  "Offline stock changed or is expired; refresh the cart and try again"
                );
              }
              row.quantity = Number(update.quantity);
              if (Object.prototype.hasOwnProperty.call(row, "available_quantity")) {
                row.available_quantity = Number(update.quantity);
              }
            }

            outbox.push(sale);
            committedSale = sale;
            entries.put({
              ...batchEntry,
              value: updatedRows,
              updated_at: Date.now(),
            });
            entries.put({
              id: this._entryId(tenantId, "sync_outbox"),
              pharmacy_id: tenantId,
              key: "sync_outbox",
              value: outbox,
              updated_at: Date.now(),
            });
            entries.put({
              id: this._entryId(tenantId, "pos_cart"),
              pharmacy_id: tenantId,
              key: "pos_cart",
              value: {},
              updated_at: Date.now(),
            });
          } catch (error) {
            abortWith(error);
          }
        };

        for (const request of requests) {
          request.onsuccess = applyCommit;
          request.onerror = () =>
            abortWith(request.error || new Error("Could not read offline sale data"));
        }
        transaction.oncomplete = () => resolve(committedSale);
        transaction.onerror = () =>
          reject(failure || transaction.error || new Error("Offline sale commit failed"));
        transaction.onabort = () =>
          reject(failure || transaction.error || new Error("Offline sale was aborted"));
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
      const result =
        typeof this.bridge.platform === "function" &&
        this.bridge.platform() === "android"
          ? this.bridge[method](...args.map((value, index) => {
              if (method === "putSnapshot" && index === 2) {
                return JSON.stringify(value);
              }
              if (method === "commitOfflineSale" && index === 1) {
                return JSON.stringify(value);
              }
              if (method === "commitOfflineSale" && index === 2) {
                return JSON.stringify(value);
              }
              return value;
            }))
          : this.bridge[method](...args);
      if (typeof result === "string") {
        const trimmed = result.trim();
        if (
          (trimmed.startsWith("{") && trimmed.endsWith("}")) ||
          (trimmed.startsWith("[") && trimmed.endsWith("]")) ||
          trimmed === "true" ||
          trimmed === "false" ||
          /^-?\d+(?:\.\d+)?$/.test(trimmed)
        ) {
          try {
            return JSON.parse(trimmed);
          } catch (_) {
            return result;
          }
        }
      }
      return result;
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

    async commitOfflineSale(pharmacyId, sale, batchUpdates) {
      const tenantId = normalizePharmacyId(pharmacyId);
      if (!tenantId || tenantId !== (await this.getActivePharmacyId())) {
        throw new Error("Refusing to commit outside the active pharmacy");
      }
      return this._call(
        "commitOfflineSale",
        tenantId,
        sale,
        batchUpdates
      );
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
    isLocalDjangoHost,
    normalizePharmacyId,
  });
})(window);
