#!/bin/bash
# Copy a git ref of this repo (default: HEAD, i.e. committed code only) to the
# build directory and prove the copy is identical (file-by-file SHA-256).
# Usage: scripts/lab/sync-to-builder.sh [git-ref]
set -euo pipefail; source "$(dirname "$0")/lab.env"; [ -z "${LAB_ENV:-}" ] || source "${LAB_ENV}"
REF=${1:-HEAD}
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
PATHS=(src scripts profiles examples config docs pyproject.toml)
git -C "$REPO_DIR" archive "$REF" "${PATHS[@]}" | tar -x -C "$TMP"
builder_ssh "sudo mkdir -p $BUILD_SRC && sudo chown -R \$USER:\$USER /opt/opencenter"
( cd "$TMP" && rsync -e "$BUILDER_RSH" -a --checksum "${PATHS[@]}" "$BUILDER:$BUILD_SRC/" )
( cd "$TMP" && find . -type f | sort > files.lst && sed -i.bak '/files.lst/d' files.lst )
L=$(cd "$TMP" && xargs shasum -a 256 < files.lst | awk '{print $1}' | shasum -a 256 | cut -c1-16)
R=$(builder_ssh "cd $BUILD_SRC && xargs sha256sum | awk '{print \$1}' | sha256sum | cut -c1-16" < "$TMP/files.lst")
[ "$L" = "$R" ] || die "builder copy differs from $REF (local $L, builder $R)"
log "builder has $(git -C "$REPO_DIR" rev-parse --short "$REF") ($REF): $(wc -l < "$TMP/files.lst" | tr -d ' ') files verified"
