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
import time
from collections import defaultdict
from contextlib import suppress

from tool import ConfigUtil, Cursor
from _stdio import FormatText
from _deploy import ObserverIdentity, ObserverIdentityError

tenant_cursor_cache = defaultdict(dict)


def replicated_standbyro_ready(cursor, tenant, mode, password, endpoints, stdio, retry):
    # The account and its grants can arrive after all log streams report NORMAL.
    # Use fresh sessions so each successful probe verifies the supplied credential.
    schema = 'oceanbase' if mode == 'mysql' else 'SYS'
    query = 'SELECT COUNT(*) FROM %s.GV$OB_LOG_STAT WHERE 1=0' % schema
    deadline = time.monotonic() + 60
    for delay in ((0, 15, 30) if mode == 'mysql' and retry else (0,)):
        if delay:
            time.sleep(min(delay, max(0, deadline - time.monotonic())))
        for endpoint in endpoints.split(';'):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            host, port = endpoint.rsplit(':', 1)
            probe = None
            try:
                connection = dict(tenant=tenant, user='standbyro', password=password,
                                  ip=host.strip('[]'), port=int(port), mode=mode)
                if mode == 'mysql':
                    limit = min(3, remaining / 4)
                    probe = Cursor(stdio=stdio, connect_timeout=limit, read_timeout=limit,
                                   write_timeout=limit, **connection)
                else:
                    probe = cursor.new_cursor(print_exception=False, **connection)
                if probe and probe.fetchone(query, exc_level='verbose'):
                    return True
            except Exception:
                pass  # Connection errors can include credentials.
            finally:
                if probe is not None:
                    with suppress(Exception):
                        probe.close()
    return False


def exec_sql_in_tenant(sql, cursor, tenant, mode, user='', password='', args=None,
                       print_exception=True, retries=20, exec_type='exec', cluster_config=None):
    if not user:
        user = 'SYS' if mode == 'oracle' else 'root'
    # find tenant ip, port
    tenant_cursor = None
    if cursor in tenant_cursor_cache and tenant in tenant_cursor_cache[cursor] and user in tenant_cursor_cache[cursor][tenant]:
        tenant_cursor = tenant_cursor_cache[cursor][tenant][user]
    else:
        query_sql = "select a.SVR_IP,c.SQL_PORT from oceanbase.DBA_OB_UNITS as a, oceanbase.DBA_OB_TENANTS as b, oceanbase.DBA_OB_SERVERS as c  where a.TENANT_ID=b.TENANT_ID and a.SVR_IP=c.SVR_IP and a.svr_port=c.SVR_PORT and TENANT_NAME=%s"
        tenant_server_ports = cursor.fetchall(query_sql, (tenant, ), raise_exception=False, exc_level='verbose')
        for tenant_server_port in tenant_server_ports:
            tenant_ip = ObserverIdentity.externalize_ip(
                cluster_config, tenant_server_port['SVR_IP']) if cluster_config else tenant_server_port['SVR_IP']
            tenant_port = tenant_server_port['SQL_PORT']
            tenant_cursor = cursor.new_cursor(tenant=tenant, user=user, password=password, ip=tenant_ip, port=tenant_port, mode=mode, print_exception=print_exception)
            if tenant_cursor:
                if tenant not in tenant_cursor_cache[cursor]:
                    tenant_cursor_cache[cursor][tenant] = {}
                tenant_cursor_cache[cursor][tenant][user] = tenant_cursor
                break
    if not tenant_cursor and retries:
        time.sleep(1)
        return exec_sql_in_tenant(
            sql, cursor, tenant, mode, user, password, args=args,
            print_exception=print_exception, retries=retries-1,
            exec_type=exec_type, cluster_config=cluster_config)
    if exec_type == 'exec':
        return tenant_cursor.execute(sql, args=args, raise_exception=False, exc_level='verbose') if tenant_cursor else False
    elif exec_type == 'fetchone':
        return tenant_cursor.fetchone(sql, args=args, raise_exception=False, exc_level='verbose') if tenant_cursor else False
    else:
        return False


