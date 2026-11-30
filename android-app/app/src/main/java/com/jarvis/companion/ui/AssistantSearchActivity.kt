package com.jarvis.companion.ui

import android.os.Bundle
import android.content.Intent
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp
import com.jarvis.companion.core.BridgeClient
import kotlinx.coroutines.launch

/** Compact assistant surface opened after “Jarvis, search …” is heard. */
class AssistantSearchActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val bridge = BridgeClient(this)
        setContent { JarvisTheme { SearchPanel(bridge, intent.getStringExtra(EXTRA_QUERY).orEmpty()) { finish() } } }
    }
    companion object { const val EXTRA_QUERY = "query" }
}

@Composable private fun SearchPanel(bridge: BridgeClient, initial: String, close: () -> Unit) {
    val scope = rememberCoroutineScope()
    var query by remember { mutableStateOf(initial) }
    var answer by remember { mutableStateOf("") }
    var busy by remember { mutableStateOf(false) }
    Surface(color = Color(0xFF08111F), modifier = Modifier.fillMaxSize()) {
        Column(Modifier.fillMaxSize().padding(20.dp), verticalArrangement = Arrangement.spacedBy(14.dp)) {
            Row(horizontalArrangement = Arrangement.SpaceBetween, modifier = Modifier.fillMaxWidth()) { Text("Jarvis search", style = MaterialTheme.typography.headlineSmall, color = Color.White); TextButton(onClick = close) { Text("Close") } }
            Text("Searches are routed through your private PC/Brave bridge.", color = Color(0xFF9CB1C8), style = MaterialTheme.typography.bodySmall)
            OutlinedTextField(query, { query = it }, label = { Text("What should I search?") }, modifier = Modifier.fillMaxWidth(), enabled = !busy, singleLine = false)
            Button(onClick = { val text = query.trim(); if (text.isNotBlank() && !busy) { busy = true; answer = "Searching…"; scope.launch { runCatching { bridge.chat("Search deeply for: $text. Use Brave/web research, filter sources, and return a concise answer with source links.") }.onSuccess { answer = it }.onFailure { answer = it.message ?: "Jarvis could not complete the search." }; busy = false } } }, enabled = query.isNotBlank() && !busy, modifier = Modifier.fillMaxWidth()) { Text(if (busy) "Searching…" else "Search") }
            if (answer.isNotBlank()) Card(colors = CardDefaults.cardColors(containerColor = Color(0xFF172940)), modifier = Modifier.fillMaxWidth().weight(1f)) { Text(answer, color = Color.White, modifier = Modifier.padding(16.dp).verticalScroll(rememberScrollState())) }
        }
    }
}
