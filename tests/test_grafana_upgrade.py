import base64
from hashlib import pbkdf2_hmac
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from Crypto.Cipher import AES


def load_plugin(name):
    path = Path(__file__).resolve().parents[1] / 'plugins/grafana/7.5.17' / (name + '.py')
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


config = load_plugin('grafana_upgrade_config')
with patch.dict(sys.modules, {'grafana_upgrade_config': config}):
    api = load_plugin('grafana_upgrade_api')
    with patch.dict(sys.modules, {'grafana_upgrade_api': api}):
        legacy = load_plugin('grafana_legacy_alerts')
        with patch.dict(sys.modules, {'grafana_legacy_alerts': legacy}):
            upgrade = load_plugin('upgrade')
            route = load_plugin('upgrade_route')


class CommandResult(SimpleNamespace):
    def __bool__(self):
        return self.returncode == 0


class LocalClient:
    def get_file(self, local_path, remote_path):
        shutil.copyfile(remote_path, local_path)
        return True

    def execute_command(self, command):
        result = subprocess.run(command, shell=True, capture_output=True, text=True)
        return CommandResult(stdout=result.stdout, stderr=result.stderr, returncode=result.returncode)


def test_upgrade_routes_directly_to_the_target():
    context = Mock()
    context.cluster_config.docker_install = False
    context.cluster_config.servers = []
    route.upgrade_route(context, SimpleNamespace(version='7.5.17'), SimpleNamespace(version='13.3.2'))
    context.return_true.assert_called_once_with(route=[{'version': '7.5.17'}, {'version': '13.3.2'}])


def test_direct_conversion_preserves_rule_queries_and_default_and_explicit_routes(monkeypatch):
    condition = {
        'type': 'query', 'query': {'datasourceId': 7, 'model': {'expr': 'up'}, 'params': ['A', '5m', 'now']},
        'reducer': {'type': 'last', 'params': []}, 'evaluator': {'type': 'gt', 'params': [1]},
        'operator': {'type': 'and'},
    }
    rule = json.dumps({
        'conditions': [condition],
        'notifications': [{'uid': 'webhook-uid'}], 'for': '2m', 'noDataState': 'keep_state',
        'alertRuleTags': {'severity': 'urgent'},
    })
    results = [
        [('1', '1', 'mail-uid', 'Email', 'email', '{"addresses":"oncall@example.test"}', '{}', '1', '1', '300000000000', '0'),
         ('2', '1', 'webhook-uid', 'Team', 'webhook', '{"url":"http://127.0.0.1/"}', '{}', '0', '0', '0', '1')],
        [('1', '7', 'prom-uid', 'prometheus')],
        [('10', '1', '5', 'board', '12', 'folder', '0', 'Legacy high count', 'alert text', 'paused', '60', rule)],
    ]
    monkeypatch.setattr(legacy, 'query_rows', Mock(side_effect=results))
    migration = legacy.load_migration(None, 'grafana.db', None)[1]
    migrated, = migration['groups']['folder', 'Migrated legacy alerts (60s)', 60]
    assert migrated['isPaused']
    assert migrated['for'] == '120s'
    assert migrated['noDataState'] == 'KeepLast'
    assert migrated['annotations'] == {'__dashboardUid__': 'board', '__panelId__': '5', 'summary': 'alert text'}
    assert migrated['labels'] == {'severity': 'urgent', api.MIGRATED: 'true',
                                  'obd_legacy_channel_1': 'true', 'obd_legacy_channel_2': 'true'}
    assert migrated['data'][0]['datasourceUid'] == 'prom-uid'
    assert migrated['data'][0]['relativeTimeRange'] == {'from': 300, 'to': 0}
    assert migrated['data'][1]['model']['conditions'][0]['query'] == {'params': ['Q1']}
    assert {item['name'] for item in migration['contacts']} == {'Email', 'Team'}
    assert migration['contacts'][1]['disableResolveMessage']
    assert all(entry['continue'] for entry in migration['routes'])
    assert migration['routes'][0]['repeat_interval'] == '300s'
    assert migration['routes'][1]['repeat_interval'] == '5d'


def test_encrypted_legacy_webhook_settings_are_converted():
    secret = 'grafana-fixture-key'
    salt = b'test-slt'
    iv = bytes(range(16))
    key = pbkdf2_hmac('sha256', secret.encode(), salt, 10000, dklen=32)
    encrypted = AES.new(key, AES.MODE_CFB, iv=iv, segment_size=128).encrypt(b'test-password')
    secure = json.dumps({'password': base64.b64encode(salt + iv + encrypted).decode()})
    _, contact, _ = legacy.convert_contact(
        ('1', '1', 'webhook', 'Operations', 'webhook', '{"url":"https://example.test"}', secure,
         '0', '0', '0', '0'), secret)
    assert contact['settings']['password'] == 'test-password'


