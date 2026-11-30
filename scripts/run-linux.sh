#!/usr/bin/env bash
# Start LightWorld's browser frontend. Arguments are passed to web/server.py (see --help).
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
upbge=${LIGHTWORLD_UPBGE:-$PWD/.linux-runtime/upbge}
python=$(find "$upbge" -maxdepth 4 -path '*/python/bin/python3.*' -type f 2>/dev/null | sort | head -n 1)
if [[ -z "$python" ]]; then
    echo "Run scripts/setup-linux.sh first." >&2
    exit 1
fi
exec "$python" -I -B web/server.py "$@"
