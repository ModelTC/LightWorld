#!/usr/bin/env bash
# Fetch the Linux runtime for LightWorld: UPBGE and Blender Lab MCP, and check for the
# system programs that put the player's window on a virtual display and send it to the browser.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
root=$PWD

if [[ "$(uname -s)-$(uname -m)" != Linux-x86_64 ]]; then
    echo "Run this setup on an x86_64 Linux machine." >&2
    exit 1
fi

# The weekly build is named 0.53 and is built from the 0.54 line that the macOS app pins.
upbge_release=weekly-build-109
upbge_file=upbge-0.53-alpha-linux-x86_64-2026-11-15.tar.gz
upbge_sha=de0cd0e4133251b3d63e64537480aba9b6314a4d592ccfb14cba9bcd3204d671
mcp_release=v1.0.3
mcp_sha=2cea8d566dde07fbac28a61d698909d69724e853

runtime="$root/.linux-runtime"
upbge="$runtime/upbge"
bridge="$root/blender-mcp"
packages="$bridge/site-packages"
mkdir -p "$runtime"
scratch=$(mktemp -d "$runtime/.setup.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT

verify() {
    printf '%s  %s\n' "$1" "$2" | sha256sum --check --quiet >&2
}

fetch() {
    curl --fail --location --retry 3 --silent --show-error "$1" --output "$2"
}

# The player draws on a virtual display (Xvfb), ffmpeg turns the display into pictures for the
# page, and libXtst passes the page's keys and mouse to the player.
system_packages=()
command -v Xvfb > /dev/null || system_packages+=(xvfb)
command -v ffmpeg > /dev/null || system_packages+=(ffmpeg)
ldconfig -p | grep -q 'libXtst\.so\.6' || system_packages+=(libxtst6)
if (( ${#system_packages[@]} )); then
    install=(apt-get install --yes --no-install-recommends "${system_packages[@]}")
    if [[ $EUID -eq 0 ]] && command -v apt-get > /dev/null; then
        echo "Installing system packages: ${system_packages[*]}…"
        apt-get update --quiet --quiet
        DEBIAN_FRONTEND=noninteractive "${install[@]}" > "$scratch/apt.log" 2>&1 || {
            cat "$scratch/apt.log" >&2
            exit 1
        }
    else
        echo "LightWorld needs these system packages: ${system_packages[*]}" >&2
        echo "Install them, for example with: sudo ${install[*]}" >&2
        exit 1
    fi
fi

if [[ "$(cat "$upbge/.lightworld-release" 2>/dev/null)" != "$upbge_release" ]]; then
    echo "Downloading UPBGE ($upbge_release)…"
    fetch "https://github.com/UPBGE/upbge/releases/download/$upbge_release/$upbge_file" "$scratch/$upbge_file"
    verify "$upbge_sha" "$scratch/$upbge_file"
    echo "Unpacking UPBGE…"
    mkdir "$scratch/unpacked"
    tar -xzf "$scratch/$upbge_file" -C "$scratch/unpacked"
    [[ -x "$scratch/unpacked/build/bin/blender" ]]
    printf '%s\n' "$upbge_release" > "$scratch/unpacked/build/bin/.lightworld-release"
    rm -rf -- "$upbge"
    mv -- "$scratch/unpacked/build/bin" "$upbge"
    rm -rf -- "$scratch/unpacked" "$scratch/$upbge_file"
fi

python=$(find "$upbge" -maxdepth 4 -path '*/python/bin/python3.*' -type f | sort | head -n 1)
if [[ -z "$python" ]]; then
    echo "The UPBGE archive has no bundled Python." >&2
    exit 1
fi

missing=$(ldd "$upbge/blender" "$upbge/blenderplayer" | awk '/not found/ {print $1}' | sort -u)
if [[ -n "$missing" ]]; then
    echo "UPBGE needs these system libraries:" >&2
    echo "$missing" >&2
    echo "Install them with apt-get and run this setup again." >&2
    exit 1
fi

if [[ "$(cat "$bridge/.lightworld-release" 2>/dev/null)" != "$mcp_sha" ]]; then
    echo "Fetching Blender Lab MCP ($mcp_release)…"
    git clone --quiet --depth 1 --branch "$mcp_release" --config advice.detachedHead=false \
        https://projects.blender.org/lab/blender_mcp.git "$scratch/blender-mcp"
    [[ "$(git -C "$scratch/blender-mcp" rev-parse HEAD)" == "$mcp_sha" ]]
    rm -rf -- "$bridge"
    mkdir -p "$packages"
    cp -R "$scratch/blender-mcp/addon/blender_mcp_addon" "$bridge/addon"
    cp -R "$scratch/blender-mcp/mcp/blmcp" "$packages/blmcp"
    license=$(find "$upbge" -name 'GPL-3.0-or-later.txt' -type f | head -n 1)
    if [[ -n "$license" ]]; then install -m 644 "$license" "$bridge/LICENSE"; fi

    echo "Installing the MCP server's Python packages…"
    "$python" -I -B -m pip --isolated install --disable-pip-version-check --quiet --root-user-action=ignore \
        --index-url https://pypi.org/simple --only-binary=:all: --require-hashes --ignore-installed \
        --no-compile --target "$packages" -r scripts/linux-requirements.txt
    rm -rf -- "$packages/bin"
    printf '%s\n' "$mcp_sha" > "$bridge/.lightworld-release"
fi

echo "LightWorld's Linux runtime is ready in $runtime."