def create_standby_tenant_pre(plugin_context, cursors={}, cluster_configs={}, *args, **kwargs):
    def error(msg='', *arg, **kwargs):
        msg and stdio.error(msg, *arg, **kwargs)
        stdio.stop_loading('fail')

    def get_option(key, default=''):
        value = getattr(options, key, default)
        if not value:
            value = default
        return value

    options = plugin_context.options
    stdio = plugin_context.stdio
    standby_deploy_name = plugin_context.cluster_config.deploy_name
    current_cluster_config = plugin_context.cluster_config
    try:
        ObserverIdentity.require_verified_loopback_capability(
            list(cluster_configs.values()) + [current_cluster_config],
            'tenant standby creation')
    except ObserverIdentityError as e:
        stdio.error(str(e))
        return plugin_context.return_false()
    plugin_context.cluster_config = current_cluster_config
    cmds = plugin_context.cmds
    primary_deploy_name = cmds[1]
    primary_tenant = cmds[2]
    primary_cursor = cursors.get(primary_deploy_name)
    stdio.start_loading('Check primary tenant')
    if primary_tenant.lower() == 'sys':
        error('Primary tenant can not be sys.')
        return

    primary_cluster_config = cluster_configs.get(primary_deploy_name)
    if not primary_cluster_config:
        stdio.error('No such deploy: %s.' % primary_deploy_name)
        return False
    
    ob_repository = kwargs.get('ob_repository')
    if ob_repository.version >= '4.4.2.0':
        sync_mode = get_option('sync_mode', 'performance')
        if sync_mode not in ['performance', 'availability', 'protection']:
            error("Invalid mode: %s. Supported modes: performance, availability, protection." % sync_mode)
            return False

    root_password = get_option('tenant_root_password', '')
    standbyro_password_input = get_option('standbyro_password', None)
    # check standbyro_password
    if standbyro_password_input == '':
        error('Invalid standbyro password. The password cannot be an empty string')
        return
    if standbyro_password_input is not None:
        invalid_char = ["'", '"', '`', ";", " ", ]
        for char in invalid_char:
            if char in standbyro_password_input:
                error('Invalid standbyro password. The password can not contain %s' % invalid_char)
                return

    # check primary tenant is exist
    sql = 'select tenant_id,compatibility_mode,primary_zone from oceanbase.__all_tenant where tenant_name=%s'
    primary_tenant_info = primary_cursor.fetchone(sql, (primary_tenant, ))
    if not primary_tenant_info:
        error('Primary tenant {}:{} is not exist.'.format(primary_deploy_name, primary_tenant))
        return

    # check compatibility mode
    sql = 'SELECT compatibility_mode, TENANT_ROLE AS tenant_role FROM oceanbase.DBA_OB_TENANTS where tenant_name=%s'
    res_compatibility = primary_cursor.fetchone(sql, (primary_tenant, ))
    if not res_compatibility:
        error('Query {}:{} compatibility_mode fail.'.format(primary_deploy_name, primary_tenant))
        return
    if res_compatibility['compatibility_mode'].lower() not in ['mysql', 'oracle']:
        error('Primary tenant {}:{} compatibility_mode is not mysql or oracle. only support mysql or oracle now!'.format(primary_deploy_name, primary_tenant))
        return
    mode = res_compatibility['compatibility_mode'].lower()
    setattr(options, 'mode', mode)
    role = res_compatibility.get('tenant_role')
    if role not in ('PRIMARY', 'STANDBY'):
        error('Cannot prepare standbyro for upstream tenant {}:{} with role {}.'.format(
            primary_deploy_name, primary_tenant, role))
        return

    # check primary tenant have full log stream
    sql = '(select LS_ID from oceanbase.DBA_OB_LS_HISTORY) minus (select LS_ID from oceanbase.DBA_OB_LS)'
    try:
        res = primary_cursor.fetchone(sql, raise_exception=True)
    except Exception as e:
        error('Check primary tenant have full log stream failed. error:{}'.format(e))
        return
    if res:
        error('Primary cluster have not full log stream, not support create standby cluster.')
        return

    # check primary tenant have full log
    sql = 'select MAX(BEGIN_LSN) as max_begin_lsn from oceanbase.GV$OB_LOG_STAT as a WHERE a.tenant_id =%s'
    res = primary_cursor.fetchone(sql, (primary_tenant_info['tenant_id'], ))
    if not res or res['max_begin_lsn'] is None:
        error('Check primary tenant have full log failed.')
        stdio.print(FormatText.success('Please try again in a moment.'))
        return
    if res['max_begin_lsn'] > 0:
        error('Primary cluster have not full log, not support create standby cluster.')
        return

    sql = '''
            select time_to_usec(t1.modify_time) as update_time, t1.resource_pool_id, t1.name, t1.unit_count, t1.unit_config_id, t1.zone_list, t1.tenant_id,
               t1.replica_type,t2.name as unit_config_name, t2.max_cpu, t2.min_cpu, t2.memory_size, t2.log_disk_size, t2.max_iops, t2.min_iops, t2.iops_weight
            from oceanbase.dba_ob_resource_pools as t1 join oceanbase.dba_ob_unit_configs as t2  on t1.unit_config_id = t2.unit_config_id and t1.tenant_id=%s
          '''
    res = primary_cursor.fetchone(sql, (primary_tenant_info['tenant_id'], ))
    if res is False:
        error('Check primary tenant info failed.')
        return
    res['max_cpu'] = int(res['max_cpu'])
    res['min_cpu'] = int(res['min_cpu'])
    res['unit_num'] = int(res['unit_count'])
    res['primary_deploy_name'] = primary_deploy_name
    res['primary_tenant'] = primary_tenant
    plugin_context.set_variable('primary_tenant_info', res)
    cluster_configs[standby_deploy_name] = current_cluster_config
    plugin_context.set_variable('cluster_configs', cluster_configs)

    # Validate the SERVICE restore source before creating or modifying the
    # standbyro user.  A mismatched loopback identity must fail without
    # leaving any tenant user, unit, or resource pool behind.
    sql = '''select group_concat(host separator ";") as ip_list from (select concat(svr_ip,":",SQL_PORT) as host  from oceanbase.cdb_ob_access_point where tenant_name=%s)'''
    res = primary_cursor.fetchone(sql, (primary_tenant, ))
    if not res or not res.get('ip_list'):
        error('ip_list query error.')
        return
    try:
        restore_source_endpoints = ';'.join(
            ObserverIdentity.externalize_sql_endpoint(
                primary_cluster_config, endpoint)
            for endpoint in res['ip_list'].split(';'))
    except ObserverIdentityError as e:
        error(str(e))
        return
    plugin_context.set_variable(
        'restore_source_endpoints', restore_source_endpoints)

    saved_passwords = primary_cluster_config.get_component_attr('standbyro_password') or {}
    standbyro_password = standbyro_password_input or saved_passwords.get(primary_tenant)
    show_db_sql = 'show databases like "oceanbase"' if mode == 'mysql' else "SELECT username FROM all_users WHERE username = 'SYS'"
    if role == 'STANDBY':
        if not standbyro_password:
            error('Supply the existing standbyro password with --standbyro-password for the upstream standby tenant.')
            return
        if not replicated_standbyro_ready(primary_cursor, primary_tenant, mode, standbyro_password,
                                          restore_source_endpoints, stdio,
                                          retry=standbyro_password == saved_passwords.get(primary_tenant)):
            error('standbyro is not ready on upstream standby tenant {}:{}. Check replication, '
                  'the standbyro password and grants on the primary, then retry.'.format(primary_deploy_name, primary_tenant))
            return
    elif not standbyro_password or not exec_sql_in_tenant(
            'select 1' if mode == 'mysql' else 'select 1 from DUAL',
            primary_cursor, primary_tenant, mode, user='standbyro',
            password=standbyro_password, print_exception=False, retries=2,
            exec_type='fetchone', cluster_config=primary_cluster_config):
        # can not connect to tenant with standbyro user, try to connect to tenant with root user
        if exec_sql_in_tenant(
                'select 1' if mode == 'mysql' else 'select 1 from DUAL',
                primary_cursor, primary_tenant, mode, password=root_password,
                print_exception=False, retries=2, exec_type='fetchone',
                cluster_config=primary_cluster_config):
            # if standbyro exists ?
            sql = "select * from oceanbase.__all_user where user_name = 'standbyro'" if mode == 'mysql' else "select * from SYS.ALL_USERS where username = 'standbyro'"
            if exec_sql_in_tenant(
                    sql, primary_cursor, primary_tenant, mode,
                    password=root_password, print_exception=False, retries=1,
                    exec_type='fetchone', cluster_config=primary_cluster_config):
                error("Authentication failed because the standbyro user already exists but the password is incorrect. Please re-create the tenant with ' --standbyro-password=xxxxxx'")
                return
            # create standbyro
            if not standbyro_password:
                standbyro_password = ConfigUtil.get_random_pwd_by_total_length()
            sql = f"""CREATE USER standbyro IDENTIFIED BY "{standbyro_password}" """
            if not exec_sql_in_tenant(
                    sql, primary_cursor, primary_tenant, mode,
                    password=root_password, retries=1,
                    cluster_config=primary_cluster_config):
                error('Create standbyro user failed')
                return
            if mode == "oracle":
                sql = "GRANT CREATE SESSION TO standbyro"
                if not exec_sql_in_tenant(
                        sql, primary_cursor, primary_tenant, mode,
                        password=root_password, retries=1,
                        cluster_config=primary_cluster_config):
                    error("Grant create session failed")
                    return
                sql = "GRANT STANDBY_REPLICATION TO standbyro"
                if not exec_sql_in_tenant(
                        sql, primary_cursor, primary_tenant, mode,
                        password=root_password, retries=1,
                        cluster_config=primary_cluster_config):
                    error("Grant STANDBY_REPLICATION failed")
                    return

        else:
            # can not connect to tenant with root user,need user supply password
            error("Authentication failed because the root_password is invalid for the primary tenant. Please re-create the tenant with '--tenant-root-password=xxxxxx'")
            return

    # GRANT oceanbase to standbyro
    grant_sql = "GRANT SELECT ON %s.* TO standbyro;" % ("oceanbase" if mode == "mysql" else "SYS")
    if role == 'PRIMARY' and not exec_sql_in_tenant(
            show_db_sql, primary_cursor, primary_tenant, mode, user='standbyro',
            password=standbyro_password, print_exception=False, retries=1,
            exec_type='fetchone', cluster_config=primary_cluster_config) and \
        not exec_sql_in_tenant(
            grant_sql, primary_cursor, primary_tenant, mode,
            password=root_password, retries=3,
            cluster_config=primary_cluster_config):
        error('Grant standbyro failed')
        return

    standbyro_password_dict = primary_cluster_config.get_component_attr('standbyro_password')
    if standbyro_password_dict:
        standbyro_password_dict[primary_tenant] = standbyro_password
    else:
        standbyro_password_dict = {primary_tenant: standbyro_password}
    if not primary_cluster_config.update_component_attr('standbyro_password', standbyro_password_dict, save=True):
        error('Dump standbyro password failed.')
        return

    plugin_context.set_variable('standbyro_password', standbyro_password)
    stdio.stop_loading('succeed')
    return plugin_context.return_true()
