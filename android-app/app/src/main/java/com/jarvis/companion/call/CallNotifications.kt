package com.jarvis.companion.call

import android.app.*
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.media.AudioAttributes
import android.net.Uri
import androidx.core.app.NotificationCompat
import com.jarvis.companion.R
import com.jarvis.companion.ui.IncomingCallActivity

object CallNotifications {
    const val CHANNEL = "jarvis_calls"
    const val ACTION_ANSWER = "com.jarvis.companion.ANSWER"
    const val ACTION_DECLINE = "com.jarvis.companion.DECLINE"
    fun channel(context: Context) { val manager = context.getSystemService(NotificationManager::class.java); if (manager.getNotificationChannel(CHANNEL) == null) { val c = NotificationChannel(CHANNEL, "Jarvis calls", NotificationManager.IMPORTANCE_HIGH); c.setSound(android.provider.Settings.System.DEFAULT_RINGTONE_URI, AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_NOTIFICATION_RINGTONE).build()); c.enableVibration(true); c.lightColor = Color.CYAN; manager.createNotificationChannel(c) } }
    fun incoming(context: Context): Notification {
        val answer = PendingIntent.getBroadcast(context, 1, Intent(context, CallActionReceiver::class.java).setAction(ACTION_ANSWER), PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
        val decline = PendingIntent.getBroadcast(context, 2, Intent(context, CallActionReceiver::class.java).setAction(ACTION_DECLINE), PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
        val full = PendingIntent.getActivity(context, 3, Intent(context, IncomingCallActivity::class.java), PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
        return NotificationCompat.Builder(context, CHANNEL).setSmallIcon(android.R.drawable.sym_call_incoming).setContentTitle("J.A.R.V.I.S.").setContentText("Incoming Jarvis call").setCategory(NotificationCompat.CATEGORY_CALL).setPriority(NotificationCompat.PRIORITY_MAX).setOngoing(true).setAutoCancel(false).setFullScreenIntent(full, true).addAction(android.R.drawable.sym_action_call, "Answer", answer).addAction(android.R.drawable.ic_menu_close_clear_cancel, "Decline", decline).build()
    }
}
