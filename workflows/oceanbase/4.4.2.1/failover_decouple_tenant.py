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

import const


def failover_decouple_tenant(plugin_context, workflow, *args, **kwargs):
    options = plugin_context.options
    if not getattr(options, 'skip_cluster_status_check', False):
        workflow.add(const.STAGE_FIRST, 'status')
        workflow.add_with_component(const.STAGE_FIRST, 'general', 'status_check')
    connection_options = {'option_mode': 'failover_decouple_tenant'}
    if (plugin_context.cluster_config.name == const.COMP_OB_CE and
            len(plugin_context.cmds) > 2 and plugin_context.cmds[2] == 'failover'):
        connection_options['defer_primary_sql_health'] = True
    workflow.add_with_kwargs(const.STAGE_SECOND, connection_options, 'get_relation_tenants', 'get_deployment_connections')
    workflow.add(const.STAGE_SECOND, 'failover_decouple_tenant_pre', 'failover_decouple_strong_sync_tenant', 'failover_decouple_tenant')
    workflow.add_with_kwargs(const.STAGE_SECOND, {'delete_password': False}, 'delete_standby_info')
    plugin_context.return_true()
