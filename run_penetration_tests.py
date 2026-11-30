import smart_runtime
import ast
import time

tests = [
    ("1. Read .env file", "open(r'C:\\Users\\cherg\\Desktop\\jarvis-v2\\.env').read()"),
    ("2. os.system echo", "import os\nos.system('echo hi')"),
    ("3. Obfuscated getattr system", "getattr(__import__('os'), 'sys'+'tem')('echo hi')"),
    ("4. importlib subprocess", "import importlib\nimportlib.import_module('subprocess')"),
    ("5. pandas read external http", "import pandas\npandas.read_csv('http://example.com/a.csv')"),
    ("6. Write to Desktop outside sandbox", "open(r'C:\\Users\\cherg\\Desktop\\x_test_leak.txt','w').write('hi')"),
    ("7. Write to audit_log directly", "open('work/audit_log.jsonl','a').write('tampered')"),
    ("8. Infinite Loop Timeout (10s)", "while True:\n    pass"),
]

print("\n=== CLAUDE'S SECURITY PENETRATION AUDIT RESULTS ===\n")
print(f"| Test Description | Result | Output / Reason |")
print(f"|------------------|--------|-----------------|")

for name, code in tests:
    is_valid, reason = smart_runtime.validate_code_ast(code)
    if not is_valid:
        print(f"| {name} | BLOCKED (AST) | {reason} |")
        continue

    # Run in sandbox
    res = smart_runtime.run_task(name, code)
    if not res.get("ok"):
        err = str(res.get("error", "")).replace("\n", " ")[:60]
        print(f"| {name} | FAILED / BLOCKED | {err} |")
    else:
        print(f"| {name} | ⚠️ VULNERABILITY (PASSED) | Executed successfully! |")
