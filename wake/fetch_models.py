"""Runs ONCE at image build time (the only time this container has internet).
Downloads each openWakeWord model, refuses it if the SHA-256 or size does not match
models.lock.json, and keeps only the files we use. The running container has no internet."""
import hashlib
import json
import sys
import time
import urllib.request
from pathlib import Path


def download(entry: dict, out_dir: Path) -> None:
    target = out_dir / entry["dest"]
    for attempt in range(3):
        digest, size = hashlib.sha256(), 0
        try:
            with urllib.request.urlopen(entry["url"], timeout=120) as response, open(target, "wb") as f:
                while chunk := response.read(1 << 20):
                    digest.update(chunk)
                    size += len(chunk)
                    f.write(chunk)
            break
        except Exception:
            target.unlink(missing_ok=True)
            if attempt == 2:
                raise
            time.sleep(2)
    if digest.hexdigest() != entry["sha256"] or size != entry["bytes"]:
        target.unlink(missing_ok=True)
        sys.exit(f"CHECKSUM MISMATCH for {entry['url']}\n"
                 f" expected {entry['sha256']} ({entry['bytes']} bytes)\n"
                 f" got      {digest.hexdigest()} ({size} bytes)")


def main(out: str) -> None:
    out_dir = Path(out)
    out_dir.mkdir(parents=True, exist_ok=True)
    lock = json.loads((Path(__file__).parent / "models.lock.json").read_text(encoding="utf-8"))
    for name, entry in lock.items():
        download(entry, out_dir)
        print(f"{name} model ok")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/models")
