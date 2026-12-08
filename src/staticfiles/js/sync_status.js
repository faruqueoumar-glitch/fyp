(function (global) {
  "use strict";

  const pill = document.getElementById("syncPill");
  if (!pill || !global.PharmaAuditOfflineVault) {
    return;
  }

  const statusText = document.getElementById("syncPillText");
  const syncButton = document.getElementById("manual-sync-btn");
  const pharmacyId = global.PharmaAuditStorage.normalizePharmacyId(
    pill.dataset.pharmacyId
  );
  let cloudAvailable = false;
  let statusReady = false;
  let syncing = false;
  let heartbeatRunning = false;
  let backoffDelayMs = 15000;
  let backoffTimer = null;

  function displayStatus(label, colors) {
    statusText.textContent = label;
    pill.style.backgroundColor = colors.background;
    pill.style.color = colors.foreground;
    pill.style.borderColor = colors.border;
  }

  const statuses = {
    online: {
      label: "ONLINE • CLOUD SYNCED",
      colors: {
        background: "#d1fae5",
        foreground: "#065f46",
        border: "#10b981",
      },
    },
    offline: {
      label: "OFFLINE MODE • SAVING LOCALLY",
      colors: {
        background: "#fef3c7",
        foreground: "#92400e",
        border: "#f59e0b",
      },
    },
    syncing: (count) => ({
      label: `SYNCING ${count} PENDING SALES...`,
      colors: {
        background: "#e0f2fe",
        foreground: "#075985",
        border: "#38bdf8",
      },
    }),
    unavailable: {
      label: "SYNC STATUS UNAVAILABLE",
      colors: {
        background: "#ffe4e6",
        foreground: "#9f1239",
        border: "#f43f5e",
      },
    },
    quarantine: {
      label: "QUARANTINED • ADMIN REVIEW REQUIRED",
      colors: {
        background: "#fee2e2",
        foreground: "#991b1b",
        border: "#ef4444",
      },
    },
    variance: {
      label: "SYNCED • STOCK VARIANCE ALERTED",
      colors: {
        background: "#ffedd5",
        foreground: "#9a3412",
        border: "#fb923c",
      },
    },
  };

  function setState(state, pendingCount) {
    const config =
      state === "syncing" ? statuses.syncing(pendingCount) : statuses[state];
    displayStatus(config.label, config.colors);
  }

  async function getPendingCount() {
    if (!pharmacyId) {
      return 0;
    }
    if (global.PharmaAuditOfflineOutbox) {
      return global.PharmaAuditOfflineOutbox.getPendingCount(pharmacyId);
    }
    return global.PharmaAuditOfflineVault.getPendingCount(pharmacyId);
  }

  async function syncNow() {
    if (syncing) {
      return;
    }
    if (!pharmacyId || !navigator.onLine) {
      setState("offline");
      return;
    }

    syncing = true;
    if (syncButton) {
      syncButton.disabled = true;
    }
    try {
      const pendingSales = await getPendingCount();
      setState("syncing", pendingSales);
      let nativeOffline = false;
      const desktopSync =
        global.pywebview?.api && global.pywebview.api.sync_now;
      if (typeof desktopSync === "function") {
        const result = await desktopSync.call(
          global.pywebview.api,
          syncButton.dataset.cloudUrl,
          syncButton.dataset.deviceId,
          Number(pharmacyId),
          ""
        );
        if (result?.status === "offline") {
          nativeOffline = true;
        } else if (result?.status !== "ok") {
          throw new Error(result?.error || "Desktop cloud sync failed");
        }
      } else if (
        global.location.hostname === "127.0.0.1" &&
        global.location.port === "8765"
      ) {
        const cloudUrl = syncButton?.dataset.cloudUrl;
        if (cloudUrl) {
          try {
            await fetch(`${cloudUrl.replace(/\/$/, "")}/healthz/?_=${Date.now()}`, {
              cache: "no-store",
              mode: "no-cors",
            });
          } catch (error) {
            nativeOffline = true;
            console.warn("PharmaAudit cloud is unreachable:", error);
          }
        }
      }

      const pendingEntries =
        global.PharmaAuditOfflineOutbox
          ? await global.PharmaAuditOfflineOutbox.listPending(pharmacyId)
          : [];
      if (pendingEntries.length > 0) {
        setState("syncing", pendingEntries.length);
        const pushResponse = await fetch("/api/sync/push/", {
          method: "POST",
          credentials: "same-origin",
          cache: "no-store",
          headers: {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Pharmacy-ID": String(pharmacyId),
          },
          body: JSON.stringify({
            device_id: syncButton?.dataset.deviceId || "device-local",
            pharmacy_id: Number(pharmacyId),
            sync_outbox: await (
              global.PharmaAuditOfflineOutbox
                ? global.PharmaAuditOfflineOutbox.list(pharmacyId)
                : Promise.resolve([])
            ),
          }),
        });
        const pushPayload = await pushResponse.json();
        if (!pushResponse.ok) {
          throw new Error(pushPayload.error || `Cloud push failed with HTTP ${pushResponse.status}`);
        }
        const acknowledged = pushPayload.acked_idempotency_keys || [];
        if (acknowledged.length && global.PharmaAuditOfflineOutbox) {
          await global.PharmaAuditOfflineOutbox.markSynced(
            pharmacyId,
            acknowledged
          );
        }
        if (
          Array.isArray(pushPayload.quarantine_idempotency_keys) &&
          pushPayload.quarantine_idempotency_keys.length
        ) {
          setState("quarantine");
        } else if (
          Array.isArray(pushPayload.conflict_variance_keys) &&
          pushPayload.conflict_variance_keys.length
        ) {
          setState("variance");
        }
      }

      const response = await fetch(
        `/api/sync/pull/?pharmacy_id=${encodeURIComponent(pharmacyId)}`,
        {
          credentials: "same-origin",
          cache: "no-store",
          headers: { Accept: "application/json" },
        }
      );
      if (!response.ok) {
        throw new Error(`Sync bootstrap failed with HTTP ${response.status}`);
      }
      const payload = await response.json();
      await global.PharmaAuditOfflineVault.savePullResponse(payload, pharmacyId);
      cloudAvailable = !nativeOffline;
      const pendingCount = await getPendingCount();
      backoffDelayMs = 15000;
      setState(
        nativeOffline ? "offline" : pendingCount ? "syncing" : "online",
        pendingCount
      );
    } catch (error) {
      cloudAvailable = false;
      console.error("PharmaAudit sync failed:", error);
      setState(navigator.onLine ? "unavailable" : "offline");
      backoffDelayMs = Math.min(backoffDelayMs * 2, 240000);
      if (backoffTimer) {
        global.clearTimeout(backoffTimer);
      }
      backoffTimer = global.setTimeout(syncNow, backoffDelayMs);
    } finally {
      syncing = false;
      statusReady = true;
      if (syncButton) {
        syncButton.disabled = false;
      }
    }
  }

  async function heartbeat() {
    if (!navigator.onLine) {
      cloudAvailable = false;
      setState("offline");
      return;
    }
    if (heartbeatRunning) {
      return;
    }

    heartbeatRunning = true;
    try {
      const response = await fetch(`/healthz/?_=${Date.now()}`, {
        credentials: "same-origin",
        cache: "no-store",
        headers: { Accept: "application/json" },
      });
      if (!response.ok) {
        throw new Error(`Health check failed with HTTP ${response.status}`);
      }
      if (!cloudAvailable) {
        await syncNow();
      }
    } catch (error) {
      cloudAvailable = false;
      console.warn("PharmaAudit heartbeat failed:", error);
      setState("offline");
    } finally {
      statusReady = true;
      heartbeatRunning = false;
    }
  }

  async function initialize() {
    try {
      await global.PharmaAuditOfflineVault.initialize(pharmacyId);
      if (!pharmacyId) {
        statusReady = true;
        setState("offline");
        return;
      }
      await heartbeat();
    } catch (error) {
      console.error("Could not initialize the offline vault:", error);
      statusReady = true;
      setState("unavailable");
    }
  }

  global.PharmaAuditSyncStatus = Object.freeze({
    isReady: () => statusReady,
    isCloudAvailable: () => cloudAvailable,
  });

  if (syncButton) {
    syncButton.addEventListener("click", syncNow);
  }

  document.addEventListener(
    "click",
    (event) => {
      const link = event.target.closest("a[href]");
      if (!link || new URL(link.href, global.location.href).pathname !== "/signout/") {
        return;
      }
      event.preventDefault();
      global.PharmaAuditOfflineVault.logout()
        .catch((error) => console.error("Could not clear offline tenant data:", error))
        .finally(() => global.location.assign(link.href));
    },
    true
  );

  global.addEventListener("online", heartbeat);
  global.addEventListener("offline", () => {
    cloudAvailable = false;
    statusReady = true;
    setState("offline");
  });

  if (global.navigator?.serviceWorker) {
    global.navigator.serviceWorker.ready
      .then((registration) => {
        if (registration?.sync) {
          return registration.sync.register("pharmaaudit-outbox-sync");
        }
      })
      .catch((error) =>
        console.warn("Could not register background outbox sync:", error)
      );
    global.navigator.serviceWorker.addEventListener("message", (event) => {
      if (event.data?.type === "PHARMAAUDIT_OUTBOX_SYNC") {
        syncNow();
      }
    });
  }

  initialize();
  global.setInterval(heartbeat, 15000);
})(window);
