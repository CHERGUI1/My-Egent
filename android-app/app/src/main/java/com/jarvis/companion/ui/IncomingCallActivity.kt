package com.jarvis.companion.ui

import android.Manifest
import android.app.KeyguardManager
import android.content.*
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.animation.*
import androidx.compose.animation.core.*
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.scale
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.jarvis.companion.core.BridgeClient
import com.jarvis.companion.core.CallHistory
import com.jarvis.companion.core.PhoneGeminiLiveClient
import kotlinx.coroutines.*

// ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
//  Color palette €” dark dialer theme
// ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
private val BackgroundTop    = Color(0xFF0D0D0D)
private val BackgroundBottom = Color(0xFF1A1A2E)
private val AvatarRing       = Color(0xFF16213E)
private val AccentBlue       = Color(0xFF4FC3F7)
private val GreenAnswer      = Color(0xFF4CAF50)
private val RedEnd           = Color(0xFFF44336)
private val ButtonBg         = Color(0xFF2A2A3E)
private val ButtonActive     = Color(0xFF3D3D5C)
private val LabelColor       = Color(0xFFB0B0C0)
private val KeypadBg         = Color(0xFF12121F)

class IncomingCallActivity : ComponentActivity() {

    // ”€”€ Audio / bridge fields (unchanged) ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
    private lateinit var bridge: BridgeClient
    private var recorder: AudioRecord?          = null
    private var track: AudioTrack?              = null
    private var scope: CoroutineScope?          = null
    private var phoneLive: PhoneGeminiLiveClient? = null
    @Volatile private var micMuted              = false
    private var callId: String?                 = null

