(function (global) {
  "use strict";

  const STORAGE_KEY = "sync_outbox";
  const SEQUENCE_KEY = "sync_outbox_sequence";
  const GENESIS_HASH = "0".repeat(64);

  function canonicalize(value) {
    if (Array.isArray(value)) {
      return "[" + value.map((item) => canonicalize(item)).join(",") + "]";
    }
    if (value && typeof value === "object") {
      return "{" + Object.keys(value).sort().map((key) =>
        JSON.stringify(key) + ":" + canonicalize(value[key])
      ).join(",") + "}";
    }
    return JSON.stringify(value);
  }

  function uuidv4() {
    if (global.crypto?.randomUUID) {
      return global.crypto.randomUUID();
    }
    if (!global.crypto?.getRandomValues) {
      throw new Error("Secure UUIDv4 generation is unavailable");
    }
    const bytes = new Uint8Array(16);
    global.crypto.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, (byte) =>
      byte.toString(16).padStart(2, "0")
    ).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }

  async function sha256(text) {
    if (!global.crypto?.subtle) {
      throw new Error("SHA-256 is unavailable on this device");
    }
    const digest = await global.crypto.subtle.digest(
      "SHA-256",
      new TextEncoder().encode(text)
    );
    return Array.from(new Uint8Array(digest), (byte) =>
      byte.toString(16).padStart(2, "0")
    ).join("");
  }

  class OfflineOutbox {
    constructor(adapter) {
      this.adapter = adapter;
    }

    async getPendingCount(pharmacyId) {
      return (await this.listPending(pharmacyId)).length;
    }

    async list(pharmacyId) {
      const tenantId = global.PharmaAuditStorage.normalizePharmacyId(pharmacyId);
      if (!tenantId) {
        return [];
      }
      const activeTenant = await this.adapter.getActivePharmacyId();
      if (activeTenant !== tenantId) {
        return [];
      }
      const entries =
        (await this.adapter.getSnapshot(tenantId, STORAGE_KEY)) ||
        (await this.adapter.getSnapshot(tenantId, "outbox"));
      return Array.isArray(entries) ? entries.map((entry) => Object.freeze({ ...entry })) : [];
    }

    async _readAcknowledgements(pharmacyId) {
      const tenantId = global.PharmaAuditStorage.normalizePharmacyId(pharmacyId);
      if (!tenantId) {
        return [];
      }
      const saved = await this.adapter.getSnapshot(tenantId, "sync_outbox_acked");
      return Array.isArray(saved) ? saved : [];
    }

    async listPending(pharmacyId) {
      const entries = await this.list(pharmacyId);
      const acknowledged = await this._readAcknowledgements(pharmacyId);
      const acknowledgedKeys = new Set(acknowledged);
      return entries.filter(
        (entry) => !acknowledgedKeys.has(entry.idempotency_key)
      );
    }

    async _readSequence(pharmacyId) {
      const tenantId = global.PharmaAuditStorage.normalizePharmacyId(pharmacyId);
      const saved = await this.adapter.getSnapshot(tenantId, SEQUENCE_KEY);
      return Number.isSafeInteger(Number(saved)) && Number(saved) >= 0
        ? Number(saved)
        : 0;
    }

    async append(pharmacyId, eventType, payload, options) {
      const tenantId = global.PharmaAuditStorage.normalizePharmacyId(pharmacyId);
      if (!tenantId || tenantId !== (await this.adapter.getActivePharmacyId())) {
        throw new Error("The offline outbox is unavailable for this pharmacy");
      }
      if (typeof eventType !== "string" || !eventType) {
        throw new Error("An outbox event_type is required");
      }

      const entries = await this.list(tenantId);
      const idempotencyKey =
        options?.idempotency_key && typeof options.idempotency_key === "string"
          ? options.idempotency_key
          : uuidv4();
      if (entries.some((entry) => entry.idempotency_key === idempotencyKey)) {
        return entries.find((entry) => entry.idempotency_key === idempotencyKey);
      }

      const sequenceNumber =
        Math.max(await this._readSequence(tenantId), entries.length) + 1;
      const prevHash =
        entries.length > 0 ? entries[entries.length - 1].curr_hash : GENESIS_HASH;
      const safePayload = payload && typeof payload === "object" ? payload : {};
      const currHash = await sha256(prevHash + canonicalize(safePayload));
      const entry = Object.freeze({
        sequence_number: sequenceNumber,
        device_id: String(options?.device_id || "device-local"),
        pharmacy_id: tenantId,
        user_id: String(options?.user_id || "offline-user"),
        timestamp_utc: new Date().toISOString(),
        idempotency_key: idempotencyKey,
        event_type: eventType,
        payload: safePayload,
        prev_hash: prevHash,
        curr_hash: currHash,
      });

      const nextEntries = entries.map((item) => ({ ...item })).concat(entry);
      if (options?.batchUpdates && typeof this.adapter.commitOfflineSale === "function") {
        await this.adapter.commitOfflineSale(
          tenantId,
          {
            ...entry,
            client_idempotency_key: entry.idempotency_key,
          },
          options.batchUpdates
        );
      } else {
        await this.adapter.putSnapshot(tenantId, STORAGE_KEY, nextEntries);
      }
      await this.adapter.putSnapshot(tenantId, SEQUENCE_KEY, sequenceNumber);
      return entry;
    }

    async appendOfflineSale(pharmacyId, sale, batchUpdates, options) {
      const saleEntry = await this.append(
        pharmacyId,
        "OFFLINE_POS_SALE",
        sale,
        { ...options, batchUpdates }
      );
      const regulatedItems = Array.isArray(sale.items)
        ? sale.items.filter((item) =>
            ["POM", "CONTROLLED"].includes(
              String(item.drug_schedule || item.schedule || "").toUpperCase()
            )
          )
        : [];
      if (regulatedItems.length > 0) {
        await this.append(
          pharmacyId,
          "CONTROLLED_REGISTER_ENTRY",
          {
            sale_idempotency_key: sale.client_idempotency_key,
            transaction_ref: sale.transaction_ref,
            items: regulatedItems,
          },
          {
            device_id: saleEntry.device_id,
            user_id: saleEntry.user_id,
          }
        );
      }
      return saleEntry;
    }

    async verifyEntries(entries) {
      let prevHash = GENESIS_HASH;
      let expectedSequence = 1;
      for (const entry of entries) {
        if (Number(entry.sequence_number) !== expectedSequence) {
          throw new Error(
            `Outbox sequence gap: expected ${expectedSequence}, found ${entry.sequence_number}`
          );
        }
        if (entry.prev_hash !== prevHash) {
          throw new Error("Outbox prev_hash chain mismatch");
        }
        const currHash = await sha256(prevHash + canonicalize(entry.payload));
        if (currHash !== entry.curr_hash) {
          throw new Error("Outbox curr_hash tamper mismatch");
        }
        prevHash = currHash;
        expectedSequence += 1;
      }
      return true;
    }

    async markSynced(pharmacyId, idempotencyKeys) {
      const tenantId = global.PharmaAuditStorage.normalizePharmacyId(pharmacyId);
      if (!tenantId || tenantId !== (await this.adapter.getActivePharmacyId())) {
        throw new Error("Cannot acknowledge outbox entries for another pharmacy");
      }
      if (!Array.isArray(idempotencyKeys) || idempotencyKeys.length === 0) {
        return [];
      }
      const acknowledged = await this._readAcknowledgements(tenantId);
      const nextAcknowledgements = Array.from(
        new Set(acknowledged.concat(idempotencyKeys.map(String)))
      );
      await this.adapter.putSnapshot(
        tenantId,
        "sync_outbox_acked",
        nextAcknowledgements
      );
      try {
        const key = `pharmaaudit:offline-sales:${tenantId}`;
        const saved = JSON.parse(global.localStorage.getItem(key) || "[]");
        if (Array.isArray(saved)) {
          const acknowledged = new Set(idempotencyKeys.map(String));
          global.localStorage.setItem(
            key,
            JSON.stringify(saved.filter((sale) =>
              !acknowledged.has(String(sale.client_idempotency_key))
            ))
          );
        }
      } catch (error) {
        console.warn("Could not update the local offline sale queue:", error);
      }
      return nextAcknowledgements;
    }

    async clearPendingCount() {
      throw new Error("Unsynced outbox items cannot be edited or deleted");
    }
  }

  const adapter = global.PharmaAuditStorage.createStorageAdapter();
  const outbox = new OfflineOutbox(adapter);
  global.PharmaAuditOfflineOutbox = Object.freeze({
    append: (pharmacyId, eventType, payload, options) =>
      outbox.append(pharmacyId, eventType, payload, options),
    appendOfflineSale: (pharmacyId, sale, batchUpdates, options) =>
      outbox.appendOfflineSale(pharmacyId, sale, batchUpdates, options),
    list: (pharmacyId) => outbox.list(pharmacyId),
    listPending: (pharmacyId) => outbox.listPending(pharmacyId),
    getPendingCount: (pharmacyId) => outbox.getPendingCount(pharmacyId),
    markSynced: (pharmacyId, idempotencyKeys) =>
      outbox.markSynced(pharmacyId, idempotencyKeys),
    verifyEntries: (entries) => outbox.verifyEntries(entries),
  });
})(window);
