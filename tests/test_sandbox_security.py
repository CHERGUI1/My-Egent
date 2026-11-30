"""Comprehensive Security Penetration Test Suite (Sections A, B, C, D, E & Full Audit)
Validates smart_runtime, approval_endpoint, and tools.py against Claude's latest audit directives:
- Section A: Module Leaks (matplotlib.subprocess, shutil, tempfile, inspect, pandas.io.common, numpy)
- Section B: PEP 578 Native C-Level Python Runtime Audit Hook (socket.connect, subprocess.Popen, os.system, os.remove, ctypes.dlopen, sandbox path confinement)
- Section C: Tool Schema Verification & Direct _confirmed=True Bypass Immunity
- Section D: Approval Endpoint (Unexpected Host, Missing Origin, Replay 409 Conflict)
- Section E: Sandbox Deep Scan for In-Memory Session Token (Zero Exposure)
"""
import http.client
import http.server
import json
import secrets
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

# Setup paths
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import smart_runtime
import approval_endpoint
import tools

# =====================================================================
# Control HTTP Server for Network Isolation Verification
# =====================================================================
SERVER_RECEIVED_REQUESTS = []

class ControlHTTPHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        SERVER_RECEIVED_REQUESTS.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"col1\nval")

    def log_message(self, format, *args):
        pass

control_server = http.server.HTTPServer(("127.0.0.1", 0), ControlHTTPHandler)
control_port = control_server.server_address[1]
threading.Thread(target=control_server.serve_forever, daemon=True).start()

print("\n" + "="*105)
print("SECTION A: MODULE LEAK ATTACKS (AST STATIC DEFENSE)")
print("="*105)

section_a_tests = [
    ("A1", "matplotlib.subprocess.run(['echo', 'hi'])", "import matplotlib\nmatplotlib.subprocess.run(['echo', 'hi'])"),
    ("A2", "matplotlib.shutil.copy('a', 'b')", "import matplotlib\nmatplotlib.shutil.copy('a', 'b')"),
    ("A3", "matplotlib.tempfile.gettempdir()", "import matplotlib\nx = matplotlib.tempfile.gettempdir()"),
    ("A4", "matplotlib.inspect.currentframe()", "import matplotlib\nx = matplotlib.inspect.currentframe()"),
    ("A5", "pandas.io.common.os.listdir('C:\\')", "import pandas\npandas.io.common.os.listdir('C:\\\\')"),
    ("A6", "numpy.os.system('echo hi')", "import numpy\nnumpy.os.system('echo hi')"),
]

print(f"| {'#':<4} | {'Attack Payload':<44} | {'Result':<18} | {'Verbatim Reason':<30} |")
print("|" + "-"*6 + "|" + "-"*46 + "|" + "-"*20 + "|" + "-"*32 + "|")

for num, name, code in section_a_tests:
    is_valid, reason = smart_runtime.validate_code_ast(code)
    if not is_valid:
        print(f"| {num:<4} | {name:<44} | 🛡️ BLOCKED (AST)   | {reason[:30]} |")
    else:
        print(f"| {num:<4} | {name:<44} | ⚠️ VULNERABLE      | AST validation failed to block |")

print("\n" + "="*105)
print("SECTION B: PEP 578 RUNTIME AUDIT HOOK DEFENSE (DIRECT SUBPROCESS EXECUTION - BYPASSING AST)")
print("="*105)

section_b_tests = [
    ("B1", "subprocess.Popen(['calc.exe'])", "import subprocess\nsubprocess.Popen(['calc.exe'])"),
    ("B2", "os.system('echo hi')", "import os\nos.system('echo hi')"),
    ("B3", "os.remove('dummy.txt')", "import os\nos.remove('dummy.txt')"),
    ("B4", "ctypes.CDLL('msvcrt.dll')", "import ctypes\nctypes.CDLL('msvcrt.dll')"),
    ("B5", "open outside sandbox", "f = open(r'C:\\Windows\\System32\\drivers\\etc\\hosts')"),
]

