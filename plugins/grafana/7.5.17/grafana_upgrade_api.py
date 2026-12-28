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

import base64
from contextlib import contextmanager
import ipaddress
import json
import os
import re
from shlex import quote
from tempfile import TemporaryDirectory
from urllib.parse import quote as urlquote, urlsplit

from grafana_upgrade_config import duration_seconds, owns_http_address


MIGRATED = 'obd_legacy_channel_migrated'
UNROUTED = 'obd_legacy_channel_unassigned'
MUTE_INTERVAL = 'obd-legacy-no-receiver'


class UpgradeAPI:
    def __init__(self, client, settings, source_config, directory, isolated):
        self.client = client
        self.directory = directory
        port = int(settings['port'])
        protocol = 'http'
        path = ''
        addresses = ['127.0.0.1']
        if not isolated:
            protocol = source_config.get('server', 'protocol', fallback='http')
            if protocol not in ('http', 'https'):
                raise RuntimeError('Grafana alert migration requires a local HTTP(S) admin API')
            bind = source_config.get('server', 'http_addr', fallback='')
            if bind == '':
                addresses = ['127.0.0.1', '::1']
            elif bind == '0.0.0.0':
                addresses = ['127.0.0.1']
            else:
                addresses = ['::1' if bind in ('::', '[::]') else bind.strip('[]')]

        selected = None
        for candidate in map(ipaddress.ip_address, addresses):
            if not candidate.is_loopback:
                result = client.execute_command('ip -o address show to {}'.format(quote(str(candidate))))
                if not result or not result.stdout.strip():
                    raise RuntimeError('Grafana migration API must use an address local to the instance')
            if owns_http_address(client, settings['home_path'], candidate, port):
                selected = candidate
                break
        if selected is None:
            raise RuntimeError('could not confirm the local HTTP address and port belong to the managed Grafana process')
        address = '[{}]'.format(selected) if selected.version == 6 else str(selected)

        self.resolve = None
        if not isolated:
            root = source_config.get('server', 'root_url', fallback='')
            domain = source_config.get('server', 'domain', fallback='localhost')
            root = urlsplit(root.replace('%(protocol)s', protocol).replace('%(domain)s', domain)
                            .replace('%(http_port)s', str(port)))
            if source_config.getboolean('server', 'serve_from_sub_path', fallback=False):
                path = root.path.rstrip('/')
            if protocol == 'https':
                hostname = root.hostname or domain
                if selected.version == 6:
                    result = client.execute_command('curl --version')
                    features = next((line.split() for line in result.stdout.splitlines()
                                     if line.startswith('Features:')), []) if result else []
                    if 'IPv6' not in features:
                        raise RuntimeError('Grafana HTTPS on IPv6 requires IPv6 support in curl')
                if not re.fullmatch(r'[A-Za-z0-9.-]+', hostname):
                    raise RuntimeError('configure the Grafana HTTPS server domain before migrating alerts')
                self.resolve = '{}:{}:{}'.format(hostname, port, selected)
                address = hostname
        self.url = '{}://{}:{}{}'.format(protocol, address, port, path)
        user = source_config.get('security', 'admin_user', fallback='admin')
        password = settings.get('login_password')
        if not password:
            raise RuntimeError('configure the Grafana administrator password in OBD before migrating alerts')
        self.auth = base64.b64encode('{}:{}'.format(user, password).encode('utf-8')).decode('ascii')

    def request(self, method, path, org=None, data=None, missing=False):
        with TemporaryDirectory() as folder:
            config = os.path.join(folder, 'request.conf')
            body = os.path.join(folder, 'body.json')
            with open(config, 'w') as stream:
                stream.write('header = "Authorization: Basic {}"\n'.format(self.auth))
                stream.write('header = "Content-Type: application/json"\n')
                stream.write('header = "X-Disable-Provenance: true"\n')
                if org is not None:
                    stream.write('header = "X-Grafana-Org-Id: {}"\n'.format(int(org)))
                if data is not None:
                    with open(body, 'w') as output:
                        json.dump(data, output)

            for local in (config, body) if data is not None else (config,):
                if not self.client.put_file(local, os.path.join(self.directory, os.path.basename(local))):
                    raise RuntimeError('could not transfer Grafana migration request')
        args = ['curl', '-q', '--silent', '--max-time', '15', '--noproxy', '*',
                '--config', os.path.join(self.directory, 'request.conf'), '--request', method,
                '--write-out', '\\n%{http_code}']
        if self.resolve:
            args.extend(('--resolve', self.resolve))
        if data is not None:
            args.extend(('--data-binary', '@' + os.path.join(self.directory, 'body.json')))
        args.append(self.url + path)
        command = ' '.join(quote(arg) for arg in args)
        result = self.client.execute_command(command)
        if not result:
            raise RuntimeError('Grafana {} {} failed to connect'.format(method, path))
        response, separator, status = result.stdout.rstrip('\n').rpartition('\n')
        if separator and status == '404' and missing:
            return None
        if not separator or status not in ('200', '201', '202', '204'):
            # A Grafana error body may echo contact settings or credentials.
            raise RuntimeError('Grafana {} {} failed (HTTP {})'.format(method, path, status if separator else 'unknown'))
        return json.loads(response) if response else None

    def check_access(self, orgs):
        accessible = {int(item['orgId']) for item in self.request('GET', '/api/user/orgs') if item['role'] == 'Admin'}
        if not set(orgs).issubset(accessible):
            raise RuntimeError('the configured Grafana administrator needs admin access in every migrated organization')

    def import_routes(self, migration, policy):
        routes = list(migration['routes'])
        if migration['unrouted']:
            routes.insert(0, {
                'receiver': policy['receiver'], 'mute_time_intervals': [MUTE_INTERVAL],
                'object_matchers': [[UNROUTED, '=', 'true']],
            })
        return [{
            'receiver': policy['receiver'], 'object_matchers': [[MIGRATED, '=', 'true']],
            'routes': routes,
        }]

    def check_collisions(self, org, migration):
        policy = self.request('GET', '/api/v1/provisioning/policies', org)
        existing = self.request('GET', '/api/v1/provisioning/contact-points', org)
        names = {item['name'] for item in existing} | policy_receivers(policy) | {'grafana-default-email'}
        uids = {item['uid'] for item in existing}
        if any(item['name'] in names or item['uid'] in uids for item in migration['contacts']):
            raise RuntimeError('legacy Grafana contact point conflicts with an existing contact in organization {}'.format(org))
        existing = self.request('GET', '/api/v1/provisioning/alert-rules', org)
        groups = {(item['folderUID'], item['ruleGroup']) for item in existing}
        uids = {item['uid'] for item in existing}
        for (folder, name, _), rules in migration['groups'].items():
            if (folder, name) in groups or any(rule['uid'] in uids for rule in rules):
                raise RuntimeError('legacy Grafana rule import conflicts with an existing rule in organization {}'.format(org))
        folder = migration['general_folder']
        if folder and self.request('GET', '/api/folders/' + folder['uid'], org, missing=True) is not None:
            raise RuntimeError('the Grafana migration folder UID is already in use in organization {}'.format(org))
        return policy

    def provision(self, plan):
        for org, migration in plan.items():
            policy = self.check_collisions(org, migration)
            folder = migration['general_folder']
            if folder:
                self.request('POST', '/api/folders', org, folder)
            for contact in migration['contacts']:
                self.request('POST', '/api/v1/provisioning/contact-points', org, contact)
            if migration['routes'] or migration['unrouted']:
                endpoint = '/api/v1/provisioning/policies'
                if migration['unrouted']:
                    self.request('POST', '/api/v1/provisioning/mute-timings', org,
                                 {'name': MUTE_INTERVAL, 'time_intervals': [{}]})
                policy['routes'] = self.import_routes(migration, policy) + policy.get('routes', [])
                self.request('PUT', endpoint, org, policy)
            for (folder, name, seconds), rules in migration['groups'].items():
                endpoint = '/api/v1/provisioning/folder/{}/rule-groups/{}'.format(
                    urlquote(folder, safe=''), urlquote(name, safe=''))
                self.request('PUT', endpoint, org, {'title': name, 'folderUid': folder,
                                                    'interval': seconds, 'rules': rules})

    def verify(self, plan):
        rule_count, contact_count = 0, 0
        for org, migration in plan.items():
            rules = self.request('GET', '/api/v1/provisioning/alert-rules', org)
            contacts = self.request('GET', '/api/v1/provisioning/contact-points', org)
            actual_rules = {(rule['uid'], rule.get('isPaused', False)) for rule in rules}
            actual_contacts = {(contact['uid'], contact['name'], contact['type']) for contact in contacts}
            expected_rules = {(rule['uid'], rule['isPaused']) for group in migration['groups'].values() for rule in group}
            expected_contacts = {(contact['uid'], contact['name'], contact['type']) for contact in migration['contacts']}
            if not expected_rules.issubset(actual_rules) or not expected_contacts.issubset(actual_contacts):
                raise RuntimeError('migrated Grafana rules or contact points are missing in organization {}'.format(org))
            if migration['routes'] or migration['unrouted']:
                policy = self.request('GET', '/api/v1/provisioning/policies', org)
                expected, = self.import_routes(migration, policy)
                actual = next(iter(policy.get('routes') or []), {})
                if (actual.get('continue', False) or actual.get('object_matchers') != expected['object_matchers']
                        or not routes_match(actual.get('routes') or [], expected['routes'])):
                    raise RuntimeError('migrated Grafana notification routing is missing in organization {}'.format(org))
            rule_count += len(expected_rules)
            contact_count += len(expected_contacts)
        return rule_count, contact_count


