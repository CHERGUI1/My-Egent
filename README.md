# 🤖 J.A.R.V.I.S. AI Voice Assistant & Autonomous Agent System

Welcome to **J.A.R.V.I.S.**, a multi-modal, ultra-low-latency real-time voice assistant and desktop automation companion designed for Windows and Android.

---

## ⚠️ Important: Configuration Checklist for First-Time Setup
When you clone or download this repository, all personal data, API keys, and private databases have been completely excluded for privacy and safety.

To customize JARVIS for your own use, review the following in your **`.env`** file (copied from `.env.example`):

1. **Google Gemini API Key (Mandatory)**:
   - `GEMINI_API_KEY`: Get a free key at [Google AI Studio](https://aistudio.google.com/app/apikey).
2. **Your Chosen Name & Identity**:
   - `JARVIS_USER_NAME`: What Jarvis should call you (defaults to `Sir` or your name).
3. **Companion Dashboard Security**:
   - `JARVIS_PHONE_TOKEN`: Enter any random secret string to secure your PC dashboard and phone app link.
4. **Authorized Folders**:
   - `JARVIS_FILE_ROOTS`: Add the folders on your PC you want Jarvis to be able to search and inspect.
5. **Discord Integration (Optional)**:
   - `DISCORD_BOT_TOKEN`, `DISCORD_OWNER_ID`: Create a bot at the [Discord Developer Portal](https://discord.com/developers/applications) if you want voice channel / music features.
6. **Academic Paper Humanizer (Optional)**:
   - When using `skills/academic-paper-humanizer/`, set your preferred author name with `-a "Your Name"`.

---

## ⚡ Quick Start in 3 Steps

1. **Install Dependencies**:
   - Double-click **`install_setup.bat`**. This creates an isolated `.venv` and installs all audio, AI, and networking packages.
2. **Add Your Gemini Key**:
   - Open **`.env`** in Notepad and paste your `GEMINI_API_KEY`.
3. **Run**:
   - Double-click **`start_jarvis.bat`**.
   - Your animated desktop companion robot will appear, and the web command centre will open in your browser!

---

## 🛠️ Built-in Capabilities, Skills & MCP Servers

### 1. Agent Skills & Toolsets
- **`academic-paper-humanizer`**: High-grade academic formatting, stylometric humanization, APA 7 reference integration, and metadata sanitization.
- **`doc-to-onetake-video`**: Converts Word (.docx), PDF files, research papers, or scripts into motion videos with synchronized neural narration.
- **`graphic-motion-expert`**: Code-driven motion design, GSAP animations, canvas visualizers, and velocity-matched transitions.
- **`hyperframes-onetake`**: Single-camera video-as-code rendering and motion graphics.
- **`valorant-copilot`**: Tactical economy tracker and buy/save coaching voice assistant.

### 2. Model Context Protocol (MCP) Integrations
- **`fetch`**: Read-only deep web research, documentation scraping, and clean markdown parsing.
- **`playwright`**: Browser automation and interaction in Brave Browser.
- **`notion`**: Workspace synchronization with Notion databases and pages.

---

## 📱 Android Companion & Screen Streaming
- **Pre-compiled APK**: Pre-built Android debug APK included at:  
  `android-app/app/build/outputs/apk/debug/app-debug.apk`
- **Features**: Real-time microphone push-to-talk, bidirectional clipboard synchronization, phone folder sharing, and **1080p FHD phone screen streaming** into your PC dashboard.

---

## 🌐 Secure Remote Access with Tailscale
Access your PC assistant and stream your phone screen over encrypted WireGuard mesh networking without exposing ports to the public internet:
- Follow **`QUICK_START_GUIDES/STEP6_TAILSCALE_REMOTE_SETUP.txt`** to pair in under 3 minutes.

---

## 📖 Step-by-Step Guides
Check the **`QUICK_START_GUIDES/`** folder for detailed walkthroughs:
- `STEP1_SETUP_AND_INSTALL.txt`: Initial setup & dependencies
- `STEP2_PC_COMPANION_AND_VOICE.txt`: Desktop robot companion states & voice controls
- `STEP3_PHONE_COMPANION_PAIRING.txt`: Android app installation & pairing
- `STEP4_INTEGRATIONS_SETUP.txt`: Discord, WhatsApp Web & Valorant
- `STEP5_TROUBLESHOOTING_AND_FAQ.txt`: Audio tuning, firewalls & quotas
- `STEP6_TAILSCALE_REMOTE_SETUP.txt`: Tailscale VPN setup for remote access
