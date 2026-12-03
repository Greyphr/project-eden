#!/usr/bin/env bash
# Host-side Eden updater. Eden itself is read-only and has no Docker socket, so it only writes a
# request to /data/update/request.json; run this on the machine that owns the repository.
#
#   ./scripts/update.sh              # install the tag queued from the panel
#   ./scripts/update.sh v1.2.0       # or name a tag explicitly
#   ./scripts/update.sh --check      # show what is available without changing anything
#   ./scripts/update.sh --allow-dirty v1.2.0   # only for local testing
set -euo pipefail

cd "$(dirname "$0")/.."
repo_dir="$(pwd)"
tag=""
allow_dirty=0
check_only=0
for arg in "$@"; do
  case "$arg" in
    --check) check_only=1 ;;
    --allow-dirty) allow_dirty=1 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    -*) echo "Unknown option: $arg" >&2; exit 2 ;;
    *) tag="$arg" ;;
  esac
done

say() { printf '%s\n' "$*"; }
die() { printf 'Update failed: %s\n' "$*" >&2; exit 1; }
write_result() {
  local ok="$1" message="$2"
  local payload
  payload=$(printf '{"ok":%s,"tag":"%s","previous":"%s","current":"%s","at":%s,"message":"%s"}' \
    "$ok" "$tag" "${old_commit:-}" "$(git rev-parse --short HEAD 2>/dev/null || true)" "$(date +%s)" "${message//\"/}")
  printf '%s' "$payload" | docker compose exec -T eden python -c \
    'import pathlib,sys; pathlib.Path("/data/update/result.json").write_text(sys.stdin.read())' 2>/dev/null || true
  docker compose exec -T eden rm -f /data/update/request.json 2>/dev/null || true
}

command -v git >/dev/null || die "git is required."
command -v docker >/dev/null || die "docker is required."

if [ -z "$tag" ]; then
  tag=$(docker compose exec -T eden cat /data/update/request.json 2>/dev/null \
    | sed -n 's/.*"tag"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1 || true)
fi
if [ -z "$tag" ] && [ "$check_only" = "1" ]; then
  git fetch --tags origin
  say "Current: $(git describe --tags --always --dirty 2>/dev/null || git rev-parse --short HEAD)"
  say "Latest tags:"
  git tag --sort=-v:refname | head -n 8
  exit 0
fi
[ -n "$tag" ] || die "No tag queued. Pass a tag, e.g. ./scripts/update.sh v0.2.0"

case "$tag" in
  *[!A-Za-z0-9._-]*) die "Tag may only contain letters, numbers, dot, dash and underscore." ;;
esac
[ "${#tag}" -le 80 ] || die "Tag is too long."

if [ "$allow_dirty" = "0" ] && [ -n "$(git status --porcelain)" ]; then
  die "The working tree has uncommitted changes. Commit/stash them first, or pass --allow-dirty for a test."
fi

old_commit=$(git rev-parse HEAD)
say "Fetching tags from origin..."
git fetch --tags origin

if ! git rev-parse -q --verify "refs/tags/$tag^{commit}" >/dev/null; then
  die "Tag $tag does not exist in this repository."
fi
if [ "$check_only" = "1" ]; then
  say "Current: $(git rev-parse --short "$old_commit")  Latest requested: $tag"
  exit 0
fi

say "Checking out $tag..."
git checkout --detach "$tag"

say "Building eden and panel..."
if ! { docker compose build --build-arg EDEN_VERSION="$tag" eden && docker compose build panel; }; then
  say "Build failed; restoring $old_commit."
  git checkout --detach "$old_commit"
  write_result false "Build failed"
  die "Build failed."
fi

say "Starting containers..."
if ! docker compose up -d --no-build eden panel; then
  say "Start failed; restoring $old_commit."
  git checkout --detach "$old_commit"
  docker compose build eden >/dev/null 2>&1 || true
  docker compose build panel >/dev/null 2>&1 || true
  docker compose up -d --no-build eden panel >/dev/null 2>&1 || true
  write_result false "Start failed"
  die "Start failed."
fi

say "Waiting for Eden to report healthy..."
healthy=0
for _ in $(seq 1 40); do
  if docker compose exec -T eden python -c \
      "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)" >/dev/null 2>&1; then
    healthy=1
    break
  fi
  sleep 3
done

if [ "$healthy" != "1" ]; then
  say "New version did not become healthy; rolling back to $old_commit."
  git checkout --detach "$old_commit"
  docker compose build eden >/dev/null 2>&1 || true
  docker compose build panel >/dev/null 2>&1 || true
  docker compose up -d --no-build eden panel >/dev/null 2>&1 || true
  write_result false "Health check failed; rolled back"
  die "Health check failed. Rolled back to $old_commit."
fi

# Put a normal branch back on top of the release when the previous checkout was main/master.
branch=$(git symbolic-ref --quiet --short HEAD 2>/dev/null || true)
# Re-attach main only when it can fast-forward to the release, so local branches are never rewritten blindly.
for candidate in main master; do
  if git rev-parse -q --verify "refs/heads/$candidate" >/dev/null; then
    if git merge-base --is-ancestor "refs/heads/$candidate" "$tag" 2>/dev/null; then
      git checkout "$candidate" >/dev/null 2>&1 && git merge --ff-only "$tag" >/dev/null 2>&1 || true
    fi
    break
  fi
done

write_result true "Updated to $tag"
say "Eden is healthy on $tag (was ${old_commit:0:7})."
