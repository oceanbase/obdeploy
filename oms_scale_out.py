# coding: utf-8

from __future__ import absolute_import, division, print_function

import base64
import copy
import errno
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import tempfile
import oms_config_transaction as transaction
import threading
import time
import uuid
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from shlex import quote
from urllib.parse import urlsplit

from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from _deploy import DefaultConfigParser, DeployConfigStatus
from _types import Capacity
from ssh import SshClient, SshConfig
from tool import YamlLoader, add_http_prefix, docker_run_sudo_prefix


REQUEST_KEY = 'scale_out'
REQUEST_ID_KEY = 'request_id'
REGION_KEYS = (
    'cm_location', 'cm_region', 'cm_region_cn', 'cm_url',
    'cm_is_default', 'cm_nodes', 'drc_cm_heartbeat_db',
    'health_tls_server_name', 'health_ca_file',
)
TSDB_KEYS = ('tsdb_service', 'tsdb_url', 'tsdb_username', 'tsdb_password', 'tsdb_enabled')
GLOBAL_KEYS = (
    'container_name', 'oms_meta_host', 'oms_meta_port', 'oms_meta_user',
    'oms_meta_password', 'drc_rm_db', 'drc_cm_db', 'tsdb_service',
    'tsdb_url', 'tsdb_username', 'tsdb_password', 'ghana_server_port',
    'nginx_server_port', 'cm_server_port', 'supervisor_server_port',
    'sshd_server_port', 'settings',
)


class OmsScaleOutError(Exception):
    pass


class ConflictError(OmsScaleOutError):
    pass


class WorkerBusy(ConflictError):
    pass


class OperationPending(ConflictError):
    def __init__(self, operation_id):
        super(OperationPending, self).__init__('Another OMS scale-out operation is active: %s' % operation_id)
        self.operation_id = operation_id


class RegionValidationError(OmsScaleOutError):
    def __init__(self, location, message, server_ip=None):
        location = str(location)
        server_ip = str(server_ip or '')
        suffix = ', server=%s' % server_ip if server_ip else ''
        super(RegionValidationError, self).__init__('region %s%s: %s' % (location, suffix, message))
        self.location = location
        self.server_ip = server_ip


class RemoteRuntimeError(OmsScaleOutError):
    pass


def normalize_cm_url(url):
    try:
        return add_http_prefix(url)
    except Exception:
        return str(url)


def shared_cm_url(value, location):
    url = normalize_cm_url(value.strip()) if isinstance(value, str) else ''
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ''
        if (not re.fullmatch(r'https?://(?:[\w.-]+|\[[\da-fA-F:]+\])(?::\d+)?/?', url, re.ASCII)
                or len(url) > 128 or not host or parsed.port == 0 or host.rstrip('.').lower() == 'localhost'):
            raise ValueError
        if re.fullmatch(r'[\d.]+', host) or ':' in host:
            address = ipaddress.ip_address(host)
            if address.is_loopback or address.is_unspecified or address.is_multicast:
                raise ValueError
        elif not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                     for label in host.rstrip('.').split('.')):
            raise ValueError
    except ValueError:
        raise RegionValidationError(location, 'cm_url must be an HTTP(S) address with a valid port.')
    return url


def request_digest(component_name, normalized):
    return hashlib.sha256(
        json.dumps({'component': component_name, 'spec': normalized}, sort_keys=True).encode('utf-8')
    ).hexdigest()


def normalize_spec(spec, precheck_only=False):
    if not isinstance(spec, dict) or len(spec) != 1:
        raise OmsScaleOutError('OMS scale-out must contain exactly one OMS component.')
    component_name = next(iter(spec))
    if component_name not in ('oms', 'oms-ce'):
        raise OmsScaleOutError('%s is not an OMS component.' % component_name)
    component_spec = copy.deepcopy(spec[component_name])
    if not isinstance(component_spec, dict):
        raise OmsScaleOutError('The %s.scale_out field must be a mapping.' % component_name)
    operation = component_spec.pop(REQUEST_KEY, None)
    if not isinstance(operation, dict):
        raise OmsScaleOutError('The %s.%s field is required.' % (component_name, REQUEST_KEY))
    request_id = str(operation.get(REQUEST_ID_KEY, '')).strip()
    if not request_id:
        raise OmsScaleOutError('The %s.%s field is required.' % (REQUEST_KEY, REQUEST_ID_KEY))
    mode = operation.get('mode')
    request_mode = operation.get('request_mode')
    if request_mode in ('resume', 'commit') and not operation.get('servers'):
        mode = operation['mode'] = 'add_nodes'
    if mode not in ('add_nodes', 'add_region'):
        raise OmsScaleOutError('Unsupported scale-out mode: %s' % mode)
    locations = set()
    servers = []
    location_settings = {}
    item_keys_by_location = {}
    health_override_locations = set()
    shorthand_location = operation.get('cm_location')
    request_servers = component_spec.pop('servers', [])
    if request_mode in ('resume', 'commit') and not request_servers and not operation.get('servers'):
        request_servers = operation.pop('servers', [])
    for item in request_servers:
        if isinstance(item, dict):
            if shorthand_location is not None:
                raise OmsScaleOutError('Do not mix server cm_location with scale_out.cm_location.')
            server_ip = str(item.get('ip', '')).strip()
            location = item.get('cm_location')
        else:
            server_ip = str(item).strip()
            location = shorthand_location
        if not server_ip:
            raise OmsScaleOutError('Every scale-out server requires an IP address.')
        try:
            ipaddress.ip_address(server_ip)
        except ValueError:
            raise OmsScaleOutError('Invalid IP address: %s' % server_ip)
        if location is None:
            raise OmsScaleOutError('Missing cm_location for %s.' % server_ip)
        try:
            location_id = int(location)
        except (TypeError, ValueError):
            raise OmsScaleOutError('Invalid cm_location for %s.' % server_ip)
        if location_id in locations:
            raise OmsScaleOutError('Each existing region may add at most one node in this release.')
        locations.add(location_id)
        location_settings.setdefault(location, set())
        server = {'ip': server_ip, 'cm_location': location}
        if mode == 'add_nodes' and isinstance(item, dict) and 'cm_url' in item:
            server['cm_url'] = item['cm_url']
        for key in ('health_tls_server_name', 'health_ca_file'):
            if key in item:
                location_settings[location].add(key)
                if key == 'health_ca_file' and not item.get(key):
                    raise OmsScaleOutError('health_ca_file cannot be empty for %s.' % server_ip)
        server.update({key: item[key] for key in ('health_tls_server_name', 'health_ca_file') if key in item})
        if location in item_keys_by_location and item_keys_by_location[location] != set(server):
            raise OmsScaleOutError('Health TLS settings must be consistent within a region.')
        item_keys_by_location[location] = set(server)
        servers.append(server)
    if not servers and not precheck_only:
        request_mode = operation.get('request_mode')
        if request_mode not in ('resume', 'commit'):
            raise OmsScaleOutError('At least one scale-out server is required.')
        request_servers = []
        operation['mode'] = 'add_nodes'
        operation['targets'] = []
    if mode == 'add_region':
        if len(servers) != 1 or shorthand_location is None:
            raise OmsScaleOutError('add_region requires exactly one server and scale_out.cm_location.')
        required = ('cm_region', 'cm_url', 'drc_cm_heartbeat_db')
        missing = [key for key in required if not operation.get(key)]
        if missing:
            raise OmsScaleOutError('add_region requires %s.' % ', '.join(missing))
        # Precheck responses include both the operation and the proposed topology.
        if not isinstance(operation['cm_url'], str) or '@' in operation['cm_url']:
            raise RegionValidationError(shorthand_location, 'cm_url must be a URL without credentials.')
        operation['cm_url'] = operation['cm_url'].strip()
        operation['cm_is_default'] = False
    if len(location_settings) > 1:
        for key in ('cm_region', 'cm_region_cn', 'cm_url', 'drc_cm_heartbeat_db',
                    'health_tls_server_name', 'health_ca_file'):
            if key in operation:
                raise OmsScaleOutError('Multi-region scale-out cannot use operation-level %s.' % key)
        for location, keys in location_settings.items():
            if any(key in operation for key in keys):
                raise OmsScaleOutError('Multi-region scale-out cannot use operation-level health settings.')
            if keys:
                health_override_locations.add(location)
    elif len(location_settings) == 1:
        location = next(iter(location_settings))
        health_override_locations.add(location)
    if health_override_locations:
        for server in servers:
            if server['cm_location'] not in health_override_locations:
                if any(key in server for key in ('health_tls_server_name', 'health_ca_file')):
                    raise OmsScaleOutError('Health TLS settings must be grouped by region.')
    if shorthand_location is not None and len(locations) > 1:
        raise OmsScaleOutError('Do not use scale_out.cm_location for multi-region scale-out.')
    operation = {key: value for key, value in operation.items() if key not in ('servers', 'cm_nodes')}
    operation['targets'] = servers
    return component_name, {
        'operation': operation,
        'servers': servers,
        'node_configs': component_spec,
    }


def merge_oms_spec(cluster_config, spec):
    component_name, normalized = normalize_spec(spec)
    src_data = cluster_config.parser.from_cluster_config(cluster_config)
    config = copy.deepcopy(src_data['config'])
    ordinary_config = {
        'servers': [item['ip'] for item in normalized['servers']],
    }
    ordinary_config.update(copy.deepcopy({key: value for key, value in normalized['node_configs'].items() if key != 'global'}))
    return component_name, normalized, DefaultConfigParser.merge_config(
        component_name, config, ordinary_config
    )


def create_target_client(cluster_config, ip, timeout=None, force_ssh=False):
    user_config = cluster_config._deploy_config.user
    client = SshClient(
        SshConfig(ip, user_config.username, user_config.password, user_config.key_file,
                  user_config.port, timeout or user_config.timeout),
        stdio=cluster_config._deploy_config.stdio, force_ssh=force_ssh,
    )
    if not client.connect(stdio_func='error'):
        raise RemoteRuntimeError('%s: SSH connection failed.' % ip)
    return client


def container_image_ref(client, prefix, data, for_scale_out=True):
    image = (data.get('Config') or {}).get('Image') or ''
    if ':' not in image.rsplit('/', 1)[-1] or image.startswith('sha256:') or '@' in image:
        # Older containers were started by ID. Resolve their local tags without comparing IDs.
        if not data.get('Image'):
            raise RemoteRuntimeError('Cannot determine the OMS image tag.')
        result = client.execute_command('%sdocker image inspect %s --format "{{json .RepoTags}}"' %
                                        (prefix, quote(data['Image'])))
        tags = (json.loads(result.stdout.strip()) or []) if result else []
        image = next((tag for tag in tags if 'oms' in tag), tags[0] if tags else '')
    if not image or (for_scale_out and not re.fullmatch(
            r'[A-Za-z0-9][A-Za-z0-9._:/-]*:[A-Za-z0-9_][A-Za-z0-9_.-]*', image)):
        raise RemoteRuntimeError('Cannot determine the OMS image tag.')
    return image


def target_image_ref(client, prefix, image):
    # Prefer the original repository. A mirror may use another registry or namespace.
    result = client.execute_command('%sdocker image ls --format "{{.Repository}}:{{.Tag}}"' % prefix)
    if not result:
        raise RemoteRuntimeError('Could not list the target Docker images.')
    refs = result.stdout.splitlines()
    if image in refs:
        return image
    # Never select an unrelated product that happens to have the same tag.
    name_and_tag = image.rsplit('/', 1)[-1]
    matches = [ref for ref in refs if ref.rsplit('/', 1)[-1] == name_and_tag]
    if not matches:
        tag = name_and_tag.rsplit(':', 1)[1]
        matches = [ref for ref in refs if ref.rsplit('/', 1)[-1] in ('oms:' + tag, 'oms-ce:' + tag)]
    if len(matches) > 1:
        raise RemoteRuntimeError('Multiple target images match %s. Tag the intended image as %s.' %
                                 (name_and_tag, image))
    return matches[0] if matches else None


def running_container_identity(cluster_config, ip, timeout=None):
    container_name = target_server_config(cluster_config, ip)['container_name']
    with closing(create_target_client(cluster_config, ip, timeout)) as client:
        prefix = docker_run_sudo_prefix(client)
        result = client.execute_command('%sdocker inspect %s --format "{{json .}}"' % (prefix, quote(container_name)))
        if not result or not result.stdout.strip():
            raise RemoteRuntimeError('%s: OMS container %s not found.' % (ip, container_name))
        try:
            data = json.loads(result.stdout.strip())
        except Exception as error:
            raise RemoteRuntimeError('%s: invalid docker inspect output: %s' % (ip, error))
        state = (data.get('State') or {}).get('Status')
        if state != 'running':
            raise RemoteRuntimeError('%s: OMS container is %s.' % (ip, state))
        image = container_image_ref(client, prefix, data)
    return {
        'image': image,
        'operation_id': ((data.get('Config') or {}).get('Labels') or {}).get('obd.oms.operation'),
        'state': state,
        'container_name': container_name,
        'source_container_id': data.get('Id'),
        'binds': (data.get('HostConfig') or {}).get('Binds', []),
    }


