# J.A.R.V.I.S.

A Windows-first voice assistant and local-first desktop automation agent built in Python. J.A.R.V.I.S. combines real-time voice interaction (Gemini Live), deterministic filesystem and security guardrails, an isolated Chrome MV3 visual browser co-pilot, offline Windows OCR and PDF tooling, media downloading, and a dual-bot Telegram interface.

---

## Architecture

```text
                         +-------------------------------+
                         |   Voice & Desktop Interfaces  |
                         |  main.py (Gemini Live Audio)  |
                         |  open_jarvis_dashboard.pyw    |
                         |  jarvis_pet.pyw (HUD Cards)   |
                         +---------------+---------------+
                                         |
                                         v
                         +-------------------------------+
                         |  Core Routing & Verification  |
                         |  tools.py / task_controller   |
                         |  modules/core/task_orchestrator
                         |  folder_policy.py (Approvals) |
                         +---+---+-------+-------+-------+
                             |   |       |       |
       +---------------------+   |       |       +----------------------+
       v                         v       v                              v
+--------------+       +---------------+ +----------------+    +-----------------+
| Chrome MV3   |       | Docs & Media  | | Messaging      |    | Learning Engine |
| chrome_bridge|       | local_ocr.py  | | telegram_svc   |    | SQLite + Leitner|
| chrome_som   |       | math_format   | | discord_service|    | Permanent Reply |
| security.js  |       | ytdlp / hls   | | whatsapp-bridge|    | Message-ID Bind |
+--------------+       +---------------+ +----------------+    +-----------------+
```

---

## Core Capabilities

### Voice Assistant and Ground-Truth Verification
- **Real-Time Voice (`main.py`, `audio_manager.py`)**: Bidirectional voice streaming with Push-to-Talk and adaptive VAD, independent speaker volume control, and automatic API key rotation.
- **Deterministic Guardrails (`task_controller.py`, `tools_files.py`)**:
  - Blocks plain-text writes into binary/container extensions (`.pdf`, `.docx`, `.xlsx`, `.zip`, media, executables) before folder-approval prompts and returns structured tool-recovery hints.
  - Verifies generated PDFs on disk against the `%PDF-` signature and file size.
  - Detects unbacked zero-tool completion claims in voice turns and surfaces an ephemeral verification status card directly from Python.

### Isolated Chrome MV3 Co-Pilot and Set-of-Mark Visual Grounding
- **Dedicated Profile Isolation (`chrome-extension/`, `modules/desktop/chrome_bridge.py`)**: Operates exclusively inside a dedicated Google Chrome profile via a loopback WebSocket hub (`127.0.0.1:8770`) with mutual HMAC-SHA256 authentication and extension ID pinning. Microsoft Edge and personal browser profiles remain untouched.
- **Set-of-Mark (SoM) Visual Grounding (`modules/desktop/chrome_som.py`)**: Temporarily draws numbered badges on in-viewport controls, captures the tab while masking typed input values for privacy, and maps ambiguous bilingual (Arabic/French/English) form controls via Gemini Vision.
- **Safe Form Filling and Visual Guidance**: Supports Shadow DOM spotlight highlighting (`highlight`), batch form filling (`fill_form`) across native inputs, selects, radios, and custom Angular/Material/PrimeNG dropdowns, while always stopping before final Submit buttons.

### Offline OCR, Document Typesetting, and PDF Generation
- **Local WinRT OCR (`modules/desktop/local_ocr.py`, `scripts/winrt_ocr.ps1`)**: Extracts text locally on Windows using WinRT OCR (`ar-SA`, `fr-FR`) and `Windows.Data.Pdf.PdfDocument` without uploading private documents when local mode is requested.
- **PDF Creation and Typesetting (`create_pdf_document`, `clean_document_to_pdf`, `modules/desktop/math_format.py`)**: Renders Markdown, tables, RTL Arabic + LTR French/English text, and LaTeX math formulas (stacked fractions, derivatives, superscripts/subscripts) into clean A4 PDFs via headless Chrome/Edge with atomic writes.
- **Desktop HUD Cards (`modules/desktop/hud_cards.py`)**: Floating notes, flashcards, quizzes, checklists, timers, and download progress bars, with automatic LaTeX-to-Unicode formatting for readable math on screen.

