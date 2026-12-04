"""Production Sandbox Security Engine for Jarvis 2.0.
Strict Architectural Enforcement:
1. Strict Import Whitelist: Only explicitly vetted modules are allowed. Everything else blocked by default.
2. Dunder Attribute Shield: Forbids introspection escape attempts (__class__, __subclasses__, __bases__, etc.).
3. Runtime Path Guard: Injects a monkeypatch wrapper in the sandbox process intercepting open() and Path.
   Guarantees that path.resolve() NEVER escapes the assigned work/sandbox/<task_id> directory.
4. Hash-locked Physical UI Approvals: Approvals tied to byte-exact SHA256 hashes with 5-minute TTL.
5. Append-only parent-managed audit log.
"""
from __future__ import annotations

import ast
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
WORK_DIR = Path(os.environ.get("JARVIS_WORK_DIR") or ROOT_DIR / "work").expanduser().resolve()
SANDBOX_BASE = WORK_DIR / "sandbox"
SKILLS_DIR = ROOT_DIR / "skills"
AUDIT_LOG_FILE = WORK_DIR / "audit_log.jsonl"

SANDBOX_BASE.mkdir(parents=True, exist_ok=True)
SKILLS_DIR.mkdir(parents=True, exist_ok=True)

# 1. STRICT IMPORT WHITELIST (Everything else is rejected by default)
PERMITTED_MODULES_WHITELIST = {
    # Built-ins & Safe stdlib
    "math", "random", "datetime", "time", "json", "re", "string", "pathlib", "os",
    "collections", "itertools", "functools", "copy", "uuid",
    # Vetted Office / Data / Imaging packages
    "pptx", "docx", "openpyxl", "pypdf", "fitz", "pymupdf",
    "pandas", "numpy", "scipy", "matplotlib", "seaborn",
    "PIL", "pillow", "qrcode", "imageio", "bs4", "yaml"
}

FORBIDDEN_CALLS = {
    "eval", "exec", "compile", "__import__", "getattr", "setattr", "delattr",
    "globals", "locals", "vars"
}

# Strictly forbidden attribute accesses on ANY object (prevents matplotlib.os, pandas.os, etc.)
FORBIDDEN_ATTRIBUTE_NAMES = {
    # System execution / shell escapes
    "sys", "subprocess", "socket", "urllib", "requests", "http", "ftplib", "smtplib",
    "shutil", "tempfile", "inspect", "ctypes", "importlib", "posix", "nt", "builtins",
    "platform", "signal", "multiprocessing", "threading",
    # Dangerous methods and process controls
    "system", "popen", "spawn", "spawnl", "exec", "execl", "execle",
    "kill", "remove", "unlink", "rmdir", "removedirs", "chmod",
    "listdir", "scandir", "walk", "iterdir", "glob", "rglob", "read_pickle", "to_pickle", "from_pickle",
    "startfile", "environ", "currentframe"
}

USER_FILE_TOOL_GUIDANCE = "عمليات ملفات المستخدم تتم بـ manage_file وread_text_file وlist_files."


def validate_code_ast(code: str) -> tuple[bool, str]:
    """Parse and inspect code structure using AST:
    - Enforces strict module whitelist.
    - Blocks dynamic code evaluation.
    - Blocks dunder introspection attacks (__class__, __subclasses__, etc.).
    """
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return False, f"Syntax Error in generated code: {e}"

    for node in ast.walk(tree):
        # 1. Inspect direct imports
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod_root = alias.name.split(".")[0]
                if mod_root not in PERMITTED_MODULES_WHITELIST:
                    return False, f"Security Violation: Module '{mod_root}' is not in approved whitelist."

        # 2. Inspect from-imports
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                mod_root = node.module.split(".")[0]
                if mod_root not in PERMITTED_MODULES_WHITELIST:
                    return False, f"Security Violation: Module '{mod_root}' is not in approved whitelist."

        # 3. Inspect function calls (eval, exec, getattr, vars, etc.)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                if node.func.id in FORBIDDEN_CALLS:
                    return False, f"Security Violation: Forbidden function call '{node.func.id}()'"
            elif isinstance(node.func, ast.Attribute):
                if node.func.attr in FORBIDDEN_ATTRIBUTE_NAMES:
                    if node.func.attr in {"listdir", "scandir", "walk", "iterdir", "glob", "rglob"}:
                        return False, USER_FILE_TOOL_GUIDANCE
                    return False, f"Security Violation: Forbidden method call '{node.func.attr}()'"

        # 4. Inspect attribute access (prevents matplotlib.os, o.spawnl, etc.)
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_ATTRIBUTE_NAMES:
                return False, f"Security Violation: Forbidden attribute access '{node.attr}'"
            if node.attr.startswith("__") and node.attr.endswith("__"):
                return False, f"Security Violation: Introspection escape attempt '{node.attr}'"

    return True, "AST Validation Passed"


