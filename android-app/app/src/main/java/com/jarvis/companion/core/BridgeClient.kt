package com.jarvis.companion.core

import android.content.Context
import android.util.Base64
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.*
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.MediaType.Companion.toMediaType
import org.json.JSONObject
import org.json.JSONArray
import java.io.File
import java.util.UUID
import java.util.concurrent.TimeUnit

data class BridgeStatus(val online: Boolean = false, val lastSeen: String = "Never", val gemini: String = "Unknown", val reason: String = "")

class BridgeClient(private val context: Context) {
    private val prefs = EncryptedSharedPreferences.create(
        context,
        "bridge",
        MasterKey.Builder(context).setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build(),
        EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
        EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
    )
    private val _status = MutableStateFlow(BridgeStatus())
    val status: StateFlow<BridgeStatus> = _status
    private val http = OkHttpClient.Builder().pingInterval(20, TimeUnit.SECONDS).build()
    private var socket: WebSocket? = null

    fun configure(baseUrl: String, token: String) { prefs.edit().putString("url", baseUrl.trimEnd('/')).putString("token", token).apply() }
    fun deviceId(): String = prefs.getString("device_id", null) ?: UUID.randomUUID().toString().also { prefs.edit().putString("device_id", it).apply() }
    fun savedUrl() = prefs.getString("url", "") ?: ""
    fun savedToken() = prefs.getString("token", "") ?: ""
    /** Optional phone-only Gemini key. It is encrypted with Android Keystore and is
     * used only when the PC bridge is unavailable. It is never bundled in the APK. */
    fun phoneGeminiKey(): String = prefs.getString("phone_gemini_key", "") ?: ""
    fun setPhoneGeminiKey(value: String) { prefs.edit().putString("phone_gemini_key", value.trim()).apply() }
    fun pair(baseUrl: String, masterToken: String, name: String, onResult: (Boolean, String) -> Unit) {
        val cleanUrl = baseUrl.trimEnd('/')
        val body = JSONObject().put("device_id", deviceId()).put("name", name).toString().toRequestBody()
        val req = Request.Builder().url("$cleanUrl/api/mobile/pair").header("X-Jarvis-Token", masterToken).post(body).build()
        http.newCall(req).enqueue(object : Callback {
            override fun onFailure(call: Call, e: java.io.IOException) { onResult(false, "Pairing failed: ${e.message ?: "network error"}") }
            override fun onResponse(call: Call, response: Response) { response.use { val text = it.body?.string().orEmpty(); if (!it.isSuccessful) onResult(false, "Pairing rejected") else { val json = JSONObject(text); configure(cleanUrl, json.optString("device_token")); onResult(true, "Device paired securely") } } }
        })
    }
    fun revoke() {
        if (configured()) runCatching { request("POST", "/api/mobile/revoke").close() }
        socket?.close(1000, "revoked"); socket = null; prefs.edit().clear().apply(); _status.value = BridgeStatus()
    }
    fun configured() = !prefs.getString("url", "").isNullOrBlank() && !prefs.getString("token", "").isNullOrBlank()
    private fun url() = prefs.getString("url", "")!!
    private fun token() = prefs.getString("token", "")!!

