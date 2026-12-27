#!/usr/bin/env bash
# Source this file in the worker and main chat. The persisted file contains
# two paths, never shell code, credentials or a login QR identifier.
export ILINK_ROOT
ILINK_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P) || return 1
if [[ -f "$ILINK_ROOT/.venv/.muse-paths" ]]; then
    {
        IFS= read -r _muse_data && IFS= read -r _muse_state
    } < "$ILINK_ROOT/.venv/.muse-paths" || return 1
    if [[ ${ILINK_DATA_DIR:-$_muse_data} != "$_muse_data" ||
          ${ILINK_HOOK_STATE_DIR:-${ILINK_HOOK_STATE:-$_muse_state}} != "$_muse_state" ]]; then
        echo 'MUSE_PATH_CONFLICT: use a separate checkout for another deployment' >&2
        return 1
    fi
    ILINK_DATA_DIR=$_muse_data
    ILINK_HOOK_STATE_DIR=$_muse_state
    unset _muse_data _muse_state
elif [[ -z ${ILINK_DATA_DIR:-} && ( -f "$ILINK_ROOT/data/session.json" || -f "$ILINK_ROOT/data/owner.json" ) ]]; then
    if [[ -f "$HOME/wechat-ilink-data/session.json" || -f "$HOME/wechat-ilink-data/owner.json" ]]; then
        echo 'MUSE_PATH_AMBIGUOUS: set ILINK_DATA_DIR to the existing deployment' >&2
        return 1
    fi
    ILINK_DATA_DIR=$ILINK_ROOT/data
fi
export ILINK_DATA_DIR=${ILINK_DATA_DIR:-$HOME/wechat-ilink-data}
export ILINK_HOOK_STATE_DIR=${ILINK_HOOK_STATE_DIR:-${ILINK_HOOK_STATE:-$HOME/hooks/state}}
export ILINK_BRIDGE_DIR="$ILINK_DATA_DIR" ILINK_CLIENT="$ILINK_ROOT/ilink.py"
# Only an existing hybrid installation should restore a systemd unit.
if [[ ! -f ${ILINK_DAEMON_UNIT_PATH:-/etc/systemd/system/ilink-daemon.service} &&
      ! -f ${ILINK_DAEMON_UNIT_SRC:-$ILINK_DATA_DIR/ilink-daemon.service} ]]; then
    export ILINK_KEEPER_SYSTEMD=${ILINK_KEEPER_SYSTEMD:-0}
fi
for _muse_path in "$ILINK_DATA_DIR" "$ILINK_HOOK_STATE_DIR"; do
    if [[ $_muse_path != /* || $_muse_path == / || $_muse_path == *$'\n'* ]]; then
        echo 'MUSE_PATH_INVALID: persistent absolute directories required' >&2
        return 1
    fi
done
unset _muse_path
if [[ $PATH != "$ILINK_ROOT/.venv/bin:"* ]]; then
    export PATH="$ILINK_ROOT/.venv/bin:$PATH"
fi
cd -- "$ILINK_ROOT" || return 1
