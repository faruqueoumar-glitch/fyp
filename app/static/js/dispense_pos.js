(function (global) {
  "use strict";

  const CATALOG_KEY = "pharmaaudit:dispense-catalog";
  const TIER_ALIASES = { CARD: "SACHET", PACK: "SACHET" };
  const TIER_OPTIONS = ["UNIT", "SACHET", "CARD", "PACK", "CARTON"];
  const root = document.querySelector("[data-dispense-pos]");
  if (!root) return;

  const parseJsonScript = (id, fallback) => {
    const node = document.getElementById(id);
    if (!node) return fallback;
    try {
      return JSON.parse(node.textContent);
    } catch (error) {
      console.error(`Could not parse ${id}:`, error);
      return fallback;
    }
  };

  let catalog = parseJsonScript("dispense-catalog", {});
  const initialCart = parseJsonScript("initial-dispense-cart", {});
  const csrfToken = parseJsonScript("dispense-csrf", "");
  const frequentIds = parseJsonScript("dispense-frequent-ids", []);
  const pharmacyId = root.dataset.pharmacyId || "";
  const endpoints = {
    cartAdd: root.dataset.cartAddUrl,
    cartUpdate: root.dataset.cartUpdateUrl,
    cartRemove: root.dataset.cartRemoveUrl,
    cartClear: root.dataset.cartClearUrl,
    cartContents: root.dataset.cartContentsUrl,
    buyerType: root.dataset.buyerTypeUrl,
    checkout: root.dataset.checkoutUrl,
    interactionCheck: root.dataset.interactionUrl,
  };

  let currentBuyerType = root.dataset.buyerType || "RETAIL";
  let currentGrandTotal = 0;
  let activeReceiptData = null;
  let currentInteractionCartKey = "";
  let lastInteractionRequestKey = "";
  let dismissedInteractionCartKey = "";
  let interactionCheckSequence = 0;
  const tierSelections = new Map();

  function catalogStorageKey() {
    return pharmacyId ? `${CATALOG_KEY}:${pharmacyId}` : CATALOG_KEY;
  }

  function cacheCatalog() {
    if (!pharmacyId || !catalog || typeof catalog !== "object") return;
    try {
      global.localStorage.setItem(
        catalogStorageKey(),
        JSON.stringify({ saved_at: Date.now(), catalog })
      );
    } catch (error) {
      console.warn("Could not cache the dispense catalog:", error);
    }
  }

  function loadCachedCatalog() {
    if (!pharmacyId) return null;
    try {
      const saved = JSON.parse(global.localStorage.getItem(catalogStorageKey()) || "null");
      if (saved?.catalog && typeof saved.catalog === "object") return saved.catalog;
    } catch (error) {
      console.warn("Could not read the cached dispense catalog:", error);
    }
    return null;
  }

  function normalizeTier(tier) {
    const normalized = String(tier || "UNIT").trim().toUpperCase();
    return TIER_ALIASES[normalized] || (
      ["UNIT", "SACHET", "CARTON"].includes(normalized) ? normalized : "UNIT"
    );
  }

  function getTierPrices(medication, tier) {
    const normalized = normalizeTier(tier);
    let multiplier = 1;
    let retailPrice = Number(medication.selling_price) || 0;
    let wholesaleField = "wholesale_unit_price_naira";

    if (normalized === "SACHET") {
      multiplier = Math.max(1, Number(medication.units_per_sachet) || 1);
      retailPrice =
        Number(medication.sachet_selling_price) || retailPrice * multiplier;
      wholesaleField = "wholesale_sachet_price_naira";
    } else if (normalized === "CARTON") {
      multiplier = Math.max(1, Number(medication.units_per_carton) || 1);
      retailPrice =
        Number(medication.carton_selling_price) || retailPrice * multiplier;
      wholesaleField = "wholesale_carton_price_naira";
    }

    const explicitWholesale = Number(medication[wholesaleField]) || 0;
    const discountPercent = Math.min(
      100,
      Math.max(0, Number(medication.wholesale_discount_percent) || 0)
    );
    const wholesalePrice = explicitWholesale > 0
      ? explicitWholesale
      : Math.round(
          (retailPrice * (1 - discountPercent / 100) + Number.EPSILON) * 100
        ) / 100;

    return {
      multiplier,
      retailPrice: Number.isFinite(retailPrice) ? retailPrice : 0,
      wholesalePrice: Number.isFinite(wholesalePrice) ? wholesalePrice : 0,
    };
  }

  function formatNaira(amount) {
    const numeric = Number(amount);
    return "₦" + (Number.isFinite(numeric) ? numeric : 0).toLocaleString("en-NG", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#039;");
  }

  function getCsrfToken() {
    if (typeof csrfToken === "string" && csrfToken && csrfToken !== "NOTPROVIDED") {
      return csrfToken;
    }
    return document.querySelector("[name=csrfmiddlewaretoken]")?.value || "";
  }

  function offlineModeActive() {
    const syncStatus = global.PharmaAuditSyncStatus;
    return !navigator.onLine || Boolean(
      syncStatus?.isReady() && !syncStatus.isCloudAvailable()
    );
  }

  function medicationById(id) {
    return catalog[String(id)] || Object.values(catalog).find(
      (medication) => String(medication.uuid).toLowerCase() === String(id).toLowerCase()
    );
  }

  function tierLabel(tier, medication) {
    const normalized = normalizeTier(tier);
    if (normalized === "UNIT") return `Unit (${medication.unit})`;
    if (normalized === "SACHET") {
      return `${tier === "CARD" ? "Card" : tier === "PACK" ? "Pack" : "Sachet"} (${Math.max(1, Number(medication.units_per_sachet) || 1)} ${medication.unit})`;
    }
    return `Carton (${Math.max(1, Number(medication.units_per_carton) || 1)} ${medication.unit})`;
  }

  function selectedTier(medicationId, fallback = "UNIT") {
    return tierSelections.get(String(medicationId)) || fallback;
  }

  function tierOptionsHtml(medication, selectedTierValue) {
    const selected = String(selectedTierValue || "UNIT").toUpperCase();
    const sachetUnits = Math.max(1, Number(medication.units_per_sachet) || 1);
    const cartonUnits = Math.max(1, Number(medication.units_per_carton) || 1);
    const options = [
      ["UNIT", `Unit (1)`],
      ["SACHET", `Sachet (${sachetUnits})`],
      ["CARD", `Card (${sachetUnits})`],
      ["PACK", `Pack (${sachetUnits})`],
      ["CARTON", `Carton (${cartonUnits})`],
    ];
    return options.map(([value, label]) =>
      `<option value="${value}" ${value === selected ? "selected" : ""}>${escapeHtml(label)}</option>`
    ).join("");
  }

  function currentPrice(medication, tier) {
    const prices = getTierPrices(medication, tier);
    return currentBuyerType === "WHOLESALE"
      ? prices.wholesalePrice
      : prices.retailPrice;
  }

  function renderCatalog(query = "") {
    const normalizedQuery = String(query || "").trim().toLowerCase();
    const allMedications = Object.values(catalog).sort((left, right) =>
      String(left.name).localeCompare(String(right.name))
    );
    const frequentSet = new Set(frequentIds.map(String));
    const medications = normalizedQuery
      ? allMedications.filter((medication) => {
          const haystack = [
            medication.name,
            medication.sku,
            medication.section,
            medication.fefo_batch_code,
            ...(medication.batches || []).map((batch) => batch.batch_number),
          ].join(" ").toLowerCase();
          return haystack.includes(normalizedQuery);
        })
      : allMedications.filter((medication) => frequentSet.has(String(medication.id)));

    const tableBody = document.querySelector("#catalogListContainer tbody");
    const grid = document.getElementById("catalogGridContainer");
    if (tableBody) {
      tableBody.innerHTML = medications.length
        ? medications.map((medication) => {
            const tier = selectedTier(medication.id, medication.units_per_sachet > 1 ? "SACHET" : "UNIT");
            const stock = Number(medication.non_expired_stock) || 0;
            const batch = medication.batches?.[0];
            return `
              <tr class="pos-catalog-row" data-med-id="${medication.id}">
                <td><strong>${escapeHtml(medication.name)}</strong><span class="block text-[10px] text-slate-500">${escapeHtml(medication.sku)}</span></td>
                <td>${escapeHtml(medication.section || "General")}</td>
                <td>${escapeHtml(batch?.batch_number || "N/A")}<span class="block text-[10px] text-slate-500">${escapeHtml(batch?.expiry_date || "")}</span></td>
                <td>${stock} ${escapeHtml(medication.unit)}</td>
                <td><select id="list-tier-${medication.id}" class="pos-tier-select" data-action="tier-change" data-med-id="${medication.id}" data-source="list">${tierOptionsHtml(medication, tier)}</select></td>
                <td><span id="list-price-${medication.id}">${formatNaira(currentPrice(medication, tier))}</span></td>
                <td><button type="button" class="pos-add-btn" data-action="add-medication" data-med-id="${medication.id}" data-tier-source="list-tier-${medication.id}" ${stock <= 0 ? "disabled" : ""}>+ Add</button></td>
              </tr>`;
          }).join("")
        : '<tr><td colspan="7" class="text-center">No medications match this search.</td></tr>';
    }

    if (grid) {
      grid.innerHTML = medications.length
        ? medications.map((medication) => {
            const tier = selectedTier(medication.id, medication.units_per_sachet > 1 ? "SACHET" : "UNIT");
            const stock = Number(medication.non_expired_stock) || 0;
            const batch = medication.batches?.[0];
            return `
              <div class="pos-med-card" data-med-id="${medication.id}">
                <div>
                  <div class="pos-med-top">
                    <div><h3 class="pos-med-name">${escapeHtml(medication.name)}</h3><div class="pos-med-unit">${escapeHtml(medication.unit)}</div></div>
                    <div class="pos-stock-pill ${stock <= 0 ? "out-of-stock" : ""}"><span class="pos-stock-num">${stock}</span><span class="pos-stock-sub">${escapeHtml(medication.unit)} Left</span></div>
                  </div>
                  <div style="margin-top:8px;"><span id="fefo-badge-${medication.id}" class="pos-batch-pill">${escapeHtml(medication.sku)}${batch ? ` / ${escapeHtml(batch.batch_number)}` : ""}</span></div>
                </div>
                <form class="pos-med-add-form" method="POST" action="${escapeHtml(endpoints.cartAdd)}" data-cart-add-form>
                  <input type="hidden" name="csrfmiddlewaretoken" value="${escapeHtml(getCsrfToken())}">
                  <input type="hidden" name="medication_id" value="${medication.id}">
                  <input type="hidden" name="quantity" value="1">
                  <input type="hidden" name="request_id" value="">
                  <div><label class="pos-tier-label" for="card-tier-${medication.id}">Package tier</label><select id="card-tier-${medication.id}" name="pack_tier" class="pos-tier-select" data-action="tier-change" data-med-id="${medication.id}" data-source="card">${tierOptionsHtml(medication, tier)}</select></div>
                  <div class="pos-med-footer"><span id="card-price-${medication.id}" class="pos-med-price">${formatNaira(currentPrice(medication, tier))}</span><button type="submit" ${stock <= 0 ? "disabled" : ""} class="pos-add-btn">+ Add to Cart</button></div>
                </form>
              </div>`;
          }).join("")
        : '<div style="grid-column:1/-1;text-align:center;padding:48px 16px;color:#64748b;font-weight:700;">No medications match this search.</div>';
    }

    const count = document.getElementById("visibleMedCount");
    if (count) {
      count.textContent = normalizedQuery
        ? `${medications.length} item${medications.length === 1 ? "" : "s"}`
        : `${medications.length} frequent item${medications.length === 1 ? "" : "s"}`;
    }
  }

  function renderQuickSelect() {
    const select = document.getElementById("allStocksSelect");
    if (!select) return;
    const previous = select.value;
    const options = Object.values(catalog).sort((left, right) =>
      String(left.name).localeCompare(String(right.name))
    );
    select.innerHTML = '<option value="">Select any active medication...</option>' +
      options.map((medication) => {
        const batch = medication.batches?.[0];
        const current = currentPrice(medication, selectedTier(medication.id, medication.units_per_sachet > 1 ? "SACHET" : "UNIT"));
        const label = `${medication.name} (${medication.sku}) — ${batch?.batch_number || "N/A"} • Exp ${batch?.expiry_date || "N/A"} • Qty ${Number(medication.non_expired_stock) || 0} • ${formatNaira(current)}`;
        return `<option value="${medication.id}" ${String(medication.id) === previous ? "selected" : ""}>${escapeHtml(label)}</option>`;
      }).join("");
    updateQuickSelection();
  }

  function updateQuickSelection() {
    const select = document.getElementById("allStocksSelect");
    const tierSelect = document.getElementById("allStocksTierSelect");
    const price = document.getElementById("allStocksPrice");
    const addButton = document.getElementById("allStocksAddButton");
    const medication = medicationById(select?.value);
    if (!medication) {
      if (price) price.textContent = formatNaira(0);
      if (addButton) addButton.disabled = true;
      return;
    }
    const defaultTier = medication.units_per_sachet > 1 ? "SACHET" : "UNIT";
    if (tierSelect && !tierSelect.value) tierSelect.value = defaultTier;
    const tier = tierSelect?.value || defaultTier;
    if (price) price.textContent = formatNaira(currentPrice(medication, tier));
    if (addButton) addButton.disabled = Number(medication.non_expired_stock) <= 0;
  }

  function setCatalogView(mode) {
    const showList = mode !== "cards";
    const list = document.getElementById("catalogListContainer");
    const grid = document.getElementById("catalogGridContainer");
    if (list) list.style.display = showList ? "" : "none";
    if (grid) grid.style.display = showList ? "none" : "";
    document.getElementById("stockListViewBtn")?.classList.toggle("active", showList);
    document.getElementById("stockCardsViewBtn")?.classList.toggle("active", !showList);
  }

  function syncModeButtons(mode) {
    currentBuyerType = mode === "WHOLESALE" ? "WHOLESALE" : "RETAIL";
    const retail = document.getElementById("modeBtnRetail");
    const wholesale = document.getElementById("modeBtnWholesale");
    const hiddenSelect = document.getElementById("buyerTypeSelect");
    const checkoutBuyer = document.getElementById("checkoutBuyerType");
    if (hiddenSelect) hiddenSelect.value = currentBuyerType;
    if (checkoutBuyer) checkoutBuyer.value = currentBuyerType;
    retail?.classList.toggle("active-retail", currentBuyerType === "RETAIL");
    wholesale?.classList.toggle("active-wholesale", currentBuyerType === "WHOLESALE");
  }

  function syncTier(medicationId, tier) {
    tierSelections.set(String(medicationId), tier);
    const medication = medicationById(medicationId);
    if (!medication) return;
    const price = currentPrice(medication, tier);
    const listTier = document.getElementById(`list-tier-${medicationId}`);
    const cardTier = document.getElementById(`card-tier-${medicationId}`);
    if (listTier) listTier.value = tier;
    if (cardTier) cardTier.value = tier;
    const listPrice = document.getElementById(`list-price-${medicationId}`);
    const cardPrice = document.getElementById(`card-price-${medicationId}`);
    if (listPrice) listPrice.textContent = formatNaira(price);
    if (cardPrice) cardPrice.textContent = formatNaira(price);
  }

  function showCartActionError(error) {
    const box = document.getElementById("cartActionError");
    if (!box) return;
    box.textContent = error?.message || String(error) || "The cart action failed.";
    box.hidden = false;
  }

  function clearCartActionError() {
    const box = document.getElementById("cartActionError");
    if (!box) return;
    box.textContent = "";
    box.hidden = true;
  }

  async function parseResponse(response) {
    let data;
    try {
      data = await response.json();
    } catch {
      throw new Error("The server returned an invalid response.");
    }
    if (!response.ok || data.success === false) {
      throw new Error(data.error || `Request failed (HTTP ${response.status}).`);
    }
    return data;
  }

  async function postJson(url, payload) {
    const response = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        "X-CSRFToken": getCsrfToken(),
        "X-Requested-With": "XMLHttpRequest",
      },
      body: JSON.stringify(payload),
    });
    return parseResponse(response);
  }

  async function requireOfflinePermission() {
    if (!pharmacyId || !global.PharmaAuditOfflineVault) {
      throw new Error("Offline pharmacy data is unavailable.");
    }
    const capability = await global.PharmaAuditOfflineVault.getCapability(pharmacyId);
    if (
      !capability?.token ||
      capability.dispense_stock !== true ||
      !capability.capabilities?.includes("dispense_stock")
    ) {
      throw new Error("Your signed offline capability does not permit dispensing.");
    }
    return capability;
  }

  function repriceOfflineItem(item, buyerType) {
    const medication = medicationById(item.medication_id);
    if (!medication) throw new Error("This medication is unavailable in the offline catalog.");
    const tier = normalizeTier(item.pack_tier);
    const prices = getTierPrices(medication, tier);
    const packPrice = buyerType === "WHOLESALE"
      ? prices.wholesalePrice
      : prices.retailPrice;
    const packQuantity = Math.max(1, Number(item.pack_quantity) || 1);
    return {
      ...item,
      cart_key: `${medication.id}:${tier}`,
      medication_id: medication.id,
      medication_uuid: medication.uuid,
      name: medication.name,
      sku: medication.sku,
      unit: medication.unit,
      drug_schedule: medication.drug_schedule || "OTC",
      pack_tier: tier,
      tier_label: tierLabel(tier, medication),
      multiplier: prices.multiplier,
      pack_quantity: packQuantity,
      base_units: packQuantity * prices.multiplier,
      quantity: packQuantity * prices.multiplier,
      pack_price: packPrice.toFixed(2),
      retail_pack_price: prices.retailPrice.toFixed(2),
      unit_price: (packPrice / prices.multiplier).toFixed(2),
      retail_unit_price: (prices.retailPrice / prices.multiplier).toFixed(2),
      discount_per_pack: Math.max(prices.retailPrice - packPrice, 0).toFixed(2),
      buyer_type: buyerType,
    };
  }

  async function offlineBatchRows() {
    return global.PharmaAuditOfflineVault.getCollection("MedicationBatch", pharmacyId);
  }

  async function availableStock(medication) {
    const today = new Date();
    const todayString = [
      today.getFullYear(),
      String(today.getMonth() + 1).padStart(2, "0"),
      String(today.getDate()).padStart(2, "0"),
    ].join("-");
    const batches = await offlineBatchRows();
    return batches
      .filter((batch) =>
        String(batch.medication_uuid) === String(medication.uuid) &&
        batch.expiry_date > todayString &&
        Number(batch.quantity) > 0
      )
      .reduce((sum, batch) => sum + Number(batch.quantity), 0);
  }

  async function getOfflineCartContents() {
    await requireOfflinePermission();
    const cart = await global.PharmaAuditOfflineVault.getPosCart(pharmacyId);
    const items = [];
    let totalUnits = 0;
    let totalNaira = 0;
    let retailTotalNaira = 0;
    let discountSavedNaira = 0;
    for (const [cartKey, savedItem] of Object.entries(cart)) {
      const item = repriceOfflineItem(savedItem, currentBuyerType);
      item.cart_key = cartKey;
      item.available_stock = await availableStock(medicationById(item.medication_id));
      item.subtotal = (Number(item.pack_price) * item.pack_quantity).toFixed(2);
      item.retail_subtotal = (Number(item.retail_pack_price) * item.pack_quantity).toFixed(2);
      item.discount_saved = (Number(item.discount_per_pack) * item.pack_quantity).toFixed(2);
      totalUnits += item.base_units;
      totalNaira += Number(item.subtotal);
      retailTotalNaira += Number(item.retail_subtotal);
      discountSavedNaira += Number(item.discount_saved);
      items.push(item);
    }
    return {
      items,
      total_units: totalUnits,
      total_naira: totalNaira.toFixed(2),
      retail_total_naira: retailTotalNaira.toFixed(2),
      discount_saved_naira: discountSavedNaira.toFixed(2),
      item_count: items.length,
      buyer_type: currentBuyerType,
      has_restricted: items.some((item) => ["POM", "CONTROLLED"].includes(item.drug_schedule)),
      has_controlled: items.some((item) => item.drug_schedule === "CONTROLLED"),
    };
  }

  async function addOfflineCartItem(medicationId, packTier) {
    await requireOfflinePermission();
    const medication = medicationById(medicationId);
    if (!medication) throw new Error("This medication is unavailable offline.");
    const tier = normalizeTier(packTier);
    const initial = repriceOfflineItem({
      medication_id: medication.id,
      medication_uuid: medication.uuid,
      pack_tier: tier,
      pack_quantity: 1,
    }, currentBuyerType);
    const cart = await global.PharmaAuditOfflineVault.getPosCart(pharmacyId);
    const key = `${medication.id}:${tier}`;
    const existingUnits = Object.values(cart)
      .filter((item) => String(item.medication_id) === String(medication.id))
      .reduce((sum, item) => sum + Number(item.base_units || item.quantity || 0), 0);
    const available = await availableStock(medication);
    if (existingUnits + initial.base_units > available) {
      throw new Error(`Only ${available} non-expired units are available.`);
    }
    initial.pack_quantity = Number(cart[key]?.pack_quantity || 0) + 1;
    cart[key] = repriceOfflineItem(initial, currentBuyerType);
    await global.PharmaAuditOfflineVault.savePosCart(pharmacyId, cart);
    renderCart(await getOfflineCartContents());
  }

  async function updateOfflineCartItem(cartKey, quantity) {
    await requireOfflinePermission();
    const cart = await global.PharmaAuditOfflineVault.getPosCart(pharmacyId);
    if (!cart[cartKey]) throw new Error("Item is no longer in the offline cart.");
    if (quantity <= 0) {
      delete cart[cartKey];
    } else {
      const item = repriceOfflineItem(cart[cartKey], currentBuyerType);
      const otherUnits = Object.entries(cart)
        .filter(([key, entry]) => key !== cartKey && String(entry.medication_id) === String(item.medication_id))
        .reduce((sum, [, entry]) => sum + Number(entry.base_units || entry.quantity || 0), 0);
      const available = await availableStock(medicationById(item.medication_id));
      if (otherUnits + quantity * item.multiplier > available) {
        throw new Error(`Only ${available} non-expired units are available.`);
      }
      item.pack_quantity = quantity;
      cart[cartKey] = repriceOfflineItem(item, currentBuyerType);
    }
    await global.PharmaAuditOfflineVault.savePosCart(pharmacyId, cart);
    renderCart(await getOfflineCartContents());
  }

  async function updateOfflineBuyerType(buyerType) {
    await requireOfflinePermission();
    currentBuyerType = buyerType;
    const cart = await global.PharmaAuditOfflineVault.getPosCart(pharmacyId);
    const repriced = {};
    Object.entries(cart).forEach(([key, item]) => {
      repriced[key] = repriceOfflineItem(item, buyerType);
    });
    await global.PharmaAuditOfflineVault.savePosCart(pharmacyId, repriced);
    renderCart(await getOfflineCartContents());
  }

  async function syncOnlineCartToOfflineVault() {
    if (!pharmacyId || !global.PharmaAuditOfflineVault || offlineModeActive()) return;
    try {
      await requireOfflinePermission();
      const cart = {};
      (initialCart.items || []).forEach((item) => {
        cart[item.cart_key] = repriceOfflineItem(item, currentBuyerType);
      });
      if (Object.keys(cart).length) {
        await global.PharmaAuditOfflineVault.savePosCart(pharmacyId, cart);
      }
    } catch (error) {
      console.debug("Offline cart seed unavailable:", error);
    }
  }

  async function setBuyerMode(mode) {
    const nextMode = mode === "WHOLESALE" ? "WHOLESALE" : "RETAIL";
    if (nextMode === currentBuyerType) return;
    const previousMode = currentBuyerType;
    syncModeButtons(nextMode);
    renderCatalog(document.getElementById("catalogSearchInput")?.value || "");
    renderQuickSelect();
    try {
      if (offlineModeActive()) {
        await updateOfflineBuyerType(nextMode);
      } else {
        const data = await postJson(endpoints.buyerType, { buyer_type: nextMode });
        currentBuyerType = data.buyer_type;
        syncModeButtons(currentBuyerType);
        renderCart(data);
      }
    } catch (error) {
      if (navigator.onLine === false || offlineModeActive()) {
        try {
          await updateOfflineBuyerType(nextMode);
          return;
        } catch (offlineError) {
          error = offlineError;
        }
      }
      currentBuyerType = previousMode;
      syncModeButtons(previousMode);
      renderCatalog(document.getElementById("catalogSearchInput")?.value || "");
      renderQuickSelect();
      showCartActionError(error);
    }
  }

  async function addMedication(medicationId, tier) {
    clearCartActionError();
    if (offlineModeActive()) {
      try {
        await addOfflineCartItem(medicationId, tier);
      } catch (error) {
        showCartActionError(error);
      }
      return;
    }
    const requestId = global.crypto?.randomUUID
      ? global.crypto.randomUUID()
      : `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    try {
      const data = await postJson(endpoints.cartAdd, {
        medication_id: medicationId,
        quantity: 1,
        pack_tier: normalizeTier(tier),
        buyer_type: currentBuyerType,
        request_id: requestId,
      });
      renderCart(data);
    } catch (error) {
      if (navigator.onLine === false) {
        try {
          await addOfflineCartItem(medicationId, tier);
          return;
        } catch (offlineError) {
          error = offlineError;
        }
      }
      showCartActionError(error);
    }
  }

  async function updateCartItemQty(cartKey, quantity) {
    clearCartActionError();
    if (offlineModeActive()) {
      try {
        await updateOfflineCartItem(cartKey, Number(quantity));
      } catch (error) {
        showCartActionError(error);
      }
      return;
    }
    try {
      renderCart(await postJson(endpoints.cartUpdate, {
        cart_key: cartKey,
        quantity: Number(quantity),
      }));
    } catch (error) {
      if (navigator.onLine === false) {
        try {
          await updateOfflineCartItem(cartKey, Number(quantity));
          return;
        } catch (offlineError) {
          error = offlineError;
        }
      }
      showCartActionError(error);
    }
  }

  async function removeCartItem(cartKey) {
    clearCartActionError();
    if (offlineModeActive()) {
      await updateOfflineCartItem(cartKey, 0);
      return;
    }
    try {
      renderCart(await postJson(endpoints.cartRemove, { cart_key: cartKey }));
    } catch (error) {
      if (navigator.onLine === false) {
        try {
          await updateOfflineCartItem(cartKey, 0);
          return;
        } catch (offlineError) {
          error = offlineError;
        }
      }
      showCartActionError(error);
    }
  }

  async function clearCart() {
    clearCartActionError();
    if (offlineModeActive()) {
      try {
        await requireOfflinePermission();
        await global.PharmaAuditOfflineVault.savePosCart(pharmacyId, {});
        renderCart(await getOfflineCartContents());
      } catch (error) {
        showCartActionError(error);
      }
      return;
    }
    try {
      await postJson(endpoints.cartClear, {});
      renderCart(await fetchCartContents());
    } catch (error) {
      if (navigator.onLine === false) {
        try {
          await requireOfflinePermission();
          await global.PharmaAuditOfflineVault.savePosCart(pharmacyId, {});
          renderCart(await getOfflineCartContents());
          return;
        } catch (offlineError) {
          error = offlineError;
        }
      }
      showCartActionError(error);
    }
  }

  async function fetchCartContents() {
    if (offlineModeActive()) {
      const cart = await getOfflineCartContents();
      renderCart(cart);
      return cart;
    }
    const response = await fetch(endpoints.cartContents, {
      credentials: "same-origin",
      headers: { "X-Requested-With": "XMLHttpRequest" },
    });
    const cart = await parseResponse(response);
    renderCart(cart);
    return cart;
  }

  function renderCart(cartData) {
    const container = document.getElementById("cartItemsContainer");
    const countBadge = document.getElementById("cartItemCountBadge");
    const unitsCounter = document.getElementById("cartUnitsCounter");
    const checkoutButton = document.getElementById("btnCheckout");
    const pcnBox = document.getElementById("pcnComplianceBox");
    const pcnBadge = document.getElementById("pcnComplianceBadge");
    if (!container) return;

    if (cartData.buyer_type && cartData.buyer_type !== currentBuyerType) {
      syncModeButtons(cartData.buyer_type);
      renderCatalog(document.getElementById("catalogSearchInput")?.value || "");
      renderQuickSelect();
    }

    if (!cartData.items?.length) {
      container.innerHTML = '<div class="pos-cart-empty"><strong>Your dispense cart is empty</strong><br>Click <strong>+ Add to Cart</strong> on a medication.</div>';
      if (countBadge) countBadge.textContent = "0 Items";
      if (unitsCounter) unitsCounter.textContent = "0 Units";
      document.getElementById("summaryRetailTotal").textContent = formatNaira(0);
      document.getElementById("summaryDiscountSaved").textContent = formatNaira(0);
      document.getElementById("summaryGrandTotal").textContent = formatNaira(0);
      currentGrandTotal = 0;
      if (pcnBox) pcnBox.style.display = "none";
      if (checkoutButton) checkoutButton.disabled = true;
      calculateChange();
      checkCartInteractions([]);
      return;
    }

    container.innerHTML = cartData.items.map((item) => `
      <div class="pos-cart-row" data-cart-key="${escapeHtml(item.cart_key)}">
        <div style="min-width:0;flex:1;">
          <div class="pos-cart-item-title">${escapeHtml(item.name)} x ${Number(item.pack_quantity)}</div>
          <div class="pos-cart-item-sub">${escapeHtml(item.tier_label || item.unit)} (${Number(item.base_units || item.quantity)} ${escapeHtml(item.unit)})</div>
        </div>
        <div class="pos-stepper">
          <button type="button" class="pos-step-btn" data-action="change-quantity" data-cart-key="${escapeHtml(item.cart_key)}" data-quantity="${Number(item.pack_quantity) - 1}">-</button>
          <span class="pos-step-qty">${Number(item.pack_quantity)}</span>
          <button type="button" class="pos-step-btn" data-action="change-quantity" data-cart-key="${escapeHtml(item.cart_key)}" data-quantity="${Number(item.pack_quantity) + 1}">+</button>
        </div>
        <div class="pos-cart-row-right">
          <span class="pos-cart-row-price">${formatNaira(item.subtotal)}</span>
          <form method="post" action="${escapeHtml(endpoints.cartRemove)}" class="pos-cart-remove-form" data-cart-remove-form>
            <input type="hidden" name="csrfmiddlewaretoken" value="${escapeHtml(getCsrfToken())}">
            <input type="hidden" name="item_id" value="${escapeHtml(item.cart_key)}">
            <button type="submit" class="pos-remove-btn" title="Remove item">
              <svg width="15" height="15" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 01-1 1v3M4 7h16"/></svg>
            </button>
          </form>
        </div>
      </div>`).join("");

    if (countBadge) countBadge.textContent = `${cartData.item_count} Item${cartData.item_count === 1 ? "" : "s"}`;
    if (unitsCounter) unitsCounter.textContent = `${cartData.total_units} Units`;
    document.getElementById("summaryRetailTotal").textContent = formatNaira(cartData.retail_total_naira);
    document.getElementById("summaryDiscountSaved").textContent = formatNaira(cartData.discount_saved_naira);
    document.getElementById("summaryGrandTotal").textContent = formatNaira(cartData.total_naira);
    currentGrandTotal = Number(cartData.total_naira) || 0;
    if (pcnBox) {
      pcnBox.style.display = cartData.has_restricted ? "block" : "none";
      if (pcnBadge) pcnBadge.textContent = cartData.has_controlled
        ? "PCN Controlled Drug Register"
        : "PCN Prescription Verification";
    }
    if (checkoutButton) checkoutButton.disabled = false;
    calculateChange();
    checkCartInteractions(cartData.items);
  }

  function calculateChange() {
    const tender = Number(document.getElementById("cashTenderInput")?.value) || 0;
    const display = document.getElementById("changeDueDisplay");
    if (!display) return;
    if (tender <= 0 || currentGrandTotal <= 0) {
      display.textContent = formatNaira(0);
      display.style.background = "#e2e8f0";
      display.style.color = "#0f172a";
      return;
    }
    const change = tender - currentGrandTotal;
    display.textContent = change >= 0
      ? formatNaira(change)
      : `Short: ${formatNaira(Math.abs(change))}`;
    display.style.background = change >= 0 ? "#d1fae5" : "#ffe4e6";
    display.style.color = change >= 0 ? "#065f46" : "#9f1239";
  }

  function toggleCashTender() {
    const cashBox = document.getElementById("cashTenderFields");
    if (cashBox) {
      cashBox.style.display =
        document.getElementById("paymentMethodSelect")?.value === "CASH" ? "" : "none";
    }
  }

  function dismissInteractionAlert() {
    const alert = document.getElementById("cartInteractionAlert");
    if (alert) alert.hidden = true;
    dismissedInteractionCartKey = currentInteractionCartKey;
  }

  function checkCartInteractions(items) {
    const alert = document.getElementById("cartInteractionAlert");
    if (!alert) return;
    const distinct = new Map((items || []).map((item) => [
      String(item.medication_id ?? item.medication_uuid ?? item.name),
      String(item.name || "").trim(),
    ]).filter(([, name]) => name));
    const names = [...distinct.values()];
    const cartKey = JSON.stringify([...distinct.keys()].sort());
    currentInteractionCartKey = cartKey;
    if (names.length < 2) {
      lastInteractionRequestKey = "";
      interactionCheckSequence += 1;
      alert.hidden = true;
      return;
    }
    if (cartKey === lastInteractionRequestKey || dismissedInteractionCartKey === cartKey) return;
    lastInteractionRequestKey = cartKey;
    alert.hidden = true;
    const sequence = ++interactionCheckSequence;
    fetch(endpoints.interactionCheck, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": getCsrfToken(),
        "X-Requested-With": "XMLHttpRequest",
      },
      body: JSON.stringify({ medication_names: names }),
    }).then(async (response) => {
      if (!response.ok) return;
      const result = await response.json();
      if (
        sequence !== interactionCheckSequence ||
        cartKey !== currentInteractionCartKey ||
        !result.has_warning ||
        dismissedInteractionCartKey === cartKey
      ) return;
      document.getElementById("cartInteractionSeverity").textContent =
        `Clinical interaction alert • ${String(result.severity || "unknown").toUpperCase()}`;
      document.getElementById("cartInteractionSummary").textContent =
        String(result.summary || "Verify this combination with an authoritative reference.");
      alert.hidden = false;
    }).catch((error) => console.debug("Optional interaction check unavailable:", error));
  }

  async function refreshOfflineCatalog() {
    const batches = await offlineBatchRows();
    const today = new Date();
    const todayString = [
      today.getFullYear(),
      String(today.getMonth() + 1).padStart(2, "0"),
      String(today.getDate()).padStart(2, "0"),
    ].join("-");
    Object.values(catalog).forEach((medication) => {
      const active = batches.filter((batch) =>
        String(batch.medication_uuid) === String(medication.uuid) &&
        batch.expiry_date > todayString &&
        Number(batch.quantity) > 0
      ).sort((left, right) =>
        String(left.expiry_date).localeCompare(String(right.expiry_date))
      );
      medication.batches = active.map((batch) => ({
        id: batch.id,
        batch_number: batch.batch_number,
        quantity: Number(batch.quantity),
        expiry_date: batch.expiry_date,
        days_to_expiry: Math.ceil((new Date(batch.expiry_date) - today) / 86400000),
      }));
      medication.non_expired_stock = active.reduce(
        (sum, batch) => sum + Number(batch.quantity),
        0
      );
    });
    cacheCatalog();
    renderCatalog(document.getElementById("catalogSearchInput")?.value || "");
    renderQuickSelect();
  }

  function createUuidV4() {
    if (global.crypto?.randomUUID) return global.crypto.randomUUID();
    if (!global.crypto?.getRandomValues) throw new Error("Secure UUID generation is unavailable.");
    const bytes = new Uint8Array(16);
    global.crypto.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = [...bytes].map((value) => value.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }

  async function processOfflineCheckout(requestData) {
    const capability = await requireOfflinePermission();
    const cartData = await getOfflineCartContents();
    if (!cartData.items.length) throw new Error("Offline cart is empty.");
    if (cartData.has_restricted && (
      !requestData.patient_info ||
      !requestData.patient_id_or_phone ||
      !requestData.prescriber_name ||
      !requestData.prescriber_reg_no
    )) {
      throw new Error("PCN Compliance Required: patient and prescriber details are mandatory.");
    }
    const branch = await global.PharmaAuditOfflineVault.getBranchSettings(pharmacyId);
    const paymentLabels = {
      CASH: "Cash (₦)",
      POS_CARD: "POS / Debit Card (₦)",
      BANK_TRANSFER: "Bank Transfer (₦)",
      USSD: "USSD (₦)",
    };
    const sale = await global.PharmaAuditOfflineVault.checkoutOfflineSale(pharmacyId, {
      client_idempotency_key: createUuidV4(),
      created_at: new Date().toISOString(),
      pharmacist: `Offline user ${capability.user_id}`,
      patient_info: requestData.patient_info,
      patient_id_or_phone: requestData.patient_id_or_phone,
      prescriber_name: requestData.prescriber_name,
      prescriber_reg_no: requestData.prescriber_reg_no,
      health_facility: requestData.health_facility,
      payment_method: requestData.payment_method,
      payment_method_display: paymentLabels[requestData.payment_method] || requestData.payment_method,
      buyer_type: currentBuyerType,
      notes: requestData.notes,
      total_amount_naira: cartData.total_naira,
      discount_amount_naira: cartData.discount_saved_naira,
      branch,
      items: cartData.items.map((item) => ({
        medication_id: item.medication_id,
        medication_uuid: item.medication_uuid,
        name: item.name,
        sku: item.sku,
        unit: item.unit,
        drug_schedule: item.drug_schedule,
        pack_tier: item.pack_tier,
        pack_quantity: item.pack_quantity,
        pack_price_naira: item.pack_price,
        retail_unit_price_naira: item.retail_unit_price,
        discount_amount_naira: item.discount_saved,
        quantity_sold: item.base_units,
        unit_price: item.unit_price,
        subtotal: item.subtotal,
      })),
    });
    sale.created_at = new Date(sale.created_at).toLocaleString();
    sale.offline_verified = true;
    sale.dispensed_items = sale.items.map((item) => ({
      ...item,
      quantity: item.quantity_sold,
      remaining_stock: item.remaining_stock,
    }));
    await refreshOfflineCatalog();
    return sale;
  }

  function requestDataFromForm() {
    return {
      patient_info: document.getElementById("patientInfoInput")?.value.trim() || "",
      patient_id_or_phone: document.getElementById("patientIdOrPhone")?.value.trim() || "",
      prescriber_name: document.getElementById("prescriberName")?.value.trim() || "",
      prescriber_reg_no: document.getElementById("prescriberRegNo")?.value.trim() || "",
      health_facility: document.getElementById("healthFacility")?.value.trim() || "",
      payment_method: document.getElementById("paymentMethodSelect")?.value || "CASH",
      buyer_type: currentBuyerType,
      notes: document.getElementById("transactionNotesInput")?.value.trim() || "",
    };
  }

  async function processCheckout() {
    clearCartActionError();
    const overlay = document.getElementById("loadingOverlay");
    overlay?.classList.remove("hidden");
    try {
      let sale;
      if (offlineModeActive()) {
        sale = await processOfflineCheckout(requestDataFromForm());
      } else {
        const requestData = requestDataFromForm();
        requestData.client_idempotency_key = createUuidV4();
        sale = await postJson(endpoints.checkout, requestData);
        updateTodayAudit(sale);
        renderCart(sale.cart_contents);
      }
      ["patientInfoInput", "transactionNotesInput", "cashTenderInput"].forEach((id) => {
        const element = document.getElementById(id);
        if (element) element.value = "";
      });
      if (offlineModeActive()) renderCart(await getOfflineCartContents());
      showReceiptModal(sale);
      setTimeout(printReceiptArea, 250);
    } catch (error) {
      if (navigator.onLine === false) {
        try {
          const sale = await processOfflineCheckout(requestDataFromForm());
          renderCart(await getOfflineCartContents());
          showReceiptModal(sale);
          setTimeout(printReceiptArea, 250);
          return;
        } catch (offlineError) {
          error = offlineError;
        }
      }
      console.error("Checkout failed:", error);
      showCartActionError(error);
    } finally {
      overlay?.classList.add("hidden");
    }
  }

  function updateTodayAudit(saleData) {
    const rows = document.getElementById("todayAuditRows");
    if (!rows) return;
    document.getElementById("todayAuditEmpty")?.remove();
    const paymentLabels = {
      CASH: "Cash (₦)",
      POS_CARD: "POS / Debit Card (₦)",
      BANK_TRANSFER: "Bank Transfer (₦)",
      USSD: "USSD (₦)",
    };
    let lineUnits = 0;
    (saleData.dispensed_items || []).forEach((item) => {
      lineUnits += Number(item.quantity) || 0;
      const row = document.createElement("tr");
      const dateCell = document.createElement("td");
      dateCell.textContent = saleData.created_at_iso
        ? new Date(saleData.created_at_iso).toLocaleString()
        : new Date().toLocaleString();
      const receiptCell = document.createElement("td");
      const receiptLink = document.createElement("a");
      receiptLink.className = "text-emerald-700 font-bold";
      receiptLink.href = `/dispense/receipt/${encodeURIComponent(saleData.transaction_ref)}/`;
      receiptLink.textContent = saleData.transaction_ref || "";
      receiptCell.appendChild(receiptLink);
      row.append(dateCell, receiptCell);
      [
        item.name || "Medication",
        item.sku || "N/A",
        `${item.pack_quantity || 1} × ${String(item.pack_tier || "UNIT").toLowerCase()}`,
        `${item.quantity || 0} ${item.unit || "Units"}`,
        paymentLabels[saleData.payment_method_code] || saleData.payment_method || "",
        saleData.buyer_type || "",
        formatNaira(item.subtotal),
      ].forEach((value) => {
        const cell = document.createElement("td");
        cell.textContent = value;
        row.appendChild(cell);
      });
      rows.prepend(row);
    });
    const amount = Number(saleData.total_amount_naira) || 0;
    const salesValue = document.getElementById("kpiTodaySales");
    const transactionBadge = document.getElementById("kpiTodayTxBadge");
    const unitValue = document.getElementById("kpiTodayUnits");
    if (salesValue) {
      const current = Number(salesValue.textContent.replace(/[^\d.-]/g, "")) || 0;
      salesValue.textContent = formatNaira(current + amount);
    }
    if (transactionBadge) {
      const count = (Number.parseInt(transactionBadge.textContent.replace(/[^\d]/g, ""), 10) || 0) + 1;
      transactionBadge.textContent = `${count} sale${count === 1 ? "" : "s"}`;
    }
    if (unitValue) {
      const current = Number.parseInt(unitValue.textContent.replace(/[^\d]/g, ""), 10) || 0;
      unitValue.textContent = `${current + lineUnits} Units`;
    }
    const totalId = {
      CASH: "todayCashTotal",
      POS_CARD: "todayPosTotal",
      BANK_TRANSFER: "todayTransferTotal",
      USSD: "todayUssdTotal",
    }[saleData.payment_method_code];
    const total = document.getElementById(totalId);
    if (total) {
      total.textContent = (
        (Number(total.textContent.replace(/[^\d.-]/g, "")) || 0) + amount
      ).toFixed(2);
    }
  }

  function showReceiptModal(saleData) {
    activeReceiptData = saleData;
    const setText = (id, value) => {
      const element = document.getElementById(id);
      if (element) element.textContent = value;
    };
    const show = (id) => {
      const element = document.getElementById(id);
      if (element) element.style.display = "inline";
    };
    if (saleData.branch) {
      const branch = saleData.branch;
      if (branch.shop_name) setText("modalBranchName", branch.shop_name);
      if (branch.address) setText("modalBranchAddress", branch.address);
      if (branch.branch_code) {
        setText("modalBranchCode", branch.branch_code);
        show("modalBranchCode");
      }
      if (branch.phone_number) {
        setText("modalBranchPhone", branch.phone_number);
        show("modalBranchPhoneWrap");
      }
      const license = branch.pcn_license_no || branch.pcn_license_number;
      if (license) {
        setText("modalBranchPcn", license);
        show("modalBranchPcnWrap");
      }
      if (branch.logo_data) {
        const image = document.getElementById("modalBranchLogoImg");
        const fallback = document.getElementById("modalBranchLogoFallback");
        if (image) {
          image.src = branch.logo_data;
          image.alt = branch.shop_name || "Branch Logo";
          image.style.display = "block";
        }
        if (fallback) fallback.style.display = "none";
      }
    }
    const fullLink = document.getElementById("modalFullReceiptLink");
    if (fullLink) fullLink.href = `/dispense/receipt/${encodeURIComponent(saleData.transaction_ref)}/`;
    setText("modalReceiptRef", `Receipt: ${saleData.transaction_ref}`);
    setText("modalReceiptRefText", saleData.transaction_ref);
    setText("modalReceiptUuid", saleData.uuid || saleData.client_idempotency_key || saleData.transaction_ref);
    setText("modalReceiptDate", saleData.created_at);
    setText("modalReceiptPayment", saleData.payment_method_display || saleData.payment_method);
    setText("modalReceiptPharmacist", saleData.pharmacist);
    setText("modalReceiptPatient", saleData.patient_info || "Walk-in Patient");
    setText("modalReceiptGrandTotal", formatNaira(saleData.total_amount_naira));
    const tbody = document.getElementById("modalReceiptItemsBody");
    if (tbody) {
      tbody.innerHTML = (saleData.dispensed_items || []).map((item) => `
        <tr style="border-bottom:1px solid #f1f5f9;">
          <td style="padding:8px;"><div style="font-weight:800;color:#0f172a;">${escapeHtml(item.name)}</div><div style="font-family:monospace;font-size:10px;color:#64748b;">${escapeHtml(item.sku)} • Bal: ${Number(item.remaining_stock) || 0} ${escapeHtml(item.unit)}</div></td>
          <td style="padding:8px;text-align:center;font-family:monospace;font-weight:800;color:#047857;">${Number(item.quantity) || 0} ${escapeHtml(item.unit)}</td>
          <td style="padding:8px;text-align:right;font-family:monospace;color:#334155;">${formatNaira(item.unit_price)}</td>
          <td style="padding:8px;text-align:right;font-family:monospace;font-weight:800;color:#0f172a;">${formatNaira(item.subtotal)}</td>
        </tr>`).join("");
    }
    const footer = document.getElementById("modalReceiptFooter");
    if (footer) {
      footer.textContent = saleData.offline_verified
        ? "Offline Verified — Pending Cloud Sync"
        : "FEFO stock deducted & verified in SHA-256 audit ledger.";
    }
    if (fullLink) fullLink.style.display = saleData.offline_verified ? "none" : "";
    const bluetooth = document.getElementById("modalBluetoothPrint");
    if (bluetooth) {
      bluetooth.style.display =
        typeof global.PharmaAuditAndroid?.printEscPos === "function" ? "inline-flex" : "none";
    }
    document.getElementById("receiptModal")?.classList.remove("hidden");
  }

  function closeReceiptModal() {
    document.getElementById("receiptModal")?.classList.add("hidden");
    global.location.reload();
  }

  function printReceiptArea() {
    if (typeof global.PharmaAuditAndroid?.printReceipt === "function") {
      global.PharmaAuditAndroid.printReceipt();
      return;
    }
    global.print();
  }

  function printBluetoothReceipt() {
    if (
      typeof global.PharmaAuditAndroid?.printEscPos !== "function" ||
      !activeReceiptData
    ) {
      global.alert("Bluetooth ESC/POS printing is unavailable on this device.");
      return;
    }
    const sale = activeReceiptData;
    const branch = sale.branch || {};
    const lines = [
      branch.shop_name || "PharmaAudit OS",
      branch.address || "",
      branch.phone_number ? `Tel: ${branch.phone_number}` : "",
      `PCN License: ${branch.pcn_license_no || branch.pcn_license_number || "N/A"}`,
      `Receipt UUID: ${sale.uuid || sale.client_idempotency_key || sale.transaction_ref}`,
      `Date: ${sale.created_at}`,
      "--------------------------------",
      ...(sale.dispensed_items || []).map((item) =>
        `${item.name} x${item.quantity} ${item.unit}  ${item.subtotal}`
      ),
      "--------------------------------",
      `TOTAL: ${sale.total_amount_naira}`,
      sale.offline_verified
        ? "Offline Verified - Pending Cloud Sync"
        : "FEFO stock deducted and audit logged",
      "",
    ].filter(Boolean);
    global.PharmaAuditAndroid.printEscPos(lines.join("\n"));
  }

  document.addEventListener("click", (event) => {
    const control = event.target.closest("[data-action]");
    if (!control) return;
    const action = control.dataset.action;
    if (action === "set-view") setCatalogView(control.dataset.view);
    if (action === "set-mode") setBuyerMode(control.dataset.mode);
    if (action === "clear-cart") clearCart();
    if (action === "add-medication") {
      const tierSource = document.getElementById(control.dataset.tierSource);
      addMedication(control.dataset.medId, tierSource?.value || "UNIT");
    }
    if (action === "change-quantity") {
      updateCartItemQty(control.dataset.cartKey, Number(control.dataset.quantity));
    }
    if (action === "dismiss-interaction") dismissInteractionAlert();
    if (action === "print-receipt") printReceiptArea();
    if (action === "print-bluetooth") printBluetoothReceipt();
    if (action === "close-receipt") closeReceiptModal();
  });

  document.addEventListener("change", (event) => {
    const target = event.target;
    if (target.matches("[data-action='tier-change']")) {
      const medicationId = target.dataset.medId;
      syncTier(medicationId, target.value);
      if (target.dataset.source === "card") {
        const listTier = document.getElementById(`list-tier-${medicationId}`);
        if (listTier) listTier.value = target.value;
      }
    }
    if (target.id === "allStocksSelect") updateQuickSelection();
    if (target.id === "allStocksTierSelect") updateQuickSelection();
    if (target.id === "paymentMethodSelect") toggleCashTender();
    if (target.id === "buyerTypeSelect") setBuyerMode(target.value);
  });

  document.addEventListener("input", (event) => {
    if (event.target.id === "catalogSearchInput") {
      renderCatalog(event.target.value);
    }
    if (event.target.id === "cashTenderInput") calculateChange();
  });

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (form.matches("[data-cart-add-form]")) {
      event.preventDefault();
      const data = new FormData(form);
      const requestId = form.querySelector('[name="request_id"]');
      if (requestId && !requestId.value) requestId.value = createUuidV4();
      addMedication(data.get("medication_id"), data.get("pack_tier"));
      return;
    }
    if (form.matches("[data-cart-remove-form]")) {
      event.preventDefault();
      removeCartItem(form.querySelector('[name="item_id"]')?.value || "");
      return;
    }
    if (form.id === "checkoutForm") {
      event.preventDefault();
      processCheckout();
    }
  });

  document.getElementById("allStocksAddButton")?.addEventListener("click", () => {
    const medicationId = document.getElementById("allStocksSelect")?.value;
    const tier = document.getElementById("allStocksTierSelect")?.value || "UNIT";
    if (medicationId) addMedication(medicationId, tier);
  });

  global.addEventListener("pharmaaudit:catalog-sync", () => {
    cacheCatalog();
    if (navigator.onLine) {
      renderCatalog(document.getElementById("catalogSearchInput")?.value || "");
      renderQuickSelect();
    }
  });

  async function initialize() {
    const cached = loadCachedCatalog();
    if (!navigator.onLine && cached) catalog = cached;
    if (navigator.onLine) cacheCatalog();
    syncModeButtons(currentBuyerType);
    renderCatalog("");
    renderQuickSelect();
    setCatalogView("list");
    toggleCashTender();
    if (offlineModeActive()) {
      await fetchCartContents();
    } else {
      renderCart(initialCart);
      await syncOnlineCartToOfflineVault();
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initialize, { once: true });
  } else {
    initialize();
  }
})(window);
