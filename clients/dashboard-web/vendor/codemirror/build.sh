#!/usr/bin/env bash
# Regenerates codemirror.bundle.js (committed, so Node is NOT needed to run the dashboard).
# Requires Node.js + npm. Versions are pinned in package.json.
set -euo pipefail
cd "$(dirname "$0")"
npm install --no-audit --no-fund
npm run build
rm -rf node_modules package-lock.json
echo "Built $(du -h codemirror.bundle.js | cut -f1) codemirror.bundle.js"
echo "Remember to bump BUNDLE_VERSION in intel/intel-editor.js (cache busting)."