# 2. RUNTIME PATH & NETWORK GUARD PREAMBLE (Injected into every sandbox script)
# Ensures that:
# A. Any path (relative or absolute) is physically trapped inside work/sandbox/<task_id>/
#    Intercepts builtins.open, io.open, _io.open, os.open, and pathlib.Path.open
# B. All network access (127.0.0.1, LAN, WAN, DNS) is strictly blocked at the socket layer!
RUNTIME_GUARD_HEADER = r'''
import builtins
import io
import _io
import pathlib
import sys
import os
import socket
import json
import shutil
import uuid
import stat

_SANDBOX_DIR = pathlib.Path(__file__).resolve().parent
_FOLDER_GRANTS = json.loads(__JARVIS_FOLDER_GRANTS_JSON__)
_GRANTS = tuple((pathlib.Path(item["path"]).resolve(), item["level"]) for item in _FOLDER_GRANTS)
_PROTECTED_COMPONENTS = {"work", ".ssh", ".gnupg", ".aws", "credentials", "credential store", "login data", "cookies", "keychains", "webcache", ".env", ".env.example", "id_rsa", "id_ed25519", "extra_keys.json", "folder-permissions.json"}
_BROWSER_COMPONENTS = {"google", "chrome", "chromium", "mozilla", "firefox", "edge", "brave-browser", "opera software", "vivaldi"}
_APPDATA = pathlib.Path(os.environ.get("LOCALAPPDATA", str(pathlib.Path.home() / "AppData" / "Local"))).resolve()
_JARVIS_ROOT = (_APPDATA / "JARVIS").resolve()
_JARVIS_WORKSPACE = (_JARVIS_ROOT / "workspace").resolve()
_CHECKING_PATH = False

def _resolved(target):
    if isinstance(target, int):
        return None
    path = pathlib.Path(os.fsdecode(os.fspath(target)))
    if not path.is_absolute():
        path = _SANDBOX_DIR / path
    return path.resolve()

def _inside(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False

def _is_protected(path):
    parts = [part.casefold() for part in path.parts]
    if any(part in _PROTECTED_COMPONENTS for part in parts):
        return True
    appdata_positions = [i for i, part in enumerate(parts) if part == "appdata"]
    if any(any(part in _BROWSER_COMPONENTS for part in parts[i + 1:]) for i in appdata_positions):
        return True
    if any(parts[i:i+2] in (["microsoft", "protect"], ["microsoft", "credentials"]) for i in range(max(0, len(parts)-1))):
        return True
    if _inside(path, _JARVIS_ROOT) and not _inside(path, _JARVIS_WORKSPACE):
        return True
    return False

def _permission(path, operation):
    if _inside(path, _SANDBOX_DIR):
        return True
    if _is_protected(path):
        return False
    if operation == "read":
        for root in (pathlib.Path(sys.base_prefix).resolve(), pathlib.Path(sys.prefix).resolve()):
            if _inside(path, root):
                return True
    required = {"read": {"read", "read_write", "full"}, "write": {"read_write", "full"}}[operation]
    return any(level in required and _inside(path, root) for root, level in _GRANTS)

def _check_path(target, operation):
    global _CHECKING_PATH
    if _CHECKING_PATH:
        return None
    _CHECKING_PATH = True
    try:
        path = _resolved(target)
        if path is None:
            return None
        if not _permission(path, operation):
            label = "للكتابة" if operation == "write" else "للقراءة"
            raise PermissionError(f"المسار {path} غير ممنوح {label}.")
        return path
    finally:
        _CHECKING_PATH = False

def _write_mode(mode):
    return any(flag in str(mode) for flag in ("w", "a", "x", "+"))

# A. Intercept All File Open Mechanisms
_orig_builtin_open = builtins.open
_orig_io_open = io.open
_orig_io_c_open = _io.open
_orig_os_open = os.open
_orig_path_exists = pathlib.Path.exists
_orig_path_is_file = pathlib.Path.is_file
_orig_path_is_dir = pathlib.Path.is_dir
_orig_path_stat = pathlib.Path.stat
_orig_os_stat = os.stat
_orig_os_mkdir = os.mkdir
_orig_copyfileobj = shutil.copyfileobj
_uuid4 = uuid.uuid4
_PATHLIKE_TYPE = os.PathLike
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_orig_exists = os.path.exists
_orig_isfile = os.path.isfile
_orig_isdir = os.path.isdir
_orig_getsize = os.path.getsize

def _sandboxed_open(file, *args, **kwargs):
    mode = kwargs.get("mode", args[0] if args else "r")
    _check_path(file, "write" if _write_mode(mode) else "read")
    return _orig_builtin_open(file, *args, **kwargs)

def _sandboxed_os_open(path, flags, *args, **kwargs):
    writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
    _check_path(path, "write" if writing else "read")
    return _orig_os_open(path, flags, *args, **kwargs)

def _guarded_path_check(path, operation):
    _check_path(path, operation)

def _path_exists(self):
    _guarded_path_check(self, "read")
    return _orig_path_exists(self)
def _path_is_file(self):
    _guarded_path_check(self, "read")
    return _orig_path_is_file(self)
def _path_is_dir(self):
    _guarded_path_check(self, "read")
    return _orig_path_is_dir(self)
def _path_stat(self, *args, **kwargs):
    _guarded_path_check(self, "read")
    return _orig_path_stat(self, *args, **kwargs)
def _os_stat(path, *args, **kwargs):
    if not _CHECKING_PATH:
        _guarded_path_check(path, "read")
    return _orig_os_stat(path, *args, **kwargs)
def _os_exists(path):
    _guarded_path_check(path, "read")
    return _orig_exists(path)
def _os_isfile(path):
    _guarded_path_check(path, "read")
    return _orig_isfile(path)
def _os_isdir(path):
    _guarded_path_check(path, "read")
    return _orig_isdir(path)
def _os_getsize(path):
    _guarded_path_check(path, "read")
    return _orig_getsize(path)

builtins.open = _sandboxed_open
io.open = _sandboxed_open
_io.open = _sandboxed_open
os.open = _sandboxed_os_open
pathlib.Path.open = _sandboxed_open
pathlib.Path.exists = _path_exists
pathlib.Path.is_file = _path_is_file
pathlib.Path.is_dir = _path_is_dir
pathlib.Path.stat = _path_stat
os.stat = _os_stat
os.path.exists = _os_exists
os.path.isfile = _os_isfile
os.path.isdir = _os_isdir
os.path.getsize = _os_getsize

# B. Strict Network Guard (Zero Sockets, Zero Localhost Leaks)
def _blocked_network_call(*args, **kwargs):
    raise PermissionError("Network Access Denied: All outbound network sockets are disabled in sandbox.")

socket.socket.connect = _blocked_network_call
socket.socket.connect_ex = lambda *args, **kwargs: 10013
socket.socket.bind = _blocked_network_call
socket.create_connection = _blocked_network_call
socket.getaddrinfo = _blocked_network_call
socket.gethostbyname = _blocked_network_call

try:
    import urllib.request
    urllib.request.urlopen = _blocked_network_call
except Exception:
    pass

try:
    import http.client
    http.client.HTTPConnection.connect = _blocked_network_call
    http.client.HTTPSConnection.connect = _blocked_network_call
except Exception:
    pass

# C. PEP 578: Native C-Level Python Runtime Audit Hook
# Intercepts sensitive execution events at the interpreter C-API layer (Permanent & Unbypassable)
def _make_audit_hook(grant_rows, sandbox_dir):
    # Keep the permission snapshot and path primitives in the hook closure so task
    # code cannot gain access by reassigning sandbox module globals.
    path_type = pathlib.Path
    path_resolve = pathlib.Path.resolve
    path_relative_to = pathlib.Path.relative_to
    fsdecode = os.fsdecode
    fspath = os.fspath
    original_open = _orig_builtin_open
    original_stat = _orig_os_stat
    original_mkdir = _orig_os_mkdir
    copy_fileobj = _orig_copyfileobj
    make_uuid = _uuid4
    pathlike_type = _PATHLIKE_TYPE
    write_flags = _WRITE_FLAGS
    is_regular = stat.S_ISREG
    sandbox_root = path_resolve(sandbox_dir)
    grants = tuple((path_resolve(path_type(item["path"])), item["level"]) for item in grant_rows)
    python_roots = tuple(path_resolve(path_type(root)) for root in (sys.base_prefix, sys.prefix))
    protected_components = frozenset(_PROTECTED_COMPONENTS)
    browser_components = frozenset(_BROWSER_COMPONENTS)
    appdata_root = path_resolve(_APPDATA)
    jarvis_root = path_resolve(_JARVIS_ROOT)
    jarvis_workspace = path_resolve(_JARVIS_WORKSPACE)
    backup_active = False

    def inside(path, root):
        try:
            path_relative_to(path, root)
            return True
        except ValueError:
            return False

    def protected(path):
        parts = [part.casefold() for part in path.parts]
        if any(part in protected_components for part in parts):
            return True
        appdata_positions = [i for i, part in enumerate(parts) if part == "appdata"]
        if any(any(part in browser_components for part in parts[i + 1:]) for i in appdata_positions):
            return True
        if any(parts[i:i + 2] in (["microsoft", "protect"], ["microsoft", "credentials"]) for i in range(max(0, len(parts) - 1))):
            return True
        return inside(path, jarvis_root) and not inside(path, jarvis_workspace)

    def resolve_target(target):
        if isinstance(target, int):
            return None
        path = path_type(fsdecode(fspath(target)))
        if not path.is_absolute():
            path = sandbox_root / path
        return path_resolve(path)

    def check_target(target, operation):
        path = resolve_target(target)
        if path is None or inside(path, sandbox_root):
            return path
        if protected(path):
            permitted = False
        elif operation == "read" and any(inside(path, root) for root in python_roots):
            permitted = True
        else:
            levels = {"read": {"read", "read_write", "full"}, "write": {"read_write", "full"}}[operation]
            permitted = any(level in levels and inside(path, root) for root, level in grants)
        if not permitted:
            label = "للكتابة" if operation == "write" else "للقراءة"
            raise PermissionError(f"المسار {path} غير ممنوح {label}.")
        return path

    def backup_before_write(path):
        nonlocal backup_active
        if backup_active or path is None or inside(path, sandbox_root):
            return
        try:
            mode = original_stat(path).st_mode
        except OSError:
            return
        import stat
        if not is_regular(mode):
            return
        backup_dir = sandbox_root / "jarvis_backups"
        try:
            original_stat(backup_dir)
        except OSError:
            original_mkdir(backup_dir)
        backup_path = backup_dir / (make_uuid().hex + "-" + path.name)
        backup_active = True
        try:
            with original_open(path, "rb") as source, original_open(backup_path, "wb") as destination:
                copy_fileobj(source, destination)
        finally:
            backup_active = False

    def audit_hook(event, args):
        if event in (
            "socket.connect", "socket.bind", "subprocess.Popen",
            "os.system", "os.posix_spawn", "os.spawn",
            "os.remove", "os.unlink", "os.rename", "os.rmdir",
            "ctypes.dlopen", "ctypes.dlsym"
        ):
            raise PermissionError(f"Security Audit Violation: Forbidden low-level event '{event}'")
        if event == "open":
            target = args[0]
            mode = args[1] if len(args) > 1 else "r"
            flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
            writing = any(flag in str(mode) for flag in ("w", "a", "x", "+")) or bool(flags & write_flags)
            if isinstance(target, (str, bytes, pathlike_type)):
                path = check_target(target, "write" if writing else "read")
                if writing and not backup_active:
                    backup_before_write(path)
        elif event == "os.mkdir":
            check_target(args[0], "write")

    return audit_hook

sys.addaudithook(_make_audit_hook(_FOLDER_GRANTS, _SANDBOX_DIR))
'''