def get_port_socket_inode(client, port):
    command = "ss -lntp | grep -E ':%s([[:space:]]|$)' || true" % port
    result = client.execute_command(command)
    return bool(result and result.stdout.strip())


def add_check(check_result, name, target_ip, result, message=None, evidence=None, **details):
    item = {'name': name, 'target_ip': target_ip, 'result': result, 'message': message}
    if evidence:
        item['evidence'] = evidence
    item.update(details)
    check_result.append(item)


def check_target_container(client, target_ip, container_name, prefix=None):
    check = {'name': 'container', 'target_ip': target_ip}
    try:
        if prefix is None:
            prefix = docker_run_sudo_prefix(client)
        # Compare literal names, including stopped containers. Docker's name filter uses regexes.
        result = client.execute_command('%sdocker ps -a --format "{{.Names}}"' % ('sudo -n ' if prefix else ''))
    except Exception:
        result = None
    # Docker accepts a leading slash in --name but omits it in the listing.
    name = str(container_name or '')
    if name.startswith('/'):
        name = name[1:]
    if not result or not name:
        check.update(result='FAILED', message_code='CONTAINER_PROBE_FAILED',
                     message='Could not check the target container name.')
    elif name in result.stdout.splitlines():
        check.update(result='FAILED', message_code='CONTAINER_NAME_OCCUPIED', detail=str(container_name),
                     message='Container name %s is already in use.' % container_name)
    else:
        check.update(result='PASSED', message='The container name is available.')
    return check


def prepare_region_target(cluster_config, target_ip, old_identity, check_result):
    client = create_target_client(cluster_config, target_ip)
    client.disable_local(stdio=getattr(getattr(cluster_config, '_deploy_config', None), 'stdio', None))
    add_check(check_result, 'ssh', target_ip, 'PASSED')
    prefix = docker_run_sudo_prefix(client)
    if not client.execute_command('%sdocker info >/dev/null 2>&1' % prefix):
        add_check(check_result, 'docker', target_ip, 'FAILED', 'Docker daemon is unavailable.')
        return client
    add_check(check_result, 'docker', target_ip, 'PASSED')
    image = target_image_ref(client, prefix, old_identity['image'])
    if not image:
        add_check(check_result, 'image', target_ip, 'FAILED', 'Image %s is missing.' % old_identity['image'])
        return client
    add_check(check_result, 'image', target_ip, 'PASSED', None, {'image': image})

    server_config = target_server_config(cluster_config, target_ip)
    check_result.append(check_target_container(client, target_ip, server_config.get('container_name'), prefix))
    for key in ('ghana_server_port', 'nginx_server_port', 'cm_server_port',
                'supervisor_server_port', 'sshd_server_port'):
        port = int(server_config[key])
        if get_port_socket_inode(client, port):
            add_check(check_result, 'port', target_ip, 'FAILED', 'Port %s is occupied.' % port)
        else:
            add_check(check_result, 'port', target_ip, 'PASSED', None, {'port': port})

    check_target_directories(client, target_ip, server_config, check_result)
    return client


def check_target_directories(client, target_ip, server_config, check_result):
    directories, config_path = target_mount_paths(server_config)
    explicit_mounts = [server_config.get(key) for key in
                       ('logs_mount_path', 'run_mount_path', 'store_mount_path')]
    if any(explicit_mounts) and not all(explicit_mounts):
        add_check(check_result, 'directory', target_ip, 'FAILED',
                  'logs_mount_path, run_mount_path and store_mount_path must all be configured.',
                  message_code='INCOMPLETE_MOUNTS')
        return
    if not any(explicit_mounts) and not server_config.get('mount_path'):
        add_check(check_result, 'directory', target_ip, 'FAILED', 'mount_path is required.',
                  message_code='MISSING_MOUNT')
        return
    mount_roots = directories if all(explicit_mounts) else [server_config['mount_path']]
    for path in mount_roots:
        check_target_path(client, target_ip, path, check_result, empty=True)
    if target_path_exists(client, config_path):
        add_check(check_result, 'directory', target_ip, 'FAILED', 'Config path exists: %s.' % config_path,
                  message_code='CONFIG_PATH_EXISTS', detail=config_path)
    else:
        check_target_path(client, target_ip, os.path.dirname(config_path) or '.', check_result)


def target_server_config(cluster_config, target_ip):
    server = next(item for item in cluster_config.servers if item.ip == target_ip)
    config = cluster_config.get_server_conf_with_default(server)
    config = config if isinstance(config, dict) else {}
    branch_config = getattr(cluster_config, "scale_out_node_configs", None) or {}
    config.update(copy.deepcopy(branch_config.get(target_ip, {})))
    return config


def target_mount_paths(server_config):
    mount_path = server_config.get('mount_path') or ''
    logs_path = server_config.get('logs_mount_path') or os.path.join(mount_path, 'logs')
    run_path = server_config.get('run_mount_path') or os.path.join(mount_path, 'run')
    store_path = server_config.get('store_mount_path') or os.path.join(mount_path, 'store')
    config_path = server_config.get('config_mount_path') or os.path.join(run_path, 'config.yaml')
    return (logs_path, run_path, store_path), config_path


def target_path_exists(client, path):
    # A failed SSH command can also return 1. Require a complete reply before trying the parent.
    result = client.execute_command(
        'if test -e {0} || test -L {0}; then echo present; else echo absent; fi'.format(quote(path)))
    if not result or result.stdout.strip() not in ('present', 'absent'):
        raise RemoteRuntimeError('Could not check the target path: %s.' % path)
    return result.stdout.strip() == 'present'


def check_target_path(client, target_ip, path, checks, empty=False):
    ancestor = path
    while not target_path_exists(client, ancestor):
        parent = os.path.dirname(ancestor) or '.'
        if parent == ancestor:
            break
        ancestor = parent
    escaped = quote(ancestor)
    if not client.execute_command('test -d {0} && test -r {0} && test -w {0} && test -x {0}'.format(escaped)):
        add_check(checks, 'directory', target_ip, 'FAILED', 'Directory %s is not accessible.' % ancestor,
                  message_code='DIRECTORY_INACCESSIBLE', detail=ancestor)
        return
    if empty and ancestor == path:
        listing = client.execute_command('ls -A -- %s' % escaped)
        if not listing:
            add_check(checks, 'directory', target_ip, 'FAILED', 'Directory %s is not accessible.' % path,
                      message_code='DIRECTORY_INACCESSIBLE', detail=path)
            return
        if listing.stdout:
            add_check(checks, 'directory', target_ip, 'FAILED', 'Directory is not empty: %s.' % path,
                      message_code='DIRECTORY_NOT_EMPTY', detail=path)
            return
    add_check(checks, 'directory', target_ip, 'PASSED', None, {'path': path})
    free_space = client.execute_command("df -BG -- %s | awk 'NR==2 {print $4}'" % escaped).stdout.strip()
    try:
        available = Capacity(free_space).bytes
    except (TypeError, ValueError):
        available = 0
    if available < 50 << 30:
        add_check(checks, 'capacity', target_ip, 'FAILED', 'Available capacity below 50G at %s.' % ancestor,
                  message_code='DIRECTORY_CAPACITY', detail=ancestor)
    else:
        add_check(checks, 'capacity', target_ip, 'PASSED', None, {'path': ancestor, 'available_bytes': available})


# OMS imports drc_cm_hb_schema.sql (CREATE/ALTER TABLE) and seeds sequence
# before the CM starts reading, writing and pruning heartbeat records.
HEARTBEAT_PRIVILEGES = ('CREATE', 'ALTER', 'SELECT', 'INSERT', 'UPDATE', 'DELETE')


def heartbeat_probe_sql(database, grants='SHOW GRANTS'):
    # Pass only hex digits from the requested database to the mysql client.
    name = "CONVERT(0x%s USING utf8mb4)" % database.encode('utf-8').hex()
    return ("SELECT 1; SELECT @@lower_case_table_names, "
            "EXISTS (SELECT 1 FROM information_schema.SCHEMATA WHERE "
            "IF(@@lower_case_table_names = 0, BINARY SCHEMA_NAME = BINARY {0}, "
            "BINARY LOWER(SCHEMA_NAME) = BINARY LOWER({0}))); "
            "SHOW VARIABLES LIKE 'partial_revokes'; "
            "SELECT IF(LOWER(VERSION()) LIKE '%oceanbase%', 'OceanBase', 'MySQL'); {1}").format(name, grants)


def heartbeat_grants(database, lines, ignore_case):
    # SHOW GRANTS is for the account matched on the new host. Never expose
    # raw output (some servers include authentication data).
    global_grants, revoked = set(), set()
    schema_grants = []
    literal = 'partial_revokes\tON' in lines
    for line in lines:
        match = re.match(r'^(GRANT|REVOKE) (.+?) ON (\*|`(?:``|[^`])+`|[\w$]+)\.\* (?:TO|FROM) ', line, re.I)
        if not match:
            continue
        action, names, scope = match.groups()
        permissions = {name.strip().upper() for name in names.split(',')}
        if permissions.intersection(('ALL PRIVILEGES', 'ALL')):
            permissions.update(HEARTBEAT_PRIVILEGES)
        if scope == '*':
            global_grants.update(permissions)
            continue

        # mysql --batch doubles backslashes. REVOKE and partial_revokes
        # use literal schema names, otherwise '_' and '%' are wildcards.
        if scope.startswith('`'):
            scope = scope[1:-1].replace('``', '`').replace('\\\\', '\\')
        pattern = re.escape(scope)
        if not literal and action.upper() == 'GRANT':
            pattern = ''.join('.*' if s == '%' else '.' if s == '_' else re.escape(s[-1])
                              for s in re.findall(r'\\.|.', scope))
        if re.fullmatch(pattern, database, re.I if ignore_case else 0):
            if action.upper() == 'REVOKE':
                revoked.update(permissions)
            else:
                schema_grants.append(permissions)

    # The server selects one matching database grant. SHOW GRANTS doesn't
    # guarantee selection order, so only rely on permissions common to all.
    effective = global_grants - revoked
    if schema_grants:
        effective.update(set.intersection(*schema_grants))
    return effective


def check_heartbeat_db(target, database, output):
    check = dict(name='heartbeat_db', target_ip=target['ip'], cm_location=int(target['cm_location']),
                 result='FAILED', detail=database, message_code='HEARTBEAT_PROBE_FAILED',
                 message='Could not verify permissions on heartbeat database %s.' % database)
    lines = output.decode('utf-8', errors='replace').splitlines()
    metadata = next((line for line in lines if re.fullmatch(r'[012]\t[01]', line)), None)
    if not metadata or not any(line.upper().startswith('GRANT ') for line in lines):
        return check
    case, exists = metadata.split('\t')
    privileges = heartbeat_grants(database, lines, case != '0')
    missing = [p for p in HEARTBEAT_PRIVILEGES if p not in privileges]
    # A database without grants can also be invisible to the current account.
    if exists == '0' and 'CREATE' in missing:
        check.update(message_code='HEARTBEAT_CREATE_DENIED',
                     message='Heartbeat database %s is not visible and OMS cannot create it.' % database)
    elif missing:
        detail = '%s (%s)' % (database, ', '.join(missing))
        check.update(message_code='HEARTBEAT_PRIVILEGES_MISSING', detail=detail,
                     message='Missing heartbeat database privileges: %s.' % detail)
    elif exists == '0':
        check.update(result='PASSED', message_code='HEARTBEAT_CREATABLE',
                     message='OMS can create heartbeat database %s.' % database)
    else:
        check.update(result='PASSED', message_code='HEARTBEAT_AVAILABLE',
                     message='OMS has the required privileges on heartbeat database %s.' % database)
    return check


def run_probe_with_stdin(client, args, data, timeout=20):
    if client.is_local():
        result = subprocess.run(args, input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=timeout)
        return result.returncode, result.stdout
    command = client.env_str + ' ' + ' '.join(quote(arg) for arg in args) + ' 2>&1'
    stdin, stdout, _ = client.ssh_client.exec_command(command, timeout=timeout)
    with closing(stdout.channel) as channel:
        stdin.write(data)
        stdin.flush()
        channel.shutdown_write()
        output = stdout.read()
        return channel.recv_exit_status(), output