    fun heartbeat(onDone: ((Boolean) -> Unit)? = null) {
        if (!configured()) { onDone?.invoke(false); return }
        val req = Request.Builder().url("${url()}/api/mobile/status").header("X-Jarvis-Token", token()).get().build()
        http.newCall(req).enqueue(object : Callback {
            override fun onFailure(call: Call, e: java.io.IOException) { _status.value = BridgeStatus(false, "Offline", "Unknown", "PC cannot be reached. Check that Tailscale is connected on this phone and both devices use the same tailnet."); onDone?.invoke(false) }
            override fun onResponse(call: Call, response: Response) {
                response.use {
                    val body = it.body?.string().orEmpty()
                    val online = it.isSuccessful
                    val reason = when {
                        online -> ""
                        it.code == 401 || it.code == 403 -> "Pairing token was rejected. Re-pair this phone with the PC."
                        it.code >= 500 -> "The PC bridge reported a server error; Jarvis will retry automatically."
                        else -> "The PC bridge returned HTTP ${it.code}; Jarvis will retry automatically."
                    }
                    if (online) {
                        _status.value = BridgeStatus(true, "Now", runCatching { JSONObject(body).optString("gemini", "Online") }.getOrDefault("Online"), "")
                        flushQueue()
                        flushMessageQueue()
                    } else {
                        _status.value = BridgeStatus(false, "Offline", "Unknown", reason)
                    }
                    onDone?.invoke(online)
                }
            }
        })
    }

