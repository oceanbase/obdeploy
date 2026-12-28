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

from base64 import b64decode
from collections import defaultdict
from hashlib import pbkdf2_hmac
import json
import os
from shlex import quote
import re

from Crypto.Cipher import AES

from grafana_upgrade_api import MIGRATED, UNROUTED, admin_api
from grafana_upgrade_config import (ALERT_UPGRADE_ENV_VARS, check_environment, duration_seconds, read_ini,
                                    validate_server)


# These integrations share the listed settings with Grafana Alerting.
CHANNEL_FIELDS = {
    'webhook': {'url', 'httpMethod', 'username', 'password'},
    'email': {'addresses', 'singleEmail'},
    'slack': {'url', 'token', 'recipient', 'username', 'iconEmoji', 'iconUrl', 'icon_emoji', 'icon_url', 'mentionChannel',
              'mentionUsers', 'mentionGroups'},
    'teams': {'url'},
    'dingding': {'url', 'msgType'},
}
ALERT_STATES = {
    'no_data': 'NoData',
    'alerting': 'Alerting',
    'ok': 'OK',
    'keep_state': 'KeepLast',
    'error': 'Error',
}


def query_rows(client, database, query):
    command = 'test -f {db} && sqlite3 -batch -bail -cmd {timeout} {db} {query}'.format(
        db=quote(database), query=quote(query), timeout=quote('.timeout 5000'))
    result = client.execute_command(command)
    if not result:
        raise RuntimeError('could not read the legacy Grafana SQLite database')
    return [tuple(bytes.fromhex(value).decode('utf-8') for value in line.split('|'))
            for line in result.stdout.splitlines()]


def secret_setting(blob, secret):
    # Grafana 7 stores base64-encoded salt, IV, and AES-CFB ciphertext.
    data = b64decode(blob, validate=True)
    if not secret or len(data) <= 24:
        raise ValueError('unsupported encrypted setting')
    key = pbkdf2_hmac('sha256', secret.encode('utf-8'), data[:8], 10000, dklen=32)
    value = AES.new(key, AES.MODE_CFB, iv=data[8:24], segment_size=128).decrypt(data[24:]).decode('utf-8')
    if any(ord(char) < 32 for char in value):
        raise ValueError('invalid decrypted setting')
    return value


def convert_contact(row, secret_key):
    channel_id, org, uid, name, kind, raw, secure, default, reminder, frequency, no_resolve = row
    if kind not in CHANNEL_FIELDS:
        raise RuntimeError('unsupported Grafana notification channel {} (type {})'.format(channel_id, kind))
    try:
        settings = json.loads(raw or '{}')
        if set(settings) - (CHANNEL_FIELDS[kind] | {'uploadImage'}):
            raise ValueError('unknown channel option')
        if settings.pop('uploadImage', False):
            raise ValueError('legacy image uploads require manual migration')
        for key, value in json.loads(secure or '{}').items():
            if key not in CHANNEL_FIELDS[kind]:
                raise ValueError('unknown secure option')
            settings[key] = secret_setting(value, secret_key)
        if not name or not (settings.get('url') or
                            kind == 'email' and settings.get('addresses') or
                            kind == 'slack' and settings.get('token') and settings.get('recipient')):
            raise ValueError('missing notification destination')
        if 'url' in settings and not settings['url'].lower().startswith(('http://', 'https://')):
            raise ValueError('invalid notification URL')
        if kind == 'slack':
            for old, new in (('iconEmoji', 'icon_emoji'), ('iconUrl', 'icon_url')):
                if old in settings:
                    settings[new] = settings.pop(old)
        reminder_seconds, fractional = divmod(int(frequency or 0), 1000000000)
        if reminder == '1' and (fractional or not 0 < reminder_seconds <= duration_seconds('5d')):
            raise ValueError('unsupported reminder interval')
    except (ValueError, TypeError, AttributeError):
        raise RuntimeError('unsupported or invalid settings on Grafana notification channel {} (type {})'.format(
            channel_id, kind)) from None

    contact = {
        'uid': uid or 'obd-legacy-channel-' + channel_id,
        'name': name, 'type': kind, 'settings': settings, 'disableResolveMessage': no_resolve == '1',
    }
    return int(org), contact, {'id': channel_id, 'default': default == '1', 'reminder': reminder_seconds if reminder == '1' else None}


