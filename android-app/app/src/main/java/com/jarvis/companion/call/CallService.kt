package com.jarvis.companion.call

import android.app.Service
import android.content.Intent
import android.os.IBinder
import androidx.core.app.NotificationCompat
import com.jarvis.companion.core.BridgeClient

class CallService : Service() {
    companion object { const val NOTIFICATION_ID = 4101; const val ACTION_RING = "com.jarvis.companion.RING" }
    private lateinit var bridge: BridgeClient
    override fun onCreate() { super.onCreate(); bridge = BridgeClient(this); CallNotifications.channel(this) }
    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_RING) { startForeground(NOTIFICATION_ID, CallNotifications.incoming(this)) }
        return START_STICKY
    }
    override fun onBind(intent: Intent?): IBinder? = null
}
