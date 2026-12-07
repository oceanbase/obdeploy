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
from _deploy import InnerConfigItem, ObserverIdentity


def _build_logservice_access_point(cluster_config, stdio):
    """For oceanbase.ai + oblogservice deployments, derive
    LOGSERVICE_ACCESS_POINT from the depended oblogservice component.

    Returns the access point string for the configured dependency.
    Returns False on validation failure.
    """
    logservices = [name for name in const.COMPS_OBLOGSERVICE if name in cluster_config.depends]
    if len(logservices) != 1:
        stdio.error('lakehouse bootstrap requires exactly one logservice dependency')
        return False
    ls_conf = cluster_config.get_depend_config(logservices[0])
    if not ls_conf:
        stdio.error('oceanbase.ai bootstrap: failed to load oblogservice config')
        return False
    object_store_url = (ls_conf.get('object_store_url') or '').strip()
    if not object_store_url:
        stdio.error('oceanbase.ai bootstrap: oblogservice.object_store_url is required to build LOGSERVICE_ACCESS_POINT')
        return False
    cluster_id = ls_conf.get('cluster_id')
    if cluster_id in (None, ''):
        stdio.error('oceanbase.ai bootstrap: oblogservice.cluster_id is required to build LOGSERVICE_ACCESS_POINT')
        return False
    sep = '&' if '?' in object_store_url else '?'
    return '%s%slogservice_cluster_id=%s' % (object_store_url, sep, cluster_id)


