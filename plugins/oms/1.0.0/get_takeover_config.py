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

import ipaddress
import json
import os.path
import re
from contextlib import ExitStack
from shlex import quote

import const
from _rpm import Version
from oms_scale_out import RemoteRuntimeError, container_image_ref
from ssh import SshClient, SshConfig
from tool import docker_run_sudo_prefix, YamlLoader, Cursor


def get_clients(host, username, password, port, stdio):
    client = SshClient(
        SshConfig(
            host,
            username,
            password,
            None,
            port,
            timeout=10
        ),
        stdio=stdio
    )
    if not client.connect(stdio_func='warn'):
        return None
    return client


def get_takeover_config(plugin_context, ssh_info, container_name, *args, **kwargs):

    with ExitStack() as resources:
        return _discover(plugin_context, ssh_info, container_name, resources, kwargs.get('for_scale_out', False))


def _bind_mounts(inspect):
    # Only bind mounts have host paths that OBD can safely reuse.
    mounts = {item['Destination']: item['Source'] for item in inspect.get('Mounts', [])
              if item['Type'] == 'bind'}
    for bind in inspect['HostConfig'].get('Binds') or []:
        source, destination = bind.split(':')[:2]
        if os.path.isabs(source):
            mounts.setdefault(destination, source)
    return mounts


def _mount_root(config_path):
    directory = os.path.dirname(config_path)
    return os.path.dirname(directory) if config_path.endswith('/run/config.yaml') else directory


def _node_paths(mounts):
    return {key: mounts.get(path, '') for key, path in (
        ('config_mount_path', '/home/admin/conf/config.yaml'),
        ('run_mount_path', '/home/ds/run'),
        ('logs_mount_path', '/home/admin/logs'),
        ('store_mount_path', '/home/ds/store'),
    )}


