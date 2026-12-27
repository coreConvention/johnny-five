#!/usr/bin/env bash
# Snapshot the johnny-five Docker volume to a tar.gz file.
# Safe while the server runs: its container copies the database (volume-snapshot.py).
#
# Usage:
#   ./backup-volume.sh                   # writes to ./j5-backups/
#   ./backup-volume.sh /custom/path      # writes to /custom/path
#
# The output filename includes a UTC timestamp, e.g.
#   j5-volume-20260428-103045.tar.gz
# Only the user who runs this can read it: it holds every memory's text.

set -euo pipefail
umask 077

# Git Bash would hand docker a Windows path instead of the container's /data.
export MSYS_NO_PATHCONV=1

DEFAULT_DIR="./j5-backups"
TARGET_DIR="${1:-$DEFAULT_DIR}"
VOLUME_NAME="${JOHNNY_FIVE_VOLUME:-johnny-five-data}"
CONTAINER_NAME="${JOHNNY_FIVE_CONTAINER:-johnny-five}"
TIMESTAMP="$(date -u +%Y%m%d-%H%M%S)"
FILENAME="j5-volume-${TIMESTAMP}.tar.gz"

# Sanity checks
if ! command -v docker >/dev/null 2>&1; then
    echo "ERROR: docker not found in PATH" >&2
    exit 1
fi

if ! docker volume inspect "$VOLUME_NAME" >/dev/null 2>&1; then
    echo "ERROR: docker volume '$VOLUME_NAME' does not exist" >&2
    echo "       (set JOHNNY_FIVE_VOLUME if your volume has a different name)" >&2
    exit 1
fi

mkdir -p "$TARGET_DIR"
TARGET_DIR_ABS="$(cd "$TARGET_DIR" && pwd)"

SNAPSHOT="$TARGET_DIR_ABS/$FILENAME"
echo "Snapshotting volume '$VOLUME_NAME' → $SNAPSHOT"

RUNNING="$(docker ps --filter "volume=$VOLUME_NAME" --format '{{.Names}}')"

# This shell makes the file. A container would make it root's and readable by all.
# It gets its name when it is complete: part of a snapshot must not look like one.
PARTIAL="$(mktemp "$TARGET_DIR_ABS/.j5-partial-XXXXXX")"
trap 'rm -f "$PARTIAL"' EXIT
if [[ $'\n'"$RUNNING"$'\n' == *$'\n'"$CONTAINER_NAME"$'\n'* ]]; then
    docker exec -i "$CONTAINER_NAME" python - /data < "$(dirname "$0")/volume-snapshot.py" > "$PARTIAL"
else
    # Nothing writes to the database now, so tar cannot read half of a change.
    docker run --rm \
        -v "$VOLUME_NAME":/data:ro \
        alpine \
        tar czf - -C /data . > "$PARTIAL"
fi
# -n: another backup in the same second has the same name, and it stays.
mv -n "$PARTIAL" "$SNAPSHOT" || true
if [ -e "$PARTIAL" ]; then
    echo "ERROR: could not save the snapshot as $SNAPSHOT. Is there one with that name?" >&2
    exit 1
fi

SIZE_HUMAN="$(du -h "$SNAPSHOT" | cut -f1)"
echo "Backup written: $SNAPSHOT ($SIZE_HUMAN)"

# Print restore hint
cat <<EOF

To restore this snapshot later:
  ./setup/scripts/restore-volume.sh "$SNAPSHOT"
EOF
