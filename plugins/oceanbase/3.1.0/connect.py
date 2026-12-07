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

import sys
import time
import re
from copy import copy
if sys.version_info.major == 2:
    import MySQLdb as mysql
else:
    import pymysql as mysql

import const
from _deploy import ObserverIdentity
from _errno import EC_FAIL_TO_CONNECT
from _readiness import DEFAULT_READINESS_TIMEOUT, observer_service_ready
from _stdio import SafeStdio
from tool import Cursor


def connect(plugin_context, target_server=None, retry_times=101, connect_all=False, *args, **kwargs):
    def return_true(**kwargs):
        for key, value in kwargs.items():
            plugin_context.set_variable(key, value)
        return plugin_context.return_true(**kwargs)

    if kwargs.get('scale_out_component') in const.COMPS_OCP:
        cursor = plugin_context.get_return('cursor_check', spacename=kwargs.get('scale_out_component')).get_return('cursor')
        if cursor:
            return return_true(connect=cursor.db, cursor=cursor, server=None)
    
    partial_retry_times = kwargs.get('partial_retry_times')
    if plugin_context.get_variable('status_check_pass') is False and partial_retry_times is not None:
        retry_times = partial_retry_times
    count = retry_times
    connection_timeouts = kwargs.get('connection_timeouts') or {}
    check_recovery = kwargs.get('check_shared_storage_recovery') and plugin_context.get_variable('shared_storage_recovery')
    deadline = None
    if check_recovery:
        # Require the same authenticated sessions to see recovered services.
        # A bare SELECT 1 can succeed before the sys tenant is ready.
        connect_all = True
        connection_timeouts = dict({'connect_timeout': 3, 'read_timeout': 3, 'write_timeout': 3},
                                   **connection_timeouts)
        deadline = time.monotonic() + DEFAULT_READINESS_TIMEOUT
    unverified_connection = False
    cluster_config = plugin_context.cluster_config
    new_cluster_config = kwargs.get("new_cluster_config")
    stdio = plugin_context.stdio
    if target_server:
        servers = [target_server]
        server_config = cluster_config.get_server_conf(target_server)
        stdio.start_loading('Connect observer(%s:%s)' % (target_server, server_config['mysql_port']))
    else:
        servers = cluster_config.servers
        stdio.start_loading('Wait for Observer service' if check_recovery else 'Connect to observer')
    while count and (deadline is None or time.monotonic() < deadline):
        count -= 1
        connect_nums = 0
        for server in servers:
            if deadline is not None and time.monotonic() >= deadline:
                break
            try:
                server_config = cluster_config.get_server_conf(server)
                new_pwd = ''
                if new_cluster_config:
                    new_config = new_cluster_config.get_server_conf(server)
                    if new_config:
                        new_pwd = new_config['root_password']
                password = server_config.get('root_password', '')
                password = new_pwd if count % 2 else password
                port = server_config.get('mysql_port', 2881)
                cursor = Cursor(ip=server.ip, port=port, tenant='', password=password if password is not None else '', stdio=stdio, **connection_timeouts)
                connected = cursor.execute('select 1', raise_exception=False, exc_level='verbose')
                if connected and check_recovery:
                    identity = (ObserverIdentity.identity_ip(cluster_config, server), int(server_config['rpc_port']))
                    connected = observer_service_ready(cursor, identity, int(port))
                    connected = connected and time.monotonic() < deadline
                if connected:
                    if connection_timeouts and not kwargs.get('preserve_connection_timeouts'):
                        cursor.reset_network_timeouts()
                    if not connect_all:
                        stdio.stop_loading('succeed', text='Connect to observer {}:{}'.format(server.ip, port))
                        return return_true(connect=cursor.db, cursor=cursor, server=server)
                    else:
                        connect_nums += 1
                        if connect_nums == len(servers):
                            stdio.stop_loading('succeed')
                            return return_true(connect=cursor.db, cursor=cursor, server=server)
                        if check_recovery:
                            cursor.close()
                elif connection_timeouts:
                    # Authentication succeeded, but SQL health is unverified.
                    unverified_connection = True
                    cursor.close()
                    if check_recovery:
                        break
            except Exception as exc:
                if connection_timeouts:
                    # 2003 denotes a failure to establish a MySQL connection.
                    # Handshake/read failures and authentication errors must
                    # never be treated as proof that the primary is dead.
                    unverified_connection = unverified_connection or not (
                        isinstance(exc, mysql.err.OperationalError) and exc.args and exc.args[0] == 2003)
                if count == 0:
                    stdio.exception('')
                if connect_all:
                    break
        if deadline is None:
            time.sleep(3)
        elif count:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(3, remaining))

    stdio.stop_loading('fail')
    stdio.error(EC_FAIL_TO_CONNECT.format(component=cluster_config.name))
    plugin_context.return_false(unverified_connection=unverified_connection)
