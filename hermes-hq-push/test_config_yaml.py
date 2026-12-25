"""config.yaml is read on an install without PyYAML (0.9.112), and a failed read never drops the levels read before."""
import logging
import os
import sys

import pytest

import ideas
import tool_permissions as perms

config_yaml = perms.config_yaml
CONFIG = """
mcp_servers:
  mail:
    url: https://mcp.example.com/mail
    enabled: yes
    tools:
      permissions: {send_message: needs_approval, list_items: always_allow}
"""
READERS = {"hermes": "hermes_yaml", "pyyaml": "yaml", "ruamel": "ruamel.yaml"}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(perms, "supports_approve", lambda: True)
    perms._cache.clear()
    perms._unread.clear()
    yield
    perms._cache.clear()
    perms._unread.clear()


def only(monkeypatch, *kept):
    """Leave just these readers installed (None in sys.modules makes an import fail)."""
    for name, module in READERS.items():
        if name not in kept:
            monkeypatch.setitem(sys.modules, module, None)
        else:
            pytest.importorskip(module)


@pytest.mark.parametrize("reader", READERS)
def test_each_reader_alone_makes_the_tool_ask(monkeypatch, tmp_path, reader):
    only(monkeypatch, *{"hermes": ("hermes", "ruamel")}.get(reader, (reader,)))    # Hermes's own reader is ruamel
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG)
    assert config_yaml.safe_load(CONFIG)["mcp_servers"]["mail"]["enabled"] is True
    assert perms.check("mcp__mail__send_message", {"to": "ivy"}, path)["action"] == "approve"
    assert perms.check("mcp__mail__list_items", {}, path) is None
    assert ideas._load_yaml_dict(path)["mcp_servers"]["mail"]["tools"]["permissions"]["send_message"] == "needs_approval"


def test_a_failed_read_keeps_the_levels_and_says_so_once(monkeypatch, tmp_path, caplog):
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG)
    assert perms.check("mcp__mail__send_message", {}, path)
    path.write_text("mcp_servers: {mail: [private words")
    with caplog.at_level(logging.WARNING, logger="hermes-hq-push"):
        for _ in range(3):
            assert perms.check("mcp__mail__send_message", {}, path)["action"] == "approve"
    said = [r.getMessage() for r in caplog.records]
    assert len(said) == 1 and "could not be read" in said[0] and "private" not in said[0]
    path.write_text("mcp_servers: {}")
    assert perms.check("mcp__mail__send_message", {}, path) is None


def test_a_reader_that_comes_back_is_used_without_a_change_to_the_file(monkeypatch, tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG)
    with monkeypatch.context() as gone:
        only(gone)
        assert perms.check("mcp__mail__send_message", {}, path) is None
    before = os.stat(path).st_mtime_ns
    assert perms.check("mcp__mail__send_message", {}, path)["action"] == "approve"
    assert os.stat(path).st_mtime_ns == before
