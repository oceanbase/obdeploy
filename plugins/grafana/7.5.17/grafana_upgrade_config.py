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

import os
import re
from configparser import ConfigParser, Error
from shlex import quote
from tempfile import TemporaryDirectory

from tool import confirm_port


DATABASE_ENV_VARS = ('GF_PATHS_DATA', 'GF_DATABASE_TYPE', 'GF_DATABASE_PATH', 'GF_DATABASE_URL',
                     'GF_SECURITY_SECRET_KEY')
ALERT_UPGRADE_ENV_VARS = (
    'GF_ALERTING_ENABLED', 'GF_ALERTING_EXECUTE_ALERTS', 'GF_UNIFIED_ALERTING_EXECUTE_ALERTS',
    'GF_SERVER_HTTP_ADDR', 'GF_SERVER_HTTP_PORT', 'GF_SERVER_PROTOCOL', 'GF_SERVER_SERVE_FROM_SUB_PATH',
    'GF_SERVER_ROOT_URL',
)
DURATION_UNITS = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400, 'w': 604800}


def duration_seconds(value):
    if value == 'now':
        return 0
    value = value[4:] if value.startswith('now-') else value
    units = re.findall(r'([0-9]+)([smhdw])', value)
    if not units or ''.join(amount + unit for amount, unit in units) != value:
        raise ValueError('unsupported Grafana duration')
    return sum(int(amount) * DURATION_UNITS[unit] for amount, unit in units)


def read_ini(client, remote):
    with TemporaryDirectory() as directory:
        local_ini = os.path.join(directory, 'grafana.ini')
        if not client.get_file(local_ini, remote):
            raise RuntimeError('could not read the installed Grafana configuration')
        config = ConfigParser(interpolation=None, strict=False)
        try:
            with open(local_ini) as stream:
                # Grafana defaults allow global options before the first INI section.
                config.read_string('[DEFAULT]\n' + stream.read())
        except Error:
            raise RuntimeError('could not parse the installed Grafana configuration') from None
        return config


def validate_server(client, home):
    if not client.execute_command('command -v sqlite3'):
        raise RuntimeError('sqlite3 is required to validate legacy alert migration')
    config = read_ini(client, os.path.join(home, 'conf/obd-grafana.ini'))
    if not config.getboolean('unified_alerting', 'enabled', fallback=True):
        raise RuntimeError('enable unified alerting in the Grafana configuration before upgrading')
    data = config.get('paths', 'data', fallback='data')
    if (os.path.normpath(os.path.join(home, data)) != os.path.normpath(os.path.join(home, 'data'))
            or config.get('database', 'type', fallback='sqlite3') != 'sqlite3'
            or config.get('database', 'path', fallback='grafana.db') != 'grafana.db'
            or config.get('database', 'url', fallback='')):
        raise RuntimeError('this Grafana upgrade requires the default SQLite database (data/grafana.db)')

    check_environment(client, home, DATABASE_ENV_VARS)
    database = quote(os.path.join(home, 'data/grafana.db'))
    if not client.execute_command('test -f {0} && test ! -L {0}'.format(database)):
        raise RuntimeError('could not verify the default Grafana SQLite database')
    return config


def check_environment(client, home, keys):
    # Check only the names of settings in the running process, without reading
    # their values into OBD. A database override can point at a different store.
    command = r"""
for file in /proc/[0-9]*/cmdline; do
    if [ "$file" = "/proc/$$/cmdline" ]; then continue; fi
    if grep -Fzxq -- "$1" "$file" 2>/dev/null; then
        grep -Ezq "$2" "${file%/cmdline}/environ" 2>/dev/null
        if [ "$?" != 1 ]; then exit 1; fi
    fi
done
"""
    pid_arg = '--pidfile=' + os.path.join(home, 'run/grafana.pid')
    overrides = '^({})='.format('|'.join(keys))
    if not client.execute_command('bash -c {} -- {} {}'.format(quote(command), quote(pid_arg), quote(overrides))):
        raise RuntimeError('could not verify Grafana settings or found a protected database/key environment override')


def instance_pid(client, home):
    pidfile = os.path.join(home, 'run/grafana.pid')
    result = client.execute_command('cat -- {}'.format(quote(pidfile)))
    if not result:
        return False
    pid = result.stdout.strip()
    if not (pid.isascii() and pid.isdecimal()):
        return False
    command = 'grep -Fzxq -- {} /proc/{}/cmdline'.format(quote('--pidfile=' + pidfile), pid)
    return pid if client.execute_command(command) else None


def owns_http_port(client, home, port):
    pid = instance_pid(client, home)
    return bool(pid and confirm_port(client, pid, port))


def owns_http_address(client, home, address, port):
    pid = instance_pid(client, home)
    if not pid:
        return False
    # Linux encodes each 32-bit address word in host byte order in /proc/net/tcp*.
    packed = address.packed
    address_hex = b''.join(packed[index:index + 4][::-1] for index in range(0, len(packed), 4)).hex().upper()
    table = '/proc/{}/net/tcp{}'.format(pid, '6' if address.version == 6 else '')
    command = r"""
sockets=$(awk -v address="$2" -v wildcard="$3" '$4=="0A" && ($2==address || $2==wildcard) {print $10}' "$1") || exit 1
test -n "$sockets" || exit 1
links=$(readlink -- "/proc/$4/fd/"* 2>/dev/null)
for inode in $sockets; do
    grep -Fqx "socket:[$inode]" <<< "$links" || exit 1
done
"""
    endpoint = '{}:{:04X}'.format(address_hex, port)
    wildcard = '{}:{:04X}'.format('0' * len(address_hex), port)
    args = (command, table, endpoint, wildcard, pid)
    return bool(client.execute_command('bash -c {} -- {} {} {} {}'.format(*(quote(arg) for arg in args))))
