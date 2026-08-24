#!/bin/sh
exec "$(dirname "$0")/.venv/bin/python" -m bookvoice.web.server "$@"
