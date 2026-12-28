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

import const


def jre_start(plugin_context, workflow, **kwargs):
    # A JRE switch must not run initialization, package upload or tenant creation.
    workflow.add(const.STAGE_FIRST, 'parameter_pre', 'ocp_const')
    if not plugin_context.cluster_config.depends:
        workflow.add_with_kwargs(const.STAGE_FIRST, {'need_connect': False}, 'cursor_check')
    workflow.add_with_kwargs(const.STAGE_FIRST, {'jre_restart': True}, 'start')
    return plugin_context.return_true()
