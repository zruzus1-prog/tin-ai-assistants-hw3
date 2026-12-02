#!/usr/bin/env bash
set -eu
case "$0" in
    */*) cd -- "${0%/*}/.." ;;
    *) cd .. ;;
esac
exec "${HW3_PYTHON:-python3}" -X utf8 -m scenario.run_scenario "$@"
