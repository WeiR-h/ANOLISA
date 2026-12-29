#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run one reviewed MySQL dump in the directory checked during preflight.
set -euo pipefail

tmp=""
dump_pid=""
defaults_flag=""
mode=""
db=""
output=""

usage() {
    echo 'Usage: mysql_dump.sh [--defaults-extra-file=PATH] gtid|filepos DATABASE' >&2
    exit 2
}

stop_active_dump() {
    if [ -n "$dump_pid" ]; then
        local attempt
        # A wrapper can exit on TERM while a child still holds the dump
        # open. Give the entire job a grace period before reaping its leader.
        kill -TERM -- "-$dump_pid" 2>/dev/null || true
        for ((attempt = 0; attempt < 20; attempt++)); do
            kill -0 -- "-$dump_pid" 2>/dev/null || break
            sleep 0.05
        done
        if kill -0 -- "-$dump_pid" 2>/dev/null; then
            kill -KILL -- "-$dump_pid" 2>/dev/null || true
        fi
        wait "$dump_pid" 2>/dev/null || true
        dump_pid=""
    fi
}

handle_signal() {
    local rc=$1
    trap '' HUP INT TERM
    exit "$rc"
}

cleanup() {
    local rc=$?
    trap - EXIT
    trap '' HUP INT TERM
    set +e
    stop_active_dump
    if [ -n "$tmp" ]; then
        rm -f -- "$tmp"
        tmp=""
    fi
    exit "$rc"
}

parse_args() {
    if [[ ${1:-} == --defaults-extra-file=?* ]]; then
        defaults_flag="$1"
        shift
    fi
    (( $# == 2 )) || usage
    case "$1" in
        gtid)    mode=gtid ;;
        filepos) mode=filepos ;;
        *) usage ;;
    esac
    db="$2"
    [[ -n $db && $db != */* && $db != *[[:cntrl:]]* ]] || usage
}

build_dump_args() {
    # Never expand an array that may be empty under set -u: bash 4.3 and
    # older abort when the defaults array has no element.
    if [ -n "$defaults_flag" ]; then
        dump_args=("$defaults_flag" --single-transaction)
    else
        dump_args=(--single-transaction)
    fi
    case "$mode" in
        gtid)    dump_args+=(--set-gtid-purged=ON) ;;
        filepos) dump_args+=(--source-data=2 --set-gtid-purged=OFF) ;;
    esac
    dump_args+=(--routines --triggers --events --comments --dump-date -- "$db")
}

verify_footer() {
    if ! tail -n 1 -- "$tmp" | grep -q '^-- Dump completed on '; then
        echo 'mysql_dump: missing completion footer' >&2
        exit 1
    fi
}

publish_dump() {
    local destination=$1
    # Publish on the same filesystem without replacing an existing backup.
    ln -T -- "$tmp" "$destination"
    printf '%s\n' "$destination"
}

parse_args "$@"

umask 077
trap cleanup EXIT
trap 'handle_signal 129' HUP
trap 'handle_signal 130' INT
trap 'handle_signal 143' TERM

day=$(date +%F)
tmp=$(mktemp -- './.mysqldump.XXXXXXXX')
output="./dump_${day}_${db}_${mode}_${tmp##*.}.sql"

build_dump_args

# Enable Bash job control just for launch so the dump has its own
# process group. Keep the non-interactive stdin of a background job.
set -m
mysqldump "${dump_args[@]}" </dev/null > "$tmp" &
dump_pid=$!
set +m
dump_rc=0
wait "$dump_pid" || dump_rc=$?
dump_pid=""
if [ "$dump_rc" -ne 0 ]; then
    exit "$dump_rc"
fi

verify_footer
publish_dump "$output"
