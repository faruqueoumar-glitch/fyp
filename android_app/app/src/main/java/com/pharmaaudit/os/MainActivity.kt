package com.pharmaaudit.os

import android.annotation.SuppressLint
import android.Manifest
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothSocket
import android.content.Context
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.print.PrintAttributes
import android.print.PrintManager
import android.text.TextUtils
import android.webkit.JavascriptInterface
import android.webkit.WebChromeClient
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.app.AlertDialog
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.net.HttpURLConnection
import java.net.URL
import java.util.UUID
import kotlin.concurrent.thread

class MainActivity : AppCompatActivity() {
    private lateinit var webView: WebView
    private lateinit var androidVault: AndroidVault
    private val localUrl = "http://127.0.0.1:8765"
    private val bluetoothPermissionRequest = 4109
    private var pendingEscPosText: String? = null
    private val serialPortProfile = UUID.fromString("00001101-0000-1000-8000-00805F9B34FB")
    private val syncHandler = Handler(Looper.getMainLooper())
    private val syncTicker = object : Runnable {
        override fun run() {
            triggerWebSync()
            syncHandler.postDelayed(this, 15000)
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        androidVault = AndroidVault(applicationContext)

        webView = WebView(this).apply {
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.databaseEnabled = true
            settings.allowFileAccess = true
            webViewClient = WebViewClient()
            webChromeClient = WebChromeClient()
            addJavascriptInterface(AndroidBridge(), "PharmaAuditNativeBridge")
            addJavascriptInterface(AndroidPrintBridge(), "PharmaAuditAndroid")
        }
        setContentView(webView)

        showHtml(
            "<h2>Starting PharmaAudit OS...</h2>" +
            "<p>Initializing local database and server. Please wait a few seconds.</p>"
        )

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (webView.canGoBack()) {
                    webView.goBack()
                } else {
                    isEnabled = false
                    onBackPressedDispatcher.onBackPressed()
                }
            }
        })

        thread(start = true, isDaemon = true) {
            try {
                if (!Python.isStarted()) {
                    Python.start(AndroidPlatform(applicationContext))
                }
                val py = Python.getInstance()
                py.getModule("android_boot").callAttr("start", filesDir.absolutePath)
            } catch (t: Throwable) {
                val trace = TextUtils.htmlEncode(t.stackTraceToString())
                runOnUiThread {
                    showHtml(
                        "<h2 style='color:#b91c1c'>PharmaAudit OS Startup Error</h2>" +
                        "<pre style='white-space:pre-wrap;font-size:12px;'>$trace</pre>"
                    )
                }
            }
        }

        thread(start = true, isDaemon = true) {
            if (waitForServer(localUrl)) {
                runOnUiThread {
                    webView.loadUrl(localUrl)
                }
            }
        }
    }

    private val connectivityCallback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) {
            runOnUiThread { triggerWebSync() }
        }

        override fun onLost(network: Network) {
            runOnUiThread {
                webView.evaluateJavascript(
                    "window.dispatchEvent(new Event('offline'))",
                    null
                )
            }
        }
    }

    override fun onStart() {
        super.onStart()
        val connectivityManager =
            getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        connectivityManager.registerDefaultNetworkCallback(connectivityCallback)
        syncHandler.removeCallbacks(syncTicker)
        syncHandler.post(syncTicker)
    }

    override fun onStop() {
        syncHandler.removeCallbacks(syncTicker)
        val connectivityManager =
            getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        try {
            connectivityManager.unregisterNetworkCallback(connectivityCallback)
        } catch (_: Exception) {
        }
        super.onStop()
    }

    private fun isConnected(): Boolean {
        val manager = getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        val network = manager.activeNetwork ?: return false
        val capabilities = manager.getNetworkCapabilities(network) ?: return false
        return capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
    }

    private fun triggerWebSync() {
        if (!isConnected()) {
            webView.evaluateJavascript(
                "window.dispatchEvent(new Event('offline'))",
                null
            )
            return
        }
        webView.evaluateJavascript(
            "window.dispatchEvent(new Event('online'))",
            null
        )
    }

    inner class AndroidBridge {
        @JavascriptInterface
        fun platform(): String = "android"

        @JavascriptInterface
        fun getActivePharmacyId(): String? = androidVault.getActivePharmacyId()

        @JavascriptInterface
        fun setActivePharmacyId(pharmacyId: String?): String? =
            androidVault.setActivePharmacyId(pharmacyId)

        @JavascriptInterface
        fun getSnapshot(pharmacyId: String?, key: String?): String? =
            androidVault.getSnapshot(pharmacyId, key ?: "")

        @JavascriptInterface
        fun putSnapshot(pharmacyId: String?, key: String?, jsonValue: String?): Boolean =
            androidVault.putSnapshot(pharmacyId, key ?: "", jsonValue ?: "null")

        @JavascriptInterface
        fun clearTenant(pharmacyId: String?) =
            androidVault.clearTenant(pharmacyId)

        @JavascriptInterface
        fun getPendingSalesCount(pharmacyId: String?): Int =
            androidVault.getPendingSalesCount(pharmacyId)

        @JavascriptInterface
        fun commitOfflineSale(
            pharmacyId: String?,
            saleJson: String?,
            batchUpdatesJson: String?
        ): String =
            androidVault.commitOfflineSale(
                pharmacyId,
                saleJson ?: "{}",
                batchUpdatesJson ?: "[]"
            )
    }

    inner class AndroidPrintBridge {
        @JavascriptInterface
        fun printReceipt() {
            runOnUiThread {
                val printManager =
                    getSystemService(Context.PRINT_SERVICE) as? PrintManager
                if (printManager == null) {
                    return@runOnUiThread
                }
                printManager.print(
                    "PharmaAuditOS receipt",
                    webView.createPrintDocumentAdapter("PharmaAuditOS receipt"),
                    PrintAttributes.Builder()
                        .setMediaSize(PrintAttributes.MediaSize.ISO_A4)
                        .setMinMargins(PrintAttributes.Margins.NO_MARGINS)
                        .build()
                )
            }
        }

        @JavascriptInterface
        fun printEscPos(receiptText: String) {
            if (receiptText.isBlank()) return
            runOnUiThread {
                if (
                    Build.VERSION.SDK_INT >= Build.VERSION_CODES.S &&
                    ContextCompat.checkSelfPermission(
                        this@MainActivity,
                        Manifest.permission.BLUETOOTH_CONNECT
                    ) != PackageManager.PERMISSION_GRANTED
                ) {
                    pendingEscPosText = receiptText
                    ActivityCompat.requestPermissions(
                        this@MainActivity,
                        arrayOf(Manifest.permission.BLUETOOTH_CONNECT),
                        bluetoothPermissionRequest
                    )
                    return@runOnUiThread
                }
                chooseBluetoothPrinter(receiptText)
            }
        }
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == bluetoothPermissionRequest &&
            grantResults.firstOrNull() == PackageManager.PERMISSION_GRANTED
        ) {
            pendingEscPosText?.let(::chooseBluetoothPrinter)
        }
        pendingEscPosText = null
    }

    @SuppressLint("MissingPermission")
    private fun chooseBluetoothPrinter(receiptText: String) {
        val adapter = BluetoothAdapter.getDefaultAdapter()
        val pairedDevices = try {
            adapter?.bondedDevices?.toList().orEmpty()
        } catch (_: SecurityException) {
            emptyList()
        }
        if (pairedDevices.isEmpty()) {
            printEscPosFallback(receiptText)
            return
        }
        val labels = pairedDevices.map {
            "${it.name ?: "Bluetooth printer"} (${it.address})"
        }.toTypedArray()
        AlertDialog.Builder(this)
            .setTitle("Select ESC/POS printer")
            .setItems(labels) { _, index ->
                sendEscPos(pairedDevices[index], receiptText)
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun printEscPosFallback(receiptText: String) {
        runOnUiThread {
            webView.evaluateJavascript(
                "window.__paShowToast && window.__paShowToast('Pair a Bluetooth ESC/POS printer or use Android Print.', true)",
                null
            )
            val printManager =
                getSystemService(Context.PRINT_SERVICE) as? PrintManager
            printManager?.print(
                "PharmaAuditOS receipt",
                webView.createPrintDocumentAdapter("PharmaAuditOS receipt"),
                PrintAttributes.Builder()
                    .setMediaSize(PrintAttributes.MediaSize.ISO_A4)
                    .setMinMargins(PrintAttributes.Margins.NO_MARGINS)
                    .build()
            )
        }
    }

    @SuppressLint("MissingPermission")
    private fun sendEscPos(device: BluetoothDevice, receiptText: String) {
        thread(start = true, isDaemon = true) {
            var socket: BluetoothSocket? = null
            try {
                socket = device.createRfcommSocketToServiceRecord(serialPortProfile)
                socket.connect()
                socket.outputStream.use { output ->
                    output.write(byteArrayOf(0x1B.toByte(), 0x40.toByte()))
                    output.write(receiptText.toByteArray(Charsets.UTF_8))
                    output.write("\n\n\n".toByteArray(Charsets.UTF_8))
                    output.flush()
                }
            } catch (_: Exception) {
                runOnUiThread {
                    printEscPosFallback(receiptText)
                }
            } finally {
                try {
                    socket?.close()
                } catch (_: Exception) {
                }
            }
        }
    }

    private fun showHtml(body: String) {
        val html = "<html><body style='font-family:sans-serif;padding:24px;'>$body</body></html>"
        webView.loadDataWithBaseURL(null, html, "text/html", "utf-8", null)
    }

    private fun waitForServer(targetUrl: String, timeoutMs: Long = 35000L): Boolean {
        val deadline = System.currentTimeMillis() + timeoutMs
        while (System.currentTimeMillis() < deadline) {
            try {
                val conn = URL(targetUrl).openConnection() as HttpURLConnection
                conn.connectTimeout = 1000
                conn.readTimeout = 1000
                if (conn.responseCode < 500) {
                    conn.disconnect()
                    return true
                }
                conn.disconnect()
            } catch (_: Exception) {
                Thread.sleep(300)
            }
        }
        return false
    }
}