def alert_query(condition, datasources, queries, data):
    query = condition['query']
    reference, start, end = query['params']
    datasource = datasources[str(query['datasourceId'])]
    if not datasource[0] or datasource[1] != 'prometheus':
        raise ValueError('unsupported data source')
    model = dict(query['model'])
    if not model.get('expr'):
        raise ValueError('empty Prometheus expression')
    relative_from, relative_to = duration_seconds(start), duration_seconds(end)
    if relative_from <= relative_to:
        raise ValueError('unsupported alert time range')
    key = (reference, relative_from, relative_to, str(query['datasourceId']), json.dumps(model, sort_keys=True))
    if key not in queries:
        ref_id = 'Q' + str(len(queries) + 1)
        queries[key] = ref_id
        data.append({
            'refId': ref_id, 'datasourceUid': datasource[0],
            'relativeTimeRange': {'from': relative_from, 'to': relative_to},
            'model': dict(model, refId=ref_id, datasource={'type': 'prometheus', 'uid': datasource[0]}),
        })
    return dict(condition, query={'params': [queries[key]]})


def convert_rule(row, datasources, contacts, default_contacts):
    rule_id, org, panel, dashboard, parent, folder, dashboard_acl, name, message, state, frequency, raw = row
    try:
        if not dashboard or (parent and parent != '0' and not folder):
            raise ValueError('missing dashboard folder')
        if dashboard_acl == '1':
            raise ValueError('dashboard-specific permissions require manual migration')
        config = json.loads(raw)
        if not config['conditions'] or any(c['type'] != 'query' for c in config['conditions']):
            raise ValueError('unsupported legacy condition')
        data, queries = [], {}
        conditions = [alert_query(item, datasources, queries, data) for item in config['conditions']]
        data.append({
            'refId': 'Condition', 'datasourceUid': '-100',
            'relativeTimeRange': {'from': 0, 'to': 0},
            'model': {'refId': 'Condition', 'type': 'classic_conditions', 'conditions': conditions,
                      'datasource': {'type': '__expr__', 'uid': '-100'}},
        })
        selected = set(default_contacts)
        for notification in config.get('notifications', []):
            selected.add(contacts[str(notification.get('uid') or notification['id'])])
        labels = dict(config.get('alertRuleTags') or {})
        if any(label.startswith('obd_legacy_channel_') for label in labels):
            raise ValueError('legacy label conflicts with notification routing')
        labels[MIGRATED] = 'true'
        labels.update(('obd_legacy_channel_' + channel, 'true') for channel in selected)
        if not selected:
            labels[UNROUTED] = 'true'
        interval = int(frequency)
        if interval <= 0:
            raise ValueError('invalid legacy evaluation interval')
        rule = {
            'uid': 'obd-legacy-rule-' + rule_id, 'orgID': int(org), 'title': name,
            'condition': 'Condition', 'data': data, 'isPaused': state == 'paused',
            'noDataState': ALERT_STATES[config.get('noDataState', 'no_data')],
            'execErrState': ALERT_STATES[config.get('executionErrorState', 'alerting')],
            'for': '{}s'.format(duration_seconds(config.get('for', '0s'))),
            'annotations': {'__dashboardUid__': dashboard, '__panelId__': panel, 'summary': message},
            'labels': labels,
        }
        return folder, interval, rule
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        raise RuntimeError('unsupported Grafana legacy alert {} (dashboard {}, panel {})'.format(
            rule_id, dashboard, panel)) from None


def new_migration():
    return {'contacts': [], 'routes': [], 'groups': defaultdict(list), 'general_folder': None, 'unrouted': False}