    // ”€”€ Lifecycle ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        setShowWhenLocked(true)
        setTurnScreenOn(true)
        (getSystemService(KEYGUARD_SERVICE) as KeyguardManager)
            .requestDismissKeyguard(this, null)
        bridge = BridgeClient(this)
        setContent { CallUi() }
    }

    override fun onDestroy() {
        if (!isFinishing) finishCall()
        super.onDestroy()
    }

    // ”€”€ Root composable ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
    @Composable
    private fun CallUi() {
        val answeredOnLaunch = intent.getBooleanExtra("answer", false)
        var active   by remember { mutableStateOf(answeredOnLaunch) }
        var elapsed  by remember { mutableLongStateOf(0L) }
        var muted    by remember { mutableStateOf(false) }
        var speaker  by remember { mutableStateOf(false) }
        var showKeypad by remember { mutableStateOf(false) }
        var dialed   by remember { mutableStateOf("") }

        // Auto-start audio if launched as an active (outgoing) call
        LaunchedEffect(Unit) {
            if (answeredOnLaunch) startAudio()
        }

        // Elapsed timer while call is active
        LaunchedEffect(active) {
            while (active) {
                delay(1_000)
                elapsed++
            }
        }

        Box(
            modifier = Modifier
                .fillMaxSize()
                .background(
                    Brush.verticalGradient(
                        colors = listOf(BackgroundTop, BackgroundBottom)
                    )
                )
        ) {
            // ”€”€ Main call screen ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(horizontal = 32.dp)
                    .padding(top = 72.dp, bottom = 48.dp),
                horizontalAlignment = Alignment.CenterHorizontally,
                verticalArrangement = Arrangement.SpaceBetween
            ) {
                // Top section: avatar + name + status
                CallerHeader(active = active, elapsed = elapsed)

                // Middle section: control buttons (shown only during active call)
                AnimatedVisibility(
                    visible = active,
                    enter = fadeIn() + slideInVertically { it / 2 },
                    exit  = fadeOut() + slideOutVertically { it / 2 }
                ) {
                    ControlButtons(
                        muted      = muted,
                        speaker    = speaker,
                        onMute     = {
                            micMuted = !micMuted
                            muted = micMuted
                        },
                        onSpeaker  = {
                            speaker = !speaker
                            (getSystemService(AUDIO_SERVICE) as AudioManager)
                                .isSpeakerphoneOn = speaker
                        },
                        onKeypad   = { showKeypad = true }
                    )
                }

                // Bottom section: answer/decline OR end-call
                ActionButtons(
                    active   = active,
                    onAnswer = {
                        active = true
                        startAudio()
                    },
                    onDecline = { finish() },
                    onEnd     = { finishCall() }
                )
            }

            // ”€”€ Keypad overlay (slides up from bottom) ”€”€”€”€”€”€”€”€
            AnimatedVisibility(
                visible = showKeypad,
                modifier = Modifier.align(Alignment.BottomCenter),
                enter = slideInVertically(animationSpec = tween(250, easing = FastOutSlowInEasing)) { it } + fadeIn(animationSpec = tween(250)),
                exit  = slideOutVertically(animationSpec = tween(250, easing = FastOutSlowInEasing)) { it } + fadeOut(animationSpec = tween(250))
            ) {
                KeypadOverlay(
                    dialed    = dialed,
                    onDigit   = { dialed += it },
                    onDelete  = { if (dialed.isNotEmpty()) dialed = dialed.dropLast(1) },
                    onDismiss = { showKeypad = false }
                )
            }
        }
    }

    // ”€”€ Caller header: avatar + name + status ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
    @Composable
    private fun CallerHeader(active: Boolean, elapsed: Long) {
        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(16.dp)
        ) {
            // Pulsing ring behind avatar when incoming (not active yet)
            Box(contentAlignment = Alignment.Center) {
                if (!active) PulsingRing()

                // Avatar circle
                Box(
                    modifier = Modifier
                        .size(120.dp)
                        .clip(CircleShape)
                        .background(
                            Brush.radialGradient(
                                colors = listOf(Color(0xFF1565C0), Color(0xFF0D47A1))
                            )
                        )
                        .border(2.dp, AccentBlue, CircleShape),
                    contentAlignment = Alignment.Center
                ) {
                    Text(
                        text       = "J",
                        fontSize   = 52.sp,
                        fontWeight = FontWeight.Bold,
                        color      = Color.White
                    )
                }
            }

            Spacer(Modifier.height(8.dp))

            // Caller name
            Text(
                text       = "J.A.R.V.I.S.",
                fontSize   = 34.sp,
                fontWeight = FontWeight.Light,
                color      = Color.White,
                letterSpacing = 4.sp
            )

            // Status line
            CallStatusLabel(active = active, elapsed = elapsed)
        }
    }

    // ”€”€ Animated pulsing ring for incoming call ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
    @Composable
    private fun PulsingRing() {
        val infiniteTransition = rememberInfiniteTransition(label = "pulse")
        val scale by infiniteTransition.animateFloat(
            initialValue = 1f,
            targetValue  = 1.55f,
            animationSpec = infiniteRepeatable(
                animation  = tween(1_000, easing = FastOutSlowInEasing),
                repeatMode = RepeatMode.Reverse
            ),
            label = "pulseScale"
        )
        val alpha by infiniteTransition.animateFloat(
            initialValue = 0.45f,
            targetValue  = 0f,
            animationSpec = infiniteRepeatable(
                animation  = tween(1_000, easing = FastOutSlowInEasing),
                repeatMode = RepeatMode.Reverse
            ),
            label = "pulseAlpha"
        )
        Box(
            modifier = Modifier
                .size(120.dp)
                .scale(scale)
                .clip(CircleShape)
                .background(AccentBlue.copy(alpha = alpha))
        )
    }

    // ”€”€ Status text below caller name ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
    @Composable
    private fun CallStatusLabel(active: Boolean, elapsed: Long) {
        val statusText = when {
            !active -> "Incoming call..."
            elapsed < 3 -> "Connecting..."
            else -> "Live €” %02d:%02d".format(elapsed / 60, elapsed % 60)
        }
        Text(
            text      = statusText,
            fontSize  = 16.sp,
            color     = if (active && elapsed >= 3) AccentBlue else LabelColor,
            fontWeight = if (active && elapsed >= 3) FontWeight.Medium else FontWeight.Normal
        )
    }

    // ”€”€ Mute / Speaker / Keypad row ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
    @Composable
    private fun ControlButtons(
        muted: Boolean,
        speaker: Boolean,
        onMute: () -> Unit,
        onSpeaker: () -> Unit,
        onKeypad: () -> Unit
    ) {
        Row(
            modifier            = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceEvenly,
            verticalAlignment   = Alignment.CenterVertically
        ) {
            RoundControlButton(
                icon      = if (muted) Icons.Filled.MicOff else Icons.Filled.Mic,
                label     = if (muted) "Unmute" else "Mute",
                activated = muted,
                onClick   = onMute
            )
            RoundControlButton(
                icon      = if (speaker) Icons.Filled.VolumeUp else Icons.Filled.VolumeDown,
                label     = if (speaker) "Speaker" else "Earpiece",
                activated = speaker,
                onClick   = onSpeaker
            )
            RoundControlButton(
                icon    = Icons.Filled.Dialpad,
                label   = "Keypad",
                onClick = onKeypad
            )
        }
    }

    // ”€”€ Single circular control button ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
    @Composable
    private fun RoundControlButton(
        icon: ImageVector,
        label: String,
        activated: Boolean = false,
        onClick: () -> Unit
    ) {
        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            Box(
                modifier = Modifier
                    .size(64.dp)
                    .clip(CircleShape)
                    .background(if (activated) ButtonActive else ButtonBg)
                    .border(
                        width = 1.dp,
                        color = if (activated) AccentBlue else Color(0xFF3A3A5A),
                        shape = CircleShape
                    )
                    .clickable(onClick = onClick),
                contentAlignment = Alignment.Center
            ) {
                Icon(
                    imageVector = icon,
                    contentDescription = label,
                    tint = if (activated) AccentBlue else Color.White,
                    modifier = Modifier.size(28.dp)
                )
            }
            Text(
                text     = label,
                fontSize = 12.sp,
                color    = LabelColor,
                textAlign = TextAlign.Center
            )
        }
    }

    // ”€”€ Answer / Decline (incoming) or End (active) ”€”€”€”€”€”€”€”€”€”€”€
    @Composable
    private fun ActionButtons(
        active: Boolean,
        onAnswer: () -> Unit,
        onDecline: () -> Unit,
        onEnd: () -> Unit
    ) {
        if (!active) {
            // Incoming call: green Answer + red Decline
            Row(
                modifier              = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceEvenly,
                verticalAlignment     = Alignment.CenterVertically
            ) {
                // Decline €” red
                CallActionFab(
                    icon    = Icons.Filled.CallEnd,
                    label   = "Decline",
                    color   = RedEnd,
                    onClick = onDecline
                )
                // Answer €” green
                CallActionFab(
                    icon    = Icons.Filled.Call,
                    label   = "Answer",
                    color   = GreenAnswer,
                    onClick = onAnswer
                )
            }
        } else {
            // Active call: centred red End button
            Column(
                horizontalAlignment = Alignment.CenterHorizontally,
                verticalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                CallActionFab(
                    icon    = Icons.Filled.CallEnd,
                    label   = "End call",
                    color   = RedEnd,
                    size    = 76,
                    onClick = onEnd
                )
            }
        }
    }

    // ”€”€ FAB-style call action button ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
    @Composable
    private fun CallActionFab(
        icon: ImageVector,
        label: String,
        color: Color,
        size: Int = 68,
        onClick: () -> Unit
    ) {
        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(10.dp)
        ) {
            Box(
                modifier = Modifier
                    .size(size.dp)
                    .clip(CircleShape)
                    .background(color)
                    .clickable(onClick = onClick),
                contentAlignment = Alignment.Center
            ) {
                Icon(
                    imageVector        = icon,
                    contentDescription = label,
                    tint               = Color.White,
                    modifier           = Modifier.size((size * 0.45f).dp)
                )
            }
            Text(
                text      = label,
                fontSize  = 13.sp,
                color     = LabelColor,
                textAlign = TextAlign.Center
            )
        }
    }

    // ”€”€ Keypad overlay panel ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
    @Composable
    private fun KeypadOverlay(
        dialed: String,
        onDigit: (String) -> Unit,
        onDelete: () -> Unit,
        onDismiss: () -> Unit
    ) {
        Surface(
            modifier = Modifier.fillMaxWidth(),
            shape    = RoundedCornerShape(topStart = 24.dp, topEnd = 24.dp),
            color    = KeypadBg,
            tonalElevation = 8.dp
        ) {
            Column(
                modifier = Modifier
                    .padding(horizontal = 24.dp, vertical = 20.dp),
                horizontalAlignment = Alignment.CenterHorizontally,
                verticalArrangement = Arrangement.spacedBy(12.dp)
            ) {
                // Drag handle
                Box(
                    modifier = Modifier
                        .width(40.dp)
                        .height(4.dp)
                        .clip(CircleShape)
                        .background(Color(0xFF555570))
                )

                // Dialed digits display
                Row(
                    modifier              = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.Center,
                    verticalAlignment     = Alignment.CenterVertically
                ) {
                    Text(
                        text       = dialed.ifEmpty { " " },
                        fontSize   = 28.sp,
                        fontWeight = FontWeight.Light,
                        color      = Color.White,
                        letterSpacing = 6.sp,
                        modifier   = Modifier.weight(1f),
                        textAlign  = TextAlign.Center
                    )
                    if (dialed.isNotEmpty()) {
                        IconButton(onClick = onDelete) {
                            Icon(
                                Icons.Filled.Backspace,
                                contentDescription = "Delete",
                                tint = LabelColor
                            )
                        }
                    }
                }

                // 4 Ã— 3 key grid
                val keys = listOf(
                    "1" to "", "2" to "ABC", "3" to "DEF",
                    "4" to "GHI", "5" to "JKL", "6" to "MNO",
                    "7" to "PQRS", "8" to "TUV", "9" to "WXYZ",
                    "*" to "", "0" to "+", "#" to ""
                )
                keys.chunked(3).forEach { row ->
                    Row(
                        modifier              = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceEvenly
                    ) {
                        row.forEach { (digit, sub) ->
                            DialKey(digit = digit, sub = sub, onClick = { onDigit(digit) })
                        }
                    }
                }

                // Close keypad
                TextButton(onClick = onDismiss) {
                    Icon(
                        Icons.Filled.KeyboardArrowDown,
                        contentDescription = "Close keypad",
                        tint = LabelColor
                    )
                    Spacer(Modifier.width(4.dp))
                    Text("Hide keypad", color = LabelColor)
                }
            }
        }
    }

    // ”€”€ Individual dial key ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
    @Composable
    private fun DialKey(digit: String, sub: String, onClick: () -> Unit) {
        Box(
            modifier = Modifier
                .size(72.dp)
                .clip(CircleShape)
                .background(ButtonBg)
                .clickable(onClick = onClick),
            contentAlignment = Alignment.Center
        ) {
            Column(horizontalAlignment = Alignment.CenterHorizontally) {
                Text(
                    text       = digit,
                    fontSize   = 24.sp,
                    fontWeight = FontWeight.Normal,
                    color      = Color.White
                )
                if (sub.isNotEmpty()) {
                    Text(
                        text     = sub,
                        fontSize = 9.sp,
                        color    = LabelColor,
                        letterSpacing = 1.5.sp
                    )
                }
            }
        }
    }

    // ”€”€ Audio logic (unchanged from original) ”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€”€
    private fun startAudio() {
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO)
            != PackageManager.PERMISSION_GRANTED
        ) return

        callId = CallHistory(this).begin()
        val key          = bridge.phoneGeminiKey()
        val usePhoneOnly = !bridge.status.value.online && key.isNotBlank()

        if (usePhoneOnly) {
            phoneLive = PhoneGeminiLiveClient(
                key,
                { bytes -> runOnUiThread { play(bytes) } },
                { state ->
                    runOnUiThread {
                        if (state.startsWith("error") ||
                            state.startsWith("offline") ||
                            state == "missing_key"
                        ) { /* handled externally */ }
                    }
                }
            )
            phoneLive!!.connect()
        } else {
            bridge.connectCall { event, bytes ->
                if (event == "audio" && bytes != null) play(bytes)
            }
        }

        val min = AudioRecord.getMinBufferSize(
            16000,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT
        )
        recorder = AudioRecord(
            MediaRecorder.AudioSource.VOICE_COMMUNICATION,
            16000,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
            min * 2
        )
        recorder!!.startRecording()

        scope = CoroutineScope(Dispatchers.IO)
        scope!!.launch {
            val buffer = ByteArray(min)
            while (isActive) {
                val n = recorder?.read(buffer, 0, buffer.size) ?: 0
                if (n > 0 && !micMuted) {
                    val audio = buffer.copyOf(n)
                    if (phoneLive != null) phoneLive?.sendAudio(audio)
                    else bridge.sendAudio(audio)
                }
            }
        }
    }

    private fun play(bytes: ByteArray) {
        if (track == null) {
            track = AudioTrack.Builder()
                .setAudioFormat(
                    android.media.AudioFormat.Builder()
                        .setSampleRate(24000)
                        .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                        .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                        .build()
                )
                .setBufferSizeInBytes(bytes.size * 4)
                .setTransferMode(AudioTrack.MODE_STREAM)
                .build()
            track!!.play()
        }
        track?.write(bytes, 0, bytes.size)
    }

    private fun finishCall() {
        scope?.cancel()
        recorder?.stop()
        recorder?.release()
        track?.stop()
        track?.release()
        phoneLive?.end()
        phoneLive = null
        callId?.let { CallHistory(this).end(it) }
        bridge.endCall()
        finish()
    }
}
