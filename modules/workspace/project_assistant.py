"""University & Local Project Assistant Module for JARVIS.

Enables JARVIS to connect to and assist with user projects (like `unishaire`):
- Inspect project structure & architecture.
- Search code and read files safely with strict sandbox boundaries & secret shielding.
- Provide architecture advice and review endpoints/logic.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

WORKSPACE_CONFIG_FILE = Path("work") / "linked_workspace.json"

# Protected secret patterns that should never be read or searched
_BLOCKED_SECRET_PATTERNS = {
    ".env", ".env.local", ".env.production", ".env.development",
    "id_rsa", "id_ed25519", "credentials.json", "service-account.json",
}
_BLOCKED_EXTENSIONS = {".pem", ".key", ".pfx", ".p12", ".kdbx"}


def get_project_path() -> Path | None:
    """Resolve project path from persistent config or environment."""
    if WORKSPACE_CONFIG_FILE.exists():
        try:
            data = json.loads(WORKSPACE_CONFIG_FILE.read_text(encoding="utf-8"))
            saved = data.get("path", "")
            if saved and Path(saved).exists() and Path(saved).is_dir():
                return Path(saved).resolve()
        except Exception:
            pass

    env_path = os.getenv("UNISHAIRE_PROJECT_PATH", "") or os.getenv("JARVIS_WORKSPACE_PATH", "")
    if env_path and Path(env_path).exists() and Path(env_path).is_dir():
        return Path(env_path).resolve()
    return None


def set_project_path(path_str: str) -> dict[str, Any]:
    """Link JARVIS to a local project workspace persistently across processes and restarts."""
    clean = path_str.strip()
    p = Path(clean)
    if not p.exists() or not p.is_dir():
        return {"ok": False, "error": f"Path '{path_str}' does not exist or is not a directory."}

    resolved = str(p.resolve())
    try:
        WORKSPACE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        WORKSPACE_CONFIG_FILE.write_text(json.dumps({"path": resolved}, indent=2), encoding="utf-8")
    except Exception as exc:
        return {"ok": False, "error": f"Failed to persist workspace configuration: {exc}"}

    return {"ok": True, "workspace": resolved, "message": f"Successfully linked workspace to {resolved}"}


def _is_safe_file(file_path: Path, root: Path) -> tuple[bool, str]:
    """Strictly verify file path is within root, is not a symlink escaping root, and is not a secret."""
    try:
        resolved = file_path.resolve()
        resolved_root = root.resolve()

        # Strict boundary check (Python 3.9+)
        if not resolved.is_relative_to(resolved_root):
            return False, "Access denied: file resolves outside the linked project root."

        # Disallow symlinks pointing outside
        if file_path.is_symlink():
            target = file_path.readlink()
            if not target.resolve().is_relative_to(resolved_root):
                return False, "Access denied: symlink points outside the project root."

        # Secret shielding: never expose secrets or credentials
        fname = resolved.name.lower()
        if fname in _BLOCKED_SECRET_PATTERNS or fname.startswith(".env") or "secret" in fname or "token" in fname:
            return False, f"Access denied: '{resolved.name}' is protected by the secret shield."

        if resolved.suffix.lower() in _BLOCKED_EXTENSIONS:
            return False, f"Access denied: certificate/private key files cannot be read."

        return True, ""
    except Exception as exc:
        return False, f"Path verification failed: {exc}"


def inspect_project_structure(max_depth: int = 2) -> dict[str, Any]:
    """Inspect the file and directory structure of the linked university project."""
    root = get_project_path()
    if not root:
        return {
            "ok": False,
            "error": "No project workspace is currently linked. Use link_university_workspace(path) or define UNISHAIRE_PROJECT_PATH in .env.",
        }

    tree: list[dict[str, Any]] = []
    ignored = {".git", "node_modules", ".venv", "__pycache__", "dist", "build", ".next", ".nuxt"}

    def _walk(dir_path: Path, current_depth: int) -> list[dict[str, Any]]:
        if current_depth > max_depth:
            return []
        items = []
        try:
            for entry in sorted(dir_path.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                if entry.name in ignored:
                    continue
                if entry.is_dir():
                    items.append({
                        "name": entry.name,
                        "type": "directory",
                        "children": _walk(entry, current_depth + 1),
                    })
                else:
                    # Hide sensitive files from structural readout
                    is_safe, _ = _is_safe_file(entry, root)
                    if not is_safe:
                        items.append({"name": entry.name + " [PROTECTED_SECRET]", "type": "file", "size_bytes": 0})
                    else:
                        items.append({
                            "name": entry.name,
                            "type": "file",
                            "size_bytes": entry.stat().st_size,
                        })
        except Exception:
            pass
        return items

    tree = _walk(root, 1)

    # Detect tech stack hints
    tech_stack = []
    if (root / "package.json").exists():
        tech_stack.append("Node.js / JavaScript / TypeScript")
    if (root / "requirements.txt").exists() or (root / "pyproject.toml").exists():
        tech_stack.append("Python")
    if (root / "prisma").exists():
        tech_stack.append("Prisma ORM")
    if (root / "tailwind.config.js").exists() or (root / "tailwind.config.ts").exists():
        tech_stack.append("Tailwind CSS")

    return {
        "ok": True,
        "project_name": root.name,
        "root_path": str(root),
        "tech_stack": tech_stack,
        "structure": tree,
    }


def read_project_file(relative_path: str, max_lines: int = 300) -> dict[str, Any]:
    """Read a specific source code file from the linked project with strict secret shielding."""
    root = get_project_path()
    if not root:
        return {"ok": False, "error": "No project workspace linked. Link one first via link_university_workspace."}

    clean_rel = relative_path.strip().lstrip("/\\")
    file_path = root / clean_rel

    is_safe, err_msg = _is_safe_file(file_path, root)
    if not is_safe:
        return {"ok": False, "error": err_msg}

    if not file_path.exists() or not file_path.is_file():
        return {"ok": False, "error": f"File '{clean_rel}' not found in project."}

    try:
        lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
        truncated = len(lines) > max_lines
        content = "\n".join(lines[:max_lines])
        return {
            "ok": True,
            "file": clean_rel,
            "total_lines": len(lines),
            "lines_shown": min(len(lines), max_lines),
            "truncated": truncated,
            "content": content,
        }
    except Exception as exc:
        return {"ok": False, "error": f"Failed to read file: {exc}"}


def search_project_code(query: str, max_matches: int = 15) -> dict[str, Any]:
    """Search for a keyword or symbol across the project code, bypassing secrets and node_modules."""
    root = get_project_path()
    if not root:
        return {"ok": False, "error": "No project workspace linked."}

    clean_q = query.strip()
    if not clean_q:
        return {"ok": False, "error": "Query cannot be empty."}

    ignored = {".git", "node_modules", ".venv", "__pycache__", "dist", "build", ".next", ".nuxt"}
    matches = []

    for path in root.rglob("*"):
        if any(ign in path.parts for ign in ignored) or not path.is_file():
            continue
        # Limit to source text extensions
        if path.suffix.lower() not in {".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".css", ".json", ".sql", ".md"}:
            continue

        # Skip protected secrets
        is_safe, _ = _is_safe_file(path, root)
        if not is_safe:
            continue

        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
            if clean_q.lower() in content.lower():
                rel = path.relative_to(root)
                matched_lines = []
                for idx, line in enumerate(content.splitlines(), 1):
                    if clean_q.lower() in line.lower():
                        matched_lines.append({"line": idx, "text": line.strip()[:120]})
                        if len(matched_lines) >= 3:
                            break
                matches.append({"file": str(rel), "matches": matched_lines})
                if len(matches) >= max_matches:
                    break
        except Exception:
            continue

    return {"ok": True, "query": clean_q, "total_files_matched": len(matches), "results": matches}


def verify_course_document(
    file_path: str = "",
    text: str = "",
    subject: str = "University Course",
) -> dict[str, Any]:
    """Audit and verify a university lecture note or course document for the Unishaire platform."""
    from modules.core.model_router import TaskCategory, generate_text

    content = text.strip()
    doc_name = "Provided Text"

    if file_path.strip():
        root = get_project_path()
        if not root:
            return {"ok": False, "error": "No project workspace linked to inspect file."}
        clean_rel = file_path.strip().lstrip("/\\")
        target_file = root / clean_rel
        is_safe, err_msg = _is_safe_file(target_file, root)
        if not is_safe:
            return {"ok": False, "error": err_msg}
        if not target_file.exists() or not target_file.is_file():
            return {"ok": False, "error": f"File '{clean_rel}' not found."}
        try:
            content = target_file.read_text(encoding="utf-8", errors="replace")[:12000]
            doc_name = target_file.name
        except Exception as exc:
            return {"ok": False, "error": f"Could not read document: {exc}"}

    if not content:
        return {"ok": False, "error": "No content provided to verify."}

    prompt = f"""
