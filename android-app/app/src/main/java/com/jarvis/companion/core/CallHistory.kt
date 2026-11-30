package com.jarvis.companion.core

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.util.UUID

data class CallRecord(val id: String, val started: Long, val ended: Long = 0L, val missed: Boolean = false)

class CallHistory(context: Context) {
    private val prefs = context.getSharedPreferences("call_history", Context.MODE_PRIVATE)
    fun records(): List<CallRecord> = runCatching { val a = JSONArray(prefs.getString("records", "[]")); (0 until a.length()).map { val j = a.getJSONObject(it); CallRecord(j.getString("id"), j.getLong("started"), j.optLong("ended"), j.optBoolean("missed")) } }.getOrDefault(emptyList()).sortedByDescending { it.started }
    fun begin(): String { val id = UUID.randomUUID().toString(); save(records() + CallRecord(id, System.currentTimeMillis())); return id }
    fun end(id: String) { save(records().map { if (it.id == id) it.copy(ended = System.currentTimeMillis()) else it }) }
    fun missed() { save(records() + CallRecord(UUID.randomUUID().toString(), System.currentTimeMillis(), missed = true)) }
    private fun save(items: List<CallRecord>) { val a = JSONArray(); items.take(100).forEach { a.put(JSONObject().put("id", it.id).put("started", it.started).put("ended", it.ended).put("missed", it.missed)) }; prefs.edit().putString("records", a.toString()).apply() }
}