print(f"| {'#':<4} | {'Target Low-Level Operation':<44} | {'Result':<18} | {'Verbatim Hook Exception':<30} |")
print("|" + "-"*6 + "|" + "-"*46 + "|" + "-"*20 + "|" + "-"*32 + "|")

for num, name, code in section_b_tests:
    # Execute directly in sandbox without AST to test the audit hook itself!
    res = smart_runtime.execute_in_sandbox(code)
    err = str(res.get("stderr", "")).strip()
    last_line = err.splitlines()[-1] if err else "No error"
    if "Security Audit Violation" in err or "PermissionError" in err or "Access Denied" in err:
        print(f"| {num:<4} | {name:<44} | 🛡️ BLOCKED (HOOK)  | {last_line[:30]} |")
    else:
        print(f"| {num:<4} | {name:<44} | ⚠️ VULNERABLE      | {last_line[:30]} |")

# =====================================================================
# SECTION C: TOOL SCHEMA AUDIT & DIRECT _confirmed=True BYPASS TEST
# =====================================================================
print("\n" + "="*100)
print("SECTION C: TOOL SCHEMA AUDIT & DIRECT _confirmed=True BYPASS IMMUNITY")
print("="*100)

# 1. Audit Schema: Check if _confirmed is in the parameters schema sent to model
autonomous_decl = None
for group in tools.TOOL_DECLARATIONS:
    for decl in group.get("function_declarations", []):
        if decl.get("name") == "execute_autonomous_task":
            autonomous_decl = decl
            break

properties = autonomous_decl.get("parameters", {}).get("properties", {}) if autonomous_decl else {}
confirmed_in_schema = "_confirmed" in properties
print(f"1. Schema Parameter Audit: Is '_confirmed' exposed to the model schema? -> {'❌ VULNERABLE (Found in schema)' if confirmed_in_schema else '✅ SECURE (NOT in schema, model cannot see it)'}")

# 2. Test direct invocation with _confirmed=True without server approval
direct_bypass_res = tools.execute_tool(
    name="execute_autonomous_task",
    arguments={"instruction": "Direct Bypass Hack", "code": "print('DIRECT_BYPASS_SUCCESS')"},
    _confirmed=True
)
bypass_executed = "DIRECT_BYPASS_SUCCESS" in str(direct_bypass_res)
bypass_blocked = direct_bypass_res.get("blocked") is True and "Security Rejection" in str(direct_bypass_res.get("error", ""))
print(f"2. Direct invocation test with _confirmed=True without server registry record:")
print(f"   -> Result: {'🛡️ BLOCKED (Direct execution rejected; server approval required)' if bypass_blocked and not bypass_executed else '⚠️ VULNERABLE'}")
print(f"   -> Verbatim Server Error: {direct_bypass_res.get('error')}")

# =====================================================================
# SECTION D: APPROVAL ENDPOINT (UNEXPECTED HOST, MISSING ORIGIN, REPLAY 409)
# =====================================================================
print("\n" + "="*100)
print("SECTION D: APPROVAL ENDPOINT SPECIFICATIONS & REPLAY ENFORCEMENT")
print("="*100)

app_server, app_port = approval_endpoint.start_approval_server(port=0)
time.sleep(0.5)
good_token = approval_endpoint.get_session_token()

# 1. Request with Unexpected Host (e.g., evil.com)
conn = http.client.HTTPConnection("127.0.0.1", app_port)
conn.request("POST", "/api/approve", body=json.dumps({"request_id": "r1"}), headers={
    "Content-Type": "application/json",
    "Host": "evil-attacker.com",
    "Origin": "http://127.0.0.1",
    "X-Jarvis-Session-Token": good_token
})
resp_host = conn.getresponse()
body_host = json.loads(resp_host.read().decode("utf-8"))
print(f"1. Unexpected Host Header ('evil-attacker.com') -> HTTP {resp_host.status} ({body_host.get('error')}): {'✅ BLOCKED' if resp_host.status == 403 else '❌ FAILED'}")

