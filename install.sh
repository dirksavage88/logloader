#!/bin/bash
set -euo pipefail

THIS_DIR="$(dirname "$(realpath "$BASH_SOURCE")")"

# Build
pushd "$THIS_DIR" > /dev/null
make
popd > /dev/null

# Install binary + pymavlink download backend + .bin archive/review server
sudo mkdir -p /opt/ark/bin
sudo cp "$THIS_DIR/build/logloader" /opt/ark/bin/
sudo cp "$THIS_DIR/logloader_download.py" /opt/ark/bin/
sudo cp "$THIS_DIR/logloader_binserver.py" /opt/ark/bin/
sudo chmod +x /opt/ark/bin/logloader_download.py /opt/ark/bin/logloader_binserver.py

# Install default config
sudo mkdir -p /opt/ark/share/logloader
sudo cp "$THIS_DIR/config.toml" /opt/ark/share/logloader/

# Create data directories (logs/ for downloads, bin_store/ for the archive server)
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/ark/logloader"
mkdir -p "$DATA_DIR/logs" "$DATA_DIR/bin_store"
