"""Build-time speaker model downloads survive interrupted GitHub transfers."""
import hashlib
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
_spec = importlib.util.spec_from_file_location("speaker_fetch_models", ROOT / "speaker" / "fetch_models.py")
fetch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fetch)


class Response:
    def __init__(self, data, status=200, content_range=None, fail_at=None):
        self.data, self.status, self.pos, self.fail_at = data, status, 0, fail_at
        self.headers = {"Content-Range": content_range} if content_range else {}

    def read(self, amt):
        if self.fail_at is not None and self.pos >= self.fail_at:
            raise TimeoutError("transfer stalled")
        end = min(self.pos + amt, len(self.data), self.fail_at or len(self.data))
        chunk = self.data[self.pos:end]
        self.pos = end
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def test_download_resumes_after_an_interruption(monkeypatch, tmp_path):
    data = b"model bytes " * 256
    ranges = []

    def urlopen(request, timeout):
        ranges.append(request.get_header("Range"))
        if len(ranges) == 1:
            return Response(data, fail_at=64)
        return Response(data[64:], status=206,
                        content_range=f"bytes 64-{len(data) - 1}/{len(data)}")

    monkeypatch.setattr(fetch.urllib.request, "urlopen", urlopen)
    target = tmp_path / "model.bin"
    fetch.download("https://example.test/model", hashlib.sha256(data).hexdigest(), target)
    assert target.read_bytes() == data
    assert ranges == [None, "bytes=64-"]


def test_download_rejects_a_corrupt_file(monkeypatch, tmp_path):
    monkeypatch.setattr(fetch.urllib.request, "urlopen",
                        lambda request, timeout: Response(b"model"))
    target = tmp_path / "model.bin"
    with pytest.raises(SystemExit):
        fetch.download("https://example.test/model", "0" * 64, target)
    assert not target.exists()