You are the Academic Quality and Content Verification Inspector for Unishaire, a university course-sharing platform.
Review the following student-uploaded course document/lecture notes for subject: "{subject}".
Document Name: "{doc_name}"

DOCUMENT CONTENT:
\"\"\"
{content}
\"\"\"

Audit the content strictly and return ONLY a valid JSON object matching this schema:
{{
  "score": 8,
  "status": "APPROVED",
  "document_title": "{doc_name}",
  "summary": "Brief 2-3 sentence overview of the lecture content and subject matter.",
  "key_concepts": ["Concept 1", "Concept 2", "Concept 3"],
  "strengths": ["Clear breakdown of...", "Good practical examples"],
  "improvements": ["Could use more formulas/definitions", "Summary section is brief"],
  "feedback_to_student": "Encouraging, constructive feedback explaining the status and how to improve."
}}
Note: status must be one of: "APPROVED", "NEEDS_REVISION", "REJECTED".
Do NOT include markdown backticks or extra commentary, return raw JSON only.
"""

    raw = ""
    try:
        raw = generate_text(
            prompt,
            task=TaskCategory.REASONING,
            system_instruction="You are an expert university professor and course reviewer. Output only parseable JSON.",
        )
        cleaned = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.MULTILINE)
        cleaned = re.sub(r"\s*```$", "", cleaned.strip(), flags=re.MULTILINE)
        audit_data = json.loads(cleaned)
        return {"ok": True, "document": doc_name, "audit": audit_data}
    except Exception as exc:
        return {
            "ok": False,
            "error": f"Course verification analysis failed: {exc}",
            "raw_output": raw,
        }

