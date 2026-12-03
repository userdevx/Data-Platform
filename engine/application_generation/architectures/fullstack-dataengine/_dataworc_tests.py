"""DataWorc test harness. Owned by DataWorc; the coding agent may not edit it.

Runs inside gVisor (read-only workspace, no network, writable /tmp):
1. verifies the vendored Data Engine files against their pinned hashes;
2. runs every tests/test_*.py integration test.
"""

import hashlib
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))

manifest = root / "persistence" / "vendor" / "DATA_ENGINE.sha256"
pinned = [line.split(None, 1) for line in manifest.read_text(encoding="utf-8").splitlines() if line.strip()]
if not pinned:
    raise SystemExit("DATA_ENGINE_INTEGRITY_FAIL: empty manifest")
for digest, name in pinned:
    actual = hashlib.sha256((root / name.strip()).read_bytes()).hexdigest()
    if actual != digest:
        raise SystemExit(f"DATA_ENGINE_INTEGRITY_FAIL: {name.strip()}")
print(f"DATA_ENGINE_INTEGRITY_PASS files={len(pinned)}", flush=True)

suite = unittest.defaultTestLoader.discover(str(root / "tests"), pattern="test_*.py", top_level_dir=str(root))
if suite.countTestCases() == 0:
    raise SystemExit("No tests found")
result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2).run(suite)
print(f"DATAWORC_TESTS run={result.testsRun} failures={len(result.failures)} errors={len(result.errors)}", flush=True)
raise SystemExit(0 if result.wasSuccessful() else 1)
