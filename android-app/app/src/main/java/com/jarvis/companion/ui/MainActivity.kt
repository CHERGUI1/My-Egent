package com.jarvis.companion.ui

import android.Manifest
import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.net.Uri
import android.os.Bundle
import android.provider.MediaStore
import android.provider.Settings
import android.media.projection.MediaProjectionManager
import android.speech.RecognizerIntent
import android.util.Base64
import androidx.fragment.app.FragmentActivity
import androidx.biometric.BiometricPrompt
import androidx.biometric.BiometricManager
import androidx.core.content.ContextCompat
import androidx.activity.compose.setContent
import androidx.activity.compose.BackHandler
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.compose.animation.*
import androidx.compose.animation.core.tween
import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.animateDpAsState
import androidx.compose.animation.animateColorAsState
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.draw.clip
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.Image
import androidx.compose.foundation.pager.HorizontalPager
import androidx.compose.foundation.pager.rememberPagerState
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.gestures.detectHorizontalDragGestures
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.foundation.rememberScrollState
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.Font
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.media3.common.MediaItem
import androidx.media3.common.Player
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.ui.PlayerView
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import com.jarvis.companion.call.CallNotifications
import com.jarvis.companion.call.CallService
import com.jarvis.companion.core.*
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import org.json.JSONArray
import java.net.URLEncoder

private val Navy = Color(0xFF08111F)
private val Surface = Color(0xFF101D2E)
private val Raised = Color(0xFF172940)
private val Cyan = Color(0xFF54D9FF)
private val Green = Color(0xFF52D99A)
private val Muted = Color(0xFF9CB1C8)

private data class ChatMessage(val role: String, val text: String, val id: String = "", val attachmentId: String = "", val filename: String = "", val mime: String = "", val size: Long = 0L, val timestamp: String = "")

class MainActivity : FragmentActivity() {
    private lateinit var bridge: BridgeClient
    private lateinit var transferStore: TransferStore
    private val permissions = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { }
    private val picker = registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri -> uri?.let { importAndQueue(it) } }
    companion object {
        private const val REQ_CODE_FOLDER = 4201
    }
    private var onFolderSelected: ((Uri?) -> Unit)? = null
    fun launchFolderPicker(cb: (Uri?) -> Unit) {
        onFolderSelected = cb
        val intent = Intent(Intent.ACTION_OPEN_DOCUMENT_TREE)
        startActivityForResult(intent, REQ_CODE_FOLDER)
    }
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == REQ_CODE_FOLDER) {
            val uri = if (resultCode == android.app.Activity.RESULT_OK) data?.data else null
            onFolderSelected?.invoke(uri)
        }
    }

    
    private var isAuthenticated by mutableStateOf(false)

    private fun promptBiometric() {
        val prefs = getSharedPreferences("settings", Context.MODE_PRIVATE)
        val appLockEnabled = prefs.getBoolean("app_lock", false)
        if (!appLockEnabled) {
            isAuthenticated = true
            return
        }

        val executor = ContextCompat.getMainExecutor(this)
        val biometricPrompt = BiometricPrompt(this, executor, object : BiometricPrompt.AuthenticationCallback() {
            override fun onAuthenticationSucceeded(result: BiometricPrompt.AuthenticationResult) {
                super.onAuthenticationSucceeded(result)
                isAuthenticated = true
            }
            override fun onAuthenticationError(errorCode: Int, errString: CharSequence) {
                super.onAuthenticationError(errorCode, errString)
                if (errorCode == BiometricPrompt.ERROR_USER_CANCELED || errorCode == BiometricPrompt.ERROR_NEGATIVE_BUTTON) {
                    finish()
                }
            }
        })

        val promptInfo = BiometricPrompt.PromptInfo.Builder()
            .setTitle("J.A.R.V.I.S. Secure Access")
            .setSubtitle("Verify your identity to unlock JARVIS Companion")
            .setAllowedAuthenticators(BiometricManager.Authenticators.BIOMETRIC_STRONG or BiometricManager.Authenticators.DEVICE_CREDENTIAL)
            .build()

        biometricPrompt.authenticate(promptInfo)
    }

    override fun onResume() {
        super.onResume()
        val prefs = getSharedPreferences("settings", Context.MODE_PRIVATE)
        if (prefs.getBoolean("app_lock", false) && !isAuthenticated) {
            promptBiometric()
        } else {
            isAuthenticated = true
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.R) {
            val modes = display?.supportedModes ?: emptyArray()
            val maxMode = modes.maxByOrNull { it.refreshRate }
            if (maxMode != null) {
                window.attributes = window.attributes.apply {
                    preferredDisplayModeId = maxMode.modeId
                }
            }
        } else if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.M) {
            val modes = windowManager.defaultDisplay.supportedModes
            val maxMode = modes.maxByOrNull { it.refreshRate }
            if (maxMode != null) {
                window.attributes = window.attributes.apply {
                    preferredDisplayModeId = maxMode.modeId
                }
            }
        }
        bridge = BridgeClient(this)
        intent.getStringExtra("bridge_url")?.let { bridge.pair(it, intent.getStringExtra("bridge_token") ?: bridge.savedToken(), android.os.Build.MODEL) { _, _ -> } }
        transferStore = TransferStore(this)
        CallNotifications.channel(this)
        BridgeMonitor.start(this)
        androidx.core.content.ContextCompat.startForegroundService(this, Intent(this, BridgeMonitorService::class.java))
        permissions.launch(arrayOf(Manifest.permission.POST_NOTIFICATIONS, Manifest.permission.RECORD_AUDIO))
        setContent {
            JarvisTheme {
                if (isAuthenticated) {
                    App(bridge, transferStore, onPickFile = { picker.launch(arrayOf("*/*")) }, onPickFolder = { cb -> launchFolderPicker(cb) })
                } else {
                    Surface(color = Navy, modifier = Modifier.fillMaxSize()) {
                        Box(contentAlignment = Alignment.Center, modifier = Modifier.fillMaxSize()) {
                            Column(horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(16.dp)) {
                                Icon(Icons.Default.Lock, null, tint = Cyan, modifier = Modifier.size(54.dp))
                                Text("JARVIS Companion Locked", color = Color.White, style = MaterialTheme.typography.titleLarge)
                                Text("Biometric or device PIN required", color = Muted, style = MaterialTheme.typography.bodyMedium)
                                Button(onClick = { promptBiometric() }, colors = ButtonDefaults.buttonColors(containerColor = Cyan)) {
                                    Text("Unlock with Fingerprint / PIN", color = Navy)
                                }
                            }
                        }
                    }
                }
            }
        }
        if (bridge.configured()) bridge.heartbeat()
    }

    private fun importAndQueue(uri: Uri) {
        val name = contentResolver.query(uri, null, null, null, null)?.use { cursor ->
            val index = cursor.getColumnIndex(android.provider.OpenableColumns.DISPLAY_NAME)
            if (cursor.moveToFirst() && index >= 0) cursor.getString(index) else "phone-upload"
        } ?: "phone-upload"
        val safe = name.replace(Regex("[^A-Za-z0-9._-]"), "_")
        val target = java.io.File(cacheDir, "upload-${System.currentTimeMillis()}-$safe")
        contentResolver.openInputStream(uri)?.use { input -> target.outputStream().use { output -> input.copyTo(output) } }
        transferStore.enqueueUpload(name, target.absolutePath)
    }
}

private suspend fun savePcFile(context: Context, bridge: BridgeClient, path: String) {
    bridge.request("GET", "/api/file?path=${URLEncoder.encode(path, "UTF-8")}").use { response ->
        if (!response.isSuccessful) error("PC file unavailable")
        val name = path.substringAfterLast('\\').substringAfterLast('/').ifBlank { "jarvis-download" }
        val values = android.content.ContentValues().apply { put(MediaStore.MediaColumns.DISPLAY_NAME, name); put(MediaStore.MediaColumns.MIME_TYPE, "application/octet-stream"); put(MediaStore.MediaColumns.RELATIVE_PATH, "Download/JARVIS") }
        val target = context.contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: error("Storage unavailable")
        context.contentResolver.openOutputStream(target)?.use { it.write(response.body?.bytes() ?: ByteArray(0)) } ?: error("Storage unavailable")
    }
}

private suspend fun savePcScreenshot(context: Context, bridge: BridgeClient) {
    bridge.request("GET", "/api/screenshot").use { response ->
        if (!response.isSuccessful) error("Screenshot unavailable")
        val data = JSONObject(response.body?.string() ?: "{}").optString("data_url")
        val bytes = Base64.decode(data.substringAfter("base64,"), Base64.DEFAULT)
        val values = android.content.ContentValues().apply { put(MediaStore.Images.Media.DISPLAY_NAME, "jarvis-pc-${System.currentTimeMillis()}.png"); put(MediaStore.Images.Media.MIME_TYPE, "image/png"); put(MediaStore.Images.Media.RELATIVE_PATH, "Pictures/JARVIS") }
        val target = context.contentResolver.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values) ?: error("Storage unavailable")
        context.contentResolver.openOutputStream(target)?.use { it.write(bytes) } ?: error("Storage unavailable")
    }
}

private suspend fun saveChatAttachment(context: Context, bridge: BridgeClient, item: ChatMessage, onProgress: (String) -> Unit) {
    if (item.attachmentId.isBlank()) error("Attachment is unavailable")
    withContext(Dispatchers.Main) { onProgress("Downloading ${item.filename.ifBlank { "attachment" }}...") }
    bridge.request("GET", "/api/mobile/chat/attachment?id=${URLEncoder.encode(item.attachmentId, "UTF-8")}").use { response ->
        if (!response.isSuccessful) error("Attachment unavailable")
        val name = item.filename.ifBlank { "jarvis-attachment" }.replace(Regex("[^A-Za-z0-9._-]"), "_")
        val values = android.content.ContentValues().apply { put(MediaStore.MediaColumns.DISPLAY_NAME, name); put(MediaStore.MediaColumns.MIME_TYPE, item.mime.ifBlank { "application/octet-stream" }); put(MediaStore.MediaColumns.RELATIVE_PATH, "Download/JARVIS") }
        val target = context.contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: error("Storage unavailable")
        context.contentResolver.openOutputStream(target)?.use { it.write(response.body?.bytes() ?: ByteArray(0)) } ?: error("Storage unavailable")
    }
    withContext(Dispatchers.Main) { onProgress("Downloaded ${item.filename.ifBlank { "attachment" }}") }
}

