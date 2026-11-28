"""Runs ONCE at image build time (the only time this container has internet).
Downloads each model, refuses it if the SHA-256 does not match models.lock.json, and keeps only the
files we use. At runtime the container sits on an internal network with no internet at all."""
import hashlib
import json
import sys
import tarfile
import urllib.request
from pathlib import Path


def download(url: str, expected_sha: str, target: Path) -> None:
    h = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=120) as r, open(target, "wb") as f:
        while chunk := r.read(1 << 20):
            h.update(chunk)
            f.write(chunk)
    if h.hexdigest() != expected_sha:
        target.unlink(missing_ok=True)
        sys.exit(f"CHECKSUM MISMATCH for {url}\n expected {expected_sha}\n got      {h.hexdigest()}")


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
