#!/usr/bin/env bash
# Add app users (or reset passwords) in the app's database: Postgres when
# PNIT_APP_DATABASE_URL is set, otherwise the local SQLite file. Prompts in a loop.
set -e
cd "$(dirname "$0")"

while true; do
  read -r -p "Username or email (blank to quit): " user
  [ -z "$user" ] && break
  ./pnit adduser "$user" || true
done
