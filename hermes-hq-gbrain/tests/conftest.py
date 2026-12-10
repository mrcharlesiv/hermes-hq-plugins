"""Test isolation for hermes-hq-gbrain: throwaway HERMES_HOME."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TMP_HOME = Path(tempfile.mkdtemp(prefix="hermes-gbrain-test-"))
os.environ["HERMES_HOME"] = str(_TMP_HOME)
assert Path(os.environ["HERMES_HOME"]).resolve() != (Path.home() / ".hermes").resolve()
