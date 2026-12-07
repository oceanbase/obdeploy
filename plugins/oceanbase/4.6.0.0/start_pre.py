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
import json
import os.path
from tool import FileUtil
from collections import OrderedDict
from shlex import quote

import const
from _deploy import ObserverIdentity, ObserverIdentityError


def construct_opts(server_config, param_list, rs_list_opt, cfg_url, cmd, need_bootstrap, home_path=None):
    not_opt_str = OrderedDict({
                'mysql_port': '-p',
                'rpc_port': '-P',
                'zone': '-z',
                'nodaemon': '-N',
                'appname': '-n',
                'cluster_id': '-c',
                'data_dir': '-d',
                'devname': '-i',
                'syslog_level': '-l',
                'ipv6': '-6',
                'mode': '-m',
                'scn': '-f',
                'local_ip': '-I'
            })
    # shared_storage_info is ObD-meta consumed only by bootstrap.py
    # (ALTER SYSTEM BOOTSTRAP ... SHARED_STORAGE_INFO). Do not forward it
    # to observer via -o, or observer will reject the unknown parameter.
    not_cmd_opt = [
        'home_path', 'obconfig_url', 'root_password', 'proxyro_password', 'scenario',
        'redo_dir', 'clog_dir', 'ilog_dir', 'slog_dir', '$_zone_idc', 'production_mode',
        'ocp_monitor_tenant', 'ocp_monitor_username', 'ocp_monitor_password', 'ocp_monitor_db', 'binlog_meta_tenant',
        'ocp_meta_tenant', 'ocp_meta_username', 'ocp_meta_password', 'ocp_meta_db', 'ocp_agent_monitor_password', 'ocp_root_password', 'obshell_port',
        'shared_storage_info', 'bootstrap_timeout'
    ]
    # Changed values can be defaults absent from the explicit server config.
    get_value = lambda key: "'%s'" % param_list[key] if isinstance(param_list[key], str) else param_list[key]
    opt_str = []
    for key in param_list:
        if key not in not_cmd_opt and key not in not_opt_str and not key.startswith('ocp_meta_tenant_'):
            value = get_value(key)
            opt_str.append('%s=%s' % (key, value))
    if need_bootstrap:
        if cfg_url:
            opt_str.append('obconfig_url=\'%s\'' % cfg_url)
        else:
            cmd.append(rs_list_opt)
    param_list['mysql_port'] = server_config['mysql_port']
    for key in not_opt_str:
        if key in param_list:
            # If -d parameter (data_dir) is present, use home_path + '/store'
            if key == 'data_dir' and home_path:
                value = "'%s/store'" % home_path
            else:
                value = get_value(key)
            cmd.append('%s %s' % (not_opt_str[key], value))
    if len(opt_str) > 0:
        cmd.append('-o %s' % ','.join(opt_str))


