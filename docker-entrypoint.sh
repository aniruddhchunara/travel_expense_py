#!/bin/sh
set -e

mkdir -p /app/data /app/uploads

if [ "$(id -u)" = "0" ]; then
    chown -R appuser:appgroup /app/data /app/uploads
    exec runuser -u appuser -- "$@"
fi

exec "$@"
