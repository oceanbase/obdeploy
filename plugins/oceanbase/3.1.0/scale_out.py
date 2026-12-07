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

import time

import const


def _shared_storage_arguments(info):
    # Keep values in the same form accepted by BOOTSTRAP (not URL-decoded).
    path, separator, query = (info or '').strip().partition('?')
    fields = {}
    path_fields = []
    for field in query.split('&'):
        key, equals, value = field.partition('=')
        if key in ('access_id', 'access_key', 'max_iops', 'max_bandwidth'):
            if not equals or key in fields:
                raise ValueError('invalid shared_storage_info parameters')
            fields[key] = value
        else:
            path_fields.append(field)
    if not separator or not path or not fields.get('access_id') or not fields.get('access_key'):
        raise ValueError('shared_storage_info requires a path and access_id/access_key')
    bandwidth = fields.get('max_bandwidth') or '0B'
    if bandwidth.isdigit():
        bandwidth += 'B'
    return (path + '?' + '&'.join(path_fields),
            'access_id=%s&access_key=%s' % (fields['access_id'], fields['access_key']),
            'max_iops=%s&max_bandwidth=%s' % (fields.get('max_iops') or '0', bandwidth))


def _ensure_shared_storage(cursor, zone, info, timeout, stdio):
    query = "select state from oceanbase.DBA_OB_ZONE_STORAGE where zone = %s and used_for = 'ALL'"
    deadline = time.time() + timeout
    added = False
    while True:
        rows = cursor.fetchall(query, (zone,))
        if rows is False:
            return False
        states = set(row['state'].upper() for row in rows)
        if states and states <= {'ADDED', 'ROTATED'}:
            return True
        if states - {'ADDING', 'ROTATING', 'ADDED', 'ROTATED'}:
            stdio.error('Shared storage for zone %s is not available', zone)
            return False
        if not rows and not added:
            try:
                path, access_info, attribute = _shared_storage_arguments(info)
            except ValueError as exc:
                stdio.error(str(exc))
                return False
            sql = 'alter system add shared_storage_dest path = %s access_info = %s attribute = %s for all zone = %s'
            if cursor.execute(sql, (path, access_info, attribute, zone)) is False:
                return False
            added = True
            continue
        if time.time() >= deadline:
            stdio.error('Timed out waiting for shared storage in zone %s', zone)
            return False
        time.sleep(1)


def scale_out(plugin_context, cursor=None, *args, **kwargs):
    if not cursor:
        raise Exception('Cursor could not be None')
    def error(msg='', *arg, **kwargs):
        msg and stdio.error(msg, *arg, **kwargs)
        stdio.stop_loading('fail')
    def get_option(key, default=''):
        value = getattr(options, key)
        if value is None:
            value = default
        stdio.verbose('get option: %s value %s' % (key, value))
        return value
    
    stdio = plugin_context.stdio
    cluster_config = plugin_context.cluster_config
    options = plugin_context.options
    stdio.start_loading('scaling out')
    server_configs = {}
    global_conf = cluster_config.get_global_conf()
    shared_storage = global_conf.get('mode') == 'shared_storage' or (
        cluster_config.name in const.COMPS_OB_AI and global_conf.get('enable_logservice'))
    for server in cluster_config.added_servers:
        server_config = cluster_config.get_server_conf_with_default(server)
        server_configs[server]=server_config
        zone = server_config.get('zone')
        zone_region = server_config.get('region')
        ret = cursor.fetchone('select * from oceanbase.__all_zone where zone = %s', zone)
        if ret is False:
            error("Failed to search zone %s", zone)
            return False
        new_zone = not ret
        if new_zone:
            if not zone_region:
                ret = cursor.fetchone('select * from oceanbase.__all_zone where name = "region" limit 1')
                if ret:
                    zone_region = ret.get('info')
            # add new zone
            if not cursor.execute('alter system add zone %s region %s '%(zone, zone_region)):
                error("Failed to add zone %s", zone)
                return False
        else:
            stdio.verbose("Zone %s already exists", zone)
        start_zone = new_zone
        if shared_storage:
            # Also repair an interrupted expansion where ADD ZONE already committed.
            if not _ensure_shared_storage(cursor, zone, global_conf.get('shared_storage_info'),
                                          get_option('scale_out_timeout', 3600), stdio):
                error("Failed to prepare shared storage for zone %s", zone)
                return False
            zone_state = cursor.fetchone('select status from oceanbase.DBA_OB_ZONES where zone = %s', zone)
            if not zone_state:
                error("Failed to query status for zone %s", zone)
                return False
            start_zone = zone_state['status'].upper() == 'INACTIVE'
        if start_zone and cursor.execute('alter system start zone %s', zone) is False:
            error("Failed to start zone %s", zone)
            return False
        ret = cursor.fetchone("select * from oceanbase.__all_server where svr_ip=%s and inner_port=%s", (server.ip, server_config['mysql_port']))
        if ret:
            stdio.verbose("Server '%s:%s' already exists", server.ip, server_config['mysql_port'])
            continue
        # add new observer
        if cursor.execute("alter system add server '%s:%s' zone %s"%(server.ip, server_config['rpc_port'], zone)) is False:
            error("Failed to add server '%s:%s'"%(server.ip, server_config['rpc_port']))
            return False
    stdio.stop_loading('succeed')

    stdio.start_loading("Waiting for observers ready")
    timeout = get_option('scale_out_timeout', 3600)
    for i in range(timeout):
        observers = cursor.fetchall("select svr_ip, inner_port from oceanbase.__all_server where status = 'active' and start_service_time is not NULL")
        for server in cluster_config.added_servers:
            if any([observer['svr_ip'] == server.ip and observer['inner_port'] == server_configs[server]['mysql_port'] for observer in observers]):
                continue
            else:
                # 存在非active的observer
                break
        else:
            # 说明所有节点都是active的
            break
        time.sleep(1)
    else:
        # 说明超时了
        stdio.stop_loading('warn')
        return plugin_context.return_true()
    
    stdio.stop_loading('succeed')
    return plugin_context.return_true()