@Composable private fun App(bridge: BridgeClient, transfers: TransferStore, onPickFile: () -> Unit, onPickFolder: ((android.net.Uri?) -> Unit) -> Unit) {
    val context = LocalContext.current
    val chatPrefs = remember { context.getSharedPreferences("phone_chat", Context.MODE_PRIVATE) }
    val messages = remember { mutableStateListOf<ChatMessage>().apply {
        val saved = runCatching { JSONArray(chatPrefs.getString("history", "[]")) }.getOrNull()
        if (saved != null) for (i in 0 until saved.length()) {
            val item = saved.optJSONObject(i)
            if (item != null) add(ChatMessage(
                role = item.optString("role"),
                text = item.optString("text"),
                id = item.optString("id"),
                attachmentId = item.optString("attachmentId"),
                filename = item.optString("filename"),
                mime = item.optString("mime"),
                size = item.optLong("size"),
                timestamp = item.optString("timestamp", "")
            ))
        }
    } }
    val receivedChatIds = remember { mutableSetOf<String>().apply { addAll(chatPrefs.getStringSet("received_ids", emptySet()) ?: emptySet()) } }
    LaunchedEffect(messages.size) {
        withContext(Dispatchers.IO) {
            val saved = JSONArray()
            messages.takeLast(200).forEach { item ->
                saved.put(JSONObject()
                    .put("id", item.id)
                    .put("role", item.role)
                    .put("text", item.text)
                    .put("attachmentId", item.attachmentId)
                    .put("filename", item.filename)
                    .put("mime", item.mime)
                    .put("size", item.size)
                    .put("timestamp", item.timestamp)
                )
            }
            chatPrefs.edit().putString("history", saved.toString()).apply()
        }
    }
    LaunchedEffect(Unit) {
        while (true) {
            if (bridge.configured()) runCatching {
                withContext(Dispatchers.IO) {
                    bridge.request("GET", "/api/mobile/chat/messages").use { response ->
                        if (!response.isSuccessful) return@use null
                        JSONObject(response.body?.string().orEmpty()).optJSONArray("messages")
                    }
                }
            }.onSuccess { array ->
                if (array != null) for (i in 0 until array.length()) {
                    val item = array.optJSONObject(i) ?: continue
                    val id = item.optString("id")
                    val text = item.optString("text")
                    val ts = item.optString("timestamp", "")
                    if (id.isNotBlank() && receivedChatIds.add(id)) {
                        messages.add(ChatMessage("Jarvis", text, id, item.optString("attachment_id"), item.optString("filename"), item.optString("mime"), item.optLong("size"), ts))
                        chatPrefs.edit().putStringSet("received_ids", receivedChatIds.toSet()).apply()
                    }
                }
            }
            delay(4000)
        }
    }
    val folderAccess = remember { PhoneFolderAccess(context) }
    var folderRoots by remember { mutableStateOf(folderAccess.roots()) }
    var folderMessage by remember { mutableStateOf("") }
    val pickFolderAction: () -> Unit = {
        onPickFolder { uri ->
            if (uri != null) {
                if (folderAccess.add(uri)) { folderRoots = folderAccess.roots(); folderMessage = "Folder granted to Jarvis" }
                else folderMessage = "That folder is protected or could not be granted"
            }
        }
    }
    val pagerState = rememberPagerState(initialPage = 1, pageCount = { 4 })
    val scope = rememberCoroutineScope()
    BackHandler(enabled = pagerState.currentPage != 0) {
        scope.launch { pagerState.animateScrollToPage(0) }
    }
    val tabs = listOf("Home" to Icons.Default.Home, "Chat" to Icons.Default.Chat, "Stream" to Icons.Default.Videocam, "More" to Icons.Default.Settings)

    Scaffold(
        containerColor = Navy,
        bottomBar = {
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 16.dp, vertical = 10.dp)
                    .background(Color(0xFF0C1424), RoundedCornerShape(24.dp))
                    .border(1.dp, Brush.horizontalGradient(listOf(Color(0x4000E5FF), Color(0x1A00E5FF))), RoundedCornerShape(24.dp))
                    .padding(vertical = 4.dp, horizontal = 6.dp)
            ) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceAround,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    tabs.forEachIndexed { index, item ->
                        val selected = pagerState.currentPage == index
                        val animatedAlpha by animateFloatAsState(
                            targetValue = if (selected) 1f else 0.5f,
                            animationSpec = tween(150, easing = FastOutSlowInEasing),
                            label = "tab_alpha"
                        )
                        Box(
                            modifier = Modifier
                                .clip(RoundedCornerShape(16.dp))
                                .background(if (selected) Color(0x2600E5FF) else Color.Transparent)
                                .clickable(
                                    interactionSource = remember { MutableInteractionSource() },
                                    indication = null
                                ) {
                                    scope.launch {
                                        pagerState.animateScrollToPage(index)
                                    }
                                }
                                .padding(horizontal = 14.dp, vertical = 8.dp),
                            contentAlignment = Alignment.Center
                        ) {
                            Row(
                                verticalAlignment = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.spacedBy(6.dp)
                            ) {
                                Icon(
                                    imageVector = item.second,
                                    contentDescription = item.first,
                                    tint = if (selected) Cyan else Muted.copy(alpha = animatedAlpha),
                                    modifier = Modifier.size(20.dp)
                                )
                                AnimatedVisibility(
                                    visible = selected,
                                    enter = fadeIn(tween(150, easing = FastOutSlowInEasing)) + expandHorizontally(tween(150, easing = FastOutSlowInEasing)),
                                    exit = fadeOut(tween(150, easing = FastOutSlowInEasing)) + shrinkHorizontally(tween(150, easing = FastOutSlowInEasing))
                                ) {
                                    Text(
                                        text = item.first,
                                        fontSize = 12.sp,
                                        fontWeight = FontWeight.Bold,
                                        color = Cyan
                                    )
                                }
                            }
                        }
                    }
                }
            }
        }
    ) { padding ->
        HorizontalPager(
            state = pagerState,
            beyondViewportPageCount = 1,
            modifier = Modifier
                .padding(padding)
                .fillMaxSize()
        ) { page ->
            when (page) {
                0 -> Home(bridge, onPickFile)
                1 -> ChatScreen(bridge, messages, onPickFile)
                2 -> PcStreamScreen(bridge)
                else -> SettingsScreen(bridge, folderAccess, folderRoots, { folderRoots = folderAccess.roots() }, folderMessage, { folderMessage = it }, pickFolderAction)
            }
        }
    }
}
@Composable private fun ChatScreen(bridge: BridgeClient, messages: androidx.compose.runtime.snapshots.SnapshotStateList<ChatMessage>, onPickFile: () -> Unit) {
    val scope = rememberCoroutineScope()
    val context = LocalContext.current
    val status by bridge.status.collectAsState()
    var input by rememberSaveable { mutableStateOf("") }
    var busy by remember { mutableStateOf(false) }
    var feedback by rememberSaveable { mutableStateOf("") }
    var messageToPc by rememberSaveable { mutableStateOf("") }
    var actionFeedback by rememberSaveable { mutableStateOf("") }
    var section by rememberSaveable { mutableIntStateOf(0) }
    var showToolbarMenu by remember { mutableStateOf(false) }
    var activeMessageForMenu by remember { mutableStateOf<ChatMessage?>(null) }
    var editingMessage by remember { mutableStateOf<ChatMessage?>(null) }
    var editTextValue by remember { mutableStateOf("") }
    var deletingMessage by remember { mutableStateOf<ChatMessage?>(null) }
    var showClearDialog by remember { mutableStateOf(false) }

    fun currentIsoTimestamp(): String {
        val sdf = java.text.SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss'Z'", java.util.Locale.US)
        sdf.timeZone = java.util.TimeZone.getTimeZone("UTC")
        return sdf.format(java.util.Date())
    }

    val listState = rememberLazyListState()
    val speechLauncher = rememberLauncherForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        result.data?.getStringArrayListExtra(RecognizerIntent.EXTRA_RESULTS)?.firstOrNull()?.let { input = it }
    }
    LaunchedEffect(messages.size, busy) { if (messages.isNotEmpty()) listState.scrollToItem(messages.size - 1) }

    fun send() {
        val text = input.trim()
        if (text.isEmpty() || busy) return
        val localId = "msg_" + System.currentTimeMillis()
        val ts = currentIsoTimestamp()
        messages.add(ChatMessage("You", text, localId, timestamp = ts))
        input = ""
        busy = true
        if (status.online) {
            feedback = "Jarvis is thinking..."
            scope.launch {
                runCatching { bridge.chat(text, messages.dropLast(1).takeLast(12).map { it.role to it.text }) }
                    .onSuccess { replyText ->
                        val jarvisTs = currentIsoTimestamp()
                        messages.add(ChatMessage("Jarvis", replyText, "reply_" + System.currentTimeMillis(), timestamp = jarvisTs))
                        feedback = ""
                    }
                    .onFailure { err ->
                        messages.add(ChatMessage("Jarvis", "Could not reach PC: ${err.message}", "err_" + System.currentTimeMillis(), timestamp = currentIsoTimestamp()))
                        feedback = "Failed"
                    }
                busy = false
            }
        } else {
            // Offline: persist to disk queue, deliver when PC reconnects
            scope.launch(Dispatchers.IO) {
                bridge.sendMessageOrQueue(text) { ok, msg ->
                    scope.launch(Dispatchers.Main) {
                        feedback = if (ok) "Queued - Jarvis will reply when PC is online" else msg
                        busy = false
                    }
                }
            }
        }
    }


    fun executeEdit(target: ChatMessage, newText: String) {
        val trimmed = newText.trim()
        if (trimmed.isEmpty()) return
        scope.launch(Dispatchers.IO) {
            runCatching {
                val body = JSONObject().put("id", target.id).put("new_text", trimmed).toString().toRequestBody("application/json".toMediaType())
                bridge.request("POST", "/api/mobile/chat/edit", body).use { resp ->
                    val respBody = resp.body?.string().orEmpty()
                    if (!resp.isSuccessful) {
                        val errMsg = runCatching { JSONObject(respBody).optString("error") }.getOrNull() ?: "Edit failed HTTP ${resp.code}"
                        error(errMsg)
                    }
                }
            }.onSuccess {
                withContext(Dispatchers.Main) {
                    val idx = messages.indexOfFirst { it.id == target.id }
                    if (idx >= 0) {
                        messages[idx] = messages[idx].copy(text = trimmed)
                    }
                    feedback = "Message edited"
                }
            }.onFailure { err ->
                withContext(Dispatchers.Main) {
                    feedback = err.message ?: "Edit failed"
                }
            }
        }
    }

    fun executeDelete(target: ChatMessage) {
        scope.launch(Dispatchers.IO) {
            runCatching {
                val body = JSONObject().put("id", target.id).toString().toRequestBody("application/json".toMediaType())
                bridge.request("POST", "/api/mobile/chat/delete", body).use { resp ->
                    val respBody = resp.body?.string().orEmpty()
                    if (!resp.isSuccessful) {
                        val errMsg = runCatching { JSONObject(respBody).optString("error") }.getOrNull() ?: "Delete failed HTTP ${resp.code}"
                        error(errMsg)
                    }
                }
            }.onSuccess {
                withContext(Dispatchers.Main) {
                    messages.removeAll { it.id == target.id }
                    feedback = "Message deleted"
                }
            }.onFailure { err ->
                withContext(Dispatchers.Main) {
                    feedback = err.message ?: "Delete failed"
                }
            }
        }
    }

    fun executeClearChat() {
        scope.launch(Dispatchers.IO) {
            runCatching {
                bridge.request("POST", "/api/mobile/chat/clear").use { resp ->
                    if (!resp.isSuccessful) error("Clear failed HTTP ${resp.code}")
                }
            }.onSuccess {
                withContext(Dispatchers.Main) {
                    messages.clear()
                    feedback = "Chat cleared on phone & PC"
                }
            }.onFailure { err ->
                withContext(Dispatchers.Main) {
                    messages.clear()
                    feedback = "Chat cleared locally (${err.message})"
                }
            }
        }
    }

    Column(Modifier.fillMaxSize().padding(horizontal = 14.dp, vertical = 10.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.fillMaxWidth()) {
            Surface(shape = MaterialTheme.shapes.large, color = Cyan.copy(alpha = .16f), modifier = Modifier.size(46.dp)) {
                Box(contentAlignment = Alignment.Center) { Icon(Icons.Default.AutoAwesome, null, tint = Cyan) }
            }
            Column(Modifier.weight(1f).padding(start = 10.dp)) {
                Text("Jarvis", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)
                Text(if (status.online) "Ready when you are" else "Waiting for your PC", color = Muted, style = MaterialTheme.typography.bodySmall)
            }
            Surface(shape = MaterialTheme.shapes.large, color = if (status.online) Green.copy(alpha = .16f) else Color(0x33FF6B6B)) {
                Text(if (status.online) "Online" else "Offline", color = if (status.online) Green else Color(0xFFFF8585), modifier = Modifier.padding(horizontal = 11.dp, vertical = 7.dp), style = MaterialTheme.typography.labelMedium)
            }
            Box {
                IconButton(onClick = { showToolbarMenu = true }) {
                    Icon(Icons.Default.MoreVert, "More options", tint = Color.White)
                }
                DropdownMenu(expanded = showToolbarMenu, onDismissRequest = { showToolbarMenu = false }) {
                    DropdownMenuItem(
                        text = { Text("Copy last message") },
                        leadingIcon = { Icon(Icons.Default.ContentCopy, null) },
                        onClick = {
                            showToolbarMenu = false
                            val last = messages.lastOrNull()
                            if (last != null && last.text.isNotBlank()) {
                                val mgr = context.getSystemService(Context.CLIPBOARD_SERVICE) as android.content.ClipboardManager
                                mgr.setPrimaryClip(android.content.ClipData.newPlainText("Jarvis", last.text))
                                feedback = "Last message copied"
                            }
                        },
                        enabled = messages.isNotEmpty()
                    )
                    DropdownMenuItem(
                        text = { Text("Edit last message") },
                        leadingIcon = { Icon(Icons.Default.Edit, null) },
                        onClick = {
                            showToolbarMenu = false
                            val last = messages.lastOrNull { it.role == "You" }
                            if (last != null) {
                                editingMessage = last
                                editTextValue = last.text
                            } else {
                                feedback = "No sent message to edit"
                            }
                        },
                        enabled = messages.any { it.role == "You" }
                    )
                    DropdownMenuItem(
                        text = { Text("Delete last message") },
                        leadingIcon = { Icon(Icons.Default.Delete, null) },
                        onClick = {
                            showToolbarMenu = false
                            val last = messages.lastOrNull()
                            if (last != null) {
                                deletingMessage = last
                            }
                        },
                        enabled = messages.isNotEmpty()
                    )
                    Divider()
                    DropdownMenuItem(
                        text = { Text("Clear Chat", color = Color(0xFFFF6B6B)) },
                        leadingIcon = { Icon(Icons.Default.DeleteForever, null, tint = Color(0xFFFF6B6B)) },
                        onClick = {
                            showToolbarMenu = false
                            showClearDialog = true
                        },
                        enabled = messages.isNotEmpty() && !busy
                    )
                }
            }
        }

        Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.fillMaxWidth()) {
            Text(if (status.online) "Private connection to your PC" else status.reason.ifBlank { "Connect Tailscale to continue" }, color = Muted, style = MaterialTheme.typography.bodySmall, modifier = Modifier.weight(1f))
            TextButton(onClick = { feedback = "Checking connection..."; bridge.heartbeat { online -> scope.launch { feedback = if (online) "Connected" else status.reason.ifBlank { "PC is unreachable" } } } }) { Text("Refresh") }
        }

        OutlinedButton(onClick = { val callIntent = Intent(context, IncomingCallActivity::class.java).apply { putExtra("answer", true); flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP }; context.startActivity(callIntent) }, modifier = Modifier.fillMaxWidth()) {
            Icon(Icons.Default.Call, null); Spacer(Modifier.width(8.dp)); Text(if (status.online) "Call Jarvis" else "Call Jarvis (phone mode)")
        }

        TabRow(selectedTabIndex = section, containerColor = Color.Transparent, contentColor = Cyan) {
            Tab(selected = section == 0, onClick = { section = 0 }, text = { Text("Conversation") }, icon = { Icon(Icons.Default.Chat, null) })
            Tab(selected = section == 1, onClick = { section = 1 }, text = { Text("Quick actions") }, icon = { Icon(Icons.Default.Bolt, null) })
        }

        AnimatedContent(
            targetState = section,
            transitionSpec = {
                (fadeIn(animationSpec = tween(75, easing = FastOutSlowInEasing)) +
                    slideInHorizontally(animationSpec = tween(75, easing = FastOutSlowInEasing)) { fullWidth -> if (targetState > initialState) fullWidth / 8 else -fullWidth / 8 })
                    .togetherWith(
                        fadeOut(animationSpec = tween(75, easing = FastOutSlowInEasing)) +
                        slideOutHorizontally(animationSpec = tween(75, easing = FastOutSlowInEasing)) { fullWidth -> if (targetState > initialState) -fullWidth / 8 else fullWidth / 8 }
                    )
            },
            modifier = Modifier.weight(1f).fillMaxWidth(),
            label = "chat_section_switch"
        ) { currentSection ->
            if (currentSection == 0) {
            Column(Modifier.fillMaxSize(), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.extraLarge, modifier = Modifier.weight(1f).fillMaxWidth()) {
                    Box(Modifier.fillMaxSize()) {
                        LazyColumn(state = listState, contentPadding = PaddingValues(14.dp), verticalArrangement = Arrangement.spacedBy(10.dp), modifier = Modifier.fillMaxSize()) {
                            items(messages.size, key = { messages[it].id }) { index ->
                                val item = messages[index]
                                val mine = item.role == "You"
                                Row(Modifier.fillMaxWidth(), horizontalArrangement = if (mine) Arrangement.End else Arrangement.Start) {
                                    Card(
                                        colors = CardDefaults.cardColors(containerColor = if (mine) Color(0xFF205070) else Raised),
                                        shape = MaterialTheme.shapes.large,
                                        modifier = Modifier.pointerInput(item.id) {
                                            detectTapGestures(
                                                onLongPress = {
                                                    activeMessageForMenu = item
                                                },
                                                onTap = {
                                                    if (!mine && item.attachmentId.isNotBlank()) {
                                                        scope.launch(Dispatchers.IO) {
                                                            runCatching { saveChatAttachment(context, bridge, item) { feedback = it } }
                                                                .onFailure { withContext(Dispatchers.Main) { feedback = it.message ?: "Download failed" } }
                                                        }
                                                    }
                                                }
                                            )
                                        }
                                    ) {
                                        Column(Modifier.padding(horizontal = 14.dp, vertical = 10.dp).widthIn(max = 320.dp)) {
                                            Text(if (mine) "You" else "Jarvis", color = if (mine) Cyan else Green, style = MaterialTheme.typography.labelSmall, fontWeight = FontWeight.Bold)
                                            if (item.attachmentId.isNotBlank()) {
                                                Text("${item.filename.ifBlank { "Attachment" }}  -  ${item.size} bytes", color = Color.White, style = MaterialTheme.typography.bodyMedium, modifier = Modifier.padding(top = 3.dp))
                                                Text("Tap to download", color = Cyan, style = MaterialTheme.typography.labelSmall, modifier = Modifier.padding(top = 6.dp))
                                            } else if (item.text.isNotBlank()) {
                                                Text(item.text, color = Color.White, style = MaterialTheme.typography.bodyMedium, modifier = Modifier.padding(top = 3.dp))
                                            }
                                        }
                                    }
                                }
                            }
                            if (busy) item { Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.Start) { Text("Jarvis is thinking...", color = Muted, style = MaterialTheme.typography.bodySmall) } }
                        }
                        if (activeMessageForMenu != null) {
                            val activeItem = activeMessageForMenu!!
                            DropdownMenu(
                                expanded = true,
                                onDismissRequest = { activeMessageForMenu = null }
                            ) {
                                DropdownMenuItem(
                                    text = { Text("Copy") },
                                    leadingIcon = { Icon(Icons.Default.ContentCopy, null) },
                                    onClick = {
                                        val mgr = context.getSystemService(Context.CLIPBOARD_SERVICE) as android.content.ClipboardManager
                                        mgr.setPrimaryClip(android.content.ClipData.newPlainText("Jarvis", activeItem.text))
                                        feedback = "Message copied"
                                        activeMessageForMenu = null
                                    }
                                )
                                DropdownMenuItem(
                                    text = { Text("Edit (30m)") },
                                    leadingIcon = { Icon(Icons.Default.Edit, null) },
                                    onClick = {
                                        editingMessage = activeItem
                                        editTextValue = activeItem.text
                                        activeMessageForMenu = null
                                    }
                                )
                                DropdownMenuItem(
                                    text = { Text("Delete (30m)") },
                                    leadingIcon = { Icon(Icons.Default.Delete, null) },
                                    onClick = {
                                        deletingMessage = activeItem
                                        activeMessageForMenu = null
                                    }
                                )
                                HorizontalDivider()
                                DropdownMenuItem(
                                    text = { Text("Clear Chat", color = Color(0xFFFF6B6B)) },
                                    leadingIcon = { Icon(Icons.Default.DeleteForever, null, tint = Color(0xFFFF6B6B)) },
                                    onClick = {
                                        activeMessageForMenu = null
                                        showClearDialog = true
                                    }
                                )
                            }
                        }
                    }
                }
                if (feedback.isNotBlank()) Text(feedback, color = Muted, style = MaterialTheme.typography.labelSmall, modifier = Modifier.padding(horizontal = 4.dp))
                Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.extraLarge, modifier = Modifier.fillMaxWidth()) {
                    Row(verticalAlignment = Alignment.Bottom, horizontalArrangement = Arrangement.spacedBy(6.dp), modifier = Modifier.padding(6.dp)) {
                        IconButton(onClick = {
                            val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
                                putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
                                putExtra(RecognizerIntent.EXTRA_PROMPT, "Speak to Jarvis")
                            }
                            speechLauncher.launch(intent)
                        }, enabled = !busy) { Icon(Icons.Default.Mic, "Dictate", tint = Cyan) }
                        OutlinedTextField(input, { input = it }, placeholder = { Text("Message Jarvis...") }, enabled = !busy, modifier = Modifier.weight(1f), maxLines = 4, shape = MaterialTheme.shapes.large)
                        IconButton(onClick = { send() }, enabled = !busy && input.isNotBlank()) { Icon(Icons.Default.Send, "Send", tint = if (input.isNotBlank()) Cyan else Muted) }
                    }
                }
                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.End) {
                    TextButton(onClick = { showClearDialog = true }, enabled = messages.isNotEmpty() && !busy) { Text("Clear chat") }
                }
            }
            } else {

            Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.extraLarge, modifier = Modifier.weight(1f).fillMaxWidth()) {
                Column(Modifier.fillMaxSize().padding(18.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    Text("Quick actions", style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.SemiBold)
                    Text("One-tap tools that work without opening the conversation.", color = Muted, style = MaterialTheme.typography.bodySmall)
                    OutlinedTextField(messageToPc, { messageToPc = it }, label = { Text("Message to send to your PC") }, modifier = Modifier.fillMaxWidth(), minLines = 2, maxLines = 3)
                    Button(onClick = {
                        val text = messageToPc.trim()
                        if (text.isNotBlank()) scope.launch(Dispatchers.IO) {
                            bridge.sendMessageOrQueue(text) { ok, msg ->
                                scope.launch(Dispatchers.Main) {
                                    actionFeedback = msg
                                    if (ok) messageToPc = ""
                                }
                            }
                        }
                    }, enabled = messageToPc.isNotBlank(), modifier = Modifier.fillMaxWidth()) {
                        Icon(Icons.Default.Send, null); Spacer(Modifier.width(8.dp)); Text(if (status.online) "Save message to PC" else "Queue message (offline)")
                    }
                    OutlinedButton(onClick = { onPickFile(); actionFeedback = "File queued to send to PC" }, modifier = Modifier.fillMaxWidth()) {
                        Icon(Icons.Default.Image, null); Spacer(Modifier.width(8.dp)); Text("Send image to PC")
                    }
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        OutlinedButton(onClick = {
                            val mgr = context.getSystemService(Context.CLIPBOARD_SERVICE) as android.content.ClipboardManager
                            val clipText = mgr.primaryClip?.getItemAt(0)?.text?.toString().orEmpty()
                            if (clipText.isNotBlank()) {
                                scope.launch(Dispatchers.IO) {
                                    runCatching {
                                        val body = JSONObject().put("text", clipText).toString().toByteArray().toRequestBody("application/json".toMediaType())
                                        bridge.request("POST", "/api/clipboard", body).use { r -> if (!r.isSuccessful) error("Sync failed") }
                                    }.onSuccess { withContext(Dispatchers.Main) { actionFeedback = "Phone clipboard copied to PC!" } }
                                     .onFailure { withContext(Dispatchers.Main) { actionFeedback = it.message ?: "Sync failed" } }
                                }
                            } else { actionFeedback = "Phone clipboard is empty" }
                        }, enabled = status.online, modifier = Modifier.weight(1f)) {
                            Icon(Icons.Default.ContentCopy, null); Spacer(Modifier.width(6.dp)); Text("Phone -> PC clip", fontSize = 11.sp, maxLines = 1)
                        }
                        OutlinedButton(onClick = {
                            scope.launch(Dispatchers.IO) {
                                runCatching {
                                    bridge.request("GET", "/api/clipboard").use { r ->
                                        if (!r.isSuccessful) error("Failed to read PC clipboard")
                                        val t = JSONObject(r.body?.string().orEmpty()).optString("text")
                                        if (t.isBlank()) error("PC clipboard is empty")
                                        t
                                    }
                                }.onSuccess { t ->
                                    withContext(Dispatchers.Main) {
                                        val mgr = context.getSystemService(Context.CLIPBOARD_SERVICE) as android.content.ClipboardManager
                                        mgr.setPrimaryClip(android.content.ClipData.newPlainText("JARVIS PC", t))
                                        actionFeedback = "PC clipboard copied to phone!"
                                    }
                                }.onFailure { withContext(Dispatchers.Main) { actionFeedback = it.message ?: "Failed" } }
                            }
                        }, enabled = status.online, modifier = Modifier.weight(1f)) {
                            Icon(Icons.Default.ContentPaste, null); Spacer(Modifier.width(6.dp)); Text("PC -> Phone clip", fontSize = 11.sp, maxLines = 1)
                        }
                    }
                    OutlinedButton(onClick = {
                        scope.launch(Dispatchers.IO) {
                            runCatching { savePcScreenshot(context, bridge) }
                                .onSuccess { withContext(Dispatchers.Main) { actionFeedback = "PC screenshot downloaded to Pictures/JARVIS" } }
                                .onFailure { withContext(Dispatchers.Main) { actionFeedback = it.message ?: "Screenshot failed" } }
                        }
                    }, enabled = status.online, modifier = Modifier.fillMaxWidth()) {
                        Icon(Icons.Default.ScreenshotMonitor, null); Spacer(Modifier.width(8.dp)); Text("Take PC screenshot and download")
                    }
                    OutlinedButton(onClick = {
                        actionFeedback = "Checking PC..."
                        bridge.heartbeat { online ->
                            scope.launch {
                                if (!online) actionFeedback = status.reason.ifBlank { "PC is unreachable" }
                                else {
                                    runCatching {
                                        bridge.request("GET", "/api/mobile/status").use { response ->
                                            if (!response.isSuccessful) error("Status HTTP ${response.code}")
                                            JSONObject(response.body?.string() ?: "{}")
                                        }
                                    }.onSuccess { root -> actionFeedback = "PC online  -  Gemini ${root.optString("gemini", "Online")}  -  Live audio ${if (root.optBoolean("live_audio", false)) "ready" else "unavailable"}" }
                                    .onFailure { actionFeedback = it.message ?: "Status check failed" }
                                }
                            }
                        }
                    }, enabled = !busy, modifier = Modifier.fillMaxWidth()) {
                        Icon(Icons.Default.MonitorHeart, null); Spacer(Modifier.width(8.dp)); Text("Check PC status")
                    }
                    Text("PC status checks the bridge connection, Gemini availability, and live-audio readiness. It does not change anything on your PC.", color = Muted, style = MaterialTheme.typography.bodySmall)
                    if (actionFeedback.isNotBlank()) Text(actionFeedback, color = Cyan, style = MaterialTheme.typography.bodySmall)
                }
            }
        }
            }
    if (editingMessage != null) {
        val target = editingMessage!!
        Dialog(
            onDismissRequest = { editingMessage = null },
            properties = DialogProperties(usePlatformDefaultWidth = false)
        ) {
            Box(
                modifier = Modifier
                    .fillMaxWidth(0.92f)
                    .background(Color(0xFF0C1424), RoundedCornerShape(20.dp))
                    .border(1.5.dp, Brush.linearGradient(listOf(Color(0xFF00E5FF), Color(0xFF0052CC))), RoundedCornerShape(20.dp))
                    .padding(22.dp)
            ) {
                Column(verticalArrangement = Arrangement.spacedBy(14.dp)) {
                    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        Box(Modifier.size(8.dp).background(Cyan, CircleShape))
                        Text("EDIT TRANSMISSION", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.Bold, color = Cyan, letterSpacing = 1.sp)
                    }
                    Text("Allowed within 30 minutes of sending.", color = Muted, style = MaterialTheme.typography.bodySmall)
                    OutlinedTextField(
                        value = editTextValue,
                        onValueChange = { editTextValue = it },
                        modifier = Modifier.fillMaxWidth(),
                        maxLines = 5,
                        shape = RoundedCornerShape(12.dp)
                    )
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.End, verticalAlignment = Alignment.CenterVertically) {
                        TextButton(onClick = { editingMessage = null }) { Text("Cancel", color = Muted) }
                        Spacer(Modifier.width(8.dp))
                        Button(
                            onClick = {
                                executeEdit(target, editTextValue)
                                editingMessage = null
                            },
                            enabled = editTextValue.trim().isNotBlank(),
                            shape = RoundedCornerShape(12.dp),
                            colors = ButtonDefaults.buttonColors(containerColor = Cyan, contentColor = Color(0xFF0B1220))
                        ) {
                            Text("Save", fontWeight = FontWeight.Bold)
                        }
                    }
                }
            }
        }
    }

    if (deletingMessage != null) {
        val target = deletingMessage!!
        Dialog(
            onDismissRequest = { deletingMessage = null },
            properties = DialogProperties(usePlatformDefaultWidth = false)
        ) {
            Box(
                modifier = Modifier
                    .fillMaxWidth(0.92f)
                    .background(Color(0xFF140C12), RoundedCornerShape(20.dp))
                    .border(1.5.dp, Brush.linearGradient(listOf(Color(0xFFFF3366), Color(0xFF880022))), RoundedCornerShape(20.dp))
                    .padding(22.dp)
            ) {
                Column(verticalArrangement = Arrangement.spacedBy(14.dp)) {
                    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        Box(Modifier.size(8.dp).background(Color(0xFFFF3366), CircleShape))
                        Text("DELETE TRANSMISSION", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.Bold, color = Color(0xFFFF3366), letterSpacing = 1.sp)
                    }
                    Text("Are you sure you want to permanently delete this message? Allowed within 30 minutes of sending.", color = Muted, style = MaterialTheme.typography.bodySmall)
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.End, verticalAlignment = Alignment.CenterVertically) {
                        TextButton(onClick = { deletingMessage = null }) { Text("Cancel", color = Muted) }
                        Spacer(Modifier.width(8.dp))
                        Button(
                            onClick = {
                                executeDelete(target)
                                deletingMessage = null
                            },
                            shape = RoundedCornerShape(12.dp),
                            colors = ButtonDefaults.buttonColors(containerColor = Color(0xFFFF3366), contentColor = Color.White)
                        ) {
                            Text("Delete", fontWeight = FontWeight.Bold)
                        }
                    }
                }
            }
        }
    }

    if (showClearDialog) {
        Dialog(
            onDismissRequest = { showClearDialog = false },
            properties = DialogProperties(usePlatformDefaultWidth = false)
        ) {
            Box(
                modifier = Modifier
                    .fillMaxWidth(0.92f)
                    .background(Color(0xFF140C12), RoundedCornerShape(20.dp))
                    .border(1.5.dp, Brush.linearGradient(listOf(Color(0xFFFF3366), Color(0xFF880022))), RoundedCornerShape(20.dp))
                    .padding(22.dp)
            ) {
                Column(verticalArrangement = Arrangement.spacedBy(14.dp)) {
                    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        Box(Modifier.size(8.dp).background(Color(0xFFFF3366), CircleShape))
                        Text("PURGE CONVERSATION", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.Bold, color = Color(0xFFFF3366), letterSpacing = 1.sp)
                    }
                    Text("This will purge all messages locally and clear the stored conversation history on your PC bridge.", color = Muted, style = MaterialTheme.typography.bodySmall)
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.End, verticalAlignment = Alignment.CenterVertically) {
                        TextButton(onClick = { showClearDialog = false }) { Text("Cancel", color = Muted) }
                        Spacer(Modifier.width(8.dp))
                        Button(
                            onClick = {
                                showClearDialog = false
                                executeClearChat()
                            },
                            shape = RoundedCornerShape(12.dp),
                            colors = ButtonDefaults.buttonColors(containerColor = Color(0xFFFF3366), contentColor = Color.White)
                        ) {
                            Text("Purge All", fontWeight = FontWeight.Bold)
                        }
                    }
                }
            }
        }
    }
}
}

