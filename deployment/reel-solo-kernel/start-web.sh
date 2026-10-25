#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
exec ./runtime/atelier-kernel --headless --config ./kernel_boot.json
