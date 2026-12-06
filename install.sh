#!/usr/bin/env bash
# Install the vphone <-> Argent bridge scripts into ~/.local/bin.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bindir="${BINDIR:-$HOME/.local/bin}"

mkdir -p "$bindir"
install -m 0755 "$here/argent-vphone-bridge.py" "$bindir/argent-vphone-bridge"
install -m 0755 "$here/argent-vphone-xcrun-shim.py" "$bindir/argent-vphone-xcrun-shim.py"

cat <<EOF
Installed:
  $bindir/argent-vphone-bridge
  $bindir/argent-vphone-xcrun-shim.py

Next:
  1. vphone-launchpad-cli status          # machine must be running
  2. BRIDGE_LIVE=1 $bindir/argent-vphone-bridge \\
       --machine <name> --native-devtools --install-shim --restart-server &
  3. argent providers check               # expect: conformant
  4. argent run list-devices              # expect: ext:vphone-<machine>:<uuid>

Drop BRIDGE_LIVE=1 for a dry run that only logs the input it would send.
Use --argent-home if your provider directory is not ~/.argent.
EOF