@Composable private fun Home(bridge: BridgeClient, onPickFile: () -> Unit) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val status by bridge.status.collectAsState()
    var fileName by rememberSaveable { mutableStateOf("") }
    var fileType by rememberSaveable { mutableStateOf("") }
    var fileResults by remember { mutableStateOf(listOf<Pair<String, String>>()) }
    var message by rememberSaveable { mutableStateOf("") }
    var refreshing by remember { mutableStateOf(false) }
    var refreshFeedback by rememberSaveable { mutableStateOf("") }
    var chatInput by rememberSaveable { mutableStateOf("") }
    var chatBusy by remember { mutableStateOf(false) }
    val chatMessages = remember { mutableStateListOf<Pair<String, String>>() }
    val speechLauncher = rememberLauncherForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        val spoken = result.data?.getStringArrayListExtra(RecognizerIntent.EXTRA_RESULTS)?.firstOrNull()
        if (!spoken.isNullOrBlank()) chatInput = spoken
    }
    LaunchedEffect(Unit) {
        while (true) {
            bridge.heartbeat()
            delay(7000)
        }
    }
    LazyColumn(contentPadding = PaddingValues(start = 16.dp, top = 16.dp, end = 16.dp, bottom = 32.dp), verticalArrangement = Arrangement.spacedBy(14.dp), modifier = Modifier.fillMaxSize()) {
        item { Column(verticalArrangement = Arrangement.spacedBy(4.dp)) { Text("JARVIS", style = MaterialTheme.typography.headlineLarge, fontWeight = FontWeight.Bold, color = Cyan); Text("Your private desktop companion", color = Muted) } }
        item { Card(colors = CardDefaults.cardColors(containerColor = Raised), shape = MaterialTheme.shapes.large) { Row(Modifier.padding(18.dp).fillMaxWidth(), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(14.dp)) { Surface(shape = MaterialTheme.shapes.medium, color = if (status.online) Green.copy(alpha = .16f) else Color(0x33FF6B6B)) { Icon(if (status.online) Icons.Default.CloudDone else Icons.Default.CloudOff, null, tint = if (status.online) Green else Color(0xFFFF8585), modifier = Modifier.padding(12.dp)) }; Column(Modifier.weight(1f)) { Text(if (status.online) "PC connected" else "PC offline", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold); Text(if (status.online) "Gemini ${status.gemini}" else status.reason.ifBlank { "Reconnect to Jarvis" }, color = Muted, style = MaterialTheme.typography.bodySmall); if (refreshFeedback.isNotBlank()) Text(refreshFeedback, color = if (refreshing) Muted else if (status.online) Green else Color(0xFFFF8585), style = MaterialTheme.typography.labelSmall) }; TextButton(enabled = !refreshing, onClick = { refreshing = true; refreshFeedback = "Refreshing..."; bridge.heartbeat { online -> scope.launch { refreshing = false; refreshFeedback = if (online) "PC online and ready" else status.reason.ifBlank { "PC unreachable; check Tailscale on the phone" } } } }) { Text(if (refreshing) "Refreshing..." else "Refresh") } } } }
        item { Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.large) { Column(Modifier.padding(18.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) { SectionTitle("From your PC", "Search by filename and type, then download an approved match"); OutlinedTextField(fileName, { fileName = it }, label = { Text("File name or part of name") }, placeholder = { Text("final, resume, photo...") }, singleLine = true, modifier = Modifier.fillMaxWidth()); OutlinedTextField(fileType, { fileType = it }, label = { Text("Type (optional)") }, placeholder = { Text("pdf, docx, png, txt...") }, singleLine = true, modifier = Modifier.fillMaxWidth()); Button(onClick = { val query = fileName.trim(); if (query.isBlank()) { message = "Enter a file name or part of a name" } else scope.launch(Dispatchers.IO) { runCatching { bridge.request("GET", "/api/file-search?q=${URLEncoder.encode(query, "UTF-8")}&type=${URLEncoder.encode(fileType.trim(), "UTF-8")}").use { response -> val body = response.body?.string().orEmpty(); if (!response.isSuccessful) error(JSONObject(body).optString("error", "Search failed")); val a = JSONObject(body).optJSONArray("files"); (0 until (a?.length() ?: 0)).mapNotNull { i -> a?.optJSONObject(i)?.let { obj -> Pair(obj.optString("path"), obj.optString("path").substringAfterLast('\\').substringAfterLast('/')) } } } }.onSuccess { rows -> withContext(Dispatchers.Main) { fileResults = rows; message = "${rows.size} match(es) found" } }.onFailure { withContext(Dispatchers.Main) { fileResults = emptyList(); message = it.message ?: "Search failed" } } } }, enabled = status.online, modifier = Modifier.fillMaxWidth()) { Text("Search approved files") }; fileResults.forEach { item -> Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) { Column(Modifier.weight(1f)) { Text(item.second, fontWeight = FontWeight.SemiBold); Text(item.first, color = Muted, style = MaterialTheme.typography.bodySmall, maxLines = 2, overflow = TextOverflow.Ellipsis) }; OutlinedButton(onClick = { scope.launch(Dispatchers.IO) { runCatching { savePcFile(context, bridge, item.first) }.onSuccess { withContext(Dispatchers.Main) { message = "Downloaded ${item.second} to Downloads/JARVIS" } }.onFailure { withContext(Dispatchers.Main) { message = it.message ?: "Download failed" } } } }) { Text("Download") } } }; OutlinedButton(onClick = { scope.launch(Dispatchers.IO) { runCatching { savePcScreenshot(context, bridge) }.onSuccess { withContext(Dispatchers.Main) { message = "Screenshot saved" } }.onFailure { withContext(Dispatchers.Main) { message = it.message ?: "Screenshot failed" } } } }, modifier = Modifier.fillMaxWidth()) { Text("Download PC screenshot") } } } }
        if (message.isNotBlank()) item { Text(message, color = Cyan, style = MaterialTheme.typography.bodySmall) }
        item { Text("External sends and actions always require a tap. Received files are never executed automatically.", color = Muted, style = MaterialTheme.typography.bodySmall) }
    }
}