def test_unsupported_notification_is_rejected_by_the_route_before_upgrade(monkeypatch):
    context = Mock()
    context.cluster_config.docker_install = False
    context.cluster_config.servers = ['server']
    context.clients = {'server': Mock()}
    monkeypatch.setattr(route, 'validate_migration', Mock(side_effect=RuntimeError('unsupported notification')))
    route.upgrade_route(context, SimpleNamespace(version='7.5.17'), SimpleNamespace(version='13.3.2'))
    context.return_false.assert_called_once()
    context.return_true.assert_not_called()


def test_import_verification_rejects_missing_rule_or_contact(monkeypatch):
    client = Mock()
    monkeypatch.setattr(api, 'owns_http_address', Mock(return_value=True))
    service = api.UpgradeAPI(client, {'port': 3000, 'login_password': 'password', 'home_path': '/grafana'},
                             Mock(), '/temp', isolated=True)
    service.request = Mock(side_effect=[[{'uid': 'migrated-rule', 'isPaused': True}], []])
    migration = {'groups': {('folder', 'group', 60): [{'uid': 'migrated-rule', 'isPaused': True}]},
                 'contacts': [{'uid': 'webhook', 'name': 'Legacy webhook', 'type': 'webhook'}], 'routes': []}
    with pytest.raises(RuntimeError, match='missing in organization 1'):
        service.verify({1: migration})


def test_versioned_assets_replace_templates_without_overwriting_custom_config(tmp_path):
    client = LocalClient()
    home = tmp_path / 'grafana'
    old_config = home / 'conf'
    old_config.mkdir(parents=True)
    provision = tmp_path / 'provisioning'
    provision.mkdir()
    (old_config / 'provisioning').symlink_to(provision)
    (old_config / 'obd-grafana.ini').write_text('[server]\nhttp_port = 3000\n')
    (old_config / 'defaults.ini').write_text('old defaults')
    (home / 'public').mkdir()
    (home / 'public/old.js').touch()
    backup = tmp_path / 'backup'
    backup.mkdir()
    assert upgrade.stage_assets(client, str(home), str(backup))
    assert not (home / 'public').exists()

    (home / 'conf/provisioning').mkdir(parents=True)
    (home / 'conf/defaults.ini').write_text('new defaults')
    assert upgrade.restore_instance_config(client, str(home), str(backup))
    assert (home / 'conf/defaults.ini').read_text() == 'new defaults'
    assert (home / 'conf/obd-grafana.ini').read_text() == '[server]\nhttp_port = 3000\n'
    assert (home / 'conf/provisioning').resolve() == provision
    assert upgrade.restore_assets(client, str(home), str(backup))
    assert (home / 'conf/defaults.ini').read_text() == 'old defaults'
    assert (home / 'public/old.js').is_file()


def test_stop_guard_excludes_its_own_command_line(tmp_path):
    assert upgrade.is_stopped(LocalClient(), str(tmp_path / 'grafana'))



@pytest.mark.skipif(not shutil.which('sqlite3'), reason='requires the sqlite3 CLI')
def test_database_path_preflight_rejects_other_database(tmp_path):
    (tmp_path / 'conf').mkdir()
    (tmp_path / 'data').mkdir()
    (tmp_path / 'data/grafana.db').touch()
    ini = tmp_path / 'conf/obd-grafana.ini'
    ini.write_text('[server]\nhttp_addr = 127.0.0.1\n')
    config.validate_server(LocalClient(), str(tmp_path))
    ini.write_text('[paths]\ndata = different-data\n')
    with pytest.raises(RuntimeError, match='default SQLite database'):
        config.validate_server(LocalClient(), str(tmp_path))


def test_upgrade_keeps_backup_when_previous_attempt_is_incomplete(tmp_path):
    client = LocalClient()
    context = Mock()
    context.clients = {'server': client}
    context.cluster_config.servers = ['server']
    context.cluster_config.get_server_conf.return_value = {'home_path': str(tmp_path)}
    source = SimpleNamespace(name='grafana', version='7.5.17')
    target = SimpleNamespace(name='grafana', version='13.3.2')
    backup = tmp_path / 'previous'
    backup.mkdir()
    (tmp_path / '.grafana-upgrade-7.5.17-13.3.2.backup').symlink_to(backup)
    ctx = {'index': 1}
    run = Mock()
    upgrade.upgrade(context, ctx, [source, target], Mock(), Mock(), run, Mock())
    context.return_false.assert_called_once()
    run.assert_not_called()
    assert ctx['index'] == 1
    assert backup.is_dir()


def test_upgrade_leaves_a_running_source_untouched_if_stop_does_not_stop_it(tmp_path, monkeypatch):
    context = Mock()
    context.cluster_config.servers = ['server']
    context.clients = {'server': LocalClient()}
    context.cluster_config.get_server_conf.return_value = {'home_path': str(tmp_path)}
    source = SimpleNamespace(name='grafana', version='7.5.17')
    target = SimpleNamespace(name='grafana', version='13.3.2')
    monkeypatch.setattr(upgrade, 'validate_migration', Mock())
    monkeypatch.setattr(upgrade, 'is_stopped', Mock(return_value=False))
    monkeypatch.setattr(upgrade, 'owns_http_port', Mock(return_value=False))
    context.cluster_config.get_server_conf.return_value['port'] = 3000
    backup = Mock()
    monkeypatch.setattr(upgrade, 'backup_database', backup)
    ctx = {'index': 1}
    run = Mock(return_value=True)
    upgrade.upgrade(context, ctx, [source, target], Mock(), Mock(), run, Mock())
    context.return_false.assert_called_once()
    run.assert_called_once()
    backup.assert_not_called()
    assert ctx['index'] == 1