### Universal Media Downloader
- **Multi-Engine Routing (`modules/desktop/ytdlp_downloader.py`, `modules/desktop/hls_downloader.py`)**:
  - `yt-dlp` for YouTube, Instagram, TikTok, X, Reddit, Vimeo, and 1000+ platforms (cookie-free, default quality cap `<= 1080p`, live-stream guard).
  - Concurrent HLS (`.m3u8`) segment downloader with retry handling and FFmpeg remuxing for streams captured by the Chrome bridge.
  - Live Desktop HUD progress card with cancel, play, and open-folder controls.

### Dual Telegram Bots and Spaced-Repetition Learning
- **Assistant Bot (`modules/core/telegram_service.py`)**: Remote PC task execution over Telegram with voice-note transcription and PIN-confirmed file delivery.
- **Dedicated Learning Bot (`modules/core/learning_engine.py`)**:
  - Daily articles across user tracks or free discovery topics with Leitner spaced repetition.
  - Permanent `message_id` binding with no 24-hour expiration: swipe-replying to any past quiz grades that exact question even days later, and replying to any article or feedback message opens a persistent per-article deep-dive discussion thread.

### Additional Integrations
- **Discord (`discord_service.py`)**: Official Bot API messaging with sent-message receipts, channel/message lookup, and live voice channel support (`discord_control` is restricted strictly to local mute/deafen/focus).
- **WhatsApp (`whatsapp-bridge/server.js`)**: Local Node.js Baileys bridge for inbox monitoring and messaging.
- **Security Email Watcher (`modules/core/email_watcher.py`)**: Read-only IMAP monitoring for security alerts.
- **Gaming Mode (`modules/core/gaming_mode.py`)**: Pauses non-essential background watchers and lowers process priority during gameplay.

---

## Security Model

- **Least-Privilege Folder Access (`folder_policy.py`)**: File mutations outside explicitly granted directories pause and trigger an Approve/Reject card on the local panel. Protected system and secret paths (`.env`, `work/`, credentials) are always denied.
- **Browser Hardening (`chrome-extension/security.js`, `manifest.json`)**:
  - The extension declares no `cookies`, `history`, `bookmarks`, `downloads`, or `debugger` permissions.
  - Banking portals, email webmail, password managers, `chrome://` / `file://` schemes, and loopback/LAN addresses (IPv4 and IPv6) are hard-blocked inside the extension.
  - Visual SoM screenshots are blocked on password, OTP, payment, or denied-iframe pages, and non-empty text inputs are masked during capture.
- **Secret Isolation**: All API keys, tokens, databases, and logs live in `.env` and `work/`, both excluded from version control.

---

## Key Design Decisions

- **Isolated Chrome MV3 + Set-of-Mark over Playwright/CDP**: Spawning a separate Playwright browser increases RAM/CPU overhead and breaks profile isolation. Using an MV3 extension pinned to a single dedicated Chrome profile over a loopback HMAC-authenticated WebSocket keeps Microsoft Edge and personal passwords untouched while allowing Gemini Vision to ground unlabeled Arabic/French and Angular/PrimeNG form controls.
- **Code-Level Guardrails over Prompt-Only Rules**: Rather than relying on LLM prompts to prevent corrupt files or hallucinated completions, `tools_files.py` blocks plain-text writes to 25 binary/container extensions prior to folder approval, `task_controller.py` validates `%PDF-` signatures on disk, and `main.py` flags zero-tool completion claims in real time via a dedicated ephemeral HUD slot.
- **Offline-First Document Pipeline**: Private scans and PDFs default to local Windows WinRT OCR (`ar-SA`, `fr-FR`) and `Windows.Data.Pdf.PdfDocument`. A4 PDF generation prints to an ASCII temporary path via headless Chrome/Edge, verifies `%PDF-`, and atomically replaces the destination file so accented French and Arabic filenames do not break on Windows.
- **Permanent Message-ID Binding for Spaced Repetition**: Telegram learning messages (articles, quizzes, evaluations, and follow-ups) are permanently bound to `card_id` in SQLite (`learning_lesson_messages`, `learning_quiz_messages`, `learning_discussions`) with no 24-hour expiration, allowing multi-day delayed answers and isolated per-article deep-dive threads via swipe-reply.