@Composable private fun PhoneScreenShareCard(bridge: BridgeClient) {
    val context = LocalContext.current
    var sharing by rememberSaveable { mutableStateOf(false) }
    var message by rememberSaveable { mutableStateOf("Your phone screen is private until you approve sharing.") }
    val launcher = rememberLauncherForActivityResult(ActivityResultContracts.StartActivityForResult()) { result: androidx.activity.result.ActivityResult ->
        if (result.resultCode == android.app.Activity.RESULT_OK && result.data != null) {
            val intent = Intent(context, PhoneStreamService::class.java).apply {
                putExtra(PhoneStreamService.EXTRA_RESULT_CODE, result.resultCode)
                putExtra(PhoneStreamService.EXTRA_DATA, result.data)
            }
            androidx.core.content.ContextCompat.startForegroundService(context, intent)
            sharing = true; message = "Sharing phone screen with the private PC bridge."
        } else message = "Screen sharing was cancelled."
    }
    Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.large) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            SectionTitle("Phone screen to PC", "Private screen sharing over your Jarvis bridge")
            Text(message, color = Muted, style = MaterialTheme.typography.bodySmall)
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(onClick = { val manager = context.getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager; launcher.launch(manager.createScreenCaptureIntent()) }, enabled = !sharing, modifier = Modifier.weight(1f)) { Text("Share screen") }
                OutlinedButton(onClick = { context.startService(Intent(context, PhoneStreamService::class.java).setAction(PhoneStreamService.ACTION_STOP)); sharing = false; message = "Phone screen sharing stopped." }, enabled = sharing, modifier = Modifier.weight(1f)) { Text("Stop") }
            }
        }
    }
}

