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
        return [];
      }
      const value = await this.adapter.getSnapshot(tenantId, name);
      return Array.isArray(value)
        ? value.filter(
            (row) => normalizePharmacyId(row?.pharmacy_id) === tenantId
          )
        : [];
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
    getPendingCount: (pharmacyId) => vault.getPendingCount(pharmacyId),
    logout: () => vault.logout(),
  });
})(window);
