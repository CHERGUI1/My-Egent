package com.jarvis.companion.core

import android.content.Context
import android.net.Uri
import androidx.documentfile.provider.DocumentFile
import org.json.JSONArray

/** Persistent user-granted access to ordinary shared-storage folders. */
class PhoneFolderAccess(private val context: Context) {
    private val prefs = context.getSharedPreferences("phone_folder_access", Context.MODE_PRIVATE)
    private val key = "roots"
    fun roots(): List<String> = runCatching {
        val array = JSONArray(prefs.getString(key, "[]"))
        (0 until array.length()).mapNotNull { array.optString(it).takeIf(String::isNotBlank) }
    }.getOrDefault(emptyList())
    fun add(uri: Uri): Boolean {
        if (!isSafeUserFolder(uri)) return false
        return runCatching {
            context.contentResolver.takePersistableUriPermission(uri, android.content.Intent.FLAG_GRANT_READ_URI_PERMISSION or android.content.Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
            prefs.edit().putString(key, JSONArray((roots() + uri.toString()).distinct()).toString()).apply()
            true
        }.getOrDefault(false)
    }
    fun remove(uriString: String) {
        runCatching { context.contentResolver.releasePersistableUriPermission(Uri.parse(uriString), android.content.Intent.FLAG_GRANT_READ_URI_PERMISSION or android.content.Intent.FLAG_GRANT_WRITE_URI_PERMISSION) }
        prefs.edit().putString(key, JSONArray(roots().filterNot { it == uriString }).toString()).apply()
    }
    fun clear() { roots().forEach(::remove) }
    fun displayName(uriString: String): String = runCatching { DocumentFile.fromTreeUri(context, Uri.parse(uriString))?.name ?: "Selected folder" }.getOrDefault("Selected folder")
    private fun isSafeUserFolder(uri: Uri): Boolean {
        val text = uri.toString().lowercase()
        if (text.contains("/android/data") || text.contains("/android/obb") || text.contains("/android/private")) return false
        val name = DocumentFile.fromTreeUri(context, uri)?.name?.lowercase().orEmpty()
        if (name.startsWith(".") || name in setOf("system", "data", "obb")) return false
        return DocumentFile.fromTreeUri(context, uri)?.canRead() == true
    }
}