def _discover(plugin_context, ssh_info, container_name, resources, for_scale_out):
    def inspect_container(client):
        prefix = docker_run_sudo_prefix(client)
        ret = client.execute_command('%sdocker inspect %s --format "{{json .}}"' % (prefix, quote(container_name)))
        return json.loads(ret.stdout.strip()) if ret else {}

    stdio = plugin_context.stdio
    client = get_clients(ssh_info['host'], ssh_info['username'], ssh_info['password'], ssh_info['port'], stdio)
    if not client:
        stdio.error('Failed to connect to the %s.' % ssh_info['host'])
        error = 'connect info error!'
        return plugin_context.return_false(error=error)

    resources.callback(client.close)
    prefix = docker_run_sudo_prefix(client)
    if not client.execute_command('%sdocker --version' % prefix):
        stdio.error('%s: docker is not installed' % ssh_info['host'])
        error = 'docker is not installed!'
        return plugin_context.return_false(error=error)

    docker_inspect_info = inspect_container(client)
    if not docker_inspect_info:
        return plugin_context.return_false(error='Cannot find the OMS container.')
    try:
        image = container_image_ref(client, prefix, docker_inspect_info, for_scale_out)
    except RemoteRuntimeError:
        return plugin_context.return_false(error='Cannot determine the OMS image tag.', error_code='IMAGE')
    image_name, image_tag = image.rsplit(':', 1)
    mounts = _node_paths(_bind_mounts(docker_inspect_info))
    config_mount_path = mounts['config_mount_path']

    global_keys = ['oms_meta_host', 'oms_meta_port', 'oms_meta_user', 'oms_meta_password', 'drc_rm_db', 'drc_cm_db', 'ghana_server_port', 'nginx_server_port', 'cm_server_port',
                   'supervisor_server_port', 'sshd_server_port', 'tsdb_service', 'tsdb_enabled', 'tsdb_url', 'tsdb_password', 'tsdb_username',
                   'apsara_audit_sls_access_key', 'apsara_audit_sls_access_secret', 'apsara_audit_sls_endpoint', 'apsara_audit_sls_ops_site_topic', 'apsara_audit_sls_user_site_topic']

    if for_scale_out:
        # Scale-out writes settings verbatim to each new node's config.yaml.
        global_keys = [key for key in global_keys if key != 'tsdb_enabled' and not key.startswith('apsara_audit_sls_')]

    region_keys = ['cm_url', 'cm_is_default', 'cm_location', 'cm_nodes', 'drc_cm_heartbeat_db', 'cm_region', 'cm_region_cn']
    cluster_config = {}
    yaml = YamlLoader()
    ret = client.execute_command('%sdocker exec -i %s cat /home/admin/conf/config.yaml' % (prefix, container_name))
    if not ret:
        stdio.error(ret.stderr)
        error = ret.stderr
        return plugin_context.return_false(error=error)
    config = yaml.load(ret.stdout.strip())

    try:
        cursor = Cursor(ip=config['oms_meta_host'], user=config['oms_meta_user'], port=int(config['oms_meta_port']), tenant='', password=config['oms_meta_password'], stdio=stdio,
                        connect_timeout=5, read_timeout=10, write_timeout=10)
    except Exception:
        stdio.error('Failed to connect to the metadb.')
        error = 'Failed to connect to the metadb.'
        return plugin_context.return_false(error=error)

    resources.callback(cursor.close)
    drc_rm_db = config['drc_rm_db']
    drc_cm_db = config['drc_cm_db']

    if for_scale_out and not all(re.fullmatch(r'[A-Za-z0-9_]+', db) for db in (drc_rm_db, drc_cm_db)):
        return plugin_context.return_false(error_code='METADB')
    regions = []
    cursor.execute('use `%s`;' % drc_rm_db.replace('`', '``'), raise_exception=True)
    regions_info = cursor.fetchall('select * from cluster_info;', raise_exception=True)
    cursor.execute('use `%s`;' % drc_cm_db.replace('`', '``'), raise_exception=True)
    cluster_group_info = cursor.fetchall('select id,name from resource_group;', raise_exception=True)
    all_ips = []
    for row in regions_info:
        region = {}
        region['cm_region'] = row['region']
        region['cm_region_cn'] = row['region_cn']
        region['cm_url'] = row['cm_url']
        region['cm_location'] = row['code']
        region['cm_is_default'] = True if int(row['is_default_cm']) == 1 else False
        groups = [group['id'] for group in cluster_group_info if str(row['code']) == str(group['name'])]
        if not groups or (for_scale_out and len(groups) != 1):
            return plugin_context.return_false(error='Cannot identify the OMS resource group.', error_code='TOPOLOGY')
        ips_info = cursor.fetchall('select resource_group_id,ip from host where resource_group_id = %s;', [groups[0]], raise_exception=True)
        ips = [item['ip'] for item in ips_info]
        if for_scale_out:
            region['cm_location'] = int(region['cm_location'])
            if not ips or not region['cm_url'] or not region['cm_region'] or not 0 <= region['cm_location'] <= 127:
                return plugin_context.return_false(error_code='TOPOLOGY')
            for ip in ips:
                if str(ipaddress.IPv4Address(ip)) != ip or ip in all_ips:
                    return plugin_context.return_false(error_code='TOPOLOGY')
                all_ips.append(ip)
        else:
            all_ips.extend(ip for ip in ips if ip not in all_ips)
        region['cm_nodes'] = ips
        regions.append(region)

    if for_scale_out and (ssh_info['host'] not in all_ips or sum(r['cm_is_default'] for r in regions) != 1
                          or len({r['cm_location'] for r in regions}) != len(regions)):
        return plugin_context.return_false(error_code='TOPOLOGY')

    if for_scale_out:
        # Registration may precede group assignment. Never silently omit those
        # nodes or guess a region from their heartbeat.
        registered = cursor.fetchall(
            'select ip from host union select ip from host_status '
            'where gmt_modified >= NOW() - INTERVAL 5 MINUTE', raise_exception=True)
        if {row['ip'] for row in registered} != set(all_ips):
            return plugin_context.return_false(error_code='TOPOLOGY')

    # check nodes ssh login
    clients = []
    failed_ips = []
    for ip in all_ips:
        client = get_clients(ip, ssh_info['username'], ssh_info['password'], ssh_info['port'], stdio)
        if not client:
            failed_ips.append(ip)
        else:
            resources.callback(client.close)
            clients.append(client)
    if failed_ips:
        stdio.error('Failed to connect to the %s.' % ','.join(failed_ips))
        error = 'Failed to connect to the %s.' % ','.join(failed_ips)
        return plugin_context.return_false(error=error)

    # check port and metadb name
    check_keys = ['ghana_server_port', 'nginx_server_port', 'cm_server_port', 'supervisor_server_port', 'sshd_server_port']
    node_mounts = {}
    for client in clients:
        prefix = docker_run_sudo_prefix(client)
        if not for_scale_out and not client.execute_command('ls %s' % quote(config_mount_path)):
            stdio.error('OMS multi-node mount_path must maintain consistency.')
            error = 'OMS multi-node mount_path must maintain consistency.'
            return plugin_context.return_false(error=error)
        ret = client.execute_command('%sdocker exec -i %s cat /home/admin/conf/config.yaml' % (prefix, container_name))
        if not ret:
            stdio.error(ret.stderr)
            error = ret.stderr
            return plugin_context.return_false(error=error)
        node_config = yaml.loads(ret.stdout.strip())
        for key in check_keys:
            # OMS images may quote ports while OBD writes YAML integers.
            if str(node_config[key]) != str(config[key]):
                stdio.error('OMS multi-node %s must maintain consistency.' % key)
                error = 'OMS multi-node %s must maintain consistency.' % key
                return plugin_context.return_false(error=error)
        inspected = inspect_container(client)
        binds = _bind_mounts(inspected)
        paths = _node_paths(binds)
        if for_scale_out:
            if any(path in binds for path in ('/etc/pki', '/etc/pki/nginx', '/etc/pki/nginx/oms_server.crt',
                                               '/etc/pki/nginx/oms_server.key')):
                return plugin_context.return_false(error_code='TLS')
            ip = client.config.host
            if not all(os.path.isabs(path) for path in paths.values()):
                return plugin_context.return_false(error_code='MOUNTS')
            try:
                node_image = container_image_ref(client, prefix, inspected)
            except RemoteRuntimeError:
                return plugin_context.return_false(error_code='IMAGE')
            if node_image.rsplit(':', 1)[1] != image_tag or not inspected['State']['Running']:
                return plugin_context.return_false(error_code='IMAGE')
            if any(str(node_config.get(key)) != str(config[key]) for key in
                   ('oms_meta_host', 'oms_meta_port', 'oms_meta_user', 'drc_cm_db', 'drc_rm_db')):
                return plugin_context.return_false(error_code='METADB')
            region = next(r for r in regions if ip in r['cm_nodes'])
            heartbeat = node_config.get('drc_cm_heartbeat_db')
            if (int(node_config['cm_location']) != region['cm_location'] or not heartbeat
                    or region.get('drc_cm_heartbeat_db', heartbeat) != heartbeat):
                return plugin_context.return_false(error_code='TOPOLOGY')
            node_mounts[ip] = paths
        elif _mount_root(paths['config_mount_path']) != _mount_root(config_mount_path):
            stdio.error('OMS multi-node mount_path must maintain consistency.')
            return plugin_context.return_false(error='OMS multi-node mount_path must maintain consistency.')
        for region in regions:
            if not region.get('drc_cm_heartbeat_db'):
                if str(region['cm_location']) == str(node_config['cm_location']) and node_config.get('drc_cm_heartbeat_db'):
                    region['drc_cm_heartbeat_db'] = node_config['drc_cm_heartbeat_db']

    if for_scale_out and len({r['drc_cm_heartbeat_db'] for r in regions}) != len(regions):
        return plugin_context.return_false(error_code='TOPOLOGY')

    # generate cluster config
    cluster_config['user'] = {}
    cluster_config['user']['username'] = ssh_info['username']
    cluster_config['user']['password'] = ssh_info['password']
    cluster_config['user']['port'] = ssh_info['port']
    global_config = {}
    if not for_scale_out:
        global_config.update(mounts)
    global_config['container_name'] = container_name
    cluster_config[const.COMP_OMS_CE] = {}
    oms_config = cluster_config[const.COMP_OMS_CE]
    # Existing bind paths belong to their nodes. New nodes must use the directory
    # entered in the scale-out form, including during precheck and recovery.
    oms_config.update(node_mounts)
    oms_config["type"] = "docker"
    oms_config["tag"] = image_tag
    if not for_scale_out and const.COMP_OMS_CE not in image_name and Version(image_tag) < Version('4.2.11'):
        image_name = image_name.replace(const.COMP_OMS, const.COMP_OMS_CE)
    oms_config["image_name"] = image_name
    oms_config['servers'] = all_ips
    settings = {}

    for key, value in config.items():
        if key in global_keys:
            global_config[key] = value
        elif key in region_keys:
            continue
        else:
            settings[key] = value

    global_config['regions'] = regions
    if settings:
        global_config['settings'] = settings
    oms_config['global'] = global_config

    return plugin_context.return_true(cluster_config=cluster_config, scale_out_validated=for_scale_out, servers=','.join(all_ips) if len(all_ips) > 1 else all_ips[0], version=image_tag)