    fun connectCall(onEvent: (String, ByteArray?) -> Unit) {
        // Tailscale Serve exposes the Live bridge as /live on the same HTTPS
        // origin as the dashboard; this avoids a second insecure phone port.
        val wsBase = url().trimEnd('/').replaceFirst("https://", "wss://").replaceFirst("http://", "ws://")
        val request = Request.Builder().url("$wsBase/live?token=${token()}").build()
        socket = http.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) { onEvent("connected", null) }
            override fun onMessage(webSocket: WebSocket, text: String) { onEvent(text, null) }
            override fun onMessage(webSocket: WebSocket, bytes: okio.ByteString) { onEvent("audio", bytes.toByteArray()) }
            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) { onEvent("offline", null) }
        })
    }
    fun sendAudio(bytes: ByteArray) { socket?.send(okio.ByteString.of(*bytes)) }
    /**
     * Sends a text message to the PC if the bridge is online, otherwise queues it locally.
     * The queue is persisted in the app's private files directory and flushed on the next successful heartbeat.
     */
    fun sendOrQueue(text: String) {
        if (configured() && _status.value.online) {
            sendText(text)
        } else {
            queueMessage(text)
        }
    }

    private val queueFile = File(context.filesDir, "queued_messages.json")

    private fun queueMessage(text: String) {
        val arr = if (queueFile.exists()) JSONArray(queueFile.readText()) else JSONArray()
        arr.put(text)
        queueFile.writeText(arr.toString())
    }

    private fun flushQueue() {
        if (!queueFile.exists()) return
        try {
            val arr = JSONArray(queueFile.readText())
            for (i in 0 until arr.length()) {
                sendText(arr.getString(i))
            }
            queueFile.delete()
        } catch (e: Exception) {
            // ignore – will retry on next heartbeat
        }
    }

    fun sendText(text: String) { socket?.send(JSONObject().put("type", "text").put("text", text).toString()) }

    // ── Offline inbox-message queue ─────────────────────────────────────────
    private val messageQueueFile = File(context.filesDir, "queued_pc_messages.json")

    /**
     * Send a text message to the PC inbox via HTTP POST /api/mobile/message.
     * If the PC is unreachable the message is persisted to disk and will be
     * automatically flushed on the next successful heartbeat.
     */
    fun sendMessageOrQueue(text: String, onResult: (Boolean, String) -> Unit) {
        if (configured() && _status.value.online) {
            try {
                val body = JSONObject().put("text", text).toString()
                    .toByteArray().toRequestBody("application/json".toMediaType())
                request("POST", "/api/mobile/message", body).use { response ->
                    val respBody = response.body?.string().orEmpty()
                    if (!response.isSuccessful) {
                        // Server rejected – still queue so nothing is lost
                        enqueueLocalMessage(text)
                        onResult(false, runCatching { JSONObject(respBody).optString("error", "PC rejected") }.getOrDefault("PC rejected"))
                    } else {
                        val filename = runCatching { JSONObject(respBody).optString("filename", "message.txt") }.getOrDefault("message.txt")
                        onResult(true, "Saved to from phone/$filename")
                    }
                }
            } catch (e: Exception) {
                enqueueLocalMessage(text)
                onResult(true, "Queued — will deliver when PC reconnects")
            }
        } else {
            enqueueLocalMessage(text)
            onResult(true, "Queued — will deliver when PC reconnects")
        }
    }

    private fun enqueueLocalMessage(text: String) {
        try {
            val arr = if (messageQueueFile.exists()) JSONArray(messageQueueFile.readText()) else JSONArray()
            arr.put(JSONObject().put("text", text).put("queued_at", System.currentTimeMillis()))
            messageQueueFile.writeText(arr.toString())
        } catch (_: Exception) { }
    }

    private fun flushMessageQueue() {
        if (!messageQueueFile.exists()) return
        try {
            val arr = JSONArray(messageQueueFile.readText())
            if (arr.length() == 0) { messageQueueFile.delete(); return }
            val delivered = mutableListOf<Int>()
            for (i in 0 until arr.length()) {
                try {
                    val item = arr.getJSONObject(i)
                    val body = item.getString("text").toByteArray().toRequestBody("application/json".toMediaType())
                    // Re-wrap as the expected JSON payload
                    val payload = JSONObject().put("text", item.getString("text")).toString()
                        .toByteArray().toRequestBody("application/json".toMediaType())
                    request("POST", "/api/mobile/message", payload).use { r ->
                        if (r.isSuccessful) delivered.add(i)
                    }
                } catch (_: Exception) { break } // stop on first network failure
            }
            if (delivered.size == arr.length()) {
                messageQueueFile.delete()
            } else if (delivered.isNotEmpty()) {
                // Remove only what was delivered
                val remaining = JSONArray()
                for (i in 0 until arr.length()) { if (i !in delivered) remaining.put(arr.getJSONObject(i)) }
                messageQueueFile.writeText(remaining.toString())
            }
        } catch (_: Exception) { }
    }
    // ───────────────────────────────────────────────────────────────────────

    suspend fun chat(text: String, history: List<Pair<String, String>> = emptyList()): String = withContext(Dispatchers.IO) {
        val context = org.json.JSONArray()
        history.takeLast(12).forEach { (role, value) -> context.put(JSONObject().put("role", role).put("text", value.take(2000))) }
        val body = JSONObject().put("text", text).put("history", context).toString().toRequestBody()
        request("POST", "/api/chat", body).use { response ->
            val payload = JSONObject(response.body?.string().orEmpty().ifBlank { "{}" })
            if (!response.isSuccessful) error(payload.optString("error", "Jarvis could not answer"))
            payload.optString("reply", "Jarvis returned an empty reply")
        }
    }
    fun endCall() { socket?.send(JSONObject().put("type", "end").toString()); socket?.close(1000, "ended"); socket = null }
    fun authHeader() = "X-Jarvis-Token" to token()
    fun baseUrl() = url()
    fun configuredToken() = token()
    fun request(method: String, path: String, body: RequestBody? = null): Response {
        val builder = Request.Builder().url("${url()}$path").header("X-Jarvis-Token", token())
        when (method) { "POST" -> builder.post(body ?: "".toRequestBody()); "PUT" -> builder.put(body ?: "".toRequestBody()) }
        return http.newCall(builder.build()).execute()
    }

    suspend fun getSettings(): JSONObject? = withContext(Dispatchers.IO) {
        runCatching {
            request("GET", "/api/settings").use { resp ->
                if (!resp.isSuccessful) null else JSONObject(resp.body?.string() ?: "{}")
            }
        }.getOrNull()
    }

    suspend fun updateSettings(payload: JSONObject): Boolean = withContext(Dispatchers.IO) {
        runCatching {
            val body = payload.toString().toRequestBody()
            request("POST", "/api/settings", body).use { it.isSuccessful }
        }.getOrDefault(false)
    }
}

private fun String.toRequestBody() = toByteArray().toRequestBody("application/json".toMediaType())
