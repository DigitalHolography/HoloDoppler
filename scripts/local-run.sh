#!/bin/sh
# Example: export HOLO_INPUT="/data/my recording.holo"
# Then run scripts/local-run.sh preview -p fast
set -eu
: "${HOLO_INPUT:?Set HOLO_INPUT to a recording or directory}"
mode=${1:-preview}
if [ "$#" -gt 0 ]; then shift; fi
exec holodoppler "$mode" "$HOLO_INPUT" "$@"
