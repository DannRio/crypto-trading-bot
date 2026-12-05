#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")/.."
if [ ! -x .venv/bin/python ]; then
  echo 'Create .venv and install requirements first; see README.md.' >&2
  exit 1
fi
exec .venv/bin/python -m kucoin_bot serve --open-browser