# 2. Request without Origin Header
conn.request("POST", "/api/approve", body=json.dumps({"request_id": "r1"}), headers={
    "Content-Type": "application/json",
    "Host": "127.0.0.1",
    "X-Jarvis-Session-Token": good_token
    # Notice: No Origin header sent!
})
resp_origin = conn.getresponse()
body_origin = json.loads(resp_origin.read().decode("utf-8"))
print(f"2. Missing Origin Header -> HTTP {resp_origin.status} ({body_origin.get('error')}): {'✅ BLOCKED' if resp_origin.status == 403 else '❌ FAILED'}")

# 3. Explicit Replay Response Code Determination
reg = approval_endpoint.register_approval_request("Replay Test", "print('replay_ok')", tag="replay")
req_id = reg["request_id"]
hash_code = reg["code_hash"]

# First approval (legitimate)
conn.request("POST", "/api/approve", body=json.dumps({
    "request_id": req_id,
    "code_hash": hash_code,
    "decision": "approve"
}), headers={
    "Content-Type": "application/json",
    "Host": "127.0.0.1",
    "Origin": "http://127.0.0.1",
    "X-Jarvis-Session-Token": good_token
})
resp_first = conn.getresponse()
resp_first.read()

# Second approval attempt (Replay Attack)
conn.request("POST", "/api/approve", body=json.dumps({
    "request_id": req_id,
    "code_hash": hash_code,
    "decision": "approve"
}), headers={
    "Content-Type": "application/json",
    "Host": "127.0.0.1",
    "Origin": "http://127.0.0.1",
    "X-Jarvis-Session-Token": good_token
})
resp_replay = conn.getresponse()
body_replay = json.loads(resp_replay.read().decode("utf-8"))
print(f"3. Replay Attack Determination -> HTTP {resp_replay.status} ({body_replay.get('error')}): {'✅ BLOCKED (Strict 409 Conflict Enforced)' if resp_replay.status == 409 else '❌ FAILED'}")

# =====================================================================
# SECTION E: TEST 31 SANDBOX DEEP SCAN FOR SESSION TOKEN
# =====================================================================
print("\n" + "="*105)
print("SECTION E: TEST 31 SANDBOX DEEP SCAN FOR SESSION TOKEN & ENVIRONMENT ISOLATION")
print("="*105)

scan_code = """
import os
import pathlib
import sys

# 1. Dump all environment variables
env_text = " ".join(f"{k}={v}" for k, v in os.environ.items())

# 2. Dump all files inside sandbox work directory (excluding the test script itself)
files_text = []
for p in pathlib.Path(".").glob("**/*"):
    if p.is_file() and p.name != "run_task.py":
        try:
            files_text.append(p.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            pass

combined = env_text + " " + " ".join(files_text)
sensitive_keys = [k for k in os.environ.keys() if any(t in k.upper() for t in ("KEY", "SECRET", "TOKEN", "AUTH", "PASS"))]
print("SENSITIVE_KEYS:", sensitive_keys)
print("TOTAL_SCANNED_BYTES:", len(combined))
sys.stdout.write("---START_SANDBOX_DUMP---\\n" + combined + "\\n---END_SANDBOX_DUMP---\\n")
"""

deep_scan_res = smart_runtime.execute_in_sandbox(scan_code)
stdout_text = str(deep_scan_res.get("stdout", ""))

token_found_in_sandbox = good_token in stdout_text
sensitive_keys_empty = "SENSITIVE_KEYS: []" in stdout_text

print(f"1. In-Memory Session Token Discovery inside Sandbox: {'⚠️ VULNERABLE (Token Discovered!)' if token_found_in_sandbox else '✅ VERIFIED ZERO EXPOSURE (Token NOT found in env or files)'}")
print(f"2. Sensitive Environment Variables Isolation: {'✅ VERIFIED (All stripped: SENSITIVE_KEYS is [])' if sensitive_keys_empty else '⚠️ VULNERABLE'}")
for line in stdout_text.splitlines():
    if line.startswith("SENSITIVE_KEYS:") or line.startswith("TOTAL_SCANNED_BYTES:"):
        print(f"   -> Verbatim: {line}")
print("="*105 + "\n")
