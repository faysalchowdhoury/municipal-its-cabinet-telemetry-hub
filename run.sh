#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")"
task="${1:-run}"

if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv
    .venv/bin/python -m pip install -q -r requirements.txt
fi

case "$task" in
    setup)   .venv/bin/python -m pip install -q -r requirements.txt ;;
    run)     .venv/bin/python -m streamlit run app/dashboard.py ;;
    test)    .venv/bin/python -m pytest -q ;;
    refresh) .venv/bin/python -m src.data_sources ;;
    *)       echo "usage: $0 [setup|run|test|refresh]" >&2; exit 2 ;;
esac
