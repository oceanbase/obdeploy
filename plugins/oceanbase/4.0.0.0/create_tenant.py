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

from tool import resolve_tenant_zones, validate_time_zone_offset

import re
import time
from collections import defaultdict

import const
from _errno import EC_OBSERVER_CAN_NOT_MIGRATE_IN
from _types import Capacity

tenant_cursor_cache = defaultdict(dict)


def validate_charset(cursor, charset, collate, mode, stdio):
    def canonical_charset(name):
        name = str(name).lower()
        return 'utf8mb4' if name in ('utf8', 'utf8mb3') else name

    if charset:
        rows = cursor.fetchall('SHOW CHARACTER SET')
        if rows is False:
            return False
        if not any(canonical_charset(row['Charset']) == canonical_charset(charset) for row in rows):
            stdio.error('Unknown character set: %s' % charset)
            return False
    if collate and mode == 'mysql':
        rows = cursor.fetchall('SHOW COLLATION')
        if rows is False:
            return False
        matches = [row for row in rows if str(row['Collation']).lower() == collate.lower()]
        if not matches or (charset and canonical_charset(matches[0]['Charset']) != canonical_charset(charset)):
            stdio.error('Invalid collation %s for character set %s' % (collate, charset))
            return False
    return True


def logonly_pool_zones(zones, locality, logonly_count, replica_count):
    if not logonly_count:
        return list(zones), []
    if (logonly_count < 0 or logonly_count >= replica_count or replica_count != len(zones)
            or len(set(zones)) != len(zones)):
        raise ValueError('LOGONLY requires at least one FULL replica and one replica per selected zone')
    if not locality:
        ordered = sorted(zones)
        return ordered[:-logonly_count], ordered[-logonly_count:]
    full, logonly = [], []
    for entry in locality.split(','):
        match = re.fullmatch(r'\s*(F|FULL|L|LOGONLY)\s*(?:\{\s*1\s*\})?\s*@\s*([\w.-]+)\s*', entry, re.I)
        if not match:
            raise ValueError('LOGONLY locality must specify one FULL or LOGONLY replica per zone')
        target = full if match.group(1).upper() in ('F', 'FULL') else logonly
        target.append(match.group(2))
    if sorted(full + logonly) != sorted(zones) or len(logonly) != logonly_count:
        raise ValueError('LOGONLY locality does not match zone-list or logonly-replica-num')
    return full, logonly


def cleanup_rejected_creation(cursor, tenant_name, unit_name, created_unit, created_pools, exception, stdio):
    # Do not infer rollback after a transport/DDL timeout. Only deterministic
    # server rejections permit cleanup, and every pool must still be unassigned.
    error_code = getattr(exception, 'sql_errno', exception.args[0] if exception.args else None)
    if error_code not in (1064, 1115, 1193, 1210, 1273, 1235, 4179, 4650, 4651, 4733):
        return
    tenant = cursor.fetchone('SELECT TENANT_ID FROM oceanbase.DBA_OB_TENANTS WHERE TENANT_NAME=%s', [tenant_name], raise_exception=False)
    if tenant is False or tenant:
        return
    for pool_name in reversed(created_pools):
        pool = cursor.fetchone('SELECT TENANT_ID FROM oceanbase.DBA_OB_RESOURCE_POOLS WHERE NAME=%s', [pool_name], raise_exception=False)
        if pool is False or (pool and pool['TENANT_ID'] is not None):
            return
        if pool and not cursor.execute('DROP RESOURCE POOL %s' % pool_name, raise_exception=False):
            stdio.warn('Failed to clean newly created resource pool %s' % pool_name)
            return
    if created_unit:
        used = cursor.fetchone('SELECT COUNT(*) AS num FROM oceanbase.DBA_OB_RESOURCE_POOLS p JOIN oceanbase.DBA_OB_UNIT_CONFIGS u ON p.UNIT_CONFIG_ID=u.UNIT_CONFIG_ID WHERE u.NAME=%s', [unit_name], raise_exception=False)
        if used and used['num'] == 0:
            if not cursor.execute('DROP RESOURCE UNIT %s' % unit_name, raise_exception=False):
                stdio.warn('Failed to clean newly created resource unit %s' % unit_name)


