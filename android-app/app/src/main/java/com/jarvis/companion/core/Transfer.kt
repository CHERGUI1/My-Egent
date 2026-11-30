package com.jarvis.companion.core

import android.content.Context
import androidx.work.*
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import org.json.JSONObject
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.MediaType.Companion.toMediaType
import java.io.File
import java.util.UUID

enum class TransferState { QUEUED, TRANSFERRING, DELIVERED, OPENED, FAILED, CANCELLED }
data class Transfer(val id: String, val name: String, val direction: String, val state: TransferState, val progress: Int, val error: String = "")

class TransferStore(context: Context) {
    private val appContext = context.applicationContext
    private val prefs = EncryptedSharedPreferences.create(
        context,
        "transfers_secure",
        MasterKey.Builder(context).setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build(),
        EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
        EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
    )
    private val _items = MutableStateFlow(load())
    val items: StateFlow<List<Transfer>> = _items
    fun add(name: String, direction: String, path: String): String { val id = UUID.randomUUID().toString(); prefs.edit().putString("path:$id", path).apply(); save(_items.value + Transfer(id, name, direction, TransferState.QUEUED, 0)); return id }
    fun enqueueUpload(name: String, path: String): String { val id = add(name, "Phone → PC", path); enqueue(id); return id }
    fun retry(id: String) { update(id, TransferState.QUEUED, 0); enqueue(id) }
    fun cancel(id: String) { WorkManager.getInstance(appContext).cancelUniqueWork("transfer-$id"); update(id, TransferState.CANCELLED, _items.value.firstOrNull { it.id == id }?.progress ?: 0) }
    private fun enqueue(id: String) { WorkManager.getInstance(appContext).enqueueUniqueWork("transfer-$id", ExistingWorkPolicy.REPLACE, OneTimeWorkRequestBuilder<TransferWorker>().setInputData(workDataOf("id" to id)).setConstraints(Constraints.Builder().setRequiredNetworkType(if (appContext.getSharedPreferences("settings", Context.MODE_PRIVATE).getBoolean("wifi_only", true)) NetworkType.UNMETERED else NetworkType.CONNECTED).build()).build()) }
    fun update(id: String, state: TransferState, progress: Int, error: String = "") { save(_items.value.map { if (it.id == id) it.copy(state = state, progress = progress, error = error) else it }) }
    fun path(id: String) = prefs.getString("path:$id", "") ?: ""
    private fun load(): List<Transfer> = prefs.getStringSet("ids", emptySet())!!.mapNotNull { id -> prefs.getString("item:$id", null)?.let { decode(id, it) } }
    private fun save(items: List<Transfer>) { prefs.edit().putStringSet("ids", items.map { it.id }.toSet()).apply { items.forEach { putString("item:${it.id}", encode(it)) } }.apply(); _items.value = items }
    private fun encode(t: Transfer) = JSONObject().put("name", t.name).put("direction", t.direction).put("state", t.state.name).put("progress", t.progress).put("error", t.error).toString()
    private fun decode(id: String, s: String): Transfer? = runCatching { val j = JSONObject(s); Transfer(id, j.optString("name"), j.optString("direction"), TransferState.valueOf(j.optString("state")), j.optInt("progress"), j.optString("error")) }.getOrNull()
}

