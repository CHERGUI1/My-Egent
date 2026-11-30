"""Production-Grade Secure Web Approval Endpoint for Jarvis 2.0.
Strict Security Specifications:
1. Binds strictly to 127.0.0.1 (Loopback only).
2. Requires a cryptographically random in-memory Session Token in custom header 'X-Jarvis-Session-Token'.
   (Never persisted to any file or environment variable; inaccessible to sandbox).
3. Validates Host ('127.0.0.1' or 'localhost') and Origin headers to reject CSRF / cross-origin requests.
4. Single-use request_id tied to byte-exact SHA256 code hash with 5-minute expiration (TTL).
5. Executes strictly the exact in-memory bytes that were hashed and reviewed.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import http.server
import json
import secrets
import threading
import time
from typing import Any

# In-memory secrets (never exposed to disk or subprocess environment)
_SESSION_TOKEN = secrets.token_hex(32)
_PENDING_APPROVALS: dict[str, dict[str, Any]] = {}
_CONSUMED_REQUEST_IDS: set[str] = set()
_LOCK = threading.Lock()


def get_session_token() -> str:
    """Return the active in-memory session token for trusted local frontend."""
    return _SESSION_TOKEN


def register_approval_request(instruction: str, code: str, tag: str = "") -> dict[str, Any]:
    """Register a pending execution request in memory."""
    raw_bytes = code.encode("utf-8")
    code_hash = hashlib.sha256(raw_bytes).hexdigest()
    request_id = f"req_{secrets.token_hex(8)}"
    now = time.time()

    with _LOCK:
        _PENDING_APPROVALS[request_id] = {
            "instruction": instruction,
            "raw_code_bytes": raw_bytes,
            "code_hash": code_hash,
            "tag": tag,
            "created_at": now,
            "expires_at": now + 300,  # 5-minute TTL
            "used": False,
        }

    return {
        "ok": True,
        "request_id": request_id,
        "code_hash": code_hash,
        "expires_in": 300,
    }


class ApprovalHTTPHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # Suppress default stdout noise

    def _send_json(self, status_code: int, data: dict[str, Any]):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        # 1. Enforce Path
        if self.path != "/api/approve":
            self._send_json(404, {"ok": False, "error": "Not Found"})
            return

        # 2. Enforce Host Header (Strict Loopback)
        host = self.headers.get("Host", "").split(":")[0].strip().lower()
        if host not in ("127.0.0.1", "localhost"):
            self._send_json(403, {"ok": False, "error": "Forbidden: Invalid Host"})
            return

        # 3. Enforce Origin Header (Strict Loopback Web UI Origin required)
        origin = self.headers.get("Origin", "").strip().lower()
        if not origin or not any(origin.startswith(prefix) for prefix in ("http://127.0.0.1", "http://localhost")):
            self._send_json(403, {"ok": False, "error": "Forbidden: Missing or untrusted Origin header"})
            return

        # 4. Enforce In-Memory Session Token Header
        auth_header = self.headers.get("X-Jarvis-Session-Token", "").strip()
        if not auth_header or not secrets.compare_digest(auth_header, _SESSION_TOKEN):
            self._send_json(401, {"ok": False, "error": "Unauthorized: Missing or invalid session token"})
            return

        # 5. Parse Payload
        try:
            content_len = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(content_len).decode("utf-8"))
        except Exception:
            self._send_json(400, {"ok": False, "error": "Malformed JSON payload"})
            return

        req_id = payload.get("request_id", "")
        provided_hash = payload.get("code_hash", "")
        decision = payload.get("decision", "")  # "approve" or "reject"

        # 6. Validate Request Expiry, Replay, and Exact Hash
        with _LOCK:
            if req_id in _CONSUMED_REQUEST_IDS:
                self._send_json(409, {"ok": False, "error": "Conflict: Request has already been used (Replay Rejected)"})
                return

            record = _PENDING_APPROVALS.get(req_id)
            if not record:
                self._send_json(404, {"ok": False, "error": "Request not found or expired"})
                return

            if time.time() > record["expires_at"]:
                _PENDING_APPROVALS.pop(req_id, None)
                self._send_json(410, {"ok": False, "error": "Gone: Approval request expired"})
                return

            if not secrets.compare_digest(record["code_hash"], provided_hash):
                _PENDING_APPROVALS.pop(req_id, None)
                self._send_json(400, {"ok": False, "error": "Security Alert: Code hash mismatch"})
                return

            # Mark as consumed immediately in-memory
            _CONSUMED_REQUEST_IDS.add(req_id)
            _PENDING_APPROVALS.pop(req_id, None)

        if decision != "approve":
            with _LOCK:
                _PENDING_APPROVALS.pop(req_id, None)
            self._send_json(200, {"ok": True, "message": "Task rejected by user."})
            return

        # 7. Execute the EXACT in-memory byte stream that was approved
        exact_code = record["raw_code_bytes"].decode("utf-8")
        import smart_runtime
        exec_res = smart_runtime.run_task(
            instruction=record["instruction"],
            code=exact_code,
            tag=record["tag"]
        )

        self._send_json(200, {"ok": True, "result": exec_res})


def start_approval_server(port: int = 8769) -> tuple[http.server.HTTPServer, int]:
    """Start the approval server strictly bound to 127.0.0.1."""
    server = http.server.HTTPServer(("127.0.0.1", port), ApprovalHTTPHandler)
    actual_port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="JarvisApprovalServer")
    thread.start()
    return server, actual_port