# OceanBase lists role membership without expanding its grants. Ask the
# server to expand only the roles active for this login. Neither the account
# nor the role list is taken from the request or interpolated into the shell.
OCEANBASE_ROLE_GRANTS = (
    "SET @account = REPLACE(CURRENT_USER(), '`', '``'); "
    "SET @host = SUBSTRING_INDEX(@account, '@', -1); "
    "SET @grants = CAST(IF(CURRENT_ROLE() = 'NONE', 'SHOW GRANTS', "
    "CONCAT('SHOW GRANTS FOR `', LEFT(@account, CHAR_LENGTH(@account) - CHAR_LENGTH(@host) - 1), "
    "'`@`', @host, '` USING ', CURRENT_ROLE())) AS CHAR); PREPARE hb FROM @grants; EXECUTE hb"
)


def check_target_metadb(cluster_config, target, config, source_ip, database):
    ip = target['ip']
    check = {'name': 'metadb', 'target_ip': ip, 'cm_location': int(target['cm_location']),
             'result': 'FAILED'}
    message_code = 'METADB_TARGET_PROBE_FAILED'
    try:
        source_image = running_container_identity(cluster_config, source_ip, timeout=5)['image']
        with closing(create_target_client(cluster_config, ip, timeout=5)) as client:
            # The OMS image contains mysql and runs with host networking. Feed
            # the password over stdin, keeping it out of argv and Docker config.
            login = ('IFS= read -r -d "" MYSQL_PWD && export MYSQL_PWD && '
                     'exec timeout 10 mysql --no-defaults --protocol=TCP --connect-timeout=5 '
                     '--host="$1" --port="$2" --user="$3" --default-character-set=utf8mb4 '
                     '--batch --skip-column-names --execute="$4"')
            prefix = docker_run_sudo_prefix(client)
            image = target_image_ref(client, prefix, source_image)
            if not image:
                check.update(message_code='METADB_TARGET_IMAGE_MISSING', detail=source_image,
                             message='%s: Missing OMS image %s. Load an OMS image with the same tag.' %
                                     (ip, source_image))
                return [check]
            args = ['docker', 'run', '--rm', '-i', '--network', 'host', '--entrypoint', '/bin/bash',
                    image, '-c', login, 'bash', config['oms_meta_host'], str(int(config['oms_meta_port'])),
                    config['oms_meta_user'], heartbeat_probe_sql(database)]
            if prefix:
                args = ['sudo', '-n'] + args
            password = (config['oms_meta_password'] or '').encode('utf-8') + b'\x00'
            status, output = run_probe_with_stdin(client, args, password)
            # If SELECT 1 succeeded but a metadata query failed, report the
            # heartbeat check separately from the successful login.
            if status == 0 or b'1' in output.splitlines():
                check.update(result='PASSED', message='MetaDB is reachable.')
                heartbeat = check_heartbeat_db(target, database, output if status == 0 else b'')
                if (status == 0 and heartbeat['result'] == 'FAILED' and b'OceanBase' in output.splitlines()
                        and re.search(rb'^GRANT `.*`@`.*` TO ', output, re.M)):
                    role_args = args[:-1] + [heartbeat_probe_sql(database, OCEANBASE_ROLE_GRANTS)]
                    try:
                        status, output = run_probe_with_stdin(client, role_args, password)
                    except Exception:
                        status, output = 1, b''
                    heartbeat = check_heartbeat_db(target, database, output if status == 0 else b'')
                return [check, heartbeat]
            code = re.search(rb'\bERROR (\d{4})\b', output)
            if code:
                message_code = 'METADB_TARGET_MYSQL_ERROR'
                detail = 'MySQL %s' % code.group(1).decode()
            else:
                detail = 'Could not run the MetaDB login check using the OMS image on the target.'
    except Exception:
        detail = 'Check SSH, Docker and the availability of the source OMS image on the target.'
    check.update(result='FAILED', message_code=message_code, detail=detail, message='%s: %s' % (ip, detail))
    return [check]


def source_tsdb_config(cluster_config, source_ip):
    # Initial deployment derives tsdb_enabled, whereas takeover preserves the
    # container settings. Only the running source tells us which values won.
    try:
        name = target_server_config(cluster_config, source_ip)['container_name']
        with closing(create_target_client(cluster_config, source_ip, timeout=5)) as client:
            result = client.execute_command('%sdocker exec %s cat /home/admin/conf/config.yaml' %
                                            (docker_run_sudo_prefix(client), quote(name)), timeout=7)
            if result:
                config = YamlLoader().loads(result.stdout)
                if isinstance(config, dict) and config:
                    return {key: config[key] for key in TSDB_KEYS if key in config}
    except Exception:
        pass
    raise RemoteRuntimeError('%s: Could not verify the source OMS InfluxDB configuration.' % source_ip)


def inherit_source_tsdb(cluster_config, old_regions, config):
    source_ip = OmsScaleOutCoordinator.find_old_source_ip(old_regions, config)
    source = source_tsdb_config(cluster_config, source_ip)
    # The takeover entry node may belong to a different region.
    for key in TSDB_KEYS:
        config.pop(key, None)
        if config.get('settings'):
            config['settings'].pop(key, None)
    config.update(source)


def precheck_target_influxdb(cluster_config, target, source_ip):
    try:
        config = source_tsdb_config(cluster_config, source_ip)
    except RemoteRuntimeError as error:
        return dict(name='influxdb', target_ip=target['ip'], cm_location=int(target['cm_location']),
                    result='FAILED', message_code='INFLUXDB_SOURCE_CONFIG_FAILED',
                    detail=source_ip, message=str(error))
    return check_target_influxdb(cluster_config, target['ip'], target['cm_location'], config)


def check_target_influxdb(cluster_config, ip, location, config):
    if config.get('tsdb_service') != 'INFLUXDB' or str(config.get('tsdb_enabled')).lower() != 'true':
        return None
    check = {'name': 'influxdb', 'target_ip': ip, 'cm_location': int(location), 'result': 'FAILED'}
    # OMS normally stores host:port. Never include credentials or raw curl output in diagnostics.
    address = str(config.get('tsdb_url') or '').strip()
    try:
        url = urlsplit(address if '://' in address else 'http://' + address)
        if (url.scheme not in ('http', 'https') or not url.hostname or not url.port or
                url.username is not None or url.path not in ('', '/') or url.query or url.fragment or
                not re.fullmatch(r'[a-zA-Z0-9._:-]+', url.hostname)):
            raise ValueError
    except ValueError:
        check.update(message_code='INFLUXDB_INVALID_ADDRESS', message='%s: Invalid InfluxDB address.' % ip)
        return check

    host = '[%s]' % url.hostname if ':' in url.hostname else url.hostname
    endpoint = '%s:%s' % (host, url.port)
    check['detail'] = endpoint
    ping = '%s://%s/ping' % (url.scheme, endpoint)
    args = ['curl', '-q', '--noproxy', '*', '--silent', '--max-time', '5', '--output', '/dev/null',
            '--write-out', '%{http_code}', '--config', '-', '--', ping]
    # Feed curl a single config line over stdin. Base64 keeps quotes and newlines in credentials
    # out of the config syntax, and neither credentials nor the header appear in argv or logs.
    data = b''
    username = config.get('tsdb_username')
    if username:
        credentials = '%s:%s' % (username, config.get('tsdb_password') or '')
        data = b'header = "Authorization: Basic %s"\n' % base64.b64encode(credentials.encode('utf-8'))
    try:
        with closing(create_target_client(cluster_config, ip, timeout=5)) as client:
            status, output = run_probe_with_stdin(client, args, data, timeout=7)
            code = output.strip() if status == 0 else b''
            if code in (b'204', b'200'):
                check.update(result='PASSED', message='%s: InfluxDB %s is reachable.' % (ip, endpoint))
                return check
            if code in (b'401', b'403'):
                check.update(message_code='INFLUXDB_AUTH_FAILED',
                             message='%s: InfluxDB at %s denied access (HTTP %s). Check the source OMS credentials '
                                     'and permissions.' % (ip, endpoint, code.decode()))
                return check
    except Exception:
        pass
    check.update(message_code='INFLUXDB_TARGET_PROBE_FAILED',
                 message='%s: Could not reach InfluxDB at %s.' % (ip, endpoint))
    return check


def metadata_settings(cluster_config):
    config = cluster_config.get_global_conf_with_default()
    return dict(config, **(config.get('settings') or {}))


def metadata_cursor(cluster_config, global_config):
    from tool import Cursor
    return Cursor(ip=global_config.get('oms_meta_host'), port=int(global_config.get('oms_meta_port')),
                  user=global_config.get('oms_meta_user'), tenant='',
                  password=global_config.get('oms_meta_password'),
                  stdio=cluster_config._deploy_config.stdio, connect_timeout=5, read_timeout=10, write_timeout=10)


def use_metadata_db(cursor, database):
    cursor.execute('use `%s`' % database.replace('`', '``'), raise_exception=True)


def recent_heartbeats(cursor, ips):
    placeholders = ', '.join(['%s'] * len(ips))
    # A future timestamp still counts as registration evidence, but cannot confirm scheduling.
    return cursor.fetchall(
        'select ip, gmt_modified <= NOW(6) as valid_heartbeat from host_status '
        'where ip in (%s) and gmt_modified >= NOW() - INTERVAL 5 MINUTE' % placeholders,
        ips, raise_exception=True)


def read_shared_metadata(cluster_config, target_ip=None):
    global_config = metadata_settings(cluster_config)
    cursor = metadata_cursor(cluster_config, global_config)
    result = {
        'metadb': {'host': global_config.get('oms_meta_host'), 'port': int(global_config.get('oms_meta_port'))},
        'rm_cluster_info': [], 'cm_hosts': [], 'resource_groups': [],
    }
    try:
        use_metadata_db(cursor, global_config.get('drc_rm_db', 'oms_rm'))
        result['rm_cluster_info'] = cursor.fetchall('select * from cluster_info', raise_exception=True)
        use_metadata_db(cursor, global_config.get('drc_cm_db', 'oms_cm'))
        result['resource_groups'] = cursor.fetchall('select id,name from resource_group', raise_exception=True)
        for group in result['resource_groups']:
            result['cm_hosts'].extend(
                cursor.fetchall('select resource_group_id,ip from host where resource_group_id = %s', [group['id']], raise_exception=True))
        if target_ip is not None:
            result['target_registered'] = bool(cursor.fetchall('select ip from host where ip = %s', [target_ip], raise_exception=True))
            # An OMS node reports heartbeats before an operator assigns it to a resource group.
            heartbeats = recent_heartbeats(cursor, [target_ip])
            result['target_heartbeat'] = bool(heartbeats)
            result['scheduling_heartbeat'] = any(row['valid_heartbeat'] for row in heartbeats)
    except Exception as error:
        raise OmsScaleOutError('Unable to verify OMS MetaDB evidence.') from error
    finally:
        cursor.close()
    return result


def prepare_target_configs(cluster_config, target_topology):
    global_config = cluster_config.get_global_conf_with_default()
    general_config = {}
    for key in GLOBAL_KEYS:
        if key not in ('container_name', 'settings'):
            general_config[key] = global_config.get(key)
    if global_config.get('settings'):
        general_config.update(global_config['settings'])
    configs = {}
    for region in target_topology:
        config = copy.deepcopy(general_config)
        config.update({key: region[key] for key in REGION_KEYS})
        inherit_source_tsdb(cluster_config, global_config['regions'], config)
        config['cm_is_default'] = 'true' if region['cm_is_default'] else 'false'
        configs[region['cm_location']] = config
    return configs


@contextmanager
def change_registered_endpoint(cluster_config, source, endpoint):
    settings = metadata_settings(cluster_config)
    location = source['cm_location']
    with closing(metadata_cursor(cluster_config, settings)) as cursor:
        cursor.db.begin()
        for database, table, column in (
            (settings.get('drc_rm_db', 'oms_rm'), 'cluster_info', 'code'),
            (settings.get('drc_cm_db', 'oms_cm'), 'location_cm', 'location'),
        ):
            use_metadata_db(cursor, database)
            rows = cursor.fetchall(
                'select id, %s as region_code, cm_url from %s where %s = %%s or cm_url = %%s for update'
                % (column, table, column), [str(location), endpoint], raise_exception=True)
            if not rows and table == 'location_cm':
                continue
            if (len(rows) != 1 or str(rows[0]['region_code']) != str(location)
                    or normalize_cm_url(rows[0]['cm_url']) not in (source['cm_url'], endpoint)):
                raise ConflictError('Cannot confirm the registered cm_url for region %s.' % location)
            row = rows[0]
            if row['cm_url'] != endpoint:
                cursor.execute('update %s set cm_url = %%s, gmt_modified = now() where id = %%s' % table,
                               [endpoint, row['id']], raise_exception=True)
        yield
        cursor.db.commit()


