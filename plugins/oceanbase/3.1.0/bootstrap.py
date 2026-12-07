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

from _deploy import InnerConfigItem, ObserverIdentity


def bootstrap(plugin_context, *args, **kwargs):
    need_bootstrap = plugin_context.get_variable('need_bootstrap')
    cluster_config = plugin_context.cluster_config
    # Newly added observers have not joined the cluster yet.
    if not need_bootstrap and cluster_config.added_servers:
        return plugin_context.return_true()
    stdio = plugin_context.stdio
    cursor = plugin_context.get_return('connect').get_return('cursor')
    added_components = cluster_config.get_deploy_added_components()
    global_conf = cluster_config.get_global_conf()
    changed_components = cluster_config.get_deploy_changed_components()
    be_depend = cluster_config.be_depends
    bootstrap = []
    floor_servers = {}
    zones_config = {}
    inner_config = {
        InnerConfigItem('$_zone_idc'): 'idc'
    }

    def is_bootstrap():
        sql = "select column_value from oceanbase.__all_core_table where table_name = '__all_global_stat' and column_name = 'baseline_schema_version'"
        ret = cursor.fetchone(sql, raise_exception=False, exc_level='verbose')
        if not ret:
            return False
        return int(ret.get("column_value")) > 0

    def init_root_password():
        root_password = global_conf.get('root_password')
        # connect may have fallen back to the initial empty password.  Only
        # complete that initialization; never replace an existing password.
        if root_password and cursor.password == '':
            sql = 'alter user "root" IDENTIFIED BY %s'
            if not cursor.execute(sql, [root_password], raise_exception=False):
                return False
            cursor.password = root_password
            cursor.raise_cursor.password = root_password
        return True

    if not need_bootstrap:
        if global_conf.get('root_password') and cursor.password == '':
            if not is_bootstrap():
                stdio.error('Cannot initialize root password before cluster bootstrap completes')
                return plugin_context.return_false()
            if not init_root_password():
                return plugin_context.return_false()
        return plugin_context.return_true()

    stdio.start_loading('oceanbase bootstrap')
    if added_components:
        stdio.verbose('bootstrap for components: %s' % added_components)

    raise_cursor = cursor.raise_cursor
    if cluster_config.name in added_components:
        for server in cluster_config.servers:
            server_config = cluster_config.get_server_conf(server)
            server_config_default = cluster_config.get_server_conf_with_default(server)
            identity_ip = ObserverIdentity.identity_ip(cluster_config, server)
            zone = server_config['zone']
            if zone in floor_servers:
                floor_servers[zone].append('%s:%s' % (identity_ip, server_config['rpc_port']))
            else:
                floor_servers[zone] = []
                zones_config[zone] = {}
                bootstrap.append('REGION "%s" ZONE "%s" SERVER "%s:%s"' % (server_config_default['zone_region'], server_config['zone'], identity_ip, server_config['rpc_port']))

            zone_config = zones_config[zone]
            zone_config['$_zone_idc'] = server_config_default['zone_idc']
            for key in server_config:
                if not isinstance(key, InnerConfigItem):
                    continue
                if key not in inner_config:
                    continue
                if key in zone_config:
                    continue
                zone_config[key] = server_config[key]
        try:
            sql = 'set session ob_query_timeout=1000000000'
            stdio.verbose('execute sql: %s' % sql)
            raise_cursor.execute(sql)
            sql = 'alter system bootstrap %s' % (','.join(bootstrap))
            stdio.start_loading('Cluster bootstrap')
            raise_cursor.execute(sql, exc_level='verbose')
            for zone in floor_servers:
                for addr in floor_servers[zone]:
                    sql = 'alter system add server "%s" zone "%s"' % (addr, zone)
                    raise_cursor.execute(sql)
            for zone in zones_config:
                zone_config = zones_config[zone]
                for key in zone_config:
                    sql = 'alter system modify zone %s set %s = %%s' % (zone, inner_config[key])
                    raise_cursor.execute(sql, [zone_config[key]])

            stdio.stop_loading('succeed')
        except:
            if not is_bootstrap():
                stdio.stop_loading('fail')
                return plugin_context.return_false()
            stdio.stop_loading('succeed')

    # Password initialization is independent of whether native bootstrap ran
    # in this attempt, and its failure must not be swallowed as bootstrap success.
    if not init_root_password():
        stdio.stop_loading('fail')
        return plugin_context.return_false()

    # wait for server online
    all_server_online = False
    while not all_server_online:
        servers = cursor.fetchall('select * from oceanbase.__all_server', raise_exception=False, exc_level='verbose')
        if servers and all([s.get('status') for s in servers]):
            all_server_online = True
        else:
            time.sleep(1)
    stdio.stop_loading('succeed')
    return plugin_context.return_true()
