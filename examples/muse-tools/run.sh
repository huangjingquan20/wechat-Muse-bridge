#!/usr/bin/env bash
set -euo pipefail
umask 077
source "$(dirname "$0")/env.sh"
case "${1:-}" in
    watch|dispatch)
        # Missing readiness marker means not bound, or intentionally removed.
        [[ -f .venv/.muse-ready ]] || exit 0
        # Keep a shared lease only in flock's parent process. Background
        # workers must not inherit it or an uninstall could never finish.
        exec flock -s -o .venv bash examples/muse-tools/run.sh "_$1" "${@:2}"
        ;;
    _watch|_dispatch)
        [[ -f .venv/.muse-ready ]] || exit 0
        [[ -x .venv/bin/python3 && -s "$ILINK_DATA_DIR/owner.json" &&
           -s "$ILINK_DATA_DIR/session.json" && ! -f "$ILINK_DATA_DIR/bind_state.json" ]] ||
            { echo 'MUSE_NOT_READY: run muse-doctor.sh' >&2; exit 1; }
        if [[ $1 == _watch && ${HATCH_HOOK_DRY_RUN:-0} != 1 ]]; then
            python3 muse_schedule.py ensure >/dev/null || echo SCHEDULER_DEGRADED >&2
        fi
        exec bash "examples/muse-hook/ilink-${1#_}.sh" "${@:2}"
        ;;
    setup|onboard|doctor|repair|uninstall)
        command -v python3.12 >/dev/null || { echo 'NEED:python3.12' >&2; exit 2; }
        exec python3.12 -u examples/muse-tools/manage.py "$@"
        ;;
    *) echo 'usage: run.sh watch|dispatch|setup|onboard|doctor|repair|uninstall' >&2; exit 2 ;;
esac
