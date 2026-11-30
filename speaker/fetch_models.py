"""Runs ONCE at image build time (the only time this container has internet).
Downloads each model, refuses it if the SHA-256 does not match models.lock.json, and keeps only the
files we use. At runtime the container sits on an internal network with no internet at all."""
import hashlib
import json
import sys
import tarfile
import urllib.error
import urllib.request
from pathlib import Path

CHUNK = 1 << 20
TIMEOUT = 600       # GitHub release downloads can stall; give each read plenty of time
ATTEMPTS = 5


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def download(url: str, expected_sha: str, target: Path) -> None:
    """Download with resumable retries, then verify the SHA-256 of the whole file."""
    last_error = None
    for attempt in range(1, ATTEMPTS + 1):
        offset = target.stat().st_size if target.exists() else 0
        h = hashlib.sha256()
        if offset:
            with target.open("rb") as f:
                while chunk := f.read(CHUNK):
                    h.update(chunk)
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as r:
                # A correct 206 continues the partial file. Anything else starts over.
                resume = offset and r.status == 206 and r.headers.get("Content-Range", "").startswith(f"bytes {offset}-")
                mode = "ab" if resume else "wb"
                if not resume:
                    h = hashlib.sha256()
                with target.open(mode) as f:
                    while chunk := r.read(CHUNK):
                        h.update(chunk)
                        f.write(chunk)
            if h.hexdigest() != expected_sha:
                target.unlink(missing_ok=True)
                sys.exit(f"CHECKSUM MISMATCH for {url}\n expected {expected_sha}\n got      {h.hexdigest()}")
            return
        except urllib.error.HTTPError as exc:
            if exc.code == 416:       # the partial file is already complete; start fresh
                target.unlink(missing_ok=True)
            last_error = exc
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            last_error = exc
        print(f"download interrupted ({type(last_error).__name__}); retry {attempt}/{ATTEMPTS}", flush=True)
    target.unlink(missing_ok=True)
    sys.exit(f"DOWNLOAD FAILED after {ATTEMPTS} attempts for {url}: {last_error}")


def main(out: str) -> None:
    out_dir, lock = Path(out), json.loads((Path(__file__).parent / "models.lock.json").read_text())
    (out_dir / "whisper").mkdir(parents=True, exist_ok=True)

    sp = lock["speaker"]
    download(sp["url"], sp["sha256"], out_dir / sp["dest"])
    print("speaker model ok")

    w = lock["whisper"]
    tmp = out_dir / "whisper.tar.bz2"
    download(w["url"], w["sha256"], tmp)
    with tarfile.open(tmp, "r:bz2") as tar:
        for member, dest in w["members"].items():
            src = tar.extractfile(member)  # explicit member names only: no path-traversal risk
            if src is None:
                sys.exit(f"missing in archive: {member}")
            (out_dir / dest).write_bytes(src.read())
    tmp.unlink()
    print("whisper model ok")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/models")