---

## Local Service Ports (Loopback-Only by Default)

| Port | Service | Authentication |
| --- | --- | --- |
| `127.0.0.1:8765` | Desktop Companion & Dashboard HTTP API (`phone_dashboard.py`) | `X-Jarvis-Token` (`JARVIS_PHONE_TOKEN`) |
| `127.0.0.1:8770` | Chrome MV3 Bridge Hub & Sibling `/rpc` (`chrome_bridge.py`) | Mutual HMAC-SHA256 + pinned extension ID |
| `127.0.0.1:8767` | WhatsApp Local Bridge (`whatsapp-bridge/server.js`) | `x-jarvis-bridge-token` (`work/whatsapp_bridge_token.txt`) |

---

## Requirements

- Windows 10/11 (64-bit)
- Python 3.11+ (managed in `.venv`)
- Node.js 18+ (for `whatsapp-bridge`)
- Google Chrome or Microsoft Edge (for headless A4 PDF printing and dedicated Chrome MV3 bridge)
- FFmpeg on `PATH` (for HLS muxing and media downloads)
- Microsoft Edge WebView2 Runtime (for `open_jarvis_dashboard.pyw`)

---

## Setup and Usage

1. **Clone the repository and create the virtual environment:**
   ```powershell
   git clone https://github.com/CHERGUI1/My-Egent.git
   cd My-Egent
   .\install_setup.bat
   ```
2. **Configure environment variables:**
   Copy `.env.example` to `.env` and fill in the required keys:

   | Variable | Required | Purpose |
   | --- | --- | --- |
   | `GEMINI_API_KEY` | Yes | Primary Gemini Live, Vision, and task orchestration (comma-separated keys supported for failover) |
   | `JARVIS_PHONE_TOKEN` | Yes | Local authentication token for the desktop companion dashboard (`127.0.0.1:8765`) |
   | `JARVIS_FILE_ROOTS` | Optional | Initial authorized directories for file search and operations |
   | `TELEGRAM_BOT_TOKEN` / `TELEGRAM_LEARNING_BOT_TOKEN` | Optional | Dual Telegram bots (PC assistant and daily learning tutor) |
   | `DISCORD_BOT_TOKEN` | Optional | Discord bot integration for channels, DMs, and voice |

3. **Launch and stop J.A.R.V.I.S.:**
   ```powershell
   .\start_jarvis.bat
   .\stop_jarvis.bat
   ```
4. **Optional: Pair the Chrome MV3 Bridge (dedicated Chrome profile only):**
   - Open `chrome://extensions` in your dedicated Chrome profile, enable Developer Mode, and load `chrome-extension/` via **Load unpacked**.
   - Paste the local bridge secret from the JARVIS dashboard into the extension popup and click **Save & Connect**.

---

## Project Structure

```text
.
├── main.py                      # Gemini Live voice entrypoint and anti-hallucination hooks
├── launcher.pyw                 # Background service supervisor
├── open_jarvis_dashboard.pyw    # Native WebView2 desktop companion window
├── jarvis_pet.pyw               # Floating desktop status companion and HUD renderer
├── phone_dashboard.py           # Local HTTP API server (127.0.0.1:8765)
├── tools.py / tools_files.py    # Tool registry, confirmation gates, and file guards
├── folder_policy.py             # Directory authorization and approval requests
├── task_controller.py           # Post-tool filesystem and PDF verification
├── chrome-extension/            # Isolated Chrome MV3 bridge and security policy
├── modules/
│   ├── core/                    # Task orchestrator, router, Telegram, learning engine, gaming mode
│   └── desktop/                 # Chrome bridge, SoM vision, local OCR, math formatter, HUD, downloaders
├── whatsapp-bridge/             # Node.js Baileys bridge
├── scripts/                     # WinRT OCR and Windows helper scripts
└── tests/                       # Automated unit and integration tests
```

---

## Running Tests

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_chrome_bridge.py tests/test_chrome_som.py tests/test_ground_truth_and_pdf.py tests/test_telegram_learning.py -q
```
