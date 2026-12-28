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

from grafana_legacy_alerts import validate_migration


def upgrade_route(plugin_context, current_repository, dest_repository, *args, **kwargs):
    source, target = str(current_repository.version), str(dest_repository.version)
    if source != '7.5.17' or target != '13.3.2':
        plugin_context.stdio.error('Supported Grafana upgrade: 7.5.17 to 13.3.2')
        return plugin_context.return_false()
    cluster_config = plugin_context.cluster_config
    if cluster_config.docker_install:
        plugin_context.stdio.error('Grafana 7.5.17 to 13.3.2 upgrade requires an RPM deployment')
        return plugin_context.return_false()
    for server in cluster_config.servers:
        try:
            validate_migration(plugin_context.clients[server], cluster_config.get_server_conf(server))
        except (RuntimeError, OSError, ValueError) as exc:
            plugin_context.stdio.error('Grafana upgrade on {}: {}'.format(server, exc))
            return plugin_context.return_false()
    return plugin_context.return_true(route=[
        {'version': source}, {'version': target},
    ])