@Composable private fun LiveStreamCard(bridge: BridgeClient) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var active by remember { mutableStateOf(false) }
    var message by remember { mutableStateOf("Stopped  -  FHD 1920x1080  -  up to 60 FPS") }
    var frame by remember { mutableStateOf<Bitmap?>(null) }
    var gpu by remember { mutableStateOf(false) }
    var fullscreen by rememberSaveable { mutableStateOf(false) }
    val streamUrl = remember(gpu, active) { if (gpu && active) "${bridge.baseUrl()}/api/mobile/stream/index.m3u8?token=${java.net.URLEncoder.encode(bridge.configuredToken(), "UTF-8")}" else "" }
    val player = remember(streamUrl) { if (streamUrl.isNotBlank()) ExoPlayer.Builder(context).build().also { p -> p.repeatMode = Player.REPEAT_MODE_ONE; p.setMediaItem(MediaItem.fromUri(streamUrl)); p.prepare(); p.playWhenReady = true } else null }
    DisposableEffect(player) { onDispose { player?.release() } }
    LaunchedEffect(Unit) {
        while (true) {
            runCatching { bridge.request("GET", "/api/mobile/stream/status").use { if (!it.isSuccessful) null else JSONObject(it.body?.string() ?: "{}") } }
                .onSuccess { statusJson ->
                    if (statusJson != null) {
                        val serverActive = statusJson.optBoolean("active", false)
                        val serverGpu = statusJson.optString("encoder") == "h264_nvenc"
                        if (serverActive && !active) { active = true; gpu = serverGpu; message = if (serverGpu) "Live  -  NVIDIA GPU  -  FHD 60 FPS" else "Live  -  CPU fallback" }
                        if (!serverActive && active) { active = false; gpu = false; frame = null; message = "Stream stopped" }
                    }
                }
            delay(2000)
        }
    }
    LaunchedEffect(active, gpu) {
        while (active && !gpu) {
            runCatching { bridge.request("GET", "/api/mobile/stream/frame").use { if (it.isSuccessful) BitmapFactory.decodeByteArray(it.body?.bytes(), 0, it.body?.contentLength()?.toInt() ?: 0) else null } }
                .onSuccess { if (it != null) frame = it }
            delay(33)
        }
    }
    Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.large) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            SectionTitle("Live PC stream", "Private FHD 1920x1080  -  NVIDIA GPU target 60 FPS")
            if (gpu && player != null) {
                Box(Modifier.fillMaxWidth().heightIn(min = 190.dp, max = 260.dp)) {
                    AndroidView(factory = { ctx -> PlayerView(ctx).apply { this.player = player; useController = true } }, modifier = Modifier.fillMaxSize())
                    TextButton(onClick = { fullscreen = true }, modifier = Modifier.align(Alignment.TopEnd)) { Text("Full screen", color = Color.White) }
                }
            }
            else if (frame != null) Image(frame!!.asImageBitmap(), "Live PC preview", Modifier.fillMaxWidth().heightIn(max = 210.dp))
            else Text(message, color = Muted, style = MaterialTheme.typography.bodySmall)
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(onClick = { scope.launch(Dispatchers.IO) { runCatching { bridge.request("POST", "/api/mobile/stream/start").use { if (!it.isSuccessful) error("Stream could not start") }; Thread.sleep(1200); bridge.request("GET", "/api/mobile/stream/status").use { if (!it.isSuccessful) error("Stream status unavailable"); JSONObject(it.body?.string() ?: "{}") } }.onSuccess { statusJson -> withContext(Dispatchers.Main) { gpu = statusJson.optString("encoder") == "h264_nvenc"; active = true; message = if (gpu) "Live  -  NVIDIA GPU  -  FHD 60 FPS" else "Live  -  CPU fallback" } }.onFailure { withContext(Dispatchers.Main) { message = it.message ?: "Could not start stream" } } } }, enabled = !active, modifier = Modifier.weight(1f)) { Text("Start") }
                OutlinedButton(onClick = { scope.launch(Dispatchers.IO) { bridge.request("POST", "/api/mobile/stream/stop").close(); withContext(Dispatchers.Main) { active = false; gpu = false; frame = null; message = "Stopped  -  FHD 1920x1080  -  up to 60 FPS" } } }, enabled = active, modifier = Modifier.weight(1f)) { Text("Stop") }
            }
        }
    }
    if (fullscreen && gpu && player != null) {
        Dialog(onDismissRequest = { fullscreen = false }, properties = DialogProperties(usePlatformDefaultWidth = false)) {
            Box(Modifier.fillMaxSize()) {
                AndroidView(factory = { ctx -> PlayerView(ctx).apply { this.player = player; useController = true } }, modifier = Modifier.fillMaxSize())
                Button(onClick = { fullscreen = false }, modifier = Modifier.align(Alignment.TopEnd).padding(16.dp)) { Text("Close") }
            }
        }
    }
}

@Composable private fun PcStreamScreen(bridge: BridgeClient) {
    LazyColumn(contentPadding = PaddingValues(start = 16.dp, top = 16.dp, end = 16.dp, bottom = 32.dp), verticalArrangement = Arrangement.spacedBy(12.dp), modifier = Modifier.fillMaxSize()) {
        item { Text("PC stream", style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.Bold); Text("Watch your PC live on this phone", color = Muted) }
        item { LiveStreamCard(bridge) }
        item { PhoneScreenShareCard(bridge) }
        item { Text("The stream stays private through your Tailscale connection. Use Full screen inside the player for an immersive view.", color = Muted, style = MaterialTheme.typography.bodySmall) }
    }
}

@Composable private fun FilesScreen(bridge: BridgeClient) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var query by rememberSaveable { mutableStateOf("") }
    var message by remember { mutableStateOf("Search approved PC folders") }
    var files by remember { mutableStateOf(listOf<Pair<String, String>>()) }
    var clipboard by rememberSaveable { mutableStateOf("") }
    fun refreshClipboard() { scope.launch(Dispatchers.IO) { runCatching { bridge.request("GET", "/api/clipboard").use { response -> val body = response.body?.string().orEmpty(); if (!response.isSuccessful) error(JSONObject(body).optString("error", "PC clipboard unavailable")); JSONObject(body).optString("text") } }.onSuccess { text -> withContext(Dispatchers.Main) { clipboard = text; message = if (text.isBlank()) "The PC clipboard is empty" else "Clipboard received from PC" } }.onFailure { withContext(Dispatchers.Main) { message = it.message ?: "PC clipboard unavailable" } } } }
    LazyColumn(contentPadding = PaddingValues(start = 16.dp, top = 16.dp, end = 16.dp, bottom = 32.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        item { Text("Files", style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.Bold); Text("Find and download files from your PC", color = Muted) }
        item { Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.large) { Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) { Text("From PC", style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.SemiBold); Text("Receive text and links copied on the PC or copied by Jarvis.", color = Muted, style = MaterialTheme.typography.bodySmall); OutlinedButton(onClick = { refreshClipboard() }, modifier = Modifier.fillMaxWidth()) { Icon(Icons.Default.ContentPaste, null); Spacer(Modifier.width(8.dp)); Text("Get clipboard from PC") }; if (clipboard.isNotBlank()) { Card(colors = CardDefaults.cardColors(containerColor = Raised), shape = MaterialTheme.shapes.medium) { Text(clipboard, color = Color.White, modifier = Modifier.padding(12.dp), maxLines = 8, overflow = TextOverflow.Ellipsis) }; Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) { Button(onClick = { val manager = context.getSystemService(Context.CLIPBOARD_SERVICE) as android.content.ClipboardManager; manager.setPrimaryClip(android.content.ClipData.newPlainText("Jarvis from PC", clipboard)); message = "Copied to phone clipboard" }, modifier = Modifier.weight(1f)) { Text("Copy to phone") }; if (clipboard.startsWith("http://") || clipboard.startsWith("https://")) OutlinedButton(onClick = { context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(clipboard))) }, modifier = Modifier.weight(1f)) { Text("Open link") } } } } } }
        item { OutlinedTextField(query, { query = it }, label = { Text("Filename") }, singleLine = true, modifier = Modifier.fillMaxWidth()); Button(onClick = { scope.launch(Dispatchers.IO) { runCatching { bridge.request("GET", "/api/file-search?q=" + URLEncoder.encode(query, "UTF-8")).use { if (!it.isSuccessful) error("Search failed"); val a = JSONObject(it.body?.string() ?: "{}").optJSONArray("files"); (0 until (a?.length() ?: 0)).mapNotNull { i -> a?.optJSONObject(i)?.let { obj -> Pair(obj.optString("path"), obj.optString("path").substringAfterLast('\\').substringAfterLast('/')) } } } }.onSuccess { rows -> withContext(Dispatchers.Main) { files = rows; message = "${rows.size} result(s)" } }.onFailure { withContext(Dispatchers.Main) { message = it.message ?: "Search failed" } } } }, modifier = Modifier.fillMaxWidth()) { Text("Search") }; Text(message, color = Muted) }
        items(files.size, key = { files[it].first }) { index -> val item = files[index]; Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.medium) { Row(Modifier.padding(14.dp).fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) { Column(Modifier.weight(1f)) { Text(item.second, fontWeight = FontWeight.SemiBold); Text(item.first, color = Muted, style = MaterialTheme.typography.bodySmall) }; OutlinedButton(onClick = { scope.launch(Dispatchers.IO) { runCatching { savePcFile(context, bridge, item.first) }.onSuccess { withContext(Dispatchers.Main) { message = "Saved to Downloads/JARVIS" } }.onFailure { withContext(Dispatchers.Main) { message = it.message ?: "Download failed" } } } }) { Text("Save") } } } }
    }
}