def update_source_endpoint(cluster_config, source, target, identity, timeout):
    source_ip, = source['cm_nodes']
    endpoint = shared_cm_url(target['cm_url'], target['cm_location'])
    with closing(create_target_client(cluster_config, source_ip)) as client:
        command = '%sdocker exec %s ' % (docker_run_sudo_prefix(client), quote(identity['source_container_id']))
        path = '/home/admin/conf/config.yaml'

        def read_config():
            result = client.execute_command(command + 'cat ' + path)
            if result:
                try:
                    config = YamlLoader().loads(result.stdout)
                    if int(config['cm_location']) == source['cm_location'] and config.get('cm_url'):
                        return config, result.stdout
                except Exception:
                    pass
            raise RemoteRuntimeError('%s: cannot verify the existing OMS region config.' % source_ip)

        config, content = read_config()
        current = normalize_cm_url(config['cm_url'])
        if current not in (source['cm_url'], endpoint):
            raise RemoteRuntimeError('%s: cm_url changed since precheck.' % source_ip)
        write_command = None
        if config['cm_url'] != endpoint:
            index = config.lc.key('cm_url')[0]
            lines = content.splitlines()
            original = lines[index]
            lines[index] = 'cm_url: "%s"' % endpoint
            config['cm_url'] = endpoint
            if YamlLoader().loads('\n'.join(lines)) != config:
                raise RemoteRuntimeError('%s: cannot safely update cm_url.' % source_ip)
            script = (
                'set -e; backup=$(mktemp); trap \'rm -f "$backup"\' EXIT; '
                'cat "$1" > "$backup"; test "$(sed -n "$2p" "$backup")" = "$3"; '
                'sed "$2c\\\\$4" "$backup" > "$1" || { cat "$backup" > "$1"; exit 1; }'
            )
            args = [script, 'bash', path, str(index + 1), original, lines[index]]
            write_command = command + '/bin/bash -c ' + ' '.join(quote(arg) for arg in args)
        with change_registered_endpoint(cluster_config, source, endpoint):
            if write_command and not client.execute_command(write_command):
                raise RemoteRuntimeError('%s: failed to update the existing OMS cm_url.' % source_ip)
            if read_config()[0] != config:
                raise RemoteRuntimeError('%s: existing OMS configuration verification failed.' % source_ip)
        if not client.execute_command(command + '/bin/bash -c ./docker_init.sh', timeout=timeout):
            raise RemoteRuntimeError('%s: failed to reload the existing OMS node.' % source_ip)
    port = int(target_server_config(cluster_config, source_ip).get('nginx_server_port', 8089))
    if not wait_target_health(source_ip, port, 60, cluster_config).get('healthy'):
        raise RemoteRuntimeError('%s: existing OMS node is unhealthy after reload.' % source_ip)


def distribute_region_config(cluster_config, client, target_ip, config):
    yaml_loader = YamlLoader(cluster_config._deploy_config.stdio)
    directories, config_path = target_mount_paths(target_server_config(cluster_config, target_ip))
    paths = directories + (os.path.dirname(config_path) or '.',)
    if not client.execute_command('mkdir -p -- %s' % ' '.join(quote(path) for path in paths)):
        raise RemoteRuntimeError('%s: failed to create OMS mount directories.' % target_ip)
    # OMS docker_cmd.sh greps for the double-quoted key and strips only
    # double quotes from the value. Match the initial deployment format.
    if config.get('nginx_server_port') is not None:
        config = dict(config)
        port = config.pop('nginx_server_port')
        config[DoubleQuotedScalarString('nginx_server_port')] = DoubleQuotedScalarString(str(port))
    if not client.write_file(yaml_loader.dumps(config), config_path):
        raise RemoteRuntimeError('%s: failed to write %s.' % (target_ip, config_path))
    return config_path


# Only expose known supervisor messages and initialization markers. Other Docker
# output may contain database URLs, configuration, credentials or SQL.
OMS_SERVICE = r'(nginx|oms_console|oms_drc_cm|oms_drc_supervisor)'
SERVICE_LOG = re.compile(OMS_SERVICE + r': (started|stopped|ERROR \(spawn error\))')
SUPERVISOR_LOG = re.compile(
    r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} INFO '
    r"(?:spawned: '" + OMS_SERVICE + r"' with pid \d+|success: " + OMS_SERVICE +
    r' entered RUNNING state, process has stayed up for > than \d+ seconds \(startsecs\))')


def safe_service_log(line):
    if line in ('start supervisord ...', 'supervisord start success') or SERVICE_LOG.fullmatch(line):
        return line
    # OMS CE 4.2.15 also logs timestamped supervisord events. Drop the PID
    # and rebuild the message from the known service and transition only.
    match = SUPERVISOR_LOG.fullmatch(line)
    if match:
        spawned, running = match.groups()
        return '%s: starting' % spawned if spawned else '%s: RUNNING' % running


def record_progress(branch, code, message=None):
    events = branch.setdefault('events', [])
    event = {'at': time.time(), 'code': code}
    if message:
        event['message'] = message
    events.append(event)
    del events[:-40]


def start_target_container(cluster_config, client, target_ip, old_identity, timeout=900, checkpoint=None):
    server_config = target_server_config(cluster_config, target_ip)
    prefix = docker_run_sudo_prefix(client)
    image = target_image_ref(client, prefix, old_identity['image'])
    if not image:
        raise RemoteRuntimeError('%s: Image %s is missing.' % (target_ip, old_identity['image']))
    (logs_path, run_path, store_path), config_mount_path = target_mount_paths(server_config)
    https_crt = server_config.get('https_crt')
    https_key = server_config.get('https_key')
    command = (
        '%sdocker run -dit --net host --label %s '
        '-v %s:/home/admin/conf/config.yaml -v %s:/home/admin/logs '
        '-v %s:/home/ds/store -v %s:/home/ds/run '
        '%s %s -e OMS_HOST_IP=%s --privileged=true --pids-limit -1 '
        '--ulimit nproc=65535:65535 --name %s %s' % (
            prefix, quote('obd.oms.operation=' + getattr(cluster_config, 'scale_out_operation_id', '')), quote(config_mount_path), quote(logs_path), quote(store_path), quote(run_path),
            '-v %s:/etc/pki/nginx/oms_server.crt' % https_crt if https_crt else '',
            '-v %s:/etc/pki/nginx/oms_server.key' % https_key if https_key else '',
            target_ip, server_config.get('container_name'), quote(image)))
    if not client.execute_command(command):
        raise RemoteRuntimeError('%s: docker run failed.' % target_ip)
    # The image entrypoint initializes OMS. Starting docker_init.sh again races
    # with startup and can register the same node concurrently.
    container_name = quote(server_config.get('container_name'))
    deadline = time.monotonic() + timeout
    last_probe = None
    next_update = 0

    seen = set()

    def report(code, lines=()):
        nonlocal last_probe, next_update
        if not checkpoint:
            return
        # Tail windows overlap. Emit each recognized line once per launch.
        new_lines = []
        for line in lines:
            message = safe_service_log(line)
            if message and message not in seen:
                new_lines.append(message)
                seen.add(message)
        # The receipt is atomically rewritten and fsynced. Coalesce repeated observations.
        now = time.monotonic()
        if new_lines or code != last_probe or now >= next_update:
            checkpoint('START_AND_INIT', None, code, new_lines)
            last_probe, next_update = code, now + 6

    while time.monotonic() < deadline:
        state = client.execute_command('%sdocker inspect --format "{{.State.Running}}" %s' % (prefix, container_name))
        if not state:
            report('PROBE_FAILED')
            raise RemoteRuntimeError('%s: failed to inspect the OMS container.' % target_ip)
        if state.stdout.strip() != 'true':
            report('CONTAINER_STOPPED')
            raise RemoteRuntimeError('%s: OMS container stopped during initialization.' % target_ip)
        logs = client.execute_command('%sdocker logs --tail 200 %s 2>&1' % (prefix, container_name))
        lines = [line.strip() for line in (logs.stdout.splitlines() if logs else [])]
        if 'OMS service start successfully' in lines:
            report('INIT_SUCCESS', lines)
            return {'container_id': server_config.get('container_name'), 'init_exit_code': 0,
                    'init_stdout': 'OMS service start successfully', 'init_stderr': ''}
        if 'init failed!' in lines:
            report('INIT_FAILED', lines)
            raise RemoteRuntimeError('%s: OMS container initialization failed. Check docker logs.' % target_ip)
        report('CONTAINER_RUNNING' if logs else 'LOGS_UNAVAILABLE', lines)
        time.sleep(2)
    raise RemoteRuntimeError('%s: timed out waiting for OMS container initialization.' % target_ip)


def resume_target_initialization(cluster_config, target_ip, old_identity, timeout, checkpoint=None):
    client = create_target_client(cluster_config, target_ip)
    prefix = docker_run_sudo_prefix(client)
    container = quote(target_server_config(cluster_config, target_ip).get('container_name'))
    command = '%sdocker exec %s ' % (prefix, container)
    if not client.execute_command(command + 'test -f /root/init_flag.txt'):
        # A previous initializer can still be running after an interrupted CLI command.
        failed = client.execute_command("%sdocker logs %s 2>&1 | tr -d '\\r' | grep -Fxq 'init failed!'" %
                                        (prefix, container))
        if not failed:
            raise RemoteRuntimeError('%s: the original OMS initializer has not reported failure.' % target_ip)
        deadline = time.monotonic() + timeout
        # A failed first startup leaves supervisor services stopped. Waiting
        # for the console socket deadlocks recovery, so retry the initializer
        # directly and reserve at least one minute for its health loop.
        remaining = max(60, int(deadline - time.monotonic()))
        script = '/root/docker_init.sh && date > /root/init_flag.txt'
        retry = command + 'sh -c %s' % quote(script)
        if checkpoint:
            # docker exec does not publish its output to docker logs. Track this
            # command only, never interpret the original startup failure as a retry failure.
            checkpoint('START_AND_INIT', None, 'RETRY_RUNNING')
            try:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(client.execute_command, retry, timeout=remaining)
                    while not wait([future], timeout=6).done:
                        checkpoint('START_AND_INIT', None, 'RETRY_RUNNING')
                    result = future.result()
            except Exception:
                checkpoint('START_AND_INIT', None, 'RETRY_FAILED')
                raise
            checkpoint('START_AND_INIT', None, 'RETRY_SUCCESS' if result else 'RETRY_FAILED')
        else:
            result = client.execute_command(retry, timeout=remaining)
        if not result:
            raise RemoteRuntimeError('%s: OMS initialization retry failed. Check docker logs.' % target_ip)
    return {'container_id': target_server_config(cluster_config, target_ip).get('container_name'), 'init_exit_code': 0,
            'init_stdout': 'OMS initialization completed', 'init_stderr': ''}


def remote_target_health(cluster_config, target_ip, url, timeout=5):
    client = create_target_client(cluster_config, target_ip)
    command = 'curl -fsS --max-time %s %s' % (timeout, quote(url))
    result = client.execute_command(command, timeout=timeout + 2)
    stdout = getattr(result, 'stdout', None) if result is not None else None
    if stdout is False or stdout is None or getattr(result, 'code', 1) != 0:
        return {'healthy': False, 'url': url, 'transport': 'ssh', 'error': 'curl failed'}
    try:
        import json
        payload = json.loads(stdout)
        healthy = payload.get('data', {}).get('healthy') is True or payload.get('result', {}).get('healthy') is True
        return {'healthy': healthy, 'url': url, 'transport': 'ssh', 'response': payload}
    except Exception as error:
        return {'healthy': False, 'url': url, 'transport': 'ssh', 'error': str(error), 'response': stdout}


def wait_target_health(target_ip, port=8089, timeout=60, cluster_config=None):
    url = 'http://%s:%s/oms/health' % (target_ip, port)
    deadline = time.time() + timeout
    last_error = ''
    while time.time() < deadline:
        try:
            import requests
            payload = requests.get(url, timeout=4).json()
            if payload.get('data', {}).get('healthy') is True:
                return {'healthy': True, 'url': url, 'transport': 'http'}
            last_error = 'unhealthy response: %s' % payload
        except Exception as error:
            last_error = str(error)
            if cluster_config is not None:
                local_url = 'http://127.0.0.1:%s/oms/health' % port
                remote = remote_target_health(cluster_config, target_ip, local_url, 4)
                if remote.get('healthy'):
                    return remote
                last_error = remote.get('error') or last_error
        time.sleep(2)
    return {'healthy': False, 'url': url, 'error': last_error}


