package com.jarvis.companion.core

import android.util.Base64
import okhttp3.*
import org.json.JSONObject
import java.util.concurrent.TimeUnit

/** Direct Gemini Live connection used only for phone-only calls.
 * The key is supplied by the user and stored in BridgeClient's encrypted prefs;
 * no credential is shipped in the application binary. */
class PhoneGeminiLiveClient(
    private val apiKey: String,
    private val onAudio: (ByteArray) -> Unit,
    private val onState: (String) -> Unit,
) {
    private val http = OkHttpClient.Builder().pingInterval(20, TimeUnit.SECONDS).build()
    private var socket: WebSocket? = null
    private val model = "models/gemini-2.5-flash-native-audio-latest"

    fun connect() {
        if (apiKey.isBlank()) { onState("missing_key"); return }
        val url = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key=" +
            java.net.URLEncoder.encode(apiKey, "UTF-8")
        socket = http.newWebSocket(Request.Builder().url(url).build(), object : WebSocketListener() {
            override fun onOpen(ws: WebSocket, response: Response) {
                onState("connected")
                val setup = JSONObject().put("setup", JSONObject()
                    .put("model", model)
                    .put("generation_config", JSONObject().put("response_modalities", org.json.JSONArray().put("AUDIO")))
                    .put("system_instruction", JSONObject().put("parts", org.json.JSONArray().put(JSONObject().put("text", "You are Jarvis, a concise helpful voice assistant. This is a phone-only call; do not claim to control the user's PC.")))))
                ws.send(setup.toString())
            }
            override fun onMessage(ws: WebSocket, text: String) {
                runCatching {
                    val root = JSONObject(text)
                    val setupError = root.optJSONObject("setupComplete")
                    val content = root.optJSONObject("serverContent") ?: return
                    val turn = content.optJSONObject("modelTurn") ?: return
                    val parts = turn.optJSONArray("parts") ?: return
                    for (i in 0 until parts.length()) {
                        val inline = parts.optJSONObject(i)?.optJSONObject("inlineData") ?: continue
                        val data = inline.optString("data")
                        if (data.isNotBlank()) onAudio(Base64.decode(data, Base64.DEFAULT))
                    }
                }.onFailure { onState("error:${it.message ?: "invalid response"}") }
            }
            override fun onFailure(ws: WebSocket, t: Throwable, response: Response?) { onState("offline:${t.message ?: "network error"}") }
            override fun onClosed(ws: WebSocket, code: Int, reason: String) { onState("closed") }
        })
    }

    fun sendAudio(bytes: ByteArray) {
        val media = JSONObject().put("mime_type", "audio/pcm;rate=16000").put("data", Base64.encodeToString(bytes, Base64.NO_WRAP))
        socket?.send(JSONObject().put("realtime_input", JSONObject().put("media_chunks", org.json.JSONArray().put(media))).toString())
    }

    fun end() { socket?.close(1000, "ended"); socket = null }
}
