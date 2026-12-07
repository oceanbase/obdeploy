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
import json


def recursive_update_dict(a, b):
    for key in b:
        if isinstance(b[key], dict) and isinstance(a.get(key), dict):
            a[key] = recursive_update_dict(a[key], b[key])
        else:
            a[key] = b[key]
    return a


def post_telemetry_background(name, data):
    """Post telemetry with untrusted values passed as literal argv entries."""
    from ssh import LocalClient

    return LocalClient.execute_command_background_argv([
        'obd', 'telemetry', 'post', name, '--data', json.dumps(data)
    ])
