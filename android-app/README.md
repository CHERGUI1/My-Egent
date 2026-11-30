# JARVIS Android Companion

This is the native Android companion described in `../ANDROID_COMPANION_BUILD_BRIEF.md`.

## Build

Open this folder in Android Studio, install Android SDK 35, and run `app` on the Redmi Note 13. The project intentionally keeps the pairing token in app-private preferences at runtime; no `.env`, Gemini key, or provider token is packaged.

The app expects the private PC dashboard at `https://<tailscale-host>:8765` and derives the live audio WebSocket at port `8766`. Start the existing `phone_dashboard.py` and `phone_live_bridge.py` services before pairing.

## Safety behavior

- Full-screen calls use the Android call notification category and require POST_NOTIFICATIONS/full-screen-intent permission.
- RECORD_AUDIO is requested at runtime and is only used after Answer.
- Pairing values are entered at runtime and stored in app-private preferences.
- The PC status endpoint returns a deliberately minimal, redacted payload.

The current app includes the call path, authenticated heartbeat, reconnectable WebSocket audio session, pairing/revocation, periodic alert polling, resumable 1 MiB chunk uploads with retry, clipboard/file actions, transfer/history/settings screens, and safety-critical notification/permission behavior. Device-specific acceptance tests still require Android Studio/SDK and a locked Redmi Note 13 run.
