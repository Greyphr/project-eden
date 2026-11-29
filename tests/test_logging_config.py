"""API logging goes to the container log in one line, at the level chosen by LOG_LEVEL."""
import logging

from eden.api import configure_logging


def _capture(monkeypatch, value):
    root = logging.getLogger()
    old_handlers, old_level = root.handlers[:], root.level
    try:
        root.handlers.clear()
        if value is None:
            monkeypatch.delenv("LOG_LEVEL", raising=False)
        else:
            monkeypatch.setenv("LOG_LEVEL", value)
        configure_logging()
        return root.level, [h.formatter._fmt for h in root.handlers]
    finally:
        root.handlers = old_handlers
        root.setLevel(old_level)


def test_logging_defaults_to_info_with_a_single_line_format(monkeypatch):
    level, formats = _capture(monkeypatch, None)
    assert level == logging.INFO
    assert formats == ["%(asctime)s %(levelname)s %(name)s %(message)s"]


def test_logging_honours_log_level_and_ignores_invalid_values(monkeypatch):
    assert _capture(monkeypatch, " debug ")[0] == logging.DEBUG
    assert _capture(monkeypatch, "not-a-level")[0] == logging.INFO
