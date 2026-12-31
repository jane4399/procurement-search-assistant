#!/bin/zsh
set -eu
cd "${0:A:h}"
export PATH="/usr/local/bin:/opt/homebrew/bin:$PATH"
print 'This starts only the previously configured HOME network entry.'
backend/.venv/bin/python deploy/home.py start --home-network-confirmed
read 'home_start_done?Press Enter to close. '
