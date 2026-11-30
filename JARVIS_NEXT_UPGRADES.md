# Jarvis companion: completed work and next upgrades

## Completed in this build

- Native Android companion installed on the Redmi Note 13.
- Professional dark navy/cyan dashboard with grouped cards and bottom navigation.
- Bundled Segoe UI typography so the phone's decorative system font cannot restyle the app.
- Stable-key lazy lists for transfer/history screens.
- PC connection status, Gemini status, call action, file transfer, clipboard transfer, screenshots, and link routing.
- Separate native-app alert cursor and acknowledgements so browser polling cannot consume a phone call.
- Adaptive launcher icon with a cyan J mark on a navy background.
- Pairing token hidden behind a collapsed settings card.
- Dashboard consolidation: the native app now has familiar bottom navigation for Home, Tasks, Files, Move, and Settings; PC file search/download and task activity are available without opening the browser dashboard.
- Live PC preview: Start/Stop controls are now present in both the native app and browser dashboard, using the authenticated bridge at up to 1280×720 and 30 frames per second.
- Live PC streaming: the bridge now prefers FFmpeg H.264 NVENC at 1920×1080/60 FPS over low-latency HLS, reports the actual encoder, and falls back to authenticated JPEG preview when NVENC is unavailable.

## Recommended next upgrades

### 1. Live screen sharing (phone to PC)

Use Android MediaProjection with an explicit user consent dialog, then stream a selected app window or the full display over a WebRTC/WebSocket media channel. Stop immediately when the user ends sharing, the device locks, or Android revokes the projection token. Never start it silently.

### 2. Live PC screen preview (PC to phone)

Add a low-rate preview mode first (for example, 2–5 JPEG frames per second) over the authenticated bridge. Add WebRTC only when continuous video and audio are needed; this keeps the normal dashboard lightweight.

### 3. Background task inbox

Implemented as the authenticated `/api/mobile/tasks` endpoint and a native Settings card showing recent task count and state.

### 4. Research workspace

Implemented as the authenticated, read-only `/api/mobile/research` index plus `/api/mobile/research/file` download endpoint and a native Settings card showing saved report count. Keep sending, posting, uploading, and account changes behind the existing final confirmation rule.

### 5. Persistent memory controls

Add a user-visible memory page with per-item delete, export, and pause controls. Store only explicit preferences and task facts; never silently save private message contents.

### 6. Device and privacy center

Last-seen device listing and a confirmation-gated revoke-all action are implemented. Notification/microphone diagnostics and screen-share status remain follow-ups.

## Not yet complete

The companion is feature-complete for the current dashboard and voice/file bridge, including a low-rate PC preview. Full WebRTC bidirectional video, release signing/updates, and full locked-screen/OEM testing still remain. Those should be implemented and tested before calling the project completely finished.
