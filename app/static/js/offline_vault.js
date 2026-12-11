(function (global) {
  "use strict";

  const { createStorageAdapter, normalizePharmacyId } = global.PharmaAuditStorage;
  const COLLECTIONS = [
    "PharmacySection",
    "Medication",
    "MedicationBatch",
  ];

  function isCapabilityCurrent(capability, pharmacyId) {
    return Boolean(
      capability &&
      normalizePharmacyId(capability.pharmacy_id) === pharmacyId &&
      Number.isFinite(Number(capability.expires_at)) &&
      Number(capability.expires_at) * 1000 > Date.now()
    );
  }

  function expiryIsValid(payload) {
    return Number.isFinite(Number(payload?.expires_at)) &&
      Number(payload.expires_at) * 1000 > Date.now();
  }

  function localDateString() {
    const now = new Date();
    return [
      now.getFullYear(),
      String(now.getMonth() + 1).padStart(2, "0"),
      String(now.getDate()).padStart(2, "0"),
    ].join("-");
  }

  function localSalesKey(pharmacyId) {
    return `pharmaaudit:offline-sales:${pharmacyId}`;
  }

  function queueLocalSale(pharmacyId, sale) {
    try {
      const key = localSalesKey(pharmacyId);
      const saved = JSON.parse(global.localStorage.getItem(key) || "[]");
      const sales = Array.isArray(saved) ? saved : [];
      if (!sales.some((item) =>
        item.client_idempotency_key === sale.client_idempotency_key
      )) {
        sales.push(sale);
        global.localStorage.setItem(key, JSON.stringify(sales));
      }
    } catch (error) {
      console.warn("Could not mirror the pending offline sale to localStorage:", error);
    }
  }

  function assertSalePermission(capability) {
    if (
      !capability ||
      typeof capability.token !== "string" ||
      !capability.token ||
      capability.dispense_stock !== true ||
      !Array.isArray(capability.capabilities) ||
      !capability.capabilities.includes("dispense_stock")
    ) {
      throw new Error("Offline dispensing is not authorized for this account");
    }
  }

  class OfflineVault {
    constructor(adapter) {
      this.adapter = adapter;
    }

    async initialize(pharmacyId) {
      return this.adapter.activateTenant(pharmacyId);
    }

    async savePullResponse(response, activePharmacyId) {
      const tenantId = normalizePharmacyId(activePharmacyId);
      const responseTenantId = normalizePharmacyId(response?.pharmacy_id);
      const capability = response?.capability_payload;
      const capabilityTenantId = normalizePharmacyId(capability?.pharmacy_id);

      if (
        !tenantId ||
        tenantId !== responseTenantId ||
        tenantId !== capabilityTenantId ||
        tenantId !== (await this.adapter.getActivePharmacyId()) ||
        typeof response.capability_token !== "string" ||
        !response.capability_token ||
        !expiryIsValid(capability) ||
        !Array.isArray(capability.capabilities) ||
        !response.records ||
        !response.branch_settings
      ) {
        throw new Error("Sync response does not match the active pharmacy or has expired");
      }

      for (const name of COLLECTIONS) {
        if (!Array.isArray(response.records[name.toLowerCase()])) {
          throw new Error(`Sync response is missing ${name} records`);
        }
      }

      const medicationRows = response.records.medication.map((row) => ({
        ...row,
        pharmacy_id: tenantId,
      }));
      const medicationsByUuid = new Map(
        medicationRows.map((row) => [String(row.uuid), row])
      );
      const batchRows = response.records.medicationbatch.map((row) => {
        const medication = medicationsByUuid.get(String(row.medication_uuid));
        return {
          uuid: row.uuid,
          pharmacy_id: tenantId,
          medication_uuid: row.medication_uuid,
          batch_number: row.batch_number,
          available_quantity: row.available_quantity ?? row.quantity,
          selling_price:
            row.selling_price ??
            medication?.selling_price_per_unit ??
            medication?.selling_price ??
            null,
          expiry_date: row.expiry_date,
          ...row,
        };
      });
      const savedOutbox =
        (await this.adapter.getSnapshot(tenantId, "sync_outbox")) ||
        (await this.adapter.getSnapshot(tenantId, "outbox"));
      const pendingDeductions = new Map();
      if (Array.isArray(savedOutbox)) {
        for (const sale of savedOutbox) {
          for (const item of sale?.items || []) {
            for (const batch of item?.batches || []) {
              const batchUuid = String(batch.batch_uuid || batch.uuid || "");
              if (!batchUuid) {
                continue;
              }
              pendingDeductions.set(
                batchUuid,
                (pendingDeductions.get(batchUuid) || 0) +
                  Number(batch.deducted_qty || 0)
              );
            }
          }
        }
      }
      for (const batch of batchRows) {
        const deducted = pendingDeductions.get(String(batch.uuid)) || 0;
        if (deducted > 0) {
          batch.quantity = Math.max(0, Number(batch.quantity) - deducted);
          batch.available_quantity = batch.quantity;
        }
      }
      const sectionRows = response.records.pharmacysection.map((row) => ({
        ...row,
        pharmacy_id: tenantId,
      }));

      const snapshots = [
        ["PharmacySection", sectionRows],
        ["Medication", medicationRows],
        ["MedicationBatch", batchRows],
        [
          "branch_settings",
          { ...response.branch_settings, pharmacy_id: tenantId },
        ],
        [
          "capability",
          {
            pharmacy_id: tenantId,
            token: response.capability_token,
            payload: capability,
          },
        ],
      ];

      try {
        for (const [key, value] of snapshots) {
          await this.adapter.putSnapshot(tenantId, key, value);
        }
      } catch (error) {
        await this.adapter.clearTenant(tenantId);
        throw error;
      }
    }

    async _getValidTenant(pharmacyId) {
      const tenantId = normalizePharmacyId(pharmacyId);
      const activeTenantId = await this.adapter.getActivePharmacyId();
      if (!tenantId || tenantId !== activeTenantId) {
        return null;
      }

      const savedCapability = await this.adapter.getSnapshot(tenantId, "capability");
      if (
        !savedCapability ||
        !isCapabilityCurrent(savedCapability.payload, tenantId) ||
        typeof savedCapability.token !== "string" ||
        !savedCapability.token
      ) {
        await this.logout();
        return null;
      }
      return tenantId;
    }

    async getCollection(name, pharmacyId) {
      if (!COLLECTIONS.includes(name)) {
        throw new Error(`Unsupported offline collection: ${name}`);
      }
      const tenantId = await this._getValidTenant(pharmacyId);
      if (!tenantId) {
        throw new Error("Offline pharmacy data is unavailable");
      }
      const value = await this.adapter.getSnapshot(tenantId, name);
      if (value === null) {
        throw new Error(
          `Offline ${name} catalog is unavailable; synchronize this pharmacy before dispensing offline`
        );
      }
      if (!Array.isArray(value)) {
        throw new Error(`Offline ${name} catalog is invalid`);
      }
      return value.filter(
        (row) => normalizePharmacyId(row?.pharmacy_id) === tenantId
      );
    }

    async getBranchSettings(pharmacyId) {
      const tenantId = await this._getValidTenant(pharmacyId);
      if (!tenantId) {
        return {};
      }
      const value = await this.adapter.getSnapshot(tenantId, "branch_settings");
      return value &&
        typeof value === "object" &&
        normalizePharmacyId(value.pharmacy_id) === tenantId
        ? value
        : {};
    }

    async getCapability(pharmacyId) {
      const tenantId = await this._getValidTenant(pharmacyId);
      if (!tenantId) {
        return null;
      }
      const saved = await this.adapter.getSnapshot(tenantId, "capability");
      return saved ? { token: saved.token, ...saved.payload } : null;
    }

    async getPosCart(pharmacyId) {
      const tenantId = await this._getValidTenant(pharmacyId);
      if (!tenantId) {
        return {};
      }
      const cart = await this.adapter.getSnapshot(tenantId, "pos_cart");
      return cart && typeof cart === "object" && !Array.isArray(cart) ? cart : {};
    }

    async savePosCart(pharmacyId, cart) {
      const tenantId = await this._getValidTenant(pharmacyId);
      if (!tenantId) {
        throw new Error("Offline pharmacy data is unavailable");
      }
      assertSalePermission(await this.getCapability(tenantId));
      if (!cart || typeof cart !== "object" || Array.isArray(cart)) {
        throw new Error("Offline cart data is invalid");
      }
      return this.adapter.putSnapshot(tenantId, "pos_cart", cart);
    }

    async checkoutOfflineSale(pharmacyId, sale) {
      const tenantId = await this._getValidTenant(pharmacyId);
      if (!tenantId) {
        throw new Error("Offline pharmacy data is unavailable");
      }
      assertSalePermission(await this.getCapability(tenantId));
      if (
        !sale ||
        typeof sale.client_idempotency_key !== "string" ||
        !/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(
          sale.client_idempotency_key
        ) ||
        !Array.isArray(sale.items) ||
        sale.items.length === 0
      ) {
        throw new Error("Offline sale data is incomplete or has an invalid UUIDv4 key");
      }

      const today = localDateString();
      const medications = await this.getCollection("Medication", tenantId);
      const batches = await this.getCollection("MedicationBatch", tenantId);
      const medicationByUuid = new Map(
        medications.map((medication) => [String(medication.uuid), medication])
      );
      const workingBatches = batches.map((batch) => ({ ...batch }));
      const batchUpdates = new Map();
      const dispensedItems = [];

      for (const item of sale.items) {
        const medication = medicationByUuid.get(String(item.medication_uuid));
        const requested = Number(item.quantity_sold);
        if (
          !medication ||
          !Number.isSafeInteger(requested) ||
          requested <= 0 ||
          String(medication.uuid) !== String(item.medication_uuid)
        ) {
          throw new Error("Offline cart contains an invalid medication or quantity");
        }

        const eligibleBatches = workingBatches
          .filter(
            (batch) =>
              String(batch.medication_uuid) === String(medication.uuid) &&
              normalizePharmacyId(batch.pharmacy_id) === tenantId &&
              typeof batch.expiry_date === "string" &&
              batch.expiry_date > today &&
              Number.isSafeInteger(Number(batch.quantity)) &&
              Number(batch.quantity) > 0
          )
          .sort((left, right) => {
            const expiryOrder = left.expiry_date.localeCompare(right.expiry_date);
            if (expiryOrder !== 0) {
              return expiryOrder;
            }
            const idOrder = Number(left.id) - Number(right.id);
            return Number.isFinite(idOrder) && idOrder !== 0
              ? idOrder
              : String(left.uuid).localeCompare(String(right.uuid));
          });
        const available = eligibleBatches.reduce(
          (total, batch) => total + Number(batch.quantity),
          0
        );
        if (requested > available) {
          throw new Error(
            `Insufficient non-expired stock for ${item.name}. Available: ${available}, requested: ${requested}.`
          );
        }

        let remaining = requested;
        const batchDetails = [];
        for (const batch of eligibleBatches) {
          if (remaining === 0) {
            break;
          }
          const expectedQuantity = Number(batch.quantity);
          const deducted = Math.min(expectedQuantity, remaining);
          batch.quantity = expectedQuantity - deducted;
          if (Object.prototype.hasOwnProperty.call(batch, "available_quantity")) {
            batch.available_quantity = batch.quantity;
          }
          remaining -= deducted;
          batchDetails.push({
            batch_uuid: batch.uuid,
            batch_number: batch.batch_number,
            expiry_date: batch.expiry_date,
            deducted_qty: deducted,
          });
          const updateKey = String(batch.uuid);
          const previousUpdate = batchUpdates.get(updateKey);
          batchUpdates.set(updateKey, {
            uuid: batch.uuid,
            expected_quantity: previousUpdate
              ? previousUpdate.expected_quantity
              : expectedQuantity,
            quantity: batch.quantity,
          });
        }
        dispensedItems.push({
          ...item,
          batches: batchDetails,
          remaining_stock: eligibleBatches.reduce(
            (total, batch) => total + Number(batch.quantity),
            0
          ),
        });
      }

      const saleToSave = {
        ...sale,
        pharmacy_id: tenantId,
        uuid: sale.client_idempotency_key,
        transaction_ref: sale.client_idempotency_key,
        type: "sale",
        record_type: "sale",
        model: "SalesTransaction",
        entity: "SalesTransaction",
        items: dispensedItems,
      };
      if (!global.PharmaAuditOfflineOutbox) {
        throw new Error("The tamper-evident offline outbox is unavailable");
      }
      await global.PharmaAuditOfflineOutbox.appendOfflineSale(
        tenantId,
        saleToSave,
        Array.from(batchUpdates.values()),
        {
          device_id: "device-local",
          user_id: String(
            sale.user_id ||
            (await this.getCapability(tenantId))?.user_id ||
            "offline-user"
          ),
          idempotency_key: saleToSave.client_idempotency_key,
        }
      );
      queueLocalSale(tenantId, saleToSave);
      return saleToSave;
    }

    async getPendingCount(pharmacyId) {
      const tenantId = await this._getValidTenant(pharmacyId);
      return tenantId ? this.adapter.getPendingCount(tenantId) : 0;
    }

    async logout() {
      const activeTenantId = await this.adapter.getActivePharmacyId();
      let clearError = null;
      try {
        if (activeTenantId) {
          await this.adapter.clearTenant(activeTenantId);
        }
      } catch (error) {
        clearError = error;
      }
      await this.adapter.setActivePharmacyId(null);
      if (clearError) {
        throw clearError;
      }
    }
  }

  const adapter = createStorageAdapter();
  const vault = new OfflineVault(adapter);
  global.PharmaAuditOfflineVault = Object.freeze({
    adapter,
    vault,
    initialize: (pharmacyId) => vault.initialize(pharmacyId),
    savePullResponse: (response, pharmacyId) =>
      vault.savePullResponse(response, pharmacyId),
    getCollection: (name, pharmacyId) => vault.getCollection(name, pharmacyId),
    getBranchSettings: (pharmacyId) => vault.getBranchSettings(pharmacyId),
    getCapability: (pharmacyId) => vault.getCapability(pharmacyId),
    getPosCart: (pharmacyId) => vault.getPosCart(pharmacyId),
    savePosCart: (pharmacyId, cart) => vault.savePosCart(pharmacyId, cart),
    checkoutOfflineSale: (pharmacyId, sale) =>
      vault.checkoutOfflineSale(pharmacyId, sale),
    getPendingCount: (pharmacyId) => vault.getPendingCount(pharmacyId),
    logout: () => vault.logout(),
  });
})(window);