def create_tenant(plugin_context, create_tenant_options=[], cursor=None, scale_out_component='',
                  created_tenants=None, *args, **kwargs):
    def get_option(key, default=''):
        value = getattr(options, key, default)
        if not value:
            value = default
        return value

    def get_parsed_option(key, default=''):
        value = get_option(key=key, default=default)
        if value is None:
            return value
        try:
            parsed_value = Capacity(value).bytes
        except:
            stdio.exception("")
            raise Exception("Invalid option {}: {}".format(key, value))
        return parsed_value

    def error(msg='', *arg, **kwargs):
        msg and stdio.error(msg, *arg, **kwargs)
        stdio.stop_loading('fail')

    stdio = plugin_context.stdio
    if created_tenants is None:
        created_tenants = {}
    multi_options = create_tenant_options if create_tenant_options else [plugin_context.options]
    create_tenant_components = const.COMPS_OCP + [const.COMP_PRAG, 'ocp-express', 'obbinlog-ce', 'obbinlog']
    if scale_out_component in create_tenant_components:
        multi_options = plugin_context.get_return('parameter_pre', spacename=scale_out_component).get_return('create_tenant_options')
    for options in multi_options:
        create_if_not_exists = get_option('create_if_not_exists', False)
        cursor = plugin_context.get_return('connect', spacename='oceanbase-ce').get_return('cursor') if not cursor else cursor
        global tenant_cursor
        tenant_cursor = None

        mode = get_option('mode', 'mysql').lower()
        if not mode in ['mysql', 'oracle']:
            error('No such tenant mode: %s.\n--mode must be `mysql` or `oracle`' % mode)
            return plugin_context.return_false()

        # options not support
        deserted_options = ('max_session_num', 'max_memory', 'min_memory', 'max_disk_size')
        for opt in deserted_options:
            if get_option(opt, None) is not None:
                stdio.warn("option {} is no longer supported".format(opt))

        name = get_option('tenant_name', 'test')
        unit_name = '%s_unit' % name
        sql = 'select * from oceanbase.DBA_OB_UNIT_CONFIGS order by name'
        res = cursor.fetchall(sql, raise_exception=True)
        if res is False:
            return
        for row in res:
            if str(row['NAME']) == unit_name:
                unit_name += '1'

        pool_name = '%s_pool' % name

        sql = "select * from oceanbase.DBA_OB_TENANTS where TENANT_NAME = %s"
        tenant_exists = False
        plugin_context.set_variable('tenant_exists', tenant_exists)
        res = cursor.fetchone(sql, [name])
        if res:
            plugin_context.set_variable('tenant_exists', True)
            created_tenants.setdefault(name, False)
            if create_if_not_exists:
                continue
            else:
                error('Tenant %s already exists' % name)
                return
        elif res is False:
            return

        if not tenant_exists:
            if not validate_charset(cursor, get_option('charset'), get_option('collate'), mode, stdio):
                return plugin_context.return_false()
            if not validate_time_zone_offset(cursor, get_option('time_zone')):
                error('Invalid tenant time zone: %s' % get_option('time_zone'))
                return plugin_context.return_false()
            stdio.start_loading('Create tenant %s' % name)
            zone_list = get_option('zone_list', set())
            zone_obs_num = {}
            sql = "select zone, count(*) num from oceanbase.__all_server where status = 'active' group by zone"
            res = cursor.fetchall(sql)
            if res is False:
                error()
                return

            for row in res:
                zone_obs_num[str(row['zone'])] = row['num']

            try:
                zones, min_unit_num = resolve_tenant_zones(zone_obs_num, zone_list)
            except ValueError as exc:
                error(str(exc))
                return plugin_context.return_false()
            zone_list = "('%s')" % "','".join(zones)

            unit_num = get_option('unit_num', min_unit_num)
            if unit_num > min_unit_num:
                error('resource pool unit num is bigger than zone server count')
                return plugin_context.return_false()

            sql = "select count(*) num from oceanbase.__all_server where status = 'active' and start_service_time > 0"
            count = 30
            while count:
                num = cursor.fetchone(sql)
                if num is False:
                    error()
                    return
                num = num['num']
                if num >= unit_num:
                    break
                count -= 1
                time.sleep(1)
            if count == 0:
                stdio.error(EC_OBSERVER_CAN_NOT_MIGRATE_IN)
                return

            # memory options
            memory_size = get_parsed_option('memory_size', None)
            log_disk_size = get_parsed_option('log_disk_size', None)

            sql = "SELECT * FROM oceanbase.GV$OB_SERVERS where zone in %s" % zone_list
            try_time = 10
            while try_time > -1:
                try_time -= 1
                servers_stats = cursor.fetchall(sql)
                if servers_stats is False:
                    error()
                    return
                cpu_available = servers_stats[0]['CPU_CAPACITY_MAX'] - servers_stats[0]['CPU_ASSIGNED_MAX']
                mem_available = servers_stats[0]['MEM_CAPACITY'] - servers_stats[0]['MEM_ASSIGNED']
                disk_available = servers_stats[0]['DATA_DISK_CAPACITY'] - servers_stats[0]['DATA_DISK_IN_USE']
                log_disk_available = servers_stats[0]['LOG_DISK_CAPACITY'] - servers_stats[0]['LOG_DISK_ASSIGNED']
                for servers_stat in servers_stats[1:]:
                    cpu_available = min(servers_stat['CPU_CAPACITY_MAX'] - servers_stat['CPU_ASSIGNED_MAX'], cpu_available)
                    mem_available = min(servers_stat['MEM_CAPACITY'] - servers_stat['MEM_ASSIGNED'], mem_available)
                    disk_available = min(servers_stat['DATA_DISK_CAPACITY'] - servers_stat['DATA_DISK_IN_USE'], disk_available)
                    log_disk_available = min(servers_stat['LOG_DISK_CAPACITY'] - servers_stat['LOG_DISK_ASSIGNED'], log_disk_available)

                if memory_size is None:
                    memory_size = mem_available
                    if log_disk_size is None:
                        log_disk_size = log_disk_available
                if mem_available >= memory_size and (log_disk_size is None or log_disk_available >= log_disk_size):
                    break
                if try_time:
                    time.sleep(1)
                    continue
                if mem_available < memory_size:
                    error('{zone} not enough memory. (Available: {available}, Need: {need})'.format(zone=zone_list,available=Capacity(mem_available),need=Capacity(memory_size)))
                    return plugin_context.return_false()

                # log disk size options
                if log_disk_size is not None and log_disk_available < log_disk_size:
                    error('{zone} not enough log_disk. (Available: {available}, Need: {need})'.format(zone=zone_list,available=Capacity(log_disk_available),need=Capacity(log_disk_size)))
                    return plugin_context.return_false()

            MIN_CPU = 1
            MIN_MEMORY = 1073741824
            MIN_LOG_DISK_SIZE = 2147483648
            MIN_IOPS = 1024

            if cpu_available < MIN_CPU:
                error('{zone} not enough cpu. (Available: {available}, Need: {need})'.format(zone=zone_list, available=cpu_available, need=MIN_CPU))
                return plugin_context.return_false()
            if mem_available < MIN_MEMORY:
                error('{zone} not enough memory. (Available: {available}, Need: {need})'.format(zone=zone_list, available=Capacity(mem_available), need=Capacity(MIN_MEMORY)))
                return plugin_context.return_false()
            if log_disk_available < MIN_LOG_DISK_SIZE:
                error('{zone} not enough log_disk. (Available: {available}, Need: {need})'.format(zone=zone_list, available=Capacity(log_disk_available), need=Capacity(MIN_LOG_DISK_SIZE)))
                return plugin_context.return_false()

            # cpu options
            max_cpu = int(get_option('max_cpu', cpu_available))
            min_cpu = int(get_option('min_cpu', max_cpu))
            if cpu_available < max_cpu:
                error('{zone} not enough cpu. (Available: {available}, Need: {need})'.format(zone=zone_list, available=cpu_available, need=max_cpu))
                return plugin_context.return_false()
            if max_cpu < min_cpu:
                error('min_cpu must less then max_cpu')
                return plugin_context.return_false()

            # iops options
            max_iops = get_option('max_iops', None)
            min_iops = get_option('min_iops', None)
            iops_weight = get_option('iops_weight', None)
            if max_iops is not None and max_iops < MIN_IOPS:
                error('max_iops must greater than %d' % MIN_IOPS)
                return plugin_context.return_false()
            if max_iops is not None and min_iops is not None and max_iops < min_iops:
                error('min_iops must less then max_iops')
                return plugin_context.return_false()

            zone_num = len(zones)
            charset = get_option('charset', '')
            collate = get_option('collate', '')
            replica_num = get_option('replica_num', zone_num)
            logonly_replica_num = get_option('logonly_replica_num', 0)
            tablegroup = get_option('tablegroup', '')
            primary_zone = get_option('primary_zone', 'RANDOM')
            locality = get_option('locality', '')
            variables = get_option('variables', "ob_tcp_invited_nodes='%'")

            if replica_num == 0:
                replica_num = zone_num
            elif replica_num > zone_num:
                error('replica_num cannot be greater than zone num (%s)' % zone_num)
                return plugin_context.return_false()
            if not primary_zone:
                primary_zone = 'RANDOM'
            if logonly_replica_num > replica_num:
                error('logonly_replica_num cannot be greater than replica_num (%s)' % replica_num)
                return plugin_context.return_false()
            try:
                full_zones, logonly_zones = logonly_pool_zones(zones, locality, logonly_replica_num, replica_num)
                if logonly_zones and not locality:
                    locality = ','.join(['F@' + zone for zone in full_zones] + ['L@' + zone for zone in logonly_zones])
            except ValueError as exc:
                error(str(exc))
                return plugin_context.return_false()

            # create resource unit
            sql = "create resource unit %s max_cpu %.1f, memory_size %d" % (unit_name, max_cpu, memory_size)
            if min_cpu is not None:
                sql += ', min_cpu %.1f' % min_cpu
            if max_iops is not None:
                sql += ', max_iops %d' % max_iops
            if min_iops is not None:
                sql += ', min_iops %d' % min_iops
            if iops_weight is not None:
                sql += ', iops_weight %d' % iops_weight
            if log_disk_size is not None:
                sql += ', log_disk_size %d' % log_disk_size
            created_unit = False
            created_pools = []
            try:
                res = cursor.execute(sql, raise_exception=True, stdio=stdio)
                if res is False:
                    error('create resource unit failed')
                    return plugin_context.return_false()
                created_unit = True

                # create resource pool
                pool_specs = [(pool_name, full_zones, 'FULL')]
                if logonly_zones:
                    pool_specs.append((name + '_logonly_pool', logonly_zones, 'LOGONLY'))
                for current_pool, pool_zones, replica_type in pool_specs:
                    pool_zone_list = "('%s')" % "','".join(pool_zones)
                    sql = "create resource pool %s unit='%s', unit_num=%d, zone_list=%s" % (current_pool, unit_name, unit_num, pool_zone_list)
                    if logonly_zones:
                        sql += ", replica_type='%s'" % replica_type
                    res = cursor.execute(sql, raise_exception=True, stdio=stdio)
                    if res is False:
                        error('create resource pool failed')
                        return plugin_context.return_false()
                    created_pools.append(current_pool)

                # create tenant
                sql = "create tenant %s replica_num=%d,zone_list=%s,primary_zone='%s',resource_pool_list=('%s')"
                sql = sql % (name, replica_num, zone_list, primary_zone, "','".join(created_pools))
                if charset:
                    sql += ", charset = '%s'" % charset
                if collate and mode == "mysql":
                    sql += ", collate = '%s'" % collate
                if logonly_replica_num:
                    sql += ", logonly_replica_num = %d" % logonly_replica_num
                if tablegroup:
                    sql += ", default tablegroup ='%s'" % tablegroup
                if locality:
                    sql += ", locality = '%s'" % locality

                set_mode = "ob_compatibility_mode = '%s'" % mode

                variables_map = {}
                ob_tcp_invited_nodes_value = None
                if variables:
                    pattern = r"(\w+)\s*=\s*((?:'[^']*'|\"[^\"]*\"|[^,]+))"
                    matches = re.findall(pattern, variables)
                    for key, value in matches:
                        key = key.strip()
                        value = value.strip()
                        if (value.startswith("'") and value.endswith("'")) or (value.startswith('"') and value.endswith('"')):
                            value = value[1:-1]
                        if key == 'ob_tcp_invited_nodes':
                            ob_tcp_invited_nodes_value = value
                            value = "'%'"

                        variables_map[key] = value

                variables_str = ','.join(['{}={}'.format(k, v) for k, v in variables_map.items()])

                if ob_tcp_invited_nodes_value:
                    tenant_whitelist = {}
                    tenant_whitelist[name] = ob_tcp_invited_nodes_value
                    plugin_context.set_variable('tenant_whitelist', tenant_whitelist)

                if variables_str:
                    sql += " set %s, %s" % (variables_str, set_mode)
                else:
                    sql += " set %s" % set_mode
                res = cursor.execute(sql, raise_exception=True, stdio=stdio)
                if res is False:
                    error('create tenant failed')
                    return plugin_context.return_false()
                created_tenants[name] = True
            except Exception as e:
                try:
                    cleanup_rejected_creation(cursor, name, unit_name, created_unit, created_pools, e, stdio)
                except Exception:
                    stdio.warn('Cleanup of newly created resources did not complete; inspect the failed tenant resources.')
                stdio.stop_loading('fail')
                stdio.error(e)
                return plugin_context.return_false()
        stdio.stop_loading('succeed')
    plugin_context.set_variable('error', error)
    return plugin_context.return_true()
