package com.jarvis.companion.call

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import com.jarvis.companion.core.CallHistory

class CallActionReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        when (intent.action) {
            CallNotifications.ACTION_ANSWER -> { context.stopService(Intent(context, CallService::class.java)); context.startActivity(Intent(context, com.jarvis.companion.ui.IncomingCallActivity::class.java).setFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP).putExtra("answer", true)) }
            CallNotifications.ACTION_DECLINE -> { CallHistory(context).missed(); context.stopService(Intent(context, CallService::class.java)); context.getSystemService(android.app.NotificationManager::class.java).cancel(CallService.NOTIFICATION_ID) }
        }
    }
}