def load_migration(client, database, secret_key, config=None):
    base_interval = 10
    min_interval = 10
    repeat_retention = '5d'
    if config is not None:
        enabled = config.get('feature_toggles', 'enable', fallback='')
        if 'configurableSchedulerTick' in re.split(r'[ ,]+', enabled):
            base_interval = duration_seconds(config.get('unified_alerting', 'scheduler_tick_interval', fallback='10s'))
        min_interval = duration_seconds(config.get('unified_alerting', 'min_interval', fallback='{}s'.format(base_interval)))
        if min_interval == base_interval:
            min_interval = max(base_interval, config.getint('alerting', 'min_interval_seconds', fallback=base_interval))
        repeat_retention = config.get('unified_alerting', 'notification_log_retention', fallback='5d')
        if not base_interval or min_interval < base_interval or min_interval % base_interval:
            raise RuntimeError('unsupported Grafana alert scheduler configuration')
    plan = defaultdict(new_migration)
    channels = defaultdict(dict)
    default_channels = defaultdict(set)
    for row in query_rows(client, database, '''
        SELECT hex(id), hex(org_id), hex(uid), hex(name), hex(type), hex(settings), hex(secure_settings),
               hex(is_default), hex(send_reminder), hex(frequency), hex(disable_resolve_message)
        FROM alert_notification ORDER BY id
    '''):
        org, contact, channel = convert_contact(row, secret_key)
        org_plan = plan[org]
        channel_id = channel['id']
        if any(c['name'] == contact['name'] for c in org_plan['contacts']):
            raise RuntimeError('ambiguous Grafana legacy notification channel names in organization {}'.format(org))
        channels[org].update({channel_id: channel_id, contact['uid']: channel_id})
        if channel['default']:
            default_channels[org].add(channel_id)
        org_plan['contacts'].append(contact)
        route = {
            'receiver': contact['name'], 'continue': True,
            'object_matchers': [['obd_legacy_channel_' + channel_id, '=', 'true']],
            'group_wait': '0s',
            'group_by': ['grafana_folder', 'alertname'],
        }
        if channel['reminder'] is not None:
            route['group_interval'] = route['repeat_interval'] = '{}s'.format(channel['reminder'])
        else:
            route['repeat_interval'] = repeat_retention
            route['group_interval'] = '10s'
        org_plan['routes'].append(route)
    sources = defaultdict(dict)
    for org, source_id, uid, kind in query_rows(client, database,
            'SELECT hex(org_id), hex(id), hex(uid), hex(type) FROM data_source'):
        sources[int(org)][source_id] = (uid, kind)
    for row in query_rows(client, database, '''
        SELECT hex(a.id), hex(a.org_id), hex(a.panel_id), hex(d.uid), hex(d.folder_id), hex(folder.uid),
               hex(EXISTS(SELECT 1 FROM dashboard_acl acl WHERE acl.dashboard_id = d.id)),
               hex(a.name), hex(a.message), hex(a.state), hex(a.frequency), hex(a.settings)
        FROM alert a LEFT JOIN dashboard d ON a.dashboard_id = d.id AND a.org_id = d.org_id
        LEFT JOIN dashboard folder ON d.folder_id = folder.id AND d.org_id = folder.org_id
        ORDER BY a.id
    '''):
        org = int(row[1])
        org_plan = plan[org]
        folder, interval, rule = convert_rule(row, sources[org], channels[org], default_channels[org])
        if interval < min_interval or interval % base_interval:
            raise RuntimeError('Grafana legacy alert {} evaluation interval {}s is incompatible with the '
                               'target scheduler'.format(row[0], interval))
        org_plan['unrouted'] |= UNROUTED in rule['labels']
        if not folder:
            org_plan['general_folder'] = {'uid': 'obd-legacy-alerts', 'title': 'Migrated Grafana alerts'}
            folder = org_plan['general_folder']['uid']
        name = 'Migrated legacy alerts ({}s)'.format(interval)
        rule.update(folderUID=folder, ruleGroup=name)
        org_plan['groups'][folder, name, interval].append(rule)
    return plan



def migration_key(client, home, database, config):
    encrypted = query_rows(client, database,
        "SELECT hex(id) FROM alert_notification WHERE trim(secure_settings) NOT IN ('', '{}', 'null') LIMIT 1")
    if not encrypted:
        return None
    key = config.get('security', 'secret_key', fallback=None)
    if key is None:
        defaults = read_ini(client, os.path.join(home, 'conf/defaults.ini'))
        key = defaults.get('security', 'secret_key', fallback='')
    if not key or key.startswith(('$__', '${')):
        raise RuntimeError('the Grafana legacy notification key requires explicit migration configuration')
    return key


def validate_migration(client, settings):
    home = settings['home_path']
    config = validate_server(client, home)
    database = os.path.join(home, 'data/grafana.db')
    key = migration_key(client, home, database, config)
    plan = load_migration(client, database, key, config)
    if plan:
        if any(item['groups'] for item in plan.values()):
            switches = [
                config.getboolean('alerting', 'enabled', fallback=True),
                config.getboolean('alerting', 'execute_alerts', fallback=True),
                config.getboolean('unified_alerting', 'execute_alerts', fallback=True),
            ]
            if not all(switches):
                raise RuntimeError('Grafana alert execution is disabled and requires an explicit migration')
        check_environment(client, home, ALERT_UPGRADE_ENV_VARS)
        if not client.execute_command('command -v curl'):
            raise RuntimeError('curl is required to import Grafana alerts through the local API')
        allowed = config.get('unified_alerting', 'allowed_integrations', fallback='')
        if allowed:
            allowed_types = {value.strip() for value in allowed.split(',')}
            contact_types = {item['type'] for org in plan.values() for item in org['contacts']}
            if not contact_types.issubset(allowed_types):
                raise RuntimeError('Grafana allowed_integrations excludes a legacy notification channel')
        with admin_api(client, settings, config) as api:
            api.check_access(plan)
    return config, key, frozenset(plan)
