#!/usr/bin/env bash
# Check that the Linux runtime can boot the service, edit a world, render a preview, and show
# the world in the player on a virtual display.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
root=$PWD
upbge=${LIGHTWORLD_UPBGE:-$root/.linux-runtime/upbge}
python=$(find "$upbge" -maxdepth 4 -path '*/python/bin/python3.*' -type f | sort | head -n 1)
if [[ -z "$python" ]]; then
    echo "Run scripts/setup-linux.sh first." >&2
    exit 1
fi
scratch=$(mktemp -d "${TMPDIR:-/tmp}/lightworld-smoke.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT

cd -- "$scratch"
SSL_CERT_FILE="$root/blender-mcp/site-packages/certifi/cacert.pem" "$python" -I -B - "$root" <<'PYTHON'
import json
from pathlib import Path
import ssl
import subprocess
import sys
import time

root = Path(sys.argv[1])
state = Path.cwd() / "Session"
events = subprocess.run(
    [sys.executable, "-I", "-B", root / "backend/main.py", "--state", state],
    input=json.dumps({"command": "quit"}) + "\n", text=True, stdout=subprocess.PIPE, timeout=90,
)
if events.returncode:
    print(events.stdout, end="")
    log = state / "build.log"
    if log.is_file():
        print(log.read_text(), file=sys.stderr)
    events.check_returncode()
boot, = (event for event in map(json.loads, events.stdout.splitlines()) if event["event"] == "boot")
world = Path(boot["blend_path"])
assert world.is_file()
assert ssl.create_default_context().cert_store_stats()["x509_ca"] > 0
print("The service created a blank world.")

sys.path.insert(0, str(root))
from bridge.client import BlenderMCP, blender_executable

log = state / "blender-mcp.log"
edited = state / "Edited.blend"
try:
    with BlenderMCP(log) as bridge:
        design = bridge.inspect(world)
        design["title"] = "Package smoke test"
        design["elements"] = [{"id": "crate", "name": "Crate", "position": [0, -10, 0], "parts": [
            {"shape": "box", "size": [1, 1, 1], "position": [0, 0, 0.5]},
        ]}]
        bridge.apply(world, edited, "replace_scene_design", design)
        assert bridge.verify_world(edited)["design"] == design
except Exception:
    if log.is_file():
        print(log.read_text(), file=sys.stderr)
    raise
print("Blender and Blender MCP opened, edited, and verified the world.")

view = {"camera_position": [0, -16, 1.69], "rotation_radians": [1.5708, 0, 0], "view_size": [1280, 800]}
preview = state / "preview.jpg"
render = subprocess.run(
    [blender_executable(), "--background", "--factory-startup", "--disable-autoexec", "--python-exit-code", "1",
     "--python", root / "runtime/render_view.py", "--", edited, preview, json.dumps(view)],
    capture_output=True, text=True, timeout=120,
)
if render.returncode or not preview.is_file():
    print(render.stdout, render.stderr, file=sys.stderr)
    raise SystemExit("Blender could not render a preview without a display.")
data = preview.read_bytes()
assert data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9") and len(data) > 512

probe = "import gpu; gpu.init(); print('LIGHTWORLD_GPU', gpu.platform.renderer_get(), '/', gpu.platform.backend_type_get())"
report = subprocess.run([blender_executable(), "--background", "--factory-startup", "--python-expr", probe],
                        capture_output=True, text=True, timeout=60).stdout
device = next((line.removeprefix("LIGHTWORLD_GPU ") for line in report.splitlines() if line.startswith("LIGHTWORLD_GPU")), "unknown")
print(f"Blender rendered a preview without a display ({device}).")

from web.server import Session

session = Session(Path.cwd() / "Player", Path.cwd() / "Worlds", Path.cwd() / "no-settings.json", (640, 400))
try:
    session.start()
    deadline = time.monotonic() + 120
    while session.phase == "booting" and time.monotonic() < deadline:
        time.sleep(0.2)
    picture, _ = session.capture.after(0, 10)
    if session.phase != "ready" or not picture:
        for name in ("player.log", "display.log", "capture.log"):
            log = session.state / name
            if log.is_file():
                print(log.read_text(errors="replace")[-3000:], file=sys.stderr)
        raise SystemExit(session.fatal or "The player did not show the world on a virtual display.")
    assert picture.startswith(b"\xff\xd8") and picture.endswith(b"\xff\xd9")
finally:
    session.close()
print("The player showed the world on a virtual display, and its picture was captured.")
PYTHON