def registration_status(checks):
    return next((check['result'] for check in checks or [] if check['name'] == 'registration'), 'PENDING')


def verify_region_target(cluster_config, target_ip, metadata, init_execution, old_identity=None):
    check_result = []
    server_config = target_server_config(cluster_config, target_ip)
    endpoint = wait_target_health(target_ip, int(server_config.get('nginx_server_port', 8089)), 60, cluster_config)
    add_check(check_result, 'health', target_ip, 'PASSED' if endpoint.get('healthy') else 'FAILED',
              endpoint.get('error'), endpoint)
    try:
        current_metadata = read_shared_metadata(cluster_config, target_ip=target_ip)
        group_member = any(item.get('ip') == target_ip for item in current_metadata['cm_hosts'])
        registered = group_member or current_metadata.get('target_heartbeat', False)
        recent_heartbeat = current_metadata.get('scheduling_heartbeat', current_metadata.get('target_heartbeat', False))
        add_check(check_result, 'registration', target_ip, 'PASSED' if registered else 'FAILED',
                  None if registered else 'Host is not registered in CM.',
                  {'resource_group_assigned': group_member, 'recent_heartbeat': recent_heartbeat})
    except Exception as error:
        registered = False
        add_check(check_result, 'registration', target_ip, 'FAILED', str(error))
    scheduling = 'NOT_REGISTERED'
    if registered:
        scheduling = 'READY' if recent_heartbeat else 'NOT_READY'
    return registered and endpoint.get('healthy'), check_result, scheduling


def run_region_branch(cluster_config, target_ip, old_identity, metadata, timeout, previous_phase=None,
                      init_execution=None, checkpoint=None, verify_existing_only=False):
    started_at = time.time()
    remote_checks = []
    resume_started_target = previous_phase in ('START_AND_INIT', 'VERIFY')
    phase = previous_phase if resume_started_target else 'PRECHECK'
    from _deploy import ClusterConfig
    if not isinstance(cluster_config, ClusterConfig):
        raise RemoteRuntimeError('%s: invalid OMS branch config type: %s' % (target_ip, type(cluster_config).__name__))
    try:
        if resume_started_target:
            branch_identity = running_container_identity(cluster_config, target_ip)
            if branch_identity['image'].rsplit(':', 1)[1] != old_identity['image'].rsplit(':', 1)[1]:
                raise RemoteRuntimeError('%s: the target OMS image tag changed after initialization.' % target_ip)
            if branch_identity.get('operation_id') != cluster_config.scale_out_operation_id:
                raise RemoteRuntimeError('%s: target container ownership is unconfirmed.' % target_ip)
            if verify_existing_only:
                client = create_target_client(cluster_config, target_ip)
                container = quote(branch_identity['container_name'])
                if not client.execute_command('%sdocker exec %s test -f /root/init_flag.txt' %
                                              (docker_run_sudo_prefix(client), container)):
                    raise RemoteRuntimeError('%s: interrupted initialization has no completion evidence.' % target_ip)
                init_execution = {'container_id': branch_identity['source_container_id'], 'init_exit_code': 0}
            elif phase == 'START_AND_INIT':
                init_execution = resume_target_initialization(cluster_config, target_ip, old_identity, timeout,
                                                              checkpoint=checkpoint)
        else:
            client = prepare_region_target(cluster_config, target_ip, old_identity, remote_checks)
            failures = [item['message'] for item in remote_checks if item['result'] == 'FAILED']
            if failures:
                raise RemoteRuntimeError('%s: %s' % (target_ip, '; '.join(failures)))
            region = cluster_config.scale_out_region
            config = prepare_target_configs(cluster_config, [region])[region['cm_location']]
            check = check_target_influxdb(cluster_config, target_ip, region['cm_location'], config)
            if check:
                remote_checks.append(check)
                if check['result'] == 'FAILED':
                    raise RemoteRuntimeError(check['message'])
            phase = 'DISTRIBUTE_CONFIG'
            if checkpoint:
                checkpoint(phase, None)
            source = cluster_config.scale_out_source_region
            if source and source['cm_url'] != cluster_config.scale_out_region['cm_url']:
                update_source_endpoint(cluster_config, source, cluster_config.scale_out_region, old_identity, timeout)
            distribute_region_config(cluster_config, client, target_ip, config)
            phase = 'START_AND_INIT'
            if checkpoint:
                checkpoint(phase, None)
            init_execution = start_target_container(cluster_config, client, target_ip, old_identity,
                                                    timeout=timeout, checkpoint=checkpoint)
        if init_execution.get('init_exit_code') != 0:
            raise RemoteRuntimeError('%s: docker_init exited %s.' %
                                     (target_ip, init_execution.get('init_exit_code')))
        phase = 'VERIFY'
        if checkpoint:
            checkpoint(phase, init_execution)
        passed, verify_checks, scheduling = verify_region_target(
            cluster_config, target_ip, metadata, init_execution, old_identity
        )
        remote_checks.extend(verify_checks)
        if not passed:
            raise RemoteRuntimeError('%s: verification failed.' % target_ip)
        return {'passed': True, 'phase': 'COMPLETED', 'checks': remote_checks, 'scheduling': scheduling,
                'init_execution': init_execution, 'started_at': started_at, 'finished_at': time.time()}
    except Exception as error:
        message = str(error)
        stdio = getattr(getattr(cluster_config, '_deploy_config', None), 'stdio', None)
        if stdio:
            stdio.error('OMS scale-out %s failed at %s: %s' % (target_ip, phase, traceback.format_exc()))
        remote_checks.append({'name': phase, 'target_ip': target_ip, 'result': 'FAILED', 'message': message})
        return {'passed': False, 'phase': phase, 'checks': remote_checks, 'scheduling': 'UNKNOWN',
                'init_execution': init_execution, 'started_at': started_at,
                'finished_at': time.time(), 'error': str(error)}


def merge_target_regions(cluster_config, topology):
    global_config = cluster_config.get_original_global_conf()
    existing_regions = global_config.get('regions') or []
    existing_by_location = {int(region['cm_location']): region for region in existing_regions}
    for target in topology:
        source = existing_by_location.get(target['cm_location'])
        if source is None:
            existing_regions.append(copy.deepcopy(target))
            continue
        for key in REGION_KEYS:
            if key in target:
                source[key] = copy.deepcopy(target[key])
    return existing_regions


def apply_target_cluster_config(deploy_config, component_name, topology, merged_cluster_config):
    global_config = merged_cluster_config.get_original_global_conf()
    global_config['regions'] = merge_target_regions(merged_cluster_config, topology)
    merged_cluster_config.set_global_conf(global_config)
    deploy_config.components[component_name] = merged_cluster_config
    return merged_cluster_config


def _canonical_region(region, operation=None):
    if operation and int(region['cm_location']) == int(operation['cm_location']):
        for key in ('cm_region', 'cm_region_cn', 'cm_url', 'drc_cm_heartbeat_db'):
            if operation.get(key):
                region[key] = operation[key]
        region['cm_is_default'] = bool(operation.get('cm_is_default', region.get('cm_is_default')))
    return {
        'cm_location': int(region['cm_location']),
        'cm_region': region.get('cm_region') or str(region['cm_location']),
        'cm_region_cn': region.get('cm_region_cn') or region.get('cm_region') or str(region['cm_location']),
        'cm_url': normalize_cm_url(region['cm_url']),
        'cm_is_default': bool(region.get('cm_is_default')),
        'cm_nodes': list(region.get('cm_nodes') or []),
        'drc_cm_heartbeat_db': region.get('drc_cm_heartbeat_db') or ('oms_cm_heartbeat_%s' % region['cm_location']),
        'health_tls_server_name': region.get('health_tls_server_name'),
        'health_ca_file': region.get('health_ca_file'),
    }


def derive_topologies(cluster_config, spec, precheck_only=False):
    _, normalized = normalize_spec(spec, precheck_only)
    operation = normalized['operation']
    global_config = cluster_config.get_global_conf_with_default()
    source_regions = global_config.get('regions') or []
    old_regions = [_canonical_region(region) for region in source_regions]
    if not old_regions:
        raise OmsScaleOutError('The current OMS topology has no regions.')
    location_map = {region['cm_location']: region for region in old_regions}
    if len(location_map) != len(old_regions):
        raise OmsScaleOutError('Duplicate cm_location values in the current topology.')
    old_servers = [server.ip for server in cluster_config.servers]
    if len(set(old_servers)) != len(old_servers):
        raise OmsScaleOutError('The current deployment contains duplicate server IPs.')
    old_members = set(old_servers)
    old_topology = copy.deepcopy(old_regions)
    target_members = set(old_members)
    for item in normalized['servers']:
        location = int(item['cm_location'])
        ip = item['ip']
        if ip in target_members:
            raise OmsScaleOutError('%s already belongs to the deployment.' % ip)
        mode = operation['mode']
        if mode == 'add_nodes':
            if location not in location_map:
                raise RegionValidationError(location, 'region does not exist', ip)
            region = location_map[location]
            if 'cm_url' in item or 'cm_url' in operation:
                if 'cm_url' in item and 'cm_url' in operation:
                    raise RegionValidationError(location, 'Specify cm_url only once.', ip)
                endpoint = shared_cm_url(item.get('cm_url', operation.get('cm_url')), location)
                if len(region['cm_nodes']) != 1 and endpoint != region['cm_url']:
                    raise RegionValidationError(location, 'Only a single-node region can change cm_url during scale-out.', ip)
                if any(other is not region and other['cm_url'].lower().rstrip('/') == endpoint.lower().rstrip('/')
                       for other in old_regions):
                    raise RegionValidationError(location, 'Another region already uses this cm_url.', ip)
                region['cm_url'] = endpoint
            region['cm_nodes'].append(ip)
            target_members.add(ip)
            for key in ('health_tls_server_name', 'health_ca_file'):
                if key in item:
                    location_map[location][key] = item[key]
        else:
            if location in location_map:
                raise RegionValidationError(location, 'region already exists', ip)
            region = _canonical_region(dict(operation), operation)
            region['cm_nodes'] = [ip]
            old_regions.append(region)
            location_map[location] = region
            target_members.add(ip)
    if len(target_members) != len(old_members) + len(normalized['servers']):
        raise OmsScaleOutError('Target topology contains duplicate new servers.')
    region_members = [set(region['cm_nodes']) for region in old_regions]
    if any(len(members) != len(set(members)) for members in region_members):
        raise OmsScaleOutError('A target region contains duplicate members.')
    if set().union(*region_members) != target_members:
        raise OmsScaleOutError('Target region members must exactly match all OMS servers.')
    defaults = [region for region in old_regions if region['cm_is_default']]
    if len(defaults) != 1:
        raise OmsScaleOutError('Exactly one region must be the default region.')
    heartbeats = [region['drc_cm_heartbeat_db'] for region in old_regions]
    if len(set(heartbeats)) != len(heartbeats):
        raise OmsScaleOutError('Region heartbeat databases must be unique.')
    return old_topology, copy.deepcopy(old_regions), operation, normalized


def region_runtime_configs(topology, global_config):
    runtime_global = {}
    for key in GLOBAL_KEYS:
        if key in global_config:
            runtime_global[key] = copy.deepcopy(global_config[key])
    configs = {}
    for region in topology:
        config = copy.deepcopy(runtime_global)
        if global_config.get('settings'):
            for key, value in global_config['settings'].items():
                config.setdefault(key, copy.deepcopy(value))
        config.update({key: region[key] for key in REGION_KEYS if region.get(key) is not None})
        config['cm_is_default'] = 'true' if region['cm_is_default'] else 'false'
        config['cm_location'] = region['cm_location']
        config['cm_nodes'] = list(region['cm_nodes'])
        if len(topology) == 1:
            config.pop('cm_region', None)
            config.pop('cm_region_cn', None)
        configs[region['cm_location']] = config
    return configs


