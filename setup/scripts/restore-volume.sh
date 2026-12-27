#!/usr/bin/env bash
# Restore a johnny-five volume from a tar.gz snapshot.
#
# DESTRUCTIVE: wipes the existing volume contents. Asks for confirmation
# unless run with -y.
#
# Usage:
#   ./restore-volume.sh /path/to/j5-volume-YYYYMMDD-HHMMSS.tar.gz
#   ./restore-volume.sh -y /path/to/snapshot.tar.gz   # skip confirmation
#
# Process:
#   1. Read the whole tarball once; stop here if that fails
#   2. Stop the johnny-five container if running
#   3. Wipe existing volume contents
#   4. Extract the tarball into the volume
#   5. Restart the container

set -euo pipefail

# Git Bash would hand docker a Windows path instead of the container's /data.
export MSYS_NO_PATHCONV=1

YES=0
if [ "${1:-}" = "-y" ]; then
    YES=1
    shift
fi

if [ $# -ne 1 ]; then
    echo "Usage: $0 [-y] <snapshot.tar.gz>" >&2
    exit 2
fi

SNAPSHOT="$1"
VOLUME_NAME="${JOHNNY_FIVE_VOLUME:-johnny-five-data}"
CONTAINER_NAME="${JOHNNY_FIVE_CONTAINER:-johnny-five}"

# Sanity checks
if ! command -v docker >/dev/null 2>&1; then
    echo "ERROR: docker not found in PATH" >&2
    exit 1
fi

if [ ! -f "$SNAPSHOT" ]; then
    echo "ERROR: snapshot file not found: $SNAPSHOT" >&2
    exit 1
fi

echo "About to restore from: $SNAPSHOT"
echo "Target volume: $VOLUME_NAME"
echo "This will WIPE the current contents of '$VOLUME_NAME'."
echo

if [ $YES -eq 0 ]; then
    printf "Continue? (type 'yes' to proceed): "
    read -r CONFIRM
    if [ "$CONFIRM" != "yes" ]; then
        echo "Aborted."
        exit 0
    fi
fi

# After the question, which can wait for a long time.
if ! docker run --rm -i alpine tar tzf - < "$SNAPSHOT" >/dev/null; then
    echo "ERROR: cannot read the snapshot, so nothing was changed: $SNAPSHOT" >&2
    exit 1
fi

if ! docker volume inspect "$VOLUME_NAME" >/dev/null 2>&1; then
    echo "Volume '$VOLUME_NAME' does not exist; creating it."
    docker volume create "$VOLUME_NAME"
fi

# Stop the container if running
RUNNING="$(docker ps --format '{{.Names}}')"
if [[ $'\n'"$RUNNING"$'\n' == *$'\n'"$CONTAINER_NAME"$'\n'* ]]; then
    echo "Stopping container '$CONTAINER_NAME'..."
    docker stop "$CONTAINER_NAME" >/dev/null
    RESTART_AFTER=1
else
    RESTART_AFTER=0
fi

# Wipe + extract in a one-shot busybox container
echo "Wiping existing volume contents..."
docker run --rm \
    -v "$VOLUME_NAME":/data \
    alpine \
    sh -c 'rm -rf /data/* /data/.[!.]* /data/..?* 2>/dev/null || true'

echo "Extracting snapshot..."
docker run --rm -i \
    -v "$VOLUME_NAME":/data \
    alpine \
    tar xzf - -C /data < "$SNAPSHOT"

if [ $RESTART_AFTER -eq 1 ]; then
    echo "Starting container '$CONTAINER_NAME'..."
    docker start "$CONTAINER_NAME" >/dev/null
fi

echo
echo "Restore complete. Verify with:"
echo "  docker exec $CONTAINER_NAME python -c \"import asyncio; from claude_memory.mcp.tools import tool_memory_stats; print(asyncio.run(tool_memory_stats()))\""