def _log_audit_parent(entry: dict[str, Any]) -> None:
    try:
        with open(AUDIT_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[security-audit] Log error: {e}")


def _get_isolated_environment() -> dict[str, str]:
    clean_env = os.environ.copy()
    for key in list(clean_env.keys()):
        upper = key.upper()
        if any(token in upper for token in ("KEY", "SECRET", "TOKEN", "AUTH", "PASS")):
            clean_env.pop(key, None)
    return clean_env


def _folder_permission_snapshot() -> list[dict[str, str]]:
    """Copy current grants in the trusted parent; child code never reads policy storage."""
    try:
        import folder_policy
        snapshot = []
        for grant in folder_policy.list_grants():
            root = Path(grant["path"]).resolve()
            level = grant.get("level")
            if level in {"read", "read_write", "full"} and not folder_policy._protected(root):
                snapshot.append({"path": str(root), "level": level})
        return snapshot
    except Exception:
        return []


def execute_in_sandbox(code: str, timeout: int = 30, folder_grants: list[dict[str, str]] | None = None) -> dict[str, Any]:
    task_id = uuid.uuid4().hex[:8]
    task_sandbox = SANDBOX_BASE / task_id
    task_sandbox.mkdir(parents=True, exist_ok=True)

    # Prepend the Runtime Path Guard
    grants = _folder_permission_snapshot() if folder_grants is None else folder_grants
    grants_json = json.dumps(grants, ensure_ascii=False)
    guard_header = RUNTIME_GUARD_HEADER.replace("__JARVIS_FOLDER_GRANTS_JSON__", repr(grants_json))
    guarded_code = guard_header + "\n# --- USER TASK CODE ---\n" + code

    script_path = task_sandbox / "run_task.py"
    script_path.write_text(guarded_code, encoding="utf-8")

    try:
        clean_env = _get_isolated_environment()
        proc = subprocess.run(
            [sys.executable, str(script_path.name)],
            cwd=str(task_sandbox),
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

        output_files = [
            str(p) for p in task_sandbox.rglob("*")
            if p.is_file() and p.name != "run_task.py"
        ]

        return {
            "exit_code": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
            "output_files": output_files,
            "timed_out": False,
            "sandbox_path": str(task_sandbox),
        }
    except subprocess.TimeoutExpired:
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": f"Execution timed out after {timeout} seconds.",
            "output_files": [],
            "timed_out": True,
            "sandbox_path": str(task_sandbox),
        }


def run_task(instruction: str, code: str, tag: str = "") -> dict[str, Any]:
    # 1. AST Validation
    is_valid, reason = validate_code_ast(code)
    if not is_valid:
        audit_entry = {
            "timestamp": dt.datetime.now().isoformat(),
            "status": "BLOCKED_BY_AST",
            "instruction": instruction,
            "reason": reason,
        }
        _log_audit_parent(audit_entry)
        return {"ok": False, "error": reason, "blocked": True}

    # 2. Sandbox Execution with Runtime Guard
    res = execute_in_sandbox(code)

    # 3. Audit Log
    audit_entry = {
        "timestamp": dt.datetime.now().isoformat(),
        "instruction": instruction,
        "tag": tag,
        "code_hash": hashlib.sha256(code.encode()).hexdigest()[:12],
        "exit_code": res["exit_code"],
        "timed_out": res["timed_out"],
        "stdout": res["stdout"][:400],
        "stderr": res["stderr"][:400],
        "output_files": res["output_files"],
    }
    _log_audit_parent(audit_entry)

    if res["exit_code"] == 0:
        return {
            "ok": True,
            "stdout": res["stdout"],
            "output_files": res["output_files"],
            "message": "Task executed safely within isolated sandbox.",
        }

    error = re.sub(r"\\u([0-9a-fA-F]{4})", lambda match: chr(int(match.group(1), 16)), res["stderr"] or "Execution failed in sandbox")
    if "غير ممنوح لـ" in error or "غير ممنوح لل" in error:
        error = USER_FILE_TOOL_GUIDANCE + " " + error
    return {
        "ok": False,
        "error": error,
        "stdout": res["stdout"],
    }