def _quote_bootstrap_value(name, value, stdio):
    """Wrap value in double quotes for the ALTER SYSTEM BOOTSTRAP clause;
    reject embedded double quotes to keep the SQL safe."""
    if '"' in value:
        stdio.error('oceanbase.ai bootstrap: %s must not contain a double-quote character' % name)
        return None
    return '"%s"' % value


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

    # This budget includes SQL execution and waiting for servers to come online.
    # Keep the historical 1000-second SQL limit as the default, but allow slow
    # environments to choose a larger finite budget.
    timeout = global_conf.get('bootstrap_timeout', 1000)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        stdio.error('bootstrap_timeout must be a positive integer (seconds)')
        return plugin_context.return_false()
    clock = getattr(time, 'monotonic', time.time)
    deadline = clock() + timeout

    def execute(sql, args=None, fetch=None):
        remaining = deadline - clock()
        if remaining <= 0:
            stdio.error('Cluster bootstrap timed out after %s seconds' % timeout)
            return False
        # The server query timeout alone does not bound a lost connection.
        # PyMySQL reads these limits for each socket operation. Restore them so
        # later lifecycle plugins do not inherit our shrinking deadline.
        db = cursor.db
        saved = {}
        for attr in ('_read_timeout', '_write_timeout'):
            if hasattr(db, attr):
                previous = getattr(db, attr)
                saved[attr] = previous
                setattr(db, attr, min(previous, remaining) if previous else remaining)
        try:
            operation = getattr(cursor, fetch) if fetch else cursor.execute
            result = operation(sql, args=args, raise_exception=False, exc_level='verbose')
            if clock() >= deadline:
                stdio.error('Cluster bootstrap timed out after %s seconds' % timeout)
                return False
            return result
        finally:
            for attr, previous in saved.items():
                setattr(db, attr, previous)

    def fail(stage):
        stdio.stop_loading('fail')
        stdio.error('Cluster bootstrap failed during %s; check the observer logs' % stage)
        return plugin_context.return_false()

    def is_bootstrap():
        sql = "select column_value from oceanbase.__all_core_table where table_name = '__all_global_stat' and column_name = 'baseline_schema_version'"
        ret = execute(sql, fetch='fetchone')
        if not ret:
            return False
        return int(ret.get("column_value")) > 0

    def init_root_password():
        root_password = global_conf.get('root_password')
        # connect may have fallen back to the initial empty password.  Only
        # complete that initialization; never replace an existing password.
        if root_password and cursor.password == '':
            sql = 'alter user "root" IDENTIFIED BY %s'
            if not execute(sql, [root_password]):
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

        # oceanbase.ai + oblogservice integration:
        # append LOGSERVICE_ACCESS_POINT and SHARED_STORAGE_INFO to the
        # bootstrap SQL. Both clauses are appended verbatim (not
        # parameterised) because OB parses BOOTSTRAP as DDL and does not
        # accept parameter markers here.
        # Gate: only trigger when the component is oceanbase.ai AND the
        # global switch enable_logservice is on. Any other component or a
        # non-logservice oceanbase.ai deploy takes the original code path
        # unchanged.
        trailing_clauses = []
        if cluster_config.name in const.COMPS_OB_AI and global_conf.get('enable_logservice'):
            shared_storage_info = (global_conf.get('shared_storage_info') or '').strip()
            if not shared_storage_info:
                stdio.stop_loading('fail')
                stdio.error('oceanbase.ai bootstrap: shared_storage_info is required when enable_logservice is true (set it under the oceanbase.ai global config).')
                return plugin_context.return_false()
            access_point = _build_logservice_access_point(cluster_config, stdio)
            if access_point is False:
                stdio.stop_loading('fail')
                return plugin_context.return_false()
            if access_point:
                quoted_ap = _quote_bootstrap_value('LOGSERVICE_ACCESS_POINT', access_point, stdio)
                if quoted_ap is None:
                    stdio.stop_loading('fail')
                    return plugin_context.return_false()
                trailing_clauses.append('LOGSERVICE_ACCESS_POINT %s' % quoted_ap)
            quoted_ssi = _quote_bootstrap_value('SHARED_STORAGE_INFO', shared_storage_info, stdio)
            if quoted_ssi is None:
                stdio.stop_loading('fail')
                return plugin_context.return_false()
            trailing_clauses.append('SHARED_STORAGE_INFO %s' % quoted_ssi)

        if not execute('set session ob_query_timeout=%s' % (timeout * 1000000)):
            return fail('setting the query timeout')
        sql = 'alter system bootstrap %s' % (','.join(bootstrap))
        if trailing_clauses:
            sql = '%s, %s' % (sql, ' '.join(trailing_clauses))
        stdio.start_loading('Cluster bootstrap')
        # Cursor.raise_cursor still defaults execute() to raise_exception=False.
        # Check the result explicitly before issuing any dependent statements.
        if not execute(sql):
            return fail('ALTER SYSTEM BOOTSTRAP')
        for zone in floor_servers:
            for addr in floor_servers[zone]:
                sql = 'alter system add server "%s" zone "%s"' % (addr, zone)
                if not execute(sql):
                    return fail('adding a server')
        for zone in zones_config:
            zone_config = zones_config[zone]
            for key in zone_config:
                sql = 'alter system modify zone %s set %s = %%s' % (zone, inner_config[key])
                if not execute(sql, [zone_config[key]]):
                    return fail('configuring a zone')

    # Password initialization is independent of whether native bootstrap ran
    # in this attempt, and its failure must not be swallowed as bootstrap success.
    if not init_root_password():
        return fail('initializing the root password')

    # Query failures are terminal; inactive servers can become ready within
    # the same finite budget used for the preceding bootstrap statements.
    while True:
        servers = execute('select * from oceanbase.__all_server', fetch='fetchall')
        if servers is False:
            return fail('waiting for servers to come online')
        if servers and all(str(s.get('status', '')).lower() == 'active' for s in servers):
            stdio.stop_loading('succeed')
            return plugin_context.return_true()
        remaining = deadline - clock()
        if remaining <= 0:
            stdio.error('Cluster bootstrap timed out after %s seconds waiting for servers' % timeout)
            return fail('waiting for servers to come online')
        time.sleep(min(1, remaining))
