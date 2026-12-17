#!/bin/bash
# Double-click to start the Kalshi BTC recorder. Close this window (or Ctrl+C) to stop.
cd "$(dirname "$0")"
( sleep 3; open "http://localhost:8765" ) &
python3 recorder.py "$@"
