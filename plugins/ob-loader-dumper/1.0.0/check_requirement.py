# coding: utf-8
# Copyright (c) 2026 OceanBase.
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

from _tool import find_java8_home


def check_requirement(plugin_context, requirement_map=None, *args, **kwargs):
    if find_java8_home():
        return plugin_context.return_true(checked=True, requirements=set())
    return plugin_context.return_true(checked=False, requirements=set(requirement_map.values()))
