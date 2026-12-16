#!/bin/bash
cd "$(dirname "$(readlink -f "$0")")" || exit 1
PID_FILE=".server.pid"

if [ ! -f "$PID_FILE" ]; then
    echo "YouTube Downloader не запущено."
    exit 0
fi

PID=$(cat "$PID_FILE")
if kill -0 "$PID" 2>/dev/null; then
    kill "$PID"
    for i in $(seq 1 20); do
        kill -0 "$PID" 2>/dev/null || break
        sleep 0.2
    done
    if kill -0 "$PID" 2>/dev/null; then
        kill -9 "$PID" 2>/dev/null
    fi
    echo "YouTube Downloader зупинено."
else
    echo "Процес уже не працює."
fi
rm -f "$PID_FILE"
