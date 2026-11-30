package com.jarvis.companion.core

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) { if (intent.action == Intent.ACTION_BOOT_COMPLETED) { BridgeMonitor.start(context); androidx.core.content.ContextCompat.startForegroundService(context, Intent(context, BridgeMonitorService::class.java)) } }
}
