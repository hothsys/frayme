#!/usr/bin/env bash
# Kept for compatibility: Frayme.app and older docs call this. The launcher is
# server.sh now, per the org convention (hothsys/.github#57).
exec "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/server.sh" "$@"
