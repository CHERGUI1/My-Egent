package com.jarvis.companion.core

import android.app.Service
import android.content.Intent
import android.os.IBinder
import androidx.core.app.ServiceCompat
import kotlinx.coroutines.*
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject

class BridgeMonitorService : Service() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    override fun onCreate() { super.onCreate(); startForeground(4201, NotificationHelper.foreground(this)); scope.launch { while (isActive) { poll(); delay(7_000) } } }
    private suspend fun poll() { runCatching {
        val bridge = BridgeClient(this@BridgeMonitorService)
        if (!bridge.configured()) return
        bridge.request("GET", "/api/mobile/alerts").use { response ->
            if (!response.isSuccessful) return
            val alerts = JSONObject(response.body?.string() ?: "{}").optJSONArray("alerts") ?: return
            val ids = mutableListOf<String>()
            for (i in 0 until alerts.length()) {
                val item = alerts.getJSONObject(i)
                ids += item.optString("id")
                if (item.optString("type") == "incoming_call") startForegroundService(Intent(this@BridgeMonitorService, com.jarvis.companion.call.CallService::class.java).setAction(com.jarvis.companion.call.CallService.ACTION_RING))
                else NotificationHelper.show(this@BridgeMonitorService, item.optString("title", "Jarvis"), item.optString("message", "New Jarvis update"))
            }
            if (ids.isNotEmpty()) {
                val body = JSONObject().put("ids", org.json.JSONArray(ids)).toString().toRequestBody("application/json".toMediaType())
                bridge.request("POST", "/api/mobile/alerts/ack", body).close()
            }
        }
    } }
    override fun onDestroy() { scope.cancel(); super.onDestroy() }
    override fun onBind(intent: Intent?): IBinder? = null
}
