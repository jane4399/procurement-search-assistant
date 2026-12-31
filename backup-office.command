#!/bin/zsh
set -eu
cd "${0:A:h}"
export PATH="/usr/local/bin:/opt/homebrew/bin:$PATH"
backend/.venv/bin/python deploy/office.py backup
read 'office_backup_done?Press Enter to close. '