@Composable private fun SectionTitle(title: String, subtitle: String, modifier: Modifier = Modifier) { Column(modifier, verticalArrangement = Arrangement.spacedBy(3.dp)) { Text(title, style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.SemiBold); Text(subtitle, color = Muted, style = MaterialTheme.typography.bodySmall) } }
@Composable private fun ActionButton(label: String, icon: androidx.compose.ui.graphics.vector.ImageVector, onClick: () -> Unit, modifier: Modifier = Modifier) { OutlinedButton(onClick = onClick, modifier = modifier.heightIn(min = 72.dp), contentPadding = PaddingValues(horizontal = 6.dp, vertical = 8.dp), shape = MaterialTheme.shapes.medium) { Column(horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.Center) { Icon(icon, null, modifier = Modifier.size(21.dp)); Spacer(Modifier.height(4.dp)); Text(label, fontSize = 12.sp, lineHeight = 14.sp, maxLines = 2, overflow = TextOverflow.Ellipsis, textAlign = TextAlign.Center) } } }
@Composable private fun Transfers(store: TransferStore) { val items by store.items.collectAsState(); LazyColumn(contentPadding = PaddingValues(20.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) { item { Text("Transfers", style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.Bold); Text("Files moving between your phone and PC", color = Muted) }; if (items.isEmpty()) item { EmptyCard("No transfers yet", "Send a file from Home to see it here.") }; items(items.size, key = { items[it].id }) { index -> val item = items[index]; Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.medium) { Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) { Row { Text(item.name, fontWeight = FontWeight.SemiBold, modifier = Modifier.weight(1f)); Text("${item.progress}%", color = Cyan) }; Text("${item.direction}   -   ${item.state.name.lowercase()}", color = Muted, style = MaterialTheme.typography.bodySmall); LinearProgressIndicator({ item.progress / 100f }, modifier = Modifier.fillMaxWidth()); if (item.error.isNotBlank()) Text(item.error, color = MaterialTheme.colorScheme.error); Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) { if (item.state == TransferState.FAILED || item.state == TransferState.CANCELLED) OutlinedButton(onClick = { store.retry(item.id) }) { Text("Retry") }; if (item.state == TransferState.QUEUED || item.state == TransferState.TRANSFERRING) OutlinedButton(onClick = { store.cancel(item.id) }) { Text("Cancel") } } } } } } }
@Composable private fun History(store: TransferStore) { val items by store.items.collectAsState(); val context = LocalContext.current; val calls = remember { CallHistory(context).records() }; LazyColumn(contentPadding = PaddingValues(20.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) { item { Text("History", style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.Bold); Text("Metadata only; private message content is not logged.", color = Muted) }; item { SectionTitle("Calls", "Recent Jarvis calls") }; if (calls.isEmpty()) item { EmptyCard("No calls yet", "Your call history will appear here.") }; items(calls.size) { index -> val call = calls[index]; Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.medium) { ListItem(headlineContent = { Text(if (call.missed) "Missed Jarvis call" else "Jarvis call") }, supportingContent = { Text(if (call.ended > 0) "Completed" else "Active", color = Muted) }, leadingContent = { Icon(if (call.missed) Icons.Default.CallMissed else Icons.Default.Call, null, tint = if (call.missed) Color(0xFFFF8585) else Green) }) } }; item { SectionTitle("Transfers", "Files exchanged with your PC") }; items(items.size) { index -> ListItem(headlineContent = { Text(items[index].name) }, supportingContent = { Text(items[index].state.name.lowercase(), color = Muted) }) } } }
@Composable private fun SettingsLegacyScreen(bridge: BridgeClient) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val prefs = remember { context.getSharedPreferences("settings", Context.MODE_PRIVATE) }
    var wifiOnly by remember { mutableStateOf(prefs.getBoolean("wifi_only", true)) }
    var autoOpen by remember { mutableStateOf(prefs.getBoolean("auto_open", false)) }
    var highSecurity by remember { mutableStateOf(prefs.getBoolean("high_security", true)) }
    var devicesText by remember { mutableStateOf("Not loaded") }
    var tasksText by remember { mutableStateOf("Not loaded") }
    var researchText by remember { mutableStateOf("Not loaded") }
    var showRevokeAll by remember { mutableStateOf(false) }
    var displayName by rememberSaveable { mutableStateOf(prefs.getString("display_name", "Sir") ?: "Sir") }
    var language by rememberSaveable { mutableStateOf(prefs.getString("language", "English") ?: "English") }
    var voiceSpeed by remember { mutableFloatStateOf(prefs.getFloat("voice_speed", 1f)) }
    var autonomy by rememberSaveable { mutableStateOf(prefs.getString("autonomy", "Normal") ?: "Normal") }
    var retainHistory by remember { mutableStateOf(prefs.getBoolean("retain_history", true)) }
    var storeTranscripts by remember { mutableStateOf(prefs.getBoolean("store_transcripts", false)) }
    var storeScreenshots by remember { mutableStateOf(prefs.getBoolean("store_screenshots", false)) }
    var appLock by remember { mutableStateOf(prefs.getBoolean("app_lock", true)) }
    var pushToTalk by remember { mutableStateOf(prefs.getBoolean("push_to_talk", false)) }
    var notifications by remember { mutableStateOf(prefs.getBoolean("notifications", true)) }
    var braveOnly by remember { mutableStateOf(prefs.getBoolean("brave_only", true)) }
    var reducedMotion by remember { mutableStateOf(prefs.getBoolean("reduced_motion", false)) }
    var integrations by remember { mutableStateOf(prefs.getBoolean("integrations", true)) }
    var settingsMessage by remember { mutableStateOf("") }
    val settingsList = rememberLazyListState()
    val sectionLinks = listOf("About", "Personalization", "Autonomy", "Privacy", "Security", "Voice", "Notifications", "Services", "Browser", "Appearance", "Diagnostics", "Policies", "Devices", "Tasks", "Research", "Permissions")
    val sectionTargets = listOf(2, 3, 4, 5, 10, 14, 16, 17, 19, 21, 22, 24, 27, 29, 31, 33)

    fun refresh(path: String, label: String, setter: (String) -> Unit) {
        scope.launch(Dispatchers.IO) {
            runCatching {
                bridge.request("GET", path).use { response ->
                    if (!response.isSuccessful) error("$label unavailable")
                    val body = JSONObject(response.body?.string() ?: "{}")
                    val key = when (path) { "/api/mobile/devices" -> "devices"; "/api/mobile/tasks" -> "tasks"; else -> "reports" }
                    val entries = body.optJSONArray(key)
                    if (path == "/api/mobile/devices") {
                        (0 until (entries?.length() ?: 0)).count { index -> entries?.optJSONObject(index)?.optBoolean("revoked", false) != true }
                    } else entries?.length() ?: 0
                }
            }.onSuccess { count -> withContext(Dispatchers.Main) { setter("$count $label") } }
             .onFailure { error -> withContext(Dispatchers.Main) { setter(error.message ?: "$label unavailable") } }
        }
    }

    LazyColumn(state = settingsList, contentPadding = PaddingValues(start = 16.dp, top = 16.dp, end = 16.dp, bottom = 32.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        item { Text("Settings", style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.Bold); Text("Privacy, notifications, and connection controls", color = Muted) }
        item { Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.medium) { Column(Modifier.padding(vertical = 10.dp)) { Text("Settings sections", fontWeight = FontWeight.SemiBold, modifier = Modifier.padding(horizontal = 14.dp)); Text("Swipe this row sideways, then tap a section to jump directly to it.", color = Muted, style = MaterialTheme.typography.bodySmall, modifier = Modifier.padding(horizontal = 14.dp, vertical = 3.dp)); Row(Modifier.horizontalScroll(rememberScrollState()).padding(horizontal = 10.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) { sectionLinks.forEachIndexed { index, label -> OutlinedButton(onClick = { scope.launch { settingsList.animateScrollToItem(sectionTargets[index]) } }, contentPadding = PaddingValues(horizontal = 12.dp, vertical = 5.dp)) { Text(label, maxLines = 1) } } } } } }
        item { SectionTitle("About JARVIS", "Identity and app information") }
        item { Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.medium) { Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) { Text("J.A.R.V.I.S. Companion", fontWeight = FontWeight.Bold); Text("Version 1.0  -  Cloud Gemini brain  -  Local device bridge", color = Muted, style = MaterialTheme.typography.bodySmall); Text("Open-source licences", fontWeight = FontWeight.SemiBold, modifier = Modifier.padding(top = 6.dp)); Text("AndroidX / Jetpack Compose  -  Apache License 2.0", color = Muted, style = MaterialTheme.typography.bodySmall); Text("Kotlin and Kotlin Coroutines  -  Apache License 2.0", color = Muted, style = MaterialTheme.typography.bodySmall); Text("OkHttp  -  Apache License 2.0", color = Muted, style = MaterialTheme.typography.bodySmall); Text("Android Media3  -  Apache License 2.0", color = Muted, style = MaterialTheme.typography.bodySmall); Text("These notices describe third-party software only. They contain no credentials or access to your devices.", color = Muted, style = MaterialTheme.typography.labelSmall) } } }
        item { SectionTitle("Personalization", "Make Jarvis respond your way") }
        item { Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.medium) { Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) { OutlinedTextField(displayName, { displayName = it; prefs.edit().putString("display_name", it).apply() }, label = { Text("How Jarvis addresses you") }, singleLine = true, modifier = Modifier.fillMaxWidth()); OutlinedTextField(language, { language = it; prefs.edit().putString("language", it).apply() }, label = { Text("Preferred language") }, singleLine = true, modifier = Modifier.fillMaxWidth()); Text("Voice speed ${String.format("%.1fx", voiceSpeed)}", color = Muted); Slider(voiceSpeed, { voiceSpeed = it; prefs.edit().putFloat("voice_speed", it).apply() }, valueRange = .7f..1.4f) } } }
        item { SectionTitle("Autonomy", "Freedom with a safety boundary") }
        item { Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.medium) { Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) { listOf("Read-only", "Normal", "Advanced").forEach { level -> Row(verticalAlignment = Alignment.CenterVertically) { RadioButton(autonomy == level, { autonomy = level; prefs.edit().putString("autonomy", level).apply(); scope.launch { val permMode = if (level == "Read-only") "read_only" else if (level == "Advanced") "advanced" else "normal"; val j = JSONObject().put("permission_mode", permMode); bridge.updateSettings(j) } }); Text(level); if (level == "Advanced") Text("  still confirms external/destructive actions", color = Muted, style = MaterialTheme.typography.labelSmall) } } } } }
        item { SectionTitle("Privacy", "Control what is retained") }
        item { SettingSwitch("Keep local conversation memory", retainHistory) { retainHistory = it; prefs.edit().putBoolean("retain_history", it).apply() } }
        item { SettingSwitch("Store voice transcripts", storeTranscripts) { storeTranscripts = it; prefs.edit().putBoolean("store_transcripts", it).apply() } }
        item { SettingSwitch("Keep screenshots after analysis", storeScreenshots) { storeScreenshots = it; prefs.edit().putBoolean("store_screenshots", it).apply() } }
        item { OutlinedButton(onClick = { prefs.edit().clear().apply(); settingsMessage = "Local app preferences cleared" }) { Text("Clear local preferences") } }
        item { SectionTitle("Security", "Keep external actions under your control") }
        item { SettingSwitch("Wi-Fi-only transfers", wifiOnly) { wifiOnly = it; prefs.edit().putBoolean("wifi_only", it).apply() } }
        item { SettingSwitch("Require tap before opening links", !autoOpen) { autoOpen = !it; prefs.edit().putBoolean("auto_open", autoOpen).apply() } }
        item { SettingSwitch("High-security confirmations", highSecurity) { highSecurity = it; prefs.edit().putBoolean("high_security", it).apply() } }
        item { SettingSwitch("App lock / biometric gate", appLock) { appLock = it; prefs.edit().putBoolean("app_lock", it).apply() } }
        item { SectionTitle("Voice & calls", "Microphone and call behaviour") }
        item { SettingSwitch("Push-to-talk toggle", pushToTalk) { pushToTalk = it; prefs.edit().putBoolean("push_to_talk", it).apply() } }
        item { Text("When enabled, the phone microphone listens only after you tap the voice control; tap again to stop.", color = Muted, style = MaterialTheme.typography.bodySmall) }
        item { SectionTitle("Notifications", "Choose what Jarvis may alert you about") }
        item { SettingSwitch("Task, file, and call notifications", notifications) { notifications = it; prefs.edit().putBoolean("notifications", it).apply() } }
        item { SectionTitle("Connected services", "Enable or disable integrations") }
        item { SettingSwitch("Allow connected services", integrations) { integrations = it; prefs.edit().putBoolean("integrations", it).apply() } }
        item { Text("Gemini keys are never displayed here. WhatsApp, Discord, GitHub, Notion, and Brave remain controlled by the PC bridge.", color = Muted, style = MaterialTheme.typography.bodySmall) }
        item { SectionTitle("Browser automation", "Keep web actions predictable") }
        item { SettingSwitch("Use Brave only", braveOnly) { braveOnly = it; prefs.edit().putBoolean("brave_only", it).apply() } }
        item { SettingSwitch("Require previews before web actions", highSecurity) { highSecurity = it; prefs.edit().putBoolean("high_security", it).apply() } }
        item { SectionTitle("Appearance & accessibility", "Comfort and readability") }
        item { SettingSwitch("Reduced motion", reducedMotion) { reducedMotion = it; prefs.edit().putBoolean("reduced_motion", it).apply() } }
        item { SectionTitle("Diagnostics & recovery", "Test, export, and restore") }
        item { Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.medium) { Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) { Text("Run connection, microphone, and bridge checks from the PC companion.", color = Muted); Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) { OutlinedButton(onClick = { bridge.heartbeat(); settingsMessage = "Connection check started" }) { Text("Run check") }; OutlinedButton(onClick = { settingsMessage = "Settings backup is stored locally on this device" }) { Text("Backup") } } } } }
        item { SectionTitle("Policies", "How Jarvis handles actions and data") }
        item { Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.medium) { Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) { Text("Privacy policy", fontWeight = FontWeight.Bold); Text("Jarvis uses your configured Gemini account for reasoning. Local preferences and task metadata stay on your devices unless you explicitly send them.", color = Muted, style = MaterialTheme.typography.bodySmall); Text("Action policy", fontWeight = FontWeight.Bold); Text("Sending, posting, purchasing, deleting, uploading, and settings changes require confirmation.", color = Muted, style = MaterialTheme.typography.bodySmall) } } }
        if (settingsMessage.isNotBlank()) item { Text(settingsMessage, color = Cyan, style = MaterialTheme.typography.bodySmall) }
        item { SectionTitle("Devices", "Review paired phones and revoke access") }
        item { Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.medium) { Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) { Text(devicesText, color = Muted); Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) { Button(onClick = { refresh("/api/mobile/devices", "paired device(s)") { devicesText = it } }) { Text("Refresh devices") }; OutlinedButton(onClick = { showRevokeAll = true }) { Text("Revoke all") } } } } }
        item { SectionTitle("Task inbox", "See what Jarvis is processing on the PC") }
        item { Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.medium) { Column(Modifier.padding(16.dp)) { Text(tasksText, color = Muted); OutlinedButton(onClick = { refresh("/api/mobile/tasks", "recent task(s)") { tasksText = it } }) { Text("Refresh task inbox") } } } }
        item { SectionTitle("Research workspace", "Saved reports created by Jarvis") }
        item { Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.medium) { Column(Modifier.padding(16.dp)) { Text(researchText, color = Muted); OutlinedButton(onClick = { refresh("/api/mobile/research", "saved report(s)") { researchText = it } }) { Text("Refresh reports") } } } }
        item { SectionTitle("Permissions", "Android controls for calls and voice") }
        if (android.os.Build.VERSION.SDK_INT >= 34) item { OutlinedButton(onClick = { runCatching { context.startActivity(Intent(Settings.ACTION_MANAGE_APP_USE_FULL_SCREEN_INTENT, Uri.parse("package:${context.packageName}"))) }.onFailure { runCatching { context.startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:${context.packageName}"))) } } }) { Text("Manage full-screen call permission") } }
        item { Button(onClick = { bridge.heartbeat() }) { Text("Check PC connection") } }
    }
    if (showRevokeAll) {
        AlertDialog(onDismissRequest = { showRevokeAll = false }, title = { Text("Revoke all devices?") }, text = { Text("Every paired phone will be disconnected. You will need to pair again.") }, confirmButton = { TextButton(onClick = { showRevokeAll = false; scope.launch(Dispatchers.IO) { bridge.request("POST", "/api/mobile/revoke-all").close(); withContext(Dispatchers.Main) { devicesText = "All devices revoked" } } }) { Text("Revoke all") } }, dismissButton = { TextButton(onClick = { showRevokeAll = false }) { Text("Cancel") } })
    }
}
private data class SettingsSection(val title: String, val subtitle: String, val icon: androidx.compose.ui.graphics.vector.ImageVector)

@Composable private fun SettingsScreen(
    bridge: BridgeClient,
    folderAccess: PhoneFolderAccess,
    folderRoots: List<String>,
    onFolderRootsChanged: () -> Unit,
    folderMessage: String,
    onFolderMessageChanged: (String) -> Unit,
    onPickFolder: () -> Unit
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val prefs = remember { context.getSharedPreferences("settings", Context.MODE_PRIVATE) }
    var selected by rememberSaveable { mutableStateOf<String?>(null) }
    BackHandler(enabled = selected != null) { selected = null }
    var wifiOnly by remember { mutableStateOf(prefs.getBoolean("wifi_only", true)) }
    var autoOpen by remember { mutableStateOf(prefs.getBoolean("auto_open", false)) }
    var highSecurity by remember { mutableStateOf(prefs.getBoolean("high_security", true)) }
    var appLock by remember { mutableStateOf(prefs.getBoolean("app_lock", true)) }
    var pushToTalk by remember { mutableStateOf(prefs.getBoolean("push_to_talk", false)) }
    var wakeEnabled by remember { mutableStateOf(prefs.getBoolean("wake_listener", false)) }
    var notifications by remember { mutableStateOf(prefs.getBoolean("notifications", true)) }
    var integrations by remember { mutableStateOf(prefs.getBoolean("integrations", true)) }
    var braveOnly by remember { mutableStateOf(prefs.getBoolean("brave_only", true)) }
    var reducedMotion by remember { mutableStateOf(prefs.getBoolean("reduced_motion", false)) }
    var retainHistory by remember { mutableStateOf(prefs.getBoolean("retain_history", true)) }
    var storeTranscripts by remember { mutableStateOf(prefs.getBoolean("store_transcripts", false)) }
    var storeScreenshots by remember { mutableStateOf(prefs.getBoolean("store_screenshots", false)) }
    var displayName by rememberSaveable { mutableStateOf(prefs.getString("display_name", "Sir") ?: "Sir") }
    var language by rememberSaveable { mutableStateOf(prefs.getString("language", "English") ?: "English") }
    var autonomy by rememberSaveable { mutableStateOf(prefs.getString("autonomy", "Normal") ?: "Normal") }
    var message by remember { mutableStateOf("") }
    var pairingUrl by remember { mutableStateOf(bridge.savedUrl()) }
    var pairingToken by remember { mutableStateOf(bridge.savedToken()) }
    var showPairing by rememberSaveable { mutableStateOf(false) }
    val sections = listOf(
        SettingsSection("Personalization", "Name, language, and voice", Icons.Default.Person),
        SettingsSection("Voice & calls", "Microphone and call behaviour", Icons.Default.Call),
        SettingsSection("Notifications", "Task, file, and call alerts", Icons.Default.Notifications),
        SettingsSection("Appearance", "Motion and readability", Icons.Default.Palette),
        SettingsSection("Autonomy", "Freedom with a safety boundary", Icons.Default.Tune),
        SettingsSection("Security", "Transfers and confirmations", Icons.Default.Security),
        SettingsSection("Privacy", "Memory, transcripts, and screenshots", Icons.Default.Lock),
        SettingsSection("Connected services", "Integrations and access", Icons.Default.Devices),
        SettingsSection("Browser automation", "Brave and action previews", Icons.Default.Search),
        SettingsSection("Devices", "Paired phones and access", Icons.Default.DevicesOther),
        SettingsSection("Task inbox", "Live PC processing", Icons.Default.CheckCircle),
        SettingsSection("Research workspace", "Saved Jarvis reports", Icons.Default.Search),
        SettingsSection("Diagnostics & recovery", "Connection checks and backups", Icons.Default.Build),
        SettingsSection("Permissions", "Android voice and call access", Icons.Default.AdminPanelSettings),
        SettingsSection("Phone folders", "Choose shared folders Jarvis may manage", Icons.Default.Folder),
        SettingsSection("About JARVIS", "Identity, version, and licences", Icons.Default.Info),
        SettingsSection("Policies", "Action and data handling", Icons.Default.Description)
    )
    AnimatedContent(
        targetState = selected,
        transitionSpec = {
            if (targetState != null) {
                (fadeIn(animationSpec = tween(75, easing = FastOutSlowInEasing)) +
                    slideInHorizontally(animationSpec = tween(75, easing = FastOutSlowInEasing)) { fullWidth -> fullWidth / 8 })
                    .togetherWith(
                        fadeOut(animationSpec = tween(75, easing = FastOutSlowInEasing)) +
                        slideOutHorizontally(animationSpec = tween(75, easing = FastOutSlowInEasing)) { fullWidth -> -fullWidth / 8 }
                    )
            } else {
                (fadeIn(animationSpec = tween(75, easing = FastOutSlowInEasing)) +
                    slideInHorizontally(animationSpec = tween(75, easing = FastOutSlowInEasing)) { fullWidth -> -fullWidth / 8 })
                    .togetherWith(
                        fadeOut(animationSpec = tween(75, easing = FastOutSlowInEasing)) +
                        slideOutHorizontally(animationSpec = tween(75, easing = FastOutSlowInEasing)) { fullWidth -> fullWidth / 8 }
                    )
            }
        },
        label = "settings_drilldown"
    ) { currentSelected ->
        if (currentSelected == null) {

        LazyColumn(contentPadding = PaddingValues(start = 16.dp, top = 18.dp, end = 16.dp, bottom = 32.dp), verticalArrangement = Arrangement.spacedBy(4.dp), modifier = Modifier.fillMaxSize()) {
            item { Text("Settings", style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.Bold); Text("Everything about your Jarvis companion", color = Muted, modifier = Modifier.padding(bottom = 12.dp)) }
            items(sections.size) { index -> val item = sections[index]; Card(onClick = { selected = item.title }, colors = CardDefaults.cardColors(containerColor = Color.Transparent), shape = MaterialTheme.shapes.large, modifier = Modifier.fillMaxWidth()) { Row(Modifier.padding(horizontal = 8.dp, vertical = 14.dp), verticalAlignment = Alignment.CenterVertically) { Icon(item.icon, null, tint = Muted, modifier = Modifier.size(30.dp)); Column(Modifier.padding(start = 18.dp).weight(1f)) { Text(item.title, style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.SemiBold); Text(item.subtitle, color = Muted, style = MaterialTheme.typography.bodyMedium) }; Icon(Icons.Default.ChevronRight, null, tint = Muted) } } }
        }
    
        } else {

        val section = sections.firstOrNull { it.title == selected }
        if (section == null) {
            selected = null
            return@AnimatedContent
        }
        LazyColumn(contentPadding = PaddingValues(start = 16.dp, top = 12.dp, end = 16.dp, bottom = 32.dp), verticalArrangement = Arrangement.spacedBy(12.dp), modifier = Modifier.fillMaxSize()) {
            item { Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.fillMaxWidth()) { IconButton(onClick = { selected = null }) { Icon(Icons.Default.ArrowBack, "Back") }; Column(Modifier.weight(1f)) { Text(section.title, style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold); Text(section.subtitle, color = Muted, style = MaterialTheme.typography.bodySmall) }; Icon(section.icon, null, tint = Cyan, modifier = Modifier.size(28.dp)) } }
            when (section.title) {
                "About JARVIS" -> item { DetailCard("J.A.R.V.I.S. Companion", "Version 1.0  -  Cloud Gemini brain  -  Local device bridge\n\nAndroidX, Kotlin, OkHttp, and Media3 are used under Apache License 2.0.") }
                "Personalization" -> item { Column(verticalArrangement = Arrangement.spacedBy(10.dp)) { DetailCard("Your preferences", "These settings are saved only on this device."); OutlinedTextField(displayName, { displayName = it; prefs.edit().putString("display_name", it).apply() }, label = { Text("How Jarvis addresses you") }, singleLine = true, modifier = Modifier.fillMaxWidth()); OutlinedTextField(language, { language = it; prefs.edit().putString("language", it).apply() }, label = { Text("Preferred language") }, singleLine = true, modifier = Modifier.fillMaxWidth()) } }
                "Autonomy" -> item { Column(verticalArrangement = Arrangement.spacedBy(10.dp)) { DetailCard("Choose an operating mode", "Advanced mode still confirms external or destructive actions."); Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.large) { Column(Modifier.padding(12.dp)) { listOf("Read-only", "Normal", "Advanced").forEach { level -> Row(verticalAlignment = Alignment.CenterVertically) { RadioButton(autonomy == level, { autonomy = level; prefs.edit().putString("autonomy", level).apply(); scope.launch { val permMode = if (level == "Read-only") "read_only" else if (level == "Advanced") "advanced" else "normal"; val j = JSONObject().put("permission_mode", permMode); bridge.updateSettings(j) } }); Text(level) } } } } } }
                "Privacy" -> item { Column(verticalArrangement = Arrangement.spacedBy(10.dp)) { SettingSwitch("Keep local conversation memory", retainHistory) { retainHistory = it; prefs.edit().putBoolean("retain_history", it).apply() }; SettingSwitch("Store voice transcripts", storeTranscripts) { storeTranscripts = it; prefs.edit().putBoolean("store_transcripts", it).apply() }; SettingSwitch("Keep screenshots after analysis", storeScreenshots) { storeScreenshots = it; prefs.edit().putBoolean("store_screenshots", it).apply() } } }
                "Security" -> item { Column(verticalArrangement = Arrangement.spacedBy(10.dp)) { SettingSwitch("Wi-Fi-only transfers", wifiOnly) { wifiOnly = it; prefs.edit().putBoolean("wifi_only", it).apply() }; SettingSwitch("Require tap before opening links", !autoOpen) { autoOpen = !it; prefs.edit().putBoolean("auto_open", autoOpen).apply() }; SettingSwitch("High-security confirmations", highSecurity) { highSecurity = it; prefs.edit().putBoolean("high_security", it).apply() }; SettingSwitch("App lock / biometric gate", appLock) { appLock = it; prefs.edit().putBoolean("app_lock", it).apply() } } }
                "Voice & calls" -> item { Column(verticalArrangement = Arrangement.spacedBy(10.dp)) { SettingSwitch("Wake phrase listener", wakeEnabled) { enabled -> wakeEnabled = enabled; prefs.edit().putBoolean("wake_listener", enabled).apply(); if (enabled) androidx.core.content.ContextCompat.startForegroundService(context, Intent(context, com.jarvis.companion.core.AssistantWakeService::class.java)) else context.stopService(Intent(context, com.jarvis.companion.core.AssistantWakeService::class.java)) }; SettingSwitch("Push-to-talk toggle", pushToTalk) { pushToTalk = it; prefs.edit().putBoolean("push_to_talk", it).apply() }; var phoneKey by remember { mutableStateOf(bridge.phoneGeminiKey()) }; OutlinedTextField(phoneKey, { phoneKey = it; bridge.setPhoneGeminiKey(it) }, label = { Text("Phone-only Gemini API key") }, supportingText = { Text("Encrypted on this phone; used when the PC is offline. Do not share this key.") }, singleLine = true, modifier = Modifier.fillMaxWidth()); DetailCard("Say 'Jarvis, search ...'", "The listener uses Android speech recognition locally and contacts Gemini only after it hears a query. Android will show an ongoing microphone notification while enabled. Phone-only calls use Gemini directly and cannot control the PC.") } }
                "Notifications" -> item { SettingSwitch("Task, file, and call notifications", notifications) { notifications = it; prefs.edit().putBoolean("notifications", it).apply() } }
                "Connected services" -> item {
                    var pcTools by remember { mutableStateOf(mapOf(
                        "discord" to true,
                        "whatsapp" to true,
                        "instagram" to true,
                        "valorant_copilot" to true,
                        "web_search" to true,
                        "desktop_control" to true,
                        "file_analysis" to true,
                        "github" to true,
                        "notion" to true
                    )) }

                    LaunchedEffect(Unit) {
                        bridge.getSettings()?.let { settingsJson ->
                            val toolsObj = settingsJson.optJSONObject("tools")
                            if (toolsObj != null) {
                                val m = mutableMapOf<String, Boolean>()
                                toolsObj.keys().forEach { k -> m[k] = toolsObj.optBoolean(k, true) }
                                pcTools = m
                            }
                        }
                    }

                    Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                        DetailCard("Live Connected Services", "Tap any integration to immediately toggle or restrict Jarvis from using that service on your PC.")
                        
                        listOf(
                            Triple("Discord Bot & Voice Music", "discord", "Control voice channels, text messages, and Spotify/YouTube music"),
                            Triple("WhatsApp Desktop Bridge", "whatsapp", "Send, inspect, and notify messages via Baileys bridge"),
                            Triple("Instagram Automation", "instagram", "Manage direct messages, user searches, and alerts"),
                            Triple("Valorant Tactical Copilot", "valorant_copilot", "Live economy analysis and buy/save coaching"),
                            Triple("Web & Deep Research (Brave)", "web_search", "Browse online documentation, search engines, and articles"),
                            Triple("Desktop PC Control", "desktop_control", "Launch applications, system shortcuts, and window controls"),
                            Triple("Local File System Analysis", "file_analysis", "Search, read, and manage workspace projects"),
                            Triple("GitHub Workspace Tools", "github", "Inspect repositories, commit logs, and pull requests"),
                            Triple("Notion Workspace Sync", "notion", "Sync documentation notes, databases, and pages")
                        ).forEach { (title, key, desc) ->
                            val isEnabled = pcTools[key] ?: true
                            Box(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .clip(RoundedCornerShape(14.dp))
                                    .background(if (isEnabled) Color(0x2200E5FF) else Color(0xFF0C1424))
                                    .border(1.dp, if (isEnabled) Color(0x5500E5FF) else Color(0x2200E5FF), RoundedCornerShape(14.dp))
                                    .clickable {
                                        val next = !isEnabled
                                        val updated = pcTools.toMutableMap().apply { put(key, next) }
                                        pcTools = updated
                                        scope.launch {
                                            val j = JSONObject()
                                            val tObj = JSONObject()
                                            updated.forEach { (k, v) -> tObj.put(k, v) }
                                            j.put("tools", tObj)
                                            bridge.updateSettings(j)
                                        }
                                    }
                                    .padding(horizontal = 16.dp, vertical = 12.dp)
                            ) {
                                Row(
                                    modifier = Modifier.fillMaxWidth(),
                                    verticalAlignment = Alignment.CenterVertically
                                ) {
                                    Column(modifier = Modifier.weight(1f)) {
                                        Text(title, style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold, color = Color.White)
                                        Text(desc, style = MaterialTheme.typography.bodySmall, color = Muted)
                                    }
                                    Switch(
                                        checked = isEnabled,
                                        onCheckedChange = { checked ->
                                            val updated = pcTools.toMutableMap().apply { put(key, checked) }
                                            pcTools = updated
                                            scope.launch {
                                                val j = JSONObject()
                                                val tObj = JSONObject()
                                                updated.forEach { (k, v) -> tObj.put(k, v) }
                                                j.put("tools", tObj)
                                                bridge.updateSettings(j)
                                            }
                                        },
                                        colors = SwitchDefaults.colors(
                                            checkedThumbColor = Cyan,
                                            checkedTrackColor = Color(0x4400E5FF),
                                            uncheckedThumbColor = Muted,
                                            uncheckedTrackColor = Color(0xFF162032)
                                        )
                                    )
                                }
                            }
                        }
                    }
                }
                "Browser automation" -> item { Column(verticalArrangement = Arrangement.spacedBy(10.dp)) { SettingSwitch("Use Brave only", braveOnly) { braveOnly = it; prefs.edit().putBoolean("brave_only", it).apply() }; SettingSwitch("Require previews before web actions", highSecurity) { highSecurity = it; prefs.edit().putBoolean("high_security", it).apply() } } }
                "Appearance" -> item { Column(verticalArrangement = Arrangement.spacedBy(10.dp)) { SettingSwitch("Reduced motion", reducedMotion) { reducedMotion = it; prefs.edit().putBoolean("reduced_motion", it).apply() }; DetailCard("Theme", "Jarvis uses a dark navy theme with cyan accents for comfortable long sessions.") } }
                "Diagnostics & recovery" -> item { Column(verticalArrangement = Arrangement.spacedBy(10.dp)) { DetailCard("Self-checks", "Jarvis retries connection checks automatically and reports the exact failure cause."); Button(onClick = { bridge.heartbeat(); message = "Connection check started" }) { Text("Run connection check") }; if (message.isNotBlank()) Text(message, color = Cyan) } }
                "Policies" -> item { DetailCard("Action policy", "Sending, posting, purchasing, deleting, uploading, and settings changes require confirmation. Local preferences stay on your devices unless you send them.") }
                "Devices" -> item { Column(verticalArrangement = Arrangement.spacedBy(10.dp)) { DetailCard("Paired devices", "Review and revoke paired phones from the PC companion. Pairing credentials are encrypted on this phone and are not shown on Home."); OutlinedButton(onClick = { showPairing = !showPairing }) { Text(if (showPairing) "Hide pairing details" else "Manage pairing") }; if (showPairing) { OutlinedTextField(pairingUrl, { pairingUrl = it }, label = { Text("PC bridge URL") }, singleLine = true, modifier = Modifier.fillMaxWidth()); OutlinedTextField(value = pairingToken, onValueChange = { pairingToken = it }, label = { Text("Pairing token") }, visualTransformation = PasswordVisualTransformation(), singleLine = true, modifier = Modifier.fillMaxWidth()); Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) { Button(onClick = { bridge.pair(pairingUrl, pairingToken, android.os.Build.MODEL) { ok, text -> message = text; if (ok) showPairing = false } }, modifier = Modifier.weight(1f)) { Text("Pair / reconnect") }; OutlinedButton(onClick = { bridge.revoke(); pairingUrl = ""; pairingToken = ""; message = "Device revoked" }) { Text("Revoke") } }; if (message.isNotBlank()) Text(message, color = Cyan, style = MaterialTheme.typography.bodySmall) }; OutlinedButton(onClick = { bridge.heartbeat(); message = "Device status refreshed" }) { Text("Refresh devices") } } }
                "Task inbox" -> item { DetailCard("Live task session", "Follow Jarvis's current work from the Tasks tab. Completed tasks are not shown as active work.") }
                "Research workspace" -> item { DetailCard("Saved reports", "Research reports created by Jarvis are stored in the approved workspace on your PC.") }
                "Permissions" -> item { Column(verticalArrangement = Arrangement.spacedBy(10.dp)) { DetailCard("Android permissions", "Voice input, notifications, and full-screen call alerts are managed by Android settings."); Button(onClick = { context.startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:${context.packageName}"))) }) { Text("Open Android app permissions") } } }
                "Phone folders" -> item {
                    // Uses folderAccess, folderRoots, folderMessage, folderPicker hoisted above
                    Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                        DetailCard("Jarvis phone folders", "Jarvis can read, organize, create, copy, move, and delete files inside folders you choose here. Android system folders, app-private data, Android/data, and Android/obb remain blocked.")
                        Button(onClick = { onPickFolder() }, modifier = Modifier.fillMaxWidth()) { Icon(Icons.Default.CreateNewFolder, null); Spacer(Modifier.width(8.dp)); Text("Add an accessible folder") }
                        if (folderRoots.isEmpty()) Text("No shared-storage folder has been granted yet.", color = Muted)
                        folderRoots.forEach { root ->
                            Card(colors = CardDefaults.cardColors(containerColor = Surface), shape = MaterialTheme.shapes.medium) {
                                Row(Modifier.fillMaxWidth().padding(12.dp), verticalAlignment = Alignment.CenterVertically) {
                                    Text(folderAccess.displayName(root), modifier = Modifier.weight(1f))
                                    TextButton(onClick = { folderAccess.remove(root); onFolderRootsChanged(); onFolderMessageChanged("Folder access removed") }) { Text("Remove") }
                                }
                            }
                        }
                        if (folderRoots.isNotEmpty()) OutlinedButton(onClick = { folderAccess.clear(); onFolderRootsChanged(); onFolderMessageChanged("All folder access removed") }, modifier = Modifier.fillMaxWidth()) { Text("Remove all folder access") }
                        if (folderMessage.isNotBlank()) Text(folderMessage, color = Cyan)
                    }
                }
            }
        }
    }
        }
    }



@Composable private fun DetailCard(title: String, body: String) {
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(16.dp))
            .background(Color(0xFF0C1424))
            .border(1.dp, Brush.horizontalGradient(listOf(Color(0x3300E5FF), Color(0x1400E5FF))), RoundedCornerShape(16.dp))
            .padding(18.dp)
    ) {
        Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Text(title, style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.Bold, color = Cyan)
            Text(body, color = Muted, style = MaterialTheme.typography.bodyMedium)
        }
    }
}