class ScaleOutStore(object):
    RECORD_NAME = 'oms_scale_out.yaml'

    def __init__(self, deploy, stdio=None):
        self.deploy = deploy
        self.stdio = stdio
        self.path = os.path.join(deploy.config_dir, self.RECORD_NAME)
        self.yaml_loader = YamlLoader(stdio)

    def load(self):
        try:
            with transaction.consistent_snapshot(self.deploy.config_dir), open(self.path, 'rb') as config_file:
                return self.yaml_loader.load(config_file) or {}
        except FileNotFoundError:
            return {}

    def save(self, records):
        fd, path = tempfile.mkstemp(prefix='.oms-scale-out-', dir=self.deploy.config_dir)
        try:
            with os.fdopen(fd, 'w') as config_file:
                self.yaml_loader.dump(records, config_file)
                config_file.flush()
                os.fsync(config_file.fileno())
            os.replace(path, self.path)
            transaction.sync_directory(self.deploy.config_dir)
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def by_request(self, deploy_name, request_id):
        for operation in self.load().get(deploy_name, {}).values():
            if operation.get('request_id') == request_id:
                return copy.deepcopy(operation)
        return None

    def by_id(self, deploy_name, operation_id):
        operation = self.load().get(deploy_name, {}).get(operation_id)
        return copy.deepcopy(operation) if operation else None

    def update(self, deploy_name, operation):
        records = self.load()
        deploy_records = records.setdefault(deploy_name, {})
        for operation_id, existing in list(deploy_records.items()):
            if operation_id != operation['operation_id'] and existing.get('request_id') == operation.get('request_id'):
                del deploy_records[operation_id]
        deploy_records[operation['operation_id']] = copy.deepcopy(operation)
        self.save(records)

    def replace(self, deploy_name, operation_id, operation):
        records = self.load()
        records.setdefault(deploy_name, {})[operation_id] = operation
        self.save(records)