class TransferWorker(appContext: Context, params: WorkerParameters) : CoroutineWorker(appContext, params) {
    override suspend fun doWork(): Result { val id = inputData.getString("id") ?: return Result.failure(); val store = TransferStore(applicationContext); val file = File(store.path(id)); if (!file.isFile) { store.update(id, TransferState.FAILED, 0, "File unavailable"); return Result.failure() }; val bridge = BridgeClient(applicationContext); store.update(id, TransferState.TRANSFERRING, 0); val chunk = 1024 * 1024; var offset = 0L; return try { bridge.request("GET", "/api/mobile/transfer/$id/progress").use { response -> if (response.isSuccessful) offset = JSONObject(response.body?.string() ?: "{}").optLong("offset", 0L) }; file.inputStream().use { input -> input.skip(offset); while (offset < file.length()) { val size = minOf(chunk.toLong(), file.length() - offset).toInt(); val bytes = ByteArray(size); input.read(bytes); val body = bytes.toRequestBody(); bridge.request("POST", "/api/mobile/transfer/$id/chunk?offset=$offset&total=${file.length()}&name=${java.net.URLEncoder.encode(file.name, "UTF-8")}", body).use { response -> if (!response.isSuccessful) error("HTTP ${response.code}") }; offset += size; store.update(id, TransferState.TRANSFERRING, ((offset * 100) / file.length()).toInt()) } }; store.update(id, TransferState.DELIVERED, 100); Result.success() } catch (e: Exception) { if (runAttemptCount < 5) Result.retry() else { store.update(id, TransferState.FAILED, ((offset * 100) / file.length()).toInt(), e.message ?: "Transfer failed"); Result.failure() } } }
}

class BridgeMonitorWorker(appContext: Context, params: WorkerParameters) : CoroutineWorker(appContext, params) {
    override suspend fun doWork(): Result = try {
        val bridge = BridgeClient(applicationContext); bridge.heartbeat(); bridge.request("GET", "/api/mobile/alerts").use { response ->
            if (response.isSuccessful) { val root = JSONObject(response.body?.string() ?: "{}"); val alerts = root.optJSONArray("alerts"); val ids = mutableListOf<String>(); for (i in 0 until (alerts?.length() ?: 0)) { val item = alerts!!.getJSONObject(i); ids += item.optString("id"); val type = item.optString("type"); if (type == "incoming_call") applicationContext.startForegroundService(android.content.Intent(applicationContext, com.jarvis.companion.call.CallService::class.java).setAction(com.jarvis.companion.call.CallService.ACTION_RING)) else NotificationHelper.show(applicationContext, item.optString("title", "Jarvis"), item.optString("message", "New Jarvis update")) }; if (ids.isNotEmpty()) bridge.request("POST", "/api/mobile/alerts/ack", JSONObject().put("ids", org.json.JSONArray(ids)).toString().toRequestBody("application/json".toMediaType())).close() }
        }; Result.success()
    } catch (_: Exception) { Result.retry() }
}

object BridgeMonitor { fun start(context: Context) { WorkManager.getInstance(context).enqueueUniquePeriodicWork("jarvis-bridge-monitor", ExistingPeriodicWorkPolicy.UPDATE, PeriodicWorkRequestBuilder<BridgeMonitorWorker>(15, java.util.concurrent.TimeUnit.MINUTES).setConstraints(Constraints.Builder().setRequiredNetworkType(if (context.applicationContext.getSharedPreferences("settings", Context.MODE_PRIVATE).getBoolean("wifi_only", true)) NetworkType.UNMETERED else NetworkType.CONNECTED).build()).build()) } }

object NotificationHelper {
    const val UPDATE_CHANNEL = "jarvis_updates"
    fun ensureUpdateChannel(context: Context) { val manager = context.getSystemService(android.app.NotificationManager::class.java); if (manager.getNotificationChannel(UPDATE_CHANNEL) == null) manager.createNotificationChannel(android.app.NotificationChannel(UPDATE_CHANNEL, "Jarvis updates", android.app.NotificationManager.IMPORTANCE_DEFAULT)) }
    fun foreground(context: Context): android.app.Notification { ensureUpdateChannel(context); return androidx.core.app.NotificationCompat.Builder(context, UPDATE_CHANNEL).setSmallIcon(android.R.drawable.ic_dialog_info).setContentTitle("JARVIS connected").setContentText("Monitoring the private PC bridge").setOngoing(true).setCategory(androidx.core.app.NotificationCompat.CATEGORY_SERVICE).build() }
    fun show(context: Context, title: String, message: String) { val manager = context.getSystemService(android.app.NotificationManager::class.java); ensureUpdateChannel(context); manager.notify((title + message).hashCode(), androidx.core.app.NotificationCompat.Builder(context, UPDATE_CHANNEL).setSmallIcon(android.R.drawable.ic_dialog_info).setContentTitle(title).setContentText(message).setAutoCancel(true).build()) }
}