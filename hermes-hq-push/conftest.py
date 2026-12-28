"""Every test here imports the real Hermes, so pin HERMES_HOME to a throwaway folder before any test module does:
nothing a test reads or writes can reach the computer's own ~/.hermes (its config.yaml, state.db or plugins)."""
import os
import tempfile
import time
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_task_title_worker(request, monkeypatch):
    # Only the dedicated title tests exercise the worker, with synthetic generation.
    # Other tests create tasks too; they must not start provider calls or retry timers.
    if request.node.path.name != 'test_task_titles.py':
        import tasks
        monkeypatch.setattr(tasks.task_titles, 'schedule', lambda store: None)


@pytest.fixture
def two_clocks(monkeypatch, tmp_path):
    """``two_clocks(server, hermes, bot="otto")``: this process on ``server``'s time zone, and a bot's home whose
    config.yaml sets ``hermes``. Its path. The process gets its own zone back afterwards."""
    pytest.importorskip("hermes_time")
    monkeypatch.delenv("HERMES_TIMEZONE", raising=False)

    def setup(server, hermes, bot="otto"):
        monkeypatch.setenv("TZ", server)
        time.tzset()
        home = tmp_path / bot
        home.mkdir()
        (home / "config.yaml").write_text(f"timezone: {hermes}\n", encoding="utf-8")
        return home

    yield setup
    monkeypatch.undo()
    time.tzset()


os.environ["HERMES_HOME"] = tempfile.mkdtemp(prefix="hermes-hq-push-tests-")
# A real 1Password key in the runner's own env (a Hermes background shell inherits the gateway's) would be frozen into
# Hermes's launch-env snapshot by the first test that turns on multi-profile hosting, and test_onepassword_allow would
# read it as an already-saved key. No test may see the computer's own key.
os.environ.pop("OP_SERVICE_ACCOUNT_TOKEN", None)
# Some Hermes calls import hermes_bootstrap, which (for a home that only borrows the checkout, as this one does)
# builds a whole Python environment in that home and re-execs the test runner into it, without pytest. Inside Hermes
# that boot has already happened; here it is turned off with Hermes's own switch (hermes_cli/venv_sync.prepare_launch).
os.environ.setdefault("HERMES_DISABLE_LAZY_INSTALLS", "1")
assert Path(os.environ["HERMES_HOME"]).resolve() != (Path.home() / ".hermes").resolve()