class OmsScaleOutCoordinator(object):
    MAX_CONCURRENCY = 2
    _owner = threading.local()

    def __init__(self, obd, deploy, component_name):
        self.obd = obd
        self.deploy = deploy
        self.component_name = component_name
        self.store = ScaleOutStore(deploy, obd.stdio)
        self.local_lock = threading.RLock()

    def acquire_deploy_lock(self):
        if not self.obd:
            return None
        lock_count = len(self.obd.lock_manager.locks)
        self.obd.lock_manager.deploy_ex_lock(self.deploy.name)
        return self.obd.lock_manager.locks[lock_count] if len(self.obd.lock_manager.locks) > lock_count else None

    def release_deploy_lock(self, lock):
        if not lock:
            return
        expected_path = os.path.join(self.obd.lock_manager.path, 'deploy_%s' % self.deploy.name)
        if getattr(lock, 'mix_lock', None) and lock.mix_lock.path == expected_path:
            lock.unlock()
            if lock in self.obd.lock_manager.locks:
                self.obd.lock_manager.locks.remove(lock)

    @contextmanager
    def deploy_lock(self):
        # MixLock permits reentry by a process. A distinct open file description
        # fences competing threads too and is released by the kernel after SIGKILL.
        path = os.path.realpath(os.path.join(self.deploy.config_dir, '.oms-scale-out.lock'))
        held = getattr(self._owner, 'paths', set())
        if path in held:
            yield
            return
        with open(path, 'a') as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno in (errno.EAGAIN, errno.EACCES):
                    raise WorkerBusy('An OMS worker owns this deployment.')
                raise
            lock = self.acquire_deploy_lock()
            self._owner.paths = held | {path}
            try:
                yield
            finally:
                self._owner.paths = held
                self.release_deploy_lock(lock)

    def load_operation(self, operation_id):
        operation = self.store.by_id(self.deploy.name, operation_id)
        if not operation:
            raise OmsScaleOutError('Operation %s not found.' % operation_id)
        return operation

    def refresh_scheduling(self, operation):
        # Registration checks are historical evidence. Only refresh the response, never the commit receipt.
        targets = [region for region in operation['regions']
                   if region['result'] == 'SUCCESS' and region.get('disposition') != 'DISCARDED']
        if not targets:
            return
        ips = [region['target_ip'] for region in targets]
        try:
            config = self.deploy.deploy_config.components[self.component_name]
            settings = metadata_settings(config)
            with closing(metadata_cursor(config, settings)) as cursor:
                use_metadata_db(cursor, settings.get('drc_cm_db', 'oms_cm'))
                reporting = {row['ip'] for row in recent_heartbeats(cursor, ips) if row['valid_heartbeat']}
        except Exception:
            for region in targets:
                region['scheduling'] = 'UNKNOWN'
            operation['scheduling_warning'] = '拓扑已提交，无法核实新增节点的调度心跳（%s）' % ', '.join(ips)
            return
        for region in targets:
            region['scheduling'] = 'READY' if region['target_ip'] in reporting else 'NOT_READY'
        missing = [ip for ip in ips if ip not in reporting]
        if missing:
            operation['scheduling_warning'] = '拓扑已提交，新增节点调度未就绪。以下节点最近 5 分钟无调度心跳：%s' % ', '.join(missing)

    def get_status(self, operation_id):
        operation = self.load_operation(operation_id)
        operation['allowed_actions'] = self.allowed_actions(operation)
        if operation.get('commit_state') == 'COMMITTED':
            self.refresh_scheduling(operation)
        if operation.get('final_topology') is not None:
            operation['final_topology_digest'] = topology_digest(operation['final_topology'])
        operation.pop('runtime_kwargs', None)
        operation.pop('close_decision', None)
        operation.pop('resume_locations', None)
        operation.pop('worker_state', None)
        operation.pop('execution_protocol', None)
        operation.pop('web', None)
        for region in operation['regions']:
            region.pop('init_execution', None)
        return self.sanitize_operation(operation)

    def sanitize_operation(self, operation):
        clean = copy.deepcopy(operation)
        clean.pop('request_digest', None)
        # Older receipts kept registration pending even after verification. Only repair the response.
        for region in clean.get('regions', []):
            if region.get('registration') == 'PENDING' and region.get('result') != 'RUNNING':
                region['registration'] = registration_status(region.get('checks'))
        self.make_json_safe(clean)
        return clean

    def make_json_safe(self, value):
        if isinstance(value, dict):
            for key, item in value.items():
                if hasattr(item, 'isoformat'):
                    value[key] = item.isoformat()
                else:
                    self.make_json_safe(item)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if hasattr(item, 'isoformat'):
                    value[index] = item.isoformat()
                else:
                    self.make_json_safe(item)
        return value

    def check_target_host(self, cluster_config, target, region, node_configs):
        ip = target['ip']
        location = int(target['cm_location'])
        directory = {'name': 'directory', 'target_ip': ip, 'cm_location': location}
        container = None
        try:
            # Serializing a branch can update the source's inner configuration.
            branch = self.merge_branch_servers(copy.deepcopy(cluster_config), region, node_configs)
            config = target_server_config(branch, ip)
            results = []
            with closing(create_target_client(branch, ip, timeout=5, force_ssh=True)) as client:
                container = check_target_container(client, ip, config.get('container_name'))
                check_target_directories(client, ip, config, results)
            # The Web table has one row per check and target. Report the first blocking path.
            failure = next((item for item in results if item['result'] == 'FAILED'), None)
            if failure:
                directory.update(failure, name='directory')
            else:
                directory.update(result='PASSED', message='Data directories are available.')
        except Exception:
            directory.update(result='FAILED', message_code='DIRECTORY_PROBE_FAILED',
                             message='Could not check the target data directories.')
        if container is None:
            return [directory]
        container['cm_location'] = location
        return [container, directory]

    def check_region_endpoint(self, cluster_config, region, target_ip):
        location = region['cm_location']
        check = dict(name='region_endpoint', cm_location=location, target_ip=target_ip,
                     result='FAILED', maintenance_required=False)
        try:
            endpoint = shared_cm_url(region['cm_url'], location)
        except RegionValidationError as error:
            check.update(message_code='CM_URL_INVALID', message=str(error))
            return check
        if not target_ip:
            # Topology-only validation has no new host to probe from.
            check.update(result='PASSED', message=endpoint)
            return check

        # The VIP can listen before the first CM backend starts. Neither an
        # HTTP response at / nor a running backend is required at this stage.
        url = urlsplit(endpoint)
        port = url.port or (443 if url.scheme == 'https' else 80)
        command = 'timeout 5 bash -c ' + quote(': > /dev/tcp/%s/%d' % (url.hostname, port))
        check['detail'] = endpoint
        try:
            with closing(create_target_client(cluster_config, target_ip, timeout=5)) as client:
                result = client.execute_command(command, timeout=7)
            if result:
                check.update(result='PASSED', message_code='CM_PORT_REACHABLE',
                             message='%s: CM port at %s is reachable.' % (target_ip, endpoint))
                return check
        except Exception:
            pass
        check.update(message_code='CM_URL_UNREACHABLE',
                     message='%s: Could not reach the CM endpoint %s.' % (target_ip, endpoint))
        return check

    def precheck(self, target_topology, normalized):
        checks = []
        default_regions = [region for region in target_topology if region['cm_is_default']]
        checks.append({
            'name': 'default_region',
            'cm_location': None,
            'result': 'PASSED' if len(default_regions) == 1 else 'FAILED',
            'message': 'Exactly one default region is required.',
        })
        heartbeat_names = [region['drc_cm_heartbeat_db'] for region in target_topology]
        checks.append({
            'name': 'heartbeat_db',
            'cm_location': None,
            'result': 'PASSED' if len(heartbeat_names) == len(set(heartbeat_names)) else 'FAILED',
            'message': 'Each region requires an independent heartbeat database.',
        })
        locations = set(region['cm_location'] for region in target_topology)
        invalid_locations = [location for location in locations if not 0 <= int(location) <= 127]
        checks.append({
            'name': 'unique_location',
            'cm_location': None,
            'result': 'PASSED' if len(locations) == len(target_topology) and not invalid_locations else 'FAILED',
            'message': 'Region codes must be unique and between 0 and 127.',
        })
        regions = {region['cm_location']: region for region in target_topology}
        message_code = None
        cluster_config = None
        try:
            cluster_config = self.deploy.deploy_config.components[self.component_name]
            global_config = cluster_config.get_global_conf_with_default()
            meta_host = str((global_config.get('settings') or {}).get(
                'oms_meta_host', global_config.get('oms_meta_host')) or '').strip()
            try:
                loopback = ipaddress.ip_address(meta_host).is_loopback
            except ValueError:
                loopback = meta_host.rstrip('.').lower() == 'localhost'
            if loopback and any(not ipaddress.ip_address(item['ip']).is_loopback for item in normalized['servers']):
                message_code = 'METADB_REMOTE_ADDRESS_REQUIRED'
                raise OmsScaleOutError('Configure a MetaDB address reachable from the new OMS nodes.')
            read_shared_metadata(cluster_config)
            checks.append({
                'name': 'metadb',
                'cm_location': None,
                'result': 'PASSED',
                'message': 'MetaDB is reachable.',
            })
        except Exception as error:
            checks.append({
                'name': 'metadb',
                'cm_location': None,
                'result': 'FAILED',
                'message': 'MetaDB is unreachable: %s' % error,
                'message_code': message_code,
                'detail': str(error),
            })
        else:
            targets = normalized['servers']
            if targets:
                config = metadata_settings(cluster_config)
                with ThreadPoolExecutor(max_workers=min(len(targets), 8)) as pool:
                    probes = []
                    for target in targets:
                        location = int(target['cm_location'])
                        source_ip = self.find_old_source_ip(global_config['regions'], target)
                        metadb = pool.submit(check_target_metadb, cluster_config, target, config, source_ip,
                                             regions[location]['drc_cm_heartbeat_db'])
                        influxdb = pool.submit(precheck_target_influxdb, cluster_config, target, source_ip)
                        host = pool.submit(self.check_target_host, cluster_config, target,
                                           regions[location], normalized.get('node_configs'))
                        probes.append((metadb, influxdb, host))
                    for metadb, influxdb, host in probes:
                        checks.extend(metadb.result())
                        check = influxdb.result()
                        if check is not None:
                            checks.append(check)
                        checks.extend(host.result())
        target_ips = {int(item['cm_location']): item['ip'] for item in normalized['servers'] if 'cm_location' in item}
        selected = sorted(target_ips or locations)
        if selected:
            with ThreadPoolExecutor(max_workers=min(len(selected), 8)) as pool:
                probes = [pool.submit(self.check_region_endpoint, cluster_config, regions[location],
                                      target_ips.get(location)) for location in selected]
                checks.extend(probe.result() for probe in probes)
        result = 'SUCCESS' if all(item['result'] == 'PASSED' for item in checks) else 'FAILED'
        return {
            'result': result,
            'topology_digest': topology_digest(target_topology),
            'operation': normalized['operation'],
            'checks': checks,
            'target_topology': target_topology,
        }

    def apply_target_topology(self, merged_cluster_config, topology):
        global_config = merged_cluster_config.get_original_global_conf()
        global_config['regions'] = merge_target_regions(merged_cluster_config, topology)
        merged_cluster_config.set_global_conf(global_config)
        return merged_cluster_config

    def repair_committed_topology(self, operation):
        cluster_config = self.deploy.deploy_config.components[self.component_name]
        source_regions = cluster_config.get_global_conf_with_default().get('regions') or []
        current_topology = [_canonical_region(region) for region in source_regions]
        target_topology = operation['baseline_topology']
        # A previous commit could persist the server list while leaving its region membership unchanged.
        if current_topology != operation.get('old_topology') or current_topology == target_topology:
            return
        target_members = {ip for region in target_topology for ip in region['cm_nodes']}
        if {server.ip for server in cluster_config.servers} != target_members:
            return
        if not cluster_config.update_global_conf('regions', merge_target_regions(cluster_config, target_topology)):
            raise OmsScaleOutError('Failed to persist the committed OMS region membership.')

    def inspect_request(self, spec, precheck_only=False):
        component_name, normalized = normalize_spec(spec, precheck_only)
        cluster_config = self.deploy.deploy_config.components.get(self.component_name)
        if not cluster_config:
            raise OmsScaleOutError('Component %s is not in deployment %s.' % (self.component_name, self.deploy.name))
        request_id = normalized['operation'][REQUEST_ID_KEY]
        existing = self.store.by_request(self.deploy.name, request_id)
        if not precheck_only and existing and existing.get('status') in ('SUCCESS', 'PARTIALLY_COMPLETED') and \
                existing.get('commit_state') == 'COMMITTED' and existing.get('request_digest'):
            target_topology = existing['baseline_topology']
            normalized['operation']['topology_version'] = topology_digest(target_topology)
            if existing['request_digest'] != request_digest(component_name, normalized):
                raise ConflictError('The request_id is bound to different scale-out content.')
            return existing, normalized, existing['old_topology'], target_topology, None, None
        old_topology, target_topology, operation, normalized = derive_topologies(cluster_config, spec, precheck_only)
        request_mode = operation.get('request_mode')
        operation['topology_version'] = topology_digest(target_topology)
        digest = request_digest(component_name, normalized)
        if precheck_only:
            return None, normalized, target_topology, None, None, None
        if existing and existing.get('request_digest') is not None:
            if existing.get('request_digest') != digest:
                raise ConflictError('The request_id is bound to different scale-out content.')
            if existing.get('baseline_topology') != target_topology:
                raise ConflictError('The request_id is bound to a different topology.')
            if request_mode == 'commit':
                return existing, normalized, old_topology, target_topology, copy.deepcopy(normalized['operation']), None
            return existing, normalized, old_topology, target_topology, None, None
        pending = self.find_pending()
        if pending:
            raise OperationPending(pending['operation_id'])
        if request_mode == 'commit':
            return None, normalized, old_topology, target_topology, digest, None
        return (None, normalized, old_topology, target_topology,
                digest, copy.deepcopy(spec))

    def commit_target(self, spec, target_topology, receipt):
        cluster_config = self.deploy.deploy_config.components[self.component_name]
        component_name, _, merged_cluster_config = merge_oms_spec(cluster_config, spec)
        if component_name != self.component_name:
            raise OmsScaleOutError('Scale-out component changed during commit.')
        self.apply_target_topology(merged_cluster_config, target_topology)
        serialized = merged_cluster_config.parser.from_cluster_config(merged_cluster_config)
        self.deploy.deploy_config._src_data[self.component_name] = serialized['config']
        from copy import deepcopy as _deepcopy
        persisted_cluster_config = _deepcopy(merged_cluster_config)
        persisted_cluster_config.apply_inner_config(serialized['inner_config'])
        self.deploy.deploy_config.components[self.component_name] = persisted_cluster_config
        persisted_cluster_config.set_deploy_config(self.deploy.deploy_config)
        self.deploy.deploy_config.set_dumpable()
        config = self.deploy.deploy_config
        directory = self.deploy.config_dir
        if config.inner_config.load_error:
            raise ConflictError('Cannot commit OMS topology with unreadable inner configuration.')
        expected = dict(config.oms_snapshot)
        with transaction.consistent_snapshot(directory):
            raw = transaction.read_bytes(self.store.path)
        expected[self.store.RECORD_NAME] = transaction.digest(raw)
        records = self.store.yaml_loader.load(raw)
        records[self.deploy.name][receipt['operation_id']] = receipt
        with tempfile.TemporaryDirectory(dir=directory, prefix='.oms-stage-') as stage:
            original = config.yaml_path, config.inner_config.path
            try:
                config.yaml_path = os.path.join(stage, 'config.yaml')
                config.inner_config.path = os.path.join(stage, 'inner_config.yaml')
                if not config.dump():
                    raise OmsScaleOutError('Failed to stage the target OMS topology.')
                files = {name: transaction.read_bytes(os.path.join(stage, name)) for name in transaction.FILES[:2]}
            finally:
                config.yaml_path, config.inner_config.path = original
        files[self.store.RECORD_NAME] = self.store.yaml_loader.dumps(records).encode('utf-8')
        transaction.publish(directory, files, expected)
        return True

    def spec_for_regions(self, operation, keep_locations):
        servers = [
            {'ip': branch['target_ip'], 'cm_location': branch['cm_location']}
            for branch in operation['regions'] if branch['cm_location'] in keep_locations
        ]
        node_configs = (operation.get('runtime_kwargs') or {}).get('node_configs', {})
        component_spec = {
            target['ip']: copy.deepcopy(node_configs[target['ip']])
            for target in servers if target['ip'] in node_configs
        }
        component_spec['servers'] = servers
        component_spec[REQUEST_KEY] = {'mode': 'add_nodes', REQUEST_ID_KEY: operation['request_id']}
        return {self.component_name: component_spec}

    def persist_operation_topology(self, operation, topology, keep_locations):
        config = self.deploy.deploy_config.components[self.component_name]
        current = sorted(
            (_canonical_region(region) for region in config.get_global_conf_with_default()['regions']),
            key=lambda region: region['cm_location'],
        )
        baseline = sorted(operation['old_topology'], key=lambda region: region['cm_location'])
        final = sorted(topology, key=lambda region: region['cm_location'])
        if current != baseline and current != final:
            raise ConflictError('The deployment topology changed during scale-out.')
        expected_servers = {ip for region in topology for ip in region['cm_nodes']}
        if current != final or {server.ip for server in config.servers} != expected_servers:
            self.commit_target(self.spec_for_regions(operation, keep_locations), topology, operation)
        else:
            self.store.update(self.deploy.name, operation)

    def complete(self, operation_id):
        operation = self.load_operation(operation_id)
        if operation.get('commit_state') == 'READY_TO_COMMIT':
            topology = operation['baseline_topology']
            keep_locations = {branch['cm_location'] for branch in operation['regions']}
            operation.update(dict(commit_state='COMMITTED', final_topology=topology,
                                  revision=operation['revision'] + 1, updated_at=time.time()))
            self.persist_operation_topology(operation, topology, keep_locations)
        return self.get_status(operation_id)

    def find_pending(self):
        for operation in self.store.load().get(self.deploy.name, {}).values():
            if operation.get('status') in ('RUNNING', 'WAITING') or operation.get('commit_state') == 'READY_TO_COMMIT':
                return operation
        return None

    def start(self, old_topology, target_topology, operation, request_digest_value, timeout, runtime_kwargs=None, web=False):
        if not self.local_lock.acquire(blocking=False):
            raise OperationPending('local coordinator')
        deploy_lock = None
        try:
            deploy_lock = self.acquire_deploy_lock()
            pending = self.find_pending()
            if pending:
                raise OperationPending(pending['operation_id'])
            operation_id = 'oms-scale-out-%s' % uuid.uuid4().hex
            record = {
                'operation_id': operation_id,
                'request_id': operation[REQUEST_ID_KEY],
                'request_digest': request_digest_value,
                'component': self.component_name,
                'mode': operation['mode'],
                'status': 'RUNNING',
                'execution_protocol': 2,
                'revision': 1,
                'commit_state': 'PENDING',
                'timeout': timeout,
                'created_at': time.time(),
                'updated_at': time.time(),
                'old_topology': copy.deepcopy(old_topology),
                'baseline_topology': copy.deepcopy(target_topology),
                'regions': [],
            }
            for item in sorted(operation_targets(target_topology, operation), key=lambda item: (item['cm_location'], item['ip'])):
                record['regions'].append({
                    'cm_location': item['cm_location'],
                    'target_ip': item['ip'],
                    'source_ip': self.find_old_source_ip(old_topology, item),
                    'phase': 'STARTED',
                    'registration': 'PENDING',
                    'endpoint': 'PENDING',
                    'scheduling': 'PENDING',
                    'result': 'RUNNING',
                })
            record['web'] = web
            record['worker_state'] = 'queued'
            if runtime_kwargs:
                record['runtime_kwargs'] = runtime_kwargs
                self.store.replace(self.deploy.name, operation_id, record)
                return self.store.by_id(self.deploy.name, operation_id)
            self.store.replace(self.deploy.name, operation_id, record)
            self.run_operation(record, target_topology)
            return self.store.by_id(self.deploy.name, operation_id)
        finally:
            self.release_deploy_lock(deploy_lock)
            self.local_lock.release()

    def recover_worker(self, operation):
        # The caller owns the per-deployment fence, so the previous worker has exited.
        for branch in operation['regions']:
            if branch['result'] == 'RUNNING':
                branch['result'] = 'FAILED'
                record_progress(branch, 'INTERRUPTED')
                branch['error'] = 'OMS worker interrupted. Check the target before resuming.'
                if not operation.get('execution_protocol') and branch['phase'] == 'STARTED':
                    # Older releases recorded STARTED before dispatch, then wrote no per-branch progress.
                    branch['phase'] = 'UNCONFIRMED'
                    branch['error'] = 'Legacy worker interrupted. Reconcile remote effects before further changes.'
                if branch['phase'] == 'START_AND_INIT':
                    branch['verify_existing_only'] = True
        if all(branch['result'] == 'SUCCESS' for branch in operation['regions']):
            operation.update(dict(status='SUCCESS', commit_state='READY_TO_COMMIT'))
        else:
            operation.update(dict(status='WAITING', commit_state='PARTIAL'))
        operation.pop('worker_state', None)
        operation.update(dict(revision=operation['revision'] + 1, updated_at=time.time()))
        self.store.update(self.deploy.name, operation)

    def run_pending(self, operation_id):
        operation = self.store.by_id(self.deploy.name, operation_id)
        if not operation:
            raise OmsScaleOutError('Operation %s not found.' % operation_id)
        if operation['status'] != 'RUNNING' or operation.get('commit_state') != 'PENDING':
            raise ConflictError('Operation %s is not pending execution.' % operation_id)
        if operation.get('worker_state') == 'queued':
            operation['worker_state'] = 'active'
            self.store.update(self.deploy.name, operation)
        return self.run_operation(
            operation, operation['baseline_topology'], operation.pop('resume_locations', None)
        )

    @staticmethod
    def find_old_source_ip(old_topology, target):
        location = int(target['cm_location'])
        for region in old_topology:
            if int(region['cm_location']) == location and region['cm_nodes']:
                return region['cm_nodes'][0]
        return next((ip for region in old_topology for ip in region['cm_nodes']), None)

    def merge_branch_servers(self, cluster_config, region, node_configs=None):
        source_config = cluster_config.parser.from_cluster_config(cluster_config)
        raw_config = copy.deepcopy(source_config['config'])
        old_servers = {str(item) for item in cluster_config.servers}
        branch_ips = [str(item) for item in region.get('cm_nodes', []) if str(item) not in old_servers]
        raw_config['servers'] = [str(item) for item in old_servers]
        ordinary_config = {'servers': branch_ips}
        for branch_ip in branch_ips:
            node_config = copy.deepcopy((node_configs or {}).get(branch_ip, {}))
            node_config.pop('global', None)
            if node_config:
                ordinary_config[branch_ip] = node_config
        from _deploy import DefaultConfigParser
        branch_cluster_config = DefaultConfigParser.merge_config(
            cluster_config.name, raw_config, ordinary_config
        )
        branch_cluster_config.set_deploy_config(cluster_config._deploy_config)
        if getattr(cluster_config, '_temp_conf', None):
            branch_cluster_config.update_temp_conf(cluster_config._temp_conf)
        branch_cluster_config.scale_out_region = dict(region)
        branch_cluster_config.scale_out_node_configs = {
            ip: copy.deepcopy((node_configs or {}).get(ip, {}))
            for ip in branch_ips
        }
        return branch_cluster_config

    def run_operation(self, operation, target_topology, selected_locations=None):
        operation_id = operation['operation_id']
        with self.local_lock:
            try:
                source_topology = copy.deepcopy(operation.get('old_topology', target_topology))
                cluster_config, identities, metadata = self.collect_runtime(source_topology)
                self.runtime_cluster_config = cluster_config
            except Exception as error:
                self.mark_operation_failed(operation, str(error))
                return operation
            target_by_location = {item['cm_location']: item for item in target_topology}
            source_by_location = {item['cm_location']: item for item in source_topology}
            progress_lock = threading.Lock()

            def execute(branch):
                def checkpoint(phase, init, probe=None, messages=()):
                    with progress_lock:
                        if probe:
                            for message in messages:
                                record_progress(branch, 'SERVICE_LOG', message)
                            if branch.get('probe') != probe:
                                record_progress(branch, probe)
                            branch.update(dict(probe=probe, last_probe_at=time.time()))
                            # This observation is optional. The next checkpoint persists
                            # the in-memory log, and phase transitions still require durable writes.
                            try:
                                self.store.update(self.deploy.name, operation)
                            except OSError:
                                if self.obd.stdio:
                                    self.obd.stdio.warn('Could not save OMS progress for %s.' % branch['target_ip'])
                            return
                        if branch['result'] == 'FAILED':
                            branch.pop('probe', None)
                            branch.pop('last_probe_at', None)
                            branch.pop('finished_at', None)
                            branch.pop('checks', None)
                            branch['registration'] = 'PENDING'
                            record_progress(branch, 'RESUMED')
                        record_progress(branch, phase)
                        if phase in ('DISTRIBUTE_CONFIG', 'START_AND_INIT', 'VERIFY'):
                            branch['remote_changes_possible'] = True
                        branch.update(dict(phase=phase, init_execution=init, result='RUNNING', error=None))
                        self.store.update(self.deploy.name, operation)

                region = target_by_location[branch['cm_location']]
                previous = branch['phase'] if selected_locations is not None else None
                init = branch.get('init_execution')
                source = identities[branch['source_ip']]
                nodes = (operation.get('runtime_kwargs') or {}).get('node_configs')
                config = self.merge_branch_servers(cluster_config, region, nodes)
                config.scale_out_source_region = source_by_location.get(branch['cm_location'])
                config.scale_out_operation_id = operation_id
                checkpoint(previous or 'PRECHECK', init)
                result = run_region_branch(config, branch['target_ip'], source, metadata, operation['timeout'],
                                           previous, init, checkpoint, branch.get('verify_existing_only', False))
                with progress_lock:
                    for key in ('phase', 'error', 'checks', 'scheduling', 'init_execution', 'started_at', 'finished_at'):
                        branch[key] = result.get(key)
                    branch['registration'] = registration_status(branch['checks'])
                    branch['result'] = 'SUCCESS' if result['passed'] else 'FAILED'
                    record_progress(branch, 'COMPLETED' if result['passed'] else 'FAILED')
                    self.store.update(self.deploy.name, operation)

            selected = [branch for branch in operation['regions'] if branch['result'] != 'SUCCESS'
                        and (selected_locations is None or branch['cm_location'] in selected_locations)]
            with ThreadPoolExecutor(self.MAX_CONCURRENCY) as executor:
                futures = [executor.submit(execute, branch) for branch in selected]
                for future in futures:
                    future.result()
            if all(region['result'] == 'SUCCESS' for region in operation['regions']):
                operation['status'] = 'SUCCESS'
                operation['commit_state'] = 'READY_TO_COMMIT'
            else:
                operation['status'] = 'WAITING'
                operation['commit_state'] = 'PARTIAL'
            operation['revision'] += 1
            operation['updated_at'] = time.time()
            operation.pop('worker_state', None)
            clean_operation = self.sanitize_operation(operation)
            self.store.replace(self.deploy.name, operation_id, operation)
            return clean_operation

    def read_metadata(self):
        cluster_config = self.deploy.deploy_config.components[self.component_name]
        return read_shared_metadata(cluster_config)

    def collect_source_identity(self, target_topology):
        cluster_config = self.deploy.deploy_config.components[self.component_name]
        new_ips = set(item['ip'] for item in operation_targets(target_topology, {'mode': 'add_nodes', 'targets': []}))
        for region in target_topology:
            for ip in region['cm_nodes']:
                if ip not in new_ips:
                    return running_container_identity(cluster_config, ip)
        raise OmsScaleOutError('No running source OMS node found.')

    def collect_runtime(self, target_topology):
        cluster_config = self.deploy.deploy_config.components[self.component_name]
        metadata = self.read_metadata()
        identities = {}
        source_ip = None
        new_ips = set(item['ip'] for item in operation_targets(target_topology, {'mode': 'add_nodes', 'targets': []}))
        for region in target_topology:
            for ip in region['cm_nodes']:
                if ip in new_ips:
                    continue
                if source_ip is None:
                    source_ip = ip
                if ip not in identities:
                    identities[ip] = running_container_identity(cluster_config, ip)
        if source_ip is None:
            raise OmsScaleOutError('No running source OMS node found.')
        return cluster_config, identities, metadata

    def mark_operation_failed(self, operation, error):
        for branch in operation['regions']:
            if branch['result'] != 'SUCCESS':
                branch['result'] = 'FAILED'
                branch['error'] = error
                record_progress(branch, 'FAILED')
        operation.update(dict(status='WAITING', commit_state='PARTIAL'))
        operation.pop('worker_state', None)
        operation['revision'] += 1
        operation['updated_at'] = time.time()
        self.store.update(self.deploy.name, operation)

    @staticmethod
    def resumable_locations(operation):
        locations = []
        for region in operation['regions']:
            if region['result'] == 'SUCCESS':
                continue
            phase = region.get('phase')
            init_execution = region.get('init_execution') or {}
            if phase in ('STARTED', 'PRECHECK', 'DISTRIBUTE_CONFIG', 'START_AND_INIT') or (
                    phase == 'VERIFY' and init_execution.get('init_exit_code') == 0):
                locations.append(region['cm_location'])
        return locations

    @staticmethod
    def can_partially_close(operation):
        regions = operation['regions']
        return (operation['status'] == 'WAITING'
                and any(region['result'] == 'SUCCESS' for region in regions)
                and any(region['result'] == 'FAILED' for region in regions)
                and all(
                    (region['result'] == 'SUCCESS' and region['phase'] == 'COMPLETED')
                    or (region['result'] == 'FAILED' and region['phase'] == 'PRECHECK'
                        and not region.get('init_execution') and not region.get('remote_changes_possible'))
                    for region in regions
                ))

    def allowed_actions(self, operation):
        if operation.get('close_decision'):
            return ['close'] if operation['status'] == 'WAITING' else []
        if operation.get('commit_state') == 'READY_TO_COMMIT':
            return ['resume']
        if operation['status'] not in ('WAITING', 'FAILED'):
            return []
        actions = ['resume'] if self.resumable_locations(operation) else []
        if self.can_partially_close(operation):
            actions.append('close')
        return actions

    @staticmethod
    def check_revision(operation, expected_revision):
        if int(expected_revision) != int(operation['revision']):
            raise ConflictError('Operation revision changed; reload the latest status.')

    def resume(self, operation_id, expected_revision, defer=False):
        with self.deploy_lock():
            operation = self.load_operation(operation_id)
            self.check_revision(operation, expected_revision)
            if 'resume' not in self.allowed_actions(operation):
                raise ConflictError('Operation %s cannot be resumed.' % operation_id)
            if operation.get('commit_state') == 'READY_TO_COMMIT':
                return operation if defer else self.complete(operation_id)
            locations = self.resumable_locations(operation)
            operation['worker_state'] = 'queued'
            if defer:
                operation['web'] = True
            operation.update(dict(status='RUNNING', commit_state='PENDING', revision=operation['revision'] + 1,
                                  resume_locations=locations, updated_at=time.time()))
            self.store.update(self.deploy.name, operation)
            if defer:
                return operation
            result = self.run_pending(operation_id)
            if result.get('commit_state') == 'READY_TO_COMMIT':
                return self.complete(operation_id)
            return result

    def close_preview(self, operation_id, expected_revision, keep_regions):
        operation = self.load_operation(operation_id)
        self.check_revision(operation, expected_revision)
        if not self.can_partially_close(operation):
            raise ConflictError('Only completed regions and failed, untouched target prechecks can be closed.')
        keep_regions = set(int(location) for location in keep_regions)
        successful = {region['cm_location'] for region in operation['regions'] if region['result'] == 'SUCCESS'}
        if keep_regions != successful:
            raise ConflictError('Retain all completed regions. Other targets cannot be retained.')
        decision = operation.get('close_decision')
        if decision and sorted(keep_regions) != decision['keep_regions']:
            raise ConflictError('A different close decision was already recorded.')
        final_topology = [
            copy.deepcopy(region) for region in operation['baseline_topology'] if region['cm_location'] in keep_regions
        ]
        final_topology.extend(
            copy.deepcopy(region) for region in operation['old_topology'] if region['cm_location'] not in keep_regions
        )
        final_topology.sort(key=lambda region: region['cm_location'])
        return {
            'operation_id': operation_id,
            'revision': operation['revision'],
            'final_topology': final_topology,
            'final_topology_digest': topology_digest(final_topology),
        }

    def close(self, operation_id, expected_revision, keep_regions, final_topology_digest, change_ref):
        change_ref = str(change_ref or '').strip()
        if not change_ref:
            raise ConflictError('A change reference is required to close scale-out.')
        keep_regions = sorted(set(int(location) for location in keep_regions))
        decision = dict(revision=int(expected_revision), keep_regions=keep_regions,
                        digest=final_topology_digest, change_ref=change_ref)
        with self.deploy_lock():
            operation = self.load_operation(operation_id)
            previous_decision = operation.get('close_decision')
            if previous_decision and previous_decision != decision:
                raise ConflictError('A different close decision was already recorded.')
            if operation['status'] == 'PARTIALLY_COMPLETED':
                if previous_decision != decision:
                    raise ConflictError('The original close decision cannot be confirmed.')
                return self.get_status(operation_id)
            preview = self.close_preview(operation_id, expected_revision, keep_regions)
            if preview['final_topology_digest'] != final_topology_digest:
                raise ConflictError('Final topology digest does not match close-preview.')
            cluster_config = self.deploy.deploy_config.components[self.component_name]
            for branch in operation['regions']:
                if branch['cm_location'] in keep_regions:
                    continue
                evidence = read_shared_metadata(cluster_config, branch['target_ip'])
                if evidence['target_registered'] or evidence['target_heartbeat']:
                    raise ConflictError('Target region %s has registered or reported a heartbeat.' % branch['cm_location'])
            nodes = (operation.get('runtime_kwargs') or {}).get('node_configs')
            for region in preview['final_topology']:
                branch_config = self.merge_branch_servers(cluster_config, region, nodes)
                for ip in region['cm_nodes']:
                    evidence = read_shared_metadata(cluster_config, ip)
                    if not (evidence['target_heartbeat'] or any(row['ip'] == ip for row in evidence['cm_hosts'])):
                        raise ConflictError('Cannot confirm retained node registration: %s.' % ip)
                    port = int(target_server_config(branch_config, ip).get('nginx_server_port', 8089))
                    if not wait_target_health(ip, port, 10, branch_config).get('healthy'):
                        raise ConflictError('Cannot confirm retained node health: %s.' % ip)
            operation['close_decision'] = decision
            topology = preview['final_topology']
            for region in operation['regions']:
                region['disposition'] = 'RETAINED' if region['cm_location'] in keep_regions else 'DISCARDED'
            operation.update(dict(status='PARTIALLY_COMPLETED', commit_state='COMMITTED', final_topology=topology,
                                  revision=operation['revision'] + 1, change_ref=change_ref, updated_at=time.time()))
            self.persist_operation_topology(operation, topology, keep_regions)
            return self.get_status(operation_id)


def operation_targets(target_topology, operation):
    targets = []
    for region in target_topology:
        if operation['mode'] == 'add_region':
            if int(region['cm_location']) == int(operation['cm_location']):
                targets.append({'cm_location': region['cm_location'], 'ip': region['cm_nodes'][0]})
        else:
            for item in operation.get('targets', []):
                if int(item['cm_location']) == int(region['cm_location']):
                    targets.append({'cm_location': region['cm_location'], 'ip': item['ip']})
    return targets


def topology_digest(topology):
    return hashlib.sha256(json.dumps(topology, sort_keys=True).encode('utf-8')).hexdigest()
