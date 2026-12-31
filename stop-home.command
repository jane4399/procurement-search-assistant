#!/bin/zsh
set -eu
cd "${0:A:h}"
export PATH="/usr/local/bin:/opt/homebrew/bin:$PATH"
backend/.venv/bin/python deploy/home.py stop
read 'home_stop_done?Press Enter to close. '
