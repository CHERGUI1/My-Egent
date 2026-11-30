package com.jarvis.companion.core

import android.app.*
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.PixelFormat
import android.hardware.display.DisplayManager
import android.hardware.display.VirtualDisplay
import android.media.ImageReader
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.os.*
import androidx.core.app.NotificationCompat
import android.content.pm.ServiceInfo
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.RequestBody.Companion.toRequestBody
import java.io.ByteArrayOutputStream
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

class PhoneStreamService : Service() {
    private var projection: MediaProjection? = null
    private var display: VirtualDisplay? = null
    private var reader: ImageReader? = null
    private var bridge: BridgeClient? = null
    private val handler = Handler(Looper.getMainLooper())
    private val uploadExecutor = Executors.newSingleThreadExecutor()
    private val uploading = AtomicBoolean(false)
    private var running = false
    private val projectionCallback = object : MediaProjection.Callback() {
        override fun onStop() {
            stopCapture()
            stopSelf()
        }
    }

    override fun onBind(intent: Intent?) = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) { stopCapture(); stopSelf(); return START_NOT_STICKY }
        val resultCode = intent?.getIntExtra(EXTRA_RESULT_CODE, Activity.RESULT_CANCELED) ?: Activity.RESULT_CANCELED
        val data = intent?.getParcelableExtra<Intent>(EXTRA_DATA) ?: return START_NOT_STICKY
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                startForeground(NOTIFICATION_ID, notification(), ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION)
            } else {
                startForeground(NOTIFICATION_ID, notification())
            }
            if (!running) startCapture(resultCode, data)
        } catch (_: SecurityException) {
            stopSelf()
        } catch (_: IllegalStateException) {
            stopSelf()
        }
        return START_STICKY
    }

    private fun notification() = NotificationCompat.Builder(this, NotificationHelper.UPDATE_CHANNEL)
        .setSmallIcon(android.R.drawable.ic_menu_view).setContentTitle("JARVIS phone stream")
        .setContentText("Sharing your phone screen with the private PC bridge")
        .setOngoing(true).setCategory(NotificationCompat.CATEGORY_SERVICE).build()

    private fun startCapture(resultCode: Int, data: Intent) {
        val metrics = resources.displayMetrics
        // Capture at Full HD in the phone's native orientation (1920x1080
        // landscape or 1080x1920 portrait), preserving aspect ratio.
        val portrait = metrics.heightPixels > metrics.widthPixels
        val maxWidth = if (portrait) 1080 else 1920
        val maxHeight = if (portrait) 1920 else 1080
        val scale = minOf(maxWidth.toFloat() / metrics.widthPixels, maxHeight.toFloat() / metrics.heightPixels, 1f)
        val width = (metrics.widthPixels * scale).toInt().coerceAtLeast(1)
        val height = (metrics.heightPixels * scale).toInt().coerceAtLeast(1)
        val density = metrics.densityDpi
        val manager = getSystemService(MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
        projection = manager.getMediaProjection(resultCode, data) ?: error("Android did not grant screen capture")
        projection?.registerCallback(projectionCallback, handler)
        reader = ImageReader.newInstance(width, height, PixelFormat.RGBA_8888, 2)
        display = projection?.createVirtualDisplay("JarvisPhoneStream", width, height, density, DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR, reader?.surface, null, handler)
        bridge = BridgeClient(this)
        running = true
        handler.post(captureRunnable)
    }

    private val captureRunnable = object : Runnable {
        override fun run() {
            if (!running) return
            try {
                reader?.acquireLatestImage()?.use { image ->
                    val plane = image.planes[0]
                    val pixelStride = plane.pixelStride
                    val rowStride = plane.rowStride
                    val rowPadding = (rowStride - pixelStride * image.width).coerceAtLeast(0)
                    val paddedWidth = image.width + rowPadding / pixelStride
                    val padded = Bitmap.createBitmap(paddedWidth, image.height, Bitmap.Config.ARGB_8888)
                    padded.copyPixelsFromBuffer(plane.buffer)
                    val bitmap = if (paddedWidth == image.width) padded else Bitmap.createBitmap(padded, 0, 0, image.width, image.height)
                    val out = ByteArrayOutputStream()
                    bitmap.compress(Bitmap.CompressFormat.JPEG, 72, out)
                    bitmap.recycle()
                    if (bitmap !== padded) padded.recycle()
                    val jpeg = out.toByteArray()
                    if (uploading.compareAndSet(false, true)) {
                        uploadExecutor.execute {
                            try {
                                bridge?.request("POST", "/api/mobile/phone-stream/frame", jpeg.toRequestBody("image/jpeg".toMediaType()))?.close()
                            } catch (_: Exception) { } finally { uploading.set(false) }
                        }
                    }
                }
            } catch (_: Exception) { }
            handler.postDelayed(this, 200L)
        }
    }

    private fun stopCapture() {
        running = false
        handler.removeCallbacks(captureRunnable)
        display?.release(); display = null
        reader?.close(); reader = null
        projection?.unregisterCallback(projectionCallback)
        projection?.stop(); projection = null
        bridge = null
        uploading.set(false)
    }

    override fun onDestroy() { stopCapture(); uploadExecutor.shutdownNow(); super.onDestroy() }

    companion object {
        const val ACTION_STOP = "com.jarvis.companion.STOP_PHONE_STREAM"
        const val EXTRA_RESULT_CODE = "result_code"
        const val EXTRA_DATA = "projection_data"
        const val NOTIFICATION_ID = 4402
    }
}
