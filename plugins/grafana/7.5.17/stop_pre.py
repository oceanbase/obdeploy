# coding: utf-8
# Copyright (c) 2025 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import absolute_import, division, print_function

import os
import shlex


STOP_GRAFANA = r'''
pidfile=$1
if [[ ! -e "$pidfile" ]]; then
    exit 0
fi
pid=$(cat -- "$pidfile") || exit 1
if ! [[ $pid =~ ^[1-9][0-9]{0,9}$ && $pid != 1 ]]; then
    echo "Invalid Grafana PID in $pidfile" >&2
    exit 1
fi

process_identity() {
    local stat fields
    { IFS= read -r stat < "/proc/$1/stat"; } 2>/dev/null || return 1
    # Strip pid and comm before parsing. comm may contain spaces and parentheses.
    read -r -a fields <<< "${stat##*) }"
    [[ -n ${fields[19]} ]] || return 1
    printf '%s %s %s\n' "${fields[19]}" "${fields[3]}" "${fields[0]}"
}

identity=$(process_identity "$pid") || {
    if [[ -d /proc/$pid ]]; then
        echo "Cannot read Grafana process identity for PID $pid" >&2
        exit 1
    fi
    rm -f -- "$pidfile"
    exit $?
}
read -r start_time process_session _ <<< "$identity"

# The PID file may outlive the Grafana process and its PID may be reused.
grep -Fzxq -- "--pidfile=$pidfile" "/proc/$pid/cmdline"
case $? in
    0) ;;
    1) rm -f -- "$pidfile"; exit $? ;;
    *) [[ ! -d /proc/$pid ]] || exit 1 ;;
esac

# Newly started instances lead their own session. For older deployments,
# only follow the process tree rooted at the PID recorded by the instance.
session=0
if [[ $process_session == "$pid" ]]; then
    session=$pid
fi

declare -A start_times=([$pid]=$start_time)
tracked=("$pid")

is_running() {
    local current current_start current_session current_state
    current=$(process_identity "$1") || return 1
    read -r current_start current_session current_state <<< "$current"
    [[ $current_start == "${start_times[$1]}" && $current_state != Z && $current_state != X ]]
}

remember_descendants() {
    local root descendants child child_start
    local roots=()
    for root in "${tracked[@]}"; do
        roots+=("$root:${start_times[$root]}")
    done
    # Capture parent, session and start time from the same /proc record before
    # following links. Keep identities of children that later lose their parent.
    descendants=$(printf '%s\n' /proc/[0-9]*/stat |
        awk -v roots="${roots[*]}" -v session="$session" -v leader_start="$start_time" '
        function walk(parent, nodes, n, i, child) {
            n = split(children[parent], nodes)
            for (i = 1; i <= n; i++) {
                child = nodes[i]
                if (seen[child]++) continue
                print child, starts[child]
                walk(child)
            }
        }
        BEGIN {
            while ((getline file) > 0) {
                result = getline row < file
                close(file)
                if (result <= 0) continue
                split(file, path, "/")
                pid = path[3]
                sub(/^.*\) /, "", row)
                split(row, fields)
                if (!fields[20]) continue
                starts[pid] = fields[20]
                if (fields[1] == "Z" || fields[1] == "X") continue
                if (session && fields[4] == session) members[pid] = fields[20]
                children[fields[2]] = children[fields[2]] " " pid
            }
            if (session) {
                if (session in starts && starts[session] != leader_start) exit
                for (pid in members) print pid, members[pid]
                exit
            }
            n = split(roots, parents)
            for (i = 1; i <= n; i++) {
                split(parents[i], root, ":")
                if (starts[root[1]] == root[2]) walk(root[1])
            }
            exit
        }') || return 1
    while read -r child child_start; do
        if [[ -n $child && -z ${start_times[$child]} ]]; then
            start_times[$child]=$child_start
            tracked+=("$child")
        fi
    done <<< "$descendants"
}

kill_remaining() {
    local i process
    for (( i=${#tracked[@]}-1; i>=0; i-- )); do
        process=${tracked[i]}
        if is_running "$process"; then
            kill -KILL "$process" || ! is_running "$process" || return 1
        fi
    done
}

wait_for_exit() {
    local seconds=$1 force=$2 process previous_count confirm_empty=0
    while true; do
        previous_count=${#tracked[@]}
        remember_descendants || exit 1
        if (( ${#tracked[@]} != previous_count )); then
            confirm_empty=0
        fi
        if [[ $force == yes ]]; then
            kill_remaining || exit 1
        fi
        for process in "${tracked[@]}"; do
            if is_running "$process"; then
                (( seconds-- )) || return 1
                confirm_empty=0
                sleep 1
                continue 2
            fi
        done
        # The process can fork after the scan and exit before is_running.
        if (( session == 0 || confirm_empty )); then
            return 0
        fi
        confirm_empty=1
    done
}

# Let Grafana run its plugin shutdown first. Keep the original descendants
# even if the main process exits and they are reparented.
remember_descendants || exit 1
if is_running "$pid"; then
    kill -TERM "$pid" || ! is_running "$pid" || exit 1
fi
if ! wait_for_exit 10 && ! wait_for_exit 3 yes; then
    echo "Grafana or its plugin processes are still running (main PID $pid)" >&2
    exit 1
fi
rm -f -- "$pidfile"
'''


def stop_grafana(client, home_path):
    pidfile = os.path.join(home_path, 'run/grafana.pid')
    return client.execute_command(
        'bash -c %s -- %s' % (shlex.quote(STOP_GRAFANA), shlex.quote(pidfile)), timeout=30,
    )


def stop_pre(plugin_context, *args, **kwargs):
    plugin_context.set_variable('stop_server', stop_grafana)

    return plugin_context.return_true()
