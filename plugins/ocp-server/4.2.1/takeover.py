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

import io
import os
import re
import time
import json
import uuid
import requests
from paramiko import Ed25519Key, RSAKey
from _rpm import Version
from copy import deepcopy
from requests.auth import HTTPBasicAuth

from tool import Cursor, FileUtil, YamlLoader
from _errno import EC_OBSERVER_CAN_NOT_MIGRATE_IN


def _takeover_private_key(ssh_config, clients, servers):
    if ssh_config.key_filename:
        with open(os.path.expanduser(ssh_config.key_filename), 'r') as fd:
            return fd.read()

    # OCP uses a single credential for the entire OceanBase cluster. Other
    # components in the deployment may have authenticated with different keys.
    identities = set()
    for server in servers:
        client = clients[server]
        if client._is_local:
            continue
        transport = client.ssh_client.get_transport()
        handler = getattr(transport, 'auth_handler', None)
        key = getattr(handler, 'private_key', None)
        if not key or not transport.is_authenticated() or handler.auth_method != 'publickey':
            raise ValueError("Cannot determine the SSH login key. Specify user.key_file or an existing OCP credential.")
        if getattr(key, 'public_blob', None):
            raise ValueError("SSH certificate authentication requires a separate OCP credential.")
        identities.add((key.get_name(), key.asbytes()))

    if len(identities) > 1:
        raise ValueError("OceanBase hosts used different SSH keys. Specify a common OCP credential.")
    if not identities:
        # Local execution bypasses SSH. Preserve the previous local RSA default.
        with open(os.path.expanduser('~/.ssh/id_rsa'), 'r') as fd:
            return fd.read()

    algorithm, public_key = identities.pop()
    defaults = {'ssh-rsa': ('id_rsa', RSAKey), 'ssh-ed25519': ('id_ed25519', Ed25519Key)}
    if algorithm not in defaults:
        raise ValueError("Unsupported default SSH key. Specify user.key_file or an existing OCP credential.")
    filename, key_type = defaults[algorithm]
    try:
        with open(os.path.expanduser('~/.ssh/' + filename), 'r') as fd:
            content = fd.read()
        # Validate the exact bytes sent to OCP, including when an agent was used.
        if key_type.from_private_key(io.StringIO(content)).asbytes() == public_key:
            return content
    except Exception:
        # Never include key parsing errors or their input in task logs.
        pass
    raise ValueError("Cannot match %s to the SSH login key. Specify user.key_file or an existing OCP credential." % filename)


def takeover(plugin_context, cursors=None, *args, **kwargs):
    try:
        # init variables, include get obcluster info from deploy config
        precheck_result = plugin_context.get_return('takeover_precheck')
        if precheck_result and precheck_result.get_return('already_taken_over'):
            plugin_context.stdio.print(
                "The OceanBase cluster is already managed by OCP; duplicate takeover is skipped.")
            return plugin_context.return_true(already_taken_over=True)
        cluster_config = plugin_context.cluster_config
        clients = plugin_context.clients
        options = plugin_context.options
        stdio = plugin_context.stdio
        host_type = getattr(options, 'host_type', '')
        credential_name = getattr(options, 'credential_name', '')
        if len(clients) == 0:
            stdio.error("no available clients")
            return plugin_context.return_false()
        ssh_config = clients[cluster_config.servers[0]].config
        cursors = plugin_context.get_return('takeover_connect').get_return('cursor') if not cursors else cursors
        cursor = cursors[cluster_config.servers[0]]
        # query host types, add host type if current host_type is not empty and no matched record in ocp, otherwise use the first one
        host_types = cursor.get_host_types(stdio=stdio)['data']['contents']
        host_type_id = None
        if host_type == "":
            if len(host_types) > 0:
                host_type_id = host_types[0]['id']
        else:
            for t in host_types:
                if host_type == t['name']:
                    host_type_id = t['id']
                    break
        if host_type_id is None:
            create_host_type_data = {'name': host_type if host_type is not None else str(uuid.uuid4()).split('-')[-1]}
            host_type_id = cursor.create_host_type(create_host_type_data, stdio=stdio)['data']['id']
        # query credentials
        credential_id = None
        if credential_name != "":
            credentials = cursor.list_credentials(stdio=stdio)['data']['contents']
            for credential in credentials:
                if credential['targetType'] == "HOST" and credential['name'] == credential_name:
                    stdio.verbose("found credential with id %d", credential['id'])
                    credential_id = credential['id']
                    break
        if credential_id is None:
            name = credential_name if credential_name != "" else str(uuid.uuid4()).split('-')[-1]
            credential_type = "PRIVATE_KEY"
            if ssh_config.password is not None and ssh_config.password != "":
                credential_type = "PASSWORD"
                pass_phrase = ssh_config.password
            else:
                pass_phrase = _takeover_private_key(ssh_config, clients, cluster_config.servers)
            create_credential_data = {"targetType": "HOST", "name": name,
                                      "sshCredentialProperty": {"type": credential_type,
                                                                "username": ssh_config.username,
                                                                "passphrase": pass_phrase}}
            credential_id = cursor.create_credential(create_credential_data, stdio=stdio)['data']['id']
        server = cluster_config.servers[0]
        server_config = cluster_config.get_server_conf_with_default(server) or {}
        mysql_port = server_config.get("mysql_port")
        root_password = server_config.get("root_password")
        takeover_data = {"switchConfigUrl": True, "connectionMode": "direct", "rootSysPassword": root_password,
                         "address": server.ip, "port": mysql_port,
                         "hostInfo": {"kind": "DEDICATED_PHYSICAL_MACHINE", "hostTypeId": host_type_id, "sshPort": ssh_config.port,
                                      "credentialId": credential_id}}
        proxyro_password = server_config.get("proxyro_password")
        if proxyro_password is not None and proxyro_password != "":
            takeover_data.update({"proxyroPassword": proxyro_password})
        takeover_result = cursor.take_over(takeover_data, stdio=stdio)
        stdio.verbose("takeover result %s" % takeover_result)
        task_id = takeover_result['data']['id']
        cluster_id = takeover_result['data']['clusterId']
        stdio.print("takeover task successfully submitted to ocp, you can check task at %s/task/%d" % (getattr(options, 'address', ''), task_id))
        return plugin_context.return_true(task_id=task_id, cluster_id=cluster_id)
    except Exception as ex:
        stdio.error("do takeover got exception:%s", ex)
        return plugin_context.return_false()
