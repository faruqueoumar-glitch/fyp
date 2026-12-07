package com.pharmaaudit.os

import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import org.json.JSONArray
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

class AndroidVault(context: Context) :
    SQLiteOpenHelper(context.applicationContext, "pharmaaudit-vault.sqlite3", null, 1) {

    override fun onCreate(database: SQLiteDatabase) {
        database.execSQL(
            """
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """.trimIndent()
        )
        database.execSQL(
            """
            CREATE TABLE IF NOT EXISTS entries (
                id TEXT PRIMARY KEY,
                pharmacy_id TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """.trimIndent()
        )
        database.execSQL(
            "CREATE INDEX IF NOT EXISTS idx_entries_pharmacy ON entries(pharmacy_id)"
        )
    }

    override fun onUpgrade(database: SQLiteDatabase, oldVersion: Int, newVersion: Int) = Unit

    private fun normalizePharmacyId(value: Any?): String? {
        val normalized = value?.toString()?.trim()?.toLongOrNull()
        return normalized?.takeIf { it > 0 }?.toString()
    }

    fun getActivePharmacyId(): String? {
        val cursor = readableDatabase.rawQuery(
            "SELECT value FROM metadata WHERE key = ?",
            arrayOf("active_pharmacy_id")
        )
        cursor.use {
            return if (it.moveToFirst()) normalizePharmacyId(it.getString(0)) else null
        }
    }

    fun setActivePharmacyId(pharmacyId: String?): String? {
        val tenantId = normalizePharmacyId(pharmacyId)
        writableDatabase.execSQL(
            "INSERT INTO metadata(key, value) VALUES(?, ?) " +
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            arrayOf("active_pharmacy_id", tenantId ?: "")
        )
        if (tenantId == null) {
            writableDatabase.execSQL(
                "DELETE FROM metadata WHERE key = ?",
                arrayOf("active_pharmacy_id")
            )
        }
        return tenantId
    }

    fun getSnapshot(pharmacyId: String?, key: String): String? {
        val tenantId = normalizePharmacyId(pharmacyId)
        if (tenantId == null || tenantId != getActivePharmacyId()) {
            return null
        }
        val cursor = readableDatabase.rawQuery(
            "SELECT value FROM entries WHERE id = ?",
            arrayOf("$tenantId:$key")
        )
        cursor.use {
            return if (it.moveToFirst()) it.getString(0) else null
        }
    }

    fun putSnapshot(pharmacyId: String?, key: String, jsonValue: String): Boolean {
        val tenantId = normalizePharmacyId(pharmacyId)
        if (tenantId == null || tenantId != getActivePharmacyId()) {
            throw SecurityException("Refusing to write outside the active pharmacy")
        }
        if (key.isBlank()) {
            throw IllegalArgumentException("Snapshot key is required")
        }
        writableDatabase.execSQL(
            "INSERT INTO entries(id, pharmacy_id, key, value, updated_at) " +
                "VALUES(?, ?, ?, ?, ?) " +
                "ON CONFLICT(id) DO UPDATE SET " +
                "pharmacy_id=excluded.pharmacy_id, key=excluded.key, " +
                "value=excluded.value, updated_at=excluded.updated_at",
            arrayOf(
                "$tenantId:$key",
                tenantId,
                key,
                jsonValue,
                System.currentTimeMillis() / 1000
            )
        )
        return true
    }

    fun clearTenant(pharmacyId: String?) {
        val tenantId = normalizePharmacyId(pharmacyId) ?: return
        writableDatabase.execSQL(
            "DELETE FROM entries WHERE pharmacy_id = ?",
            arrayOf(tenantId)
        )
        if (tenantId == getActivePharmacyId()) {
            writableDatabase.execSQL(
                "DELETE FROM metadata WHERE key = ?",
                arrayOf("active_pharmacy_id")
            )
        }
    }

    fun getPendingSalesCount(pharmacyId: String?): Int {
        val tenantId = normalizePharmacyId(pharmacyId)
        if (tenantId == null || tenantId != getActivePharmacyId()) {
            return 0
        }
        var outboxJson = getSnapshot(tenantId, "sync_outbox")
        if (outboxJson == null) {
            outboxJson = getSnapshot(tenantId, "outbox")
        }
        if (outboxJson.isNullOrBlank()) {
            return 0
        }
        return try {
            JSONArray(outboxJson).length()
        } catch (_: Exception) {
            0
        }
    }

    fun commitOfflineSale(
        pharmacyId: String?,
        saleJson: String,
        batchUpdatesJson: String
    ): String {
        val tenantId = normalizePharmacyId(pharmacyId)
        if (tenantId == null || tenantId != getActivePharmacyId()) {
            throw SecurityException("Refusing to commit outside the active pharmacy")
        }
        val sale = JSONObject(saleJson)
        val batchUpdates = JSONArray(batchUpdatesJson)
        val idempotencyKey = sale.optString(
            "client_idempotency_key",
            sale.optString("idempotency_key")
        )
        if (idempotencyKey.isBlank()) {
            throw IllegalArgumentException("Offline sale idempotency key is required")
        }

        writableDatabase.beginTransaction()
        try {
            if (tenantId != getActivePharmacyId()) {
                throw SecurityException("Active pharmacy changed before sale commit")
            }

            val batchJson = getSnapshot(tenantId, "MedicationBatch")
                ?: throw IllegalStateException("Offline medication batches are unavailable")
            val batchRows = JSONArray(batchJson)
            val outboxJson = getSnapshot(tenantId, "sync_outbox")
            val outbox = if (outboxJson.isNullOrBlank()) JSONArray() else JSONArray(outboxJson)

            for (index in 0 until outbox.length()) {
                val existing = outbox.optJSONObject(index) ?: continue
                val existingKey = existing.optString(
                    "client_idempotency_key",
                    existing.optString("idempotency_key")
                )
                if (existingKey == idempotencyKey) {
                    writableDatabase.setTransactionSuccessful()
                    return saleJson
                }
            }

            val today = SimpleDateFormat("yyyy-MM-dd", Locale.US).format(Date())
            for (index in 0 until batchUpdates.length()) {
                val update = batchUpdates.optJSONObject(index) ?: continue
                val updateUuid = update.optString("uuid")
                var target: JSONObject? = null
                for (batchIndex in 0 until batchRows.length()) {
                    val batch = batchRows.optJSONObject(batchIndex)
                    if (batch != null && batch.optString("uuid") == updateUuid) {
                        target = batch
                        break
                    }
                }
                if (target == null) {
                    throw IllegalArgumentException("Offline batch not found")
                }
                val expiry = target.optString("expiry_date")
                if (expiry.isNotBlank() && expiry <= today) {
                    throw IllegalArgumentException("Offline batch is expired")
                }
                val expected = update.optInt("expected_quantity")
                val current = if (target.has("quantity")) {
                    target.optInt("quantity")
                } else {
                    target.optInt("available_quantity")
                }
                val quantity = update.optInt("quantity")
                if (current != expected) {
                    throw IllegalStateException("Offline stock changed before sale commit")
                }
                if (quantity < 0) {
                    throw IllegalArgumentException("Offline stock cannot become negative")
                }
                target.put("quantity", quantity)
                target.put("available_quantity", quantity)
            }

            outbox.put(sale)
            putSnapshot(tenantId, "MedicationBatch", batchRows.toString())
            putSnapshot(tenantId, "sync_outbox", outbox.toString())
            putSnapshot(tenantId, "pos_cart", "{}")
            writableDatabase.setTransactionSuccessful()
            return sale.toString()
        } finally {
            if (writableDatabase.inTransaction()) {
                writableDatabase.endTransaction()
            }
        }
    }
}
