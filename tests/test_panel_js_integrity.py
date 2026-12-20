from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path


def test_desktop_pc_next_has_no_dangling_dom_id_dereferences() -> None:
    """Every unguarded $('id').prop call in desktop_pc_next.html must reference a real DOM id."""
    html = (Path(__file__).resolve().parents[1] / "desktop_pc_next.html").read_text(encoding="utf-8")
    ids = set(re.findall(r'\bid=["\']([^"\']+)["\']', html))
    js = "\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL))
    unguarded = re.findall(r"\$\(['\"]([A-Za-z0-9_\-]+)['\"]\)\s*(?:\.[A-Za-z0-9_]+|\[)", js)
    missing = sorted({dom_id for dom_id in unguarded if dom_id not in ids})
    assert missing == [], f"Dangling DOM ID dereference(s) will crash the panel on load: {missing}"


def test_desktop_pc_next_javascript_syntax_is_valid() -> None:
    """Validate inline JavaScript syntax with Node when available."""
    node = shutil.which("node")
    if not node:
        return
    html = (Path(__file__).resolve().parents[1] / "desktop_pc_next.html").read_text(encoding="utf-8")
    js = "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL))
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
        tf.write(js)
        tmp_path = Path(tf.name)
    try:
        proc = subprocess.run([node, "--check", str(tmp_path)], capture_output=True, text=True, timeout=15)
        assert proc.returncode == 0, f"JS syntax error in desktop_pc_next.html:\n{proc.stderr}"
    finally:
        tmp_path.unlink(missing_ok=True)