def start_pre(plugin_context, *args, **kwargs):
    new_cluster_config = kwargs.get('new_cluster_config')
    cluster_config = new_cluster_config if new_cluster_config else plugin_context.cluster_config
    clients = plugin_context.clients
    stdio = plugin_context.stdio
    options = plugin_context.options
    repositories = plugin_context.repositories
    cfg_url = plugin_context.get_variable('cfg_url', None)
    try:
        identity = ObserverIdentity.marker(cluster_config)
    except ObserverIdentityError as e:
        stdio.error(str(e))
        return plugin_context.return_false()
    loopback_identity = bool(identity)
    planned_identity = bool(identity and identity['state'] == const.OBSERVER_IDENTITY_PLANNED)
    if loopback_identity and cluster_config.added_servers:
        stdio.error('scale-out is not supported for standalone loopback identity')
        return plugin_context.return_false()
    if loopback_identity:
        cfg_url = ''
    root_servers = {}
    clusters_cmd = {}
    if cluster_config.added_servers:
        scale_out = True
        need_bootstrap = False
    else:
        scale_out = False
        need_bootstrap = True

    # oceanbase.ai + oblogservice gate: same as start_check_pre / bootstrap.
    # When both conditions hold, enable_logservice must be forwarded to the
    # observer command line so the started observer negotiates with the
    # external logservice. We inject it into server_config below so the
    # existing "-o key=value" flow picks it up regardless of whether the
    # user set it at global or per-server scope in yaml.
    global_conf = cluster_config.get_global_conf()
    ai_logservice_enabled = (
        cluster_config.name in const.COMPS_OB_AI
        and bool(global_conf.get('enable_logservice'))
    )

    shared_storage = False
    if ai_logservice_enabled:
        for server in cluster_config.servers:
            server_config = cluster_config.get_server_conf(server)
            if server_config.get('mode') != 'shared_storage':
                continue
            shared_storage = True
            if not need_bootstrap or planned_identity:
                break
            data_dir = server_config.get('data_dir') or os.path.join(server_config['home_path'], 'store')
            # LogService-backed observers may have no local sys tenant CLOG.
            # The sys tenant's persisted storage log still lives on Observer.
            sstable = quote(os.path.join(data_dir, 'sstable'))
            result = clients[server].execute_command(
                'cd %s && find . -maxdepth 3 -path "./1_0/slog/*" -type f -size +0c -print -quit' % sstable)
            if not result:
                stdio.error('Failed to inspect shared-storage Observer state on %s in %s' % (server, data_dir))
                return plugin_context.return_false()
            if result.stdout.strip():
                need_bootstrap = False
                break

    scenario = cluster_config.get_global_conf_with_default().get('scenario')
    need_bootstrap and stdio.print('cluster scenario: %s' % scenario)
    for server in cluster_config.original_servers:
        config = cluster_config.get_server_conf(server)
        zone = config['zone']
        if zone not in root_servers:
            root_servers[zone] = '%s:%s:%s' % (ObserverIdentity.identity_ip(cluster_config, server), config['rpc_port'], config['mysql_port'])
    rs_list_opt  = '-r \'%s\'' % ';'.join([root_servers[zone] for zone in root_servers])

    path = ''
    for repository in repositories:
        if repository.name == cluster_config.name:
            path = repository.repository_dir
            break
    optimize_data = {}
    default_parameters_json = f'{path}/etc/default_parameter.json'
    if os.path.exists(default_parameters_json):
        with FileUtil.open(default_parameters_json, 'rb') as f:
            optimize_data = json.load(f)
    else:
        stdio.verbose('default_parameter.json not found, no optimize ')

    def _optimize():
        for default_parameters in optimize_data:
            if default_parameters['scenario'] == scenario:
                if 'parameters' in default_parameters:
                    for parameter in default_parameters['parameters']['cluster']:
                        stdio.verbose('update %s to %s because of scenario' % (parameter['name'], parameter['value']))
                        if not parameter['name'] in server_config:
                            server_config[parameter['name']] = parameter['value']

    for server in cluster_config.servers:
        client = clients[server]
        server_config = cluster_config.get_server_conf(server)
        if loopback_identity:
            # local_ip is a launch-only identity override.  Never let it leak
            # into ClusterConfig's cached configuration or config.yaml.
            server_config = dict(server_config)
        home_path = server_config['home_path']

        start_parameters = {}
        if new_cluster_config:
            old_config = plugin_context.cluster_config.get_server_conf_with_default(server)
            new_config = new_cluster_config.get_server_conf_with_default(server)
            old_explicit_config = plugin_context.cluster_config.get_server_conf(server)
            new_explicit_config = new_cluster_config.get_server_conf(server)
            for key in new_config:
                param_value = new_config[key]
                newly_explicit = key in new_explicit_config and key not in old_explicit_config
                if key not in old_config or old_config[key] != param_value or newly_explicit:
                    start_parameters[key] = param_value
        else:
            start_parameters = server_config

        if not server_config.get('data_dir'):
            server_config['data_dir'] = '%s/store' % home_path

        if loopback_identity:
            server_config['local_ip'] = identity['ip']
            start_parameters['local_ip'] = identity['ip']
        elif not server_config.get('local_ip') and not server_config.get('devname'):
            server_config['local_ip'] = server.ip

        # Guarantee enable_logservice=true reaches observer for oceanbase.ai +
        # oblogservice deploys. Global switch is the source of truth; if the
        # per-server dict didn't already carry it (e.g. user set it globally
        # instead of per-server, or the reload flow filtered it out), inject
        # it here so construct_opts emits `-o enable_logservice=True`.
        if ai_logservice_enabled:
            server_config['enable_logservice'] = True
            if start_parameters is not server_config:
                start_parameters['enable_logservice'] = True

        if not planned_identity and client.execute_command('ls {}/{}/'.format(server_config['data_dir'], plugin_context.get_variable('clog_sub_dir'))).stdout.strip():
            need_bootstrap = False

        remote_pid_path = '%s/run/observer.pid' % home_path
        remote_pid = client.execute_command('cat %s' % remote_pid_path).stdout.strip()
        if remote_pid:
            if client.execute_command('ls /proc/%s' % remote_pid):
                continue

        stdio.verbose('%s start command construction' % server)
        if not planned_identity and not getattr(options, 'with_parameter', False) and client.execute_command('ls %s/etc/observer.config.bin' % home_path):
            use_parameter = False
        else:
            use_parameter = True

        cmd = []
        if use_parameter:
            optimize_scenario = ['express_oltp', 'complex_oltp', 'olap', 'htap', 'kv']
            if scenario in optimize_scenario:
                _optimize()
            construct_opts(server_config, start_parameters, rs_list_opt, cfg_url, cmd, need_bootstrap, home_path)
        else:
            cmd.append('-p %s' % server_config['mysql_port'])

        clusters_cmd[server] = 'cd %s; %s/bin/observer %s' % (home_path, home_path, ' '.join(cmd))

    plugin_context.set_variable('scale_out', scale_out)
    plugin_context.set_variable('need_bootstrap', need_bootstrap)
    plugin_context.set_variable('shared_storage_recovery', shared_storage and not need_bootstrap and not scale_out)
    plugin_context.set_variable('clusters_cmd', clusters_cmd)

    return plugin_context.return_true()