def policy_receivers(policy):
    receiver = policy.get('receiver')
    names = {receiver} if receiver else set()
    for route in policy.get('routes') or []:
        names.update(policy_receivers(route))
    return names


def routes_match(actual, expected):
    if len(actual) != len(expected):
        return False
    for route, spec in zip(actual, expected):
        for field, value in spec.items():
            observed = route.get(field)
            if field in ('group_wait', 'group_interval', 'repeat_interval') and observed is not None:
                if duration_seconds(observed) != duration_seconds(value):
                    return False
            elif observed != value:
                return False
    return True


@contextmanager
def admin_api(client, settings, source_config, isolated=False):
    home = settings['home_path']
    result = client.execute_command('umask 077 && mktemp -d -- {}'.format(quote(os.path.join(home, '.alert-import.XXXXXXXX'))))
    if not result or not result.stdout.strip().startswith(os.path.join(home, '.alert-import.')):
        raise RuntimeError('could not create a private Grafana migration directory')
    directory = result.stdout.strip()
    try:
        yield UpgradeAPI(client, settings, source_config, directory, isolated)
    finally:
        files = (os.path.join(directory, 'request.conf'), os.path.join(directory, 'body.json'))
        if not client.execute_command('rm -f -- {} {} && rmdir -- {}'.format(
                quote(files[0]), quote(files[1]), quote(directory))):
            raise RuntimeError('could not remove private Grafana migration requests from {}'.format(directory))
