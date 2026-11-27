#!/bin/sh
# (Re)starts the app with the secrets from .env (written by the Jenkins deploy, mode 600).
# Used by the Jenkins deploy and by Monit's start program, so the app comes back after a container restart.
cd "$(dirname "$0")" || exit 1
. ./.env || exit 1

if [ -f app.pid ] && ps -p "$(cat app.pid)" -o args= 2>/dev/null | grep -q server.py; then
  kill "$(cat app.pid)"
  sleep 1
fi

nohup python3 -u server.py >> app.log 2>&1 &
echo $! > app.pid