@Composable private fun SettingSwitch(label: String, value: Boolean, onChange: (Boolean) -> Unit) {
    val animatedBg by animateColorAsState(
        targetValue = if (value) Color(0x2200E5FF) else Color(0xFF0C1424),
        animationSpec = tween(150, easing = FastOutSlowInEasing),
        label = "switch_bg"
    )
    val animatedBorder by animateColorAsState(
        targetValue = if (value) Color(0x5500E5FF) else Color(0x2200E5FF),
        animationSpec = tween(150, easing = FastOutSlowInEasing),
        label = "switch_border"
    )
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(14.dp))
            .background(animatedBg)
            .border(1.dp, animatedBorder, RoundedCornerShape(14.dp))
            .clickable(
                interactionSource = remember { MutableInteractionSource() },
                indication = null
            ) { onChange(!value) }
            .padding(horizontal = 16.dp, vertical = 10.dp)
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically
        ) {
            Text(label, modifier = Modifier.weight(1f), style = MaterialTheme.typography.bodyMedium, color = Color.White)
            Switch(
                checked = value,
                onCheckedChange = onChange,
                colors = SwitchDefaults.colors(
                    checkedThumbColor = Cyan,
                    checkedTrackColor = Color(0x4400E5FF),
                    uncheckedThumbColor = Muted,
                    uncheckedTrackColor = Color(0xFF162032)
                )
            )
        }
    }
}

