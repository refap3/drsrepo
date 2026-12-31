#!/bin/sh
cd "$(dirname "$0")" || exit 1
for p in python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  if "$p" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then exec "$p" drs_downloader.py "$@"; fi
done
echo "Python 3.9 or newer was not found. Install it with: brew install python"
echo "Press Return to close."; read -r _
