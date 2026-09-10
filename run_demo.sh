#!/usr/bin/env sh
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$script_dir"

python_is_supported() {
  "$1" -c 'import sys; raise SystemExit(0 if (3, 11) <= sys.version_info[:2] < (3, 13) else 1)' \
    >/dev/null 2>&1
}

if [ -x ".venv/bin/python" ] && ! python_is_supported ".venv/bin/python"; then
  echo "Existing .venv is not compatible with Python 3.11-3.12. Recreating it." >&2
  rm -rf -- ".venv"
fi

if [ ! -x ".venv/bin/python" ]; then
  python_cmd=
  for candidate in python3.12 python3.11 python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 && python_is_supported "$candidate"; then
      python_cmd=$candidate
      break
    fi
  done
  if [ -z "$python_cmd" ]; then
    echo "Python 3.11 or 3.12 was not found. Install a supported version and retry." >&2
    exit 1
  fi
  "$python_cmd" -m venv .venv
fi

. .venv/bin/activate
python -c 'import sys; raise SystemExit(0 if (3, 11) <= sys.version_info[:2] < (3, 13) else 1)' || {
  echo "Python 3.11-3.12 is required." >&2
  exit 1
}
python -m pip install --only-binary=:all: --require-hashes -r requirements.txt --disable-pip-version-check --progress-bar off
KB_DB_PATH="$PWD/demo_kb.db"
export KB_DB_PATH
python tools/build_sample_db.py --output "$KB_DB_PATH"
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