@Composable private fun EmptyCard(title: String, subtitle: String) {
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(14.dp))
            .background(Color(0xFF0C1424))
            .border(1.dp, Color(0x1F00E5FF), RoundedCornerShape(14.dp))
            .padding(18.dp)
    ) {
        Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Text(title, fontWeight = FontWeight.Bold, color = Cyan)
            Text(subtitle, color = Muted, style = MaterialTheme.typography.bodySmall)
        }
    }
}
private fun appTypography(): Typography { val t = Typography(); val f = FontFamily.Default; return t.copy(displayLarge = t.displayLarge.copy(fontFamily = f, fontSize = 34.sp, lineHeight = 40.sp), displayMedium = t.displayMedium.copy(fontFamily = f, fontSize = 30.sp, lineHeight = 36.sp), displaySmall = t.displaySmall.copy(fontFamily = f, fontSize = 26.sp, lineHeight = 32.sp), headlineLarge = t.headlineLarge.copy(fontFamily = f, fontSize = 28.sp, lineHeight = 34.sp), headlineMedium = t.headlineMedium.copy(fontFamily = f, fontSize = 24.sp, lineHeight = 30.sp), headlineSmall = t.headlineSmall.copy(fontFamily = f, fontSize = 21.sp, lineHeight = 26.sp), titleLarge = t.titleLarge.copy(fontFamily = f, fontSize = 19.sp, lineHeight = 24.sp), titleMedium = t.titleMedium.copy(fontFamily = f, fontSize = 16.sp, lineHeight = 20.sp), titleSmall = t.titleSmall.copy(fontFamily = f, fontSize = 14.sp, lineHeight = 18.sp), bodyLarge = t.bodyLarge.copy(fontFamily = f, fontSize = 16.sp, lineHeight = 22.sp), bodyMedium = t.bodyMedium.copy(fontFamily = f, fontSize = 14.sp, lineHeight = 20.sp), bodySmall = t.bodySmall.copy(fontFamily = f, fontSize = 12.sp, lineHeight = 16.sp), labelLarge = t.labelLarge.copy(fontFamily = f, fontSize = 13.sp, lineHeight = 16.sp), labelMedium = t.labelMedium.copy(fontFamily = f, fontSize = 12.sp, lineHeight = 14.sp), labelSmall = t.labelSmall.copy(fontFamily = f, fontSize = 11.sp, lineHeight = 13.sp)) }
@Composable fun JarvisTheme(content: @Composable () -> Unit) { MaterialTheme(colorScheme = darkColorScheme(primary = Cyan, secondary = Green, background = Navy, surface = Surface, onSurface = Color(0xFFE8F0F7)), typography = appTypography(), content = content) }
