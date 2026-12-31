#!/bin/zsh
set -eu
cd "${0:A:h}"
print 'This opens the procurement app only on its configured office LAN address.'
print 'It does not change the firewall, router, or certificate trust.'
read 'office_confirmation?Are you connected to the OFFICE network now? Type OFFICE to continue: '
if [[ "$office_confirmation" != OFFICE ]]; then
  print 'Not started. Existing data is unchanged.'
  exit 0
fi
export PATH="/usr/local/bin:/opt/homebrew/bin:$PATH"
backend/.venv/bin/python deploy/office.py start --office-network-confirmed
read 'office_done?Press Enter to close. '
