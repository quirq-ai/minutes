#!/bin/bash
cd "$(dirname "$0")" || exit 1
python=.venv-unix/bin/python

if [ ! -x "$python" ]; then
  found=
  # The speech packages lag behind the newest Python, so versions they support come first.
  for p in python3.13 python3.12 python3.14 python3.11 python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    if "$p" -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; then found=$p; break; fi
  done
  if [ -z "$found" ]; then
    echo "Minutes needs Python 3.11 to 3.14."
    echo "Install it from https://www.python.org/downloads/ and open Minutes again."
    read -r -p "Press Return to close."
    exit 1
  fi
  echo "Setting up Minutes. This happens once and takes about a minute."
  "$found" -m venv .venv-unix
fi
"$python" -c 'import av, numpy, starlette, uvicorn' >/dev/null 2>&1 ||
  "$python" -m pip install --quiet --disable-pip-version-check --timeout 60 -r requirements.txt
if ! "$python" -c 'import sys, importlib.util as u; sys.exit(u.find_spec("faster_whisper") is None)' >/dev/null 2>&1; then
  echo "Adding transcripts. This happens once and can take a few minutes."
  "$python" -m pip install --quiet --disable-pip-version-check --timeout 60 -r requirements-transcripts.txt ||
    echo "Transcripts could not be added, so Minutes will try again next time. Recording works without them."
fi

"$python" -m minutes "$@" && exit 0
echo
echo "Minutes has stopped. If that was unexpected, the message above says why."
read -r -p "Press Return to close."
exit 1