def test_partial_stop_restarts_only_stopped_servers_and_restores_state(monkeypatch):
    context = Mock()
    context.cluster_config.servers = ['first', 'second']
    context.clients = {'first': Mock(), 'second': Mock()}
    context.cluster_config.get_server_conf.return_value = {'home_path': '/grafana', 'port': 3000}
    source = SimpleNamespace(name='grafana', version='7.5.17')
    target = SimpleNamespace(name='grafana', version='13.3.2')
    monkeypatch.setattr(upgrade, 'validate_migration', Mock())
    monkeypatch.setattr(upgrade, 'is_stopped', lambda client, home: client is context.clients['first'])
    monkeypatch.setattr(upgrade, 'owns_http_port', Mock(return_value=True))
    ctx = {'index': 1}
    run = Mock(side_effect=[False, True])
    upgrade.upgrade(context, ctx, [source, target], Mock(), Mock(), run, lambda name, **kwargs: name)
    assert run.call_args_list[1].kwargs['grafana']['target_servers'] == ['first']
    assert ctx == {'index': 1, 'source_restored': True}



def test_muted_route_preserves_unassigned_legacy_alerts():
    service = object.__new__(api.UpgradeAPI)
    policy = {'receiver': 'existing-default'}
    routes = service.import_routes({'routes': [], 'unrouted': True}, policy)
    parent, = routes
    assert not parent.get('continue')
    assert parent['object_matchers'] == [[api.MIGRATED, '=', 'true']]
    assert parent['routes'] == [{'receiver': 'existing-default', 'mute_time_intervals': [api.MUTE_INTERVAL],
                                'object_matchers': [[api.UNROUTED, '=', 'true']]}]


def test_import_rejects_existing_rule_groups():
    service = object.__new__(api.UpgradeAPI)
    service.request = Mock(side_effect=[
        {'receiver': 'empty'},
        [],
        [{'uid': 'existing', 'folderUID': 'folder', 'ruleGroup': 'legacy-group'}],
    ])
    migration = {'contacts': [], 'general_folder': None, 'groups': {
        ('folder', 'legacy-group', 10): [{'uid': 'legacy-rule'}],
    }}
    with pytest.raises(RuntimeError, match='conflicts with an existing rule'):
        service.check_collisions(1, migration)
    assert service.request.call_count == 3


@pytest.mark.parametrize('reserved', ['grafana-default-email', 'empty', 'future-receiver'])
def test_import_rejects_reserved_contact_names(reserved):
    service = object.__new__(api.UpgradeAPI)
    service.request = Mock(side_effect=[
        {'receiver': 'empty', 'routes': [{'routes': [{'receiver': 'future-receiver'}]}]}, [],
    ])
    migration = {'contacts': [{'uid': 'legacy', 'name': reserved}], 'groups': {}, 'general_folder': None}
    with pytest.raises(RuntimeError, match='conflicts with an existing contact'):
        service.check_collisions(1, migration)
    assert service.request.call_count == 2



def test_grafana_global_options_before_security_section(tmp_path):
    ini = tmp_path / 'defaults.ini'
    ini.write_text('app_mode = production\n[security]\nsecret_key = fixture-key\n')
    assert config.read_ini(LocalClient(), str(ini)).get('security', 'secret_key') == 'fixture-key'



@pytest.mark.parametrize('features', ['Features: SSL IPv6', 'Features: SSL'])
def test_https_upgrade_checks_curl_ipv6_before_auth(monkeypatch, features):
    from configparser import ConfigParser

    config = ConfigParser(interpolation=None)
    config.read_string('[server]\nprotocol = https\nhttp_addr = ::\ndomain = grafana.example.test\n')
    monkeypatch.setattr(api, 'owns_http_address', Mock(return_value=True))
    client = Mock()
    client.execute_command.return_value = SimpleNamespace(stdout=features + '\n')
    if 'IPv6' not in features:
        with pytest.raises(RuntimeError, match='requires IPv6 support'):
            api.UpgradeAPI(client, {'port': 3000, 'login_password': 'test', 'home_path': '/grafana'},
                           config, '/tmp/isolated', isolated=False)
        client.put_file.assert_not_called()
        return
    service = api.UpgradeAPI(client, {'port': 3000, 'login_password': 'test', 'home_path': '/grafana'},
                             config, '/tmp/isolated', isolated=False)
    assert service.resolve == 'grafana.example.test:3000:::1'
    assert service.url == 'https://grafana.example.test:3000'
