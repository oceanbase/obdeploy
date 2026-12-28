import base64
import json
from contextlib import nullcontext
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import oms_scale_out as scale
from core import ObdHome
from service.handler.oms_handler import OmsHandler
from ssh import SshReturn


def mock_curl(client, status, output):
    client.is_local.return_value = False
    client.env_str = 'export PATH=/usr/bin:$PATH;'
    stdin, stdout = Mock(), Mock()
    stdout.read.return_value = output
    stdout.channel.recv_exit_status.return_value = status
    client.ssh_client.exec_command.return_value = (stdin, stdout, None)
    return stdin


@pytest.fixture
def deployment(monkeypatch):
    source, target = '192.0.2.1', '192.0.2.2'
    region = scale._canonical_region({
        'cm_location': 0, 'cm_is_default': True, 'cm_url': 'https://oms.example',
        'cm_nodes': [source, target],
    })
    config = Mock()
    config.get_global_conf_with_default.return_value = {
        'regions': [dict(region, cm_nodes=[source])],
        'tsdb_service': 'INFLUXDB', 'tsdb_url': 'metrics.example:8086',
        'tsdb_username': 'metrics-user', 'tsdb_password': 'metrics-secret',
    }
    config.scale_out_node_configs = {}
    config.servers = [SimpleNamespace(ip=source)]
    config.get_server_conf_with_default.return_value = {'container_name': 'oms'}
    source_client, target_client = Mock(), Mock()
    source_config = dict(config.get_global_conf_with_default(), tsdb_enabled='true')
    source_client.execute_command.return_value = SshReturn(0, json.dumps(source_config), '')
    clients = {source: source_client, target: target_client}
    monkeypatch.setattr(scale, 'create_target_client', lambda cluster, ip, timeout: clients[ip])
    monkeypatch.setattr(scale, 'docker_run_sudo_prefix', lambda client: '')
    return config, region, clients


def test_influxdb_inheritance_uses_running_config(deployment):
    config, region, clients = deployment
    settings = config.get_global_conf_with_default()
    settings.update(tsdb_enabled=False, settings={'tsdb_enabled': 'false', 'tsdb_url': 'stale:8086'})
    source = clients[region['cm_nodes'][0]]
    plugin = run_path(str(Path(__file__).parents[1] / 'plugins/oms/1.0.0/scale_out.py'))
    context = Mock(cluster_config=config)
    context.get_variable.side_effect = {'target_topology': [region]}.get
    config.get_original_global_conf.return_value = settings
    config.servers.append(SimpleNamespace(ip=region['cm_nodes'][1]))
    for overrides, expected in [({'tsdb_enabled': 'true'}, 'true'), ({'tsdb_enabled': False}, False), ({}, None)]:
        live = dict(tsdb_service='INFLUXDB', tsdb_url='metrics.example:8086', tsdb_username='user',
                    tsdb_password='live-password', **overrides)
        source.execute_command.return_value = SshReturn(0, json.dumps(live), '')
        plugin['oms_scale_out_generate_region_configs'](context)
        for node in (scale.prepare_target_configs(config, [region])[0],
                     context.return_true.call_args.kwargs['region_configs'][0]):
            assert node.get('tsdb_enabled') == expected
            for key in ('tsdb_service', 'tsdb_url', 'tsdb_username', 'tsdb_password'):
                assert node[key] == live[key]
    assert 'docker exec oms cat /home/admin/conf/config.yaml' in source.execute_command.call_args.args[0]


@pytest.fixture
def precheck(deployment, monkeypatch):
    config, region, clients = deployment
    target = region['cm_nodes'][-1]
    spec = {'servers': [{'ip': target, 'cm_location': '0'}], 'operation': {'request_id': 'req'}}
    coordinator = object.__new__(scale.OmsScaleOutCoordinator)
    coordinator.deploy = SimpleNamespace(deploy_config=SimpleNamespace(components={'oms': config}))
    coordinator.component_name = 'oms'
    coordinator.inspect_request = Mock(return_value=(None, spec, [region], [region], None, None))
    coordinator.deploy_lock = nullcontext
    coordinator.start = Mock()
    passed = {'name': 'metadb', 'result': 'PASSED'}
    coordinator.check_region_endpoint = Mock(return_value={'name': 'region_endpoint', 'result': 'PASSED'})
    coordinator.check_target_host = Mock(return_value=[
        {'name': 'container', 'result': 'PASSED'}, {'name': 'directory', 'result': 'PASSED'},
    ])
    monkeypatch.setattr(scale, 'read_shared_metadata', Mock(return_value={}))
    monkeypatch.setattr(scale, 'check_target_metadb', Mock(return_value=[passed]))
    return coordinator, spec, region, clients


def test_cli_and_web_probe_new_node_and_recheck_before_start(precheck):
    coordinator, spec, region, clients = precheck
    target = region['cm_nodes'][-1]
    client = clients[target]
    stdin = mock_curl(client, 7, b'000 sensitive error')
    cli = SimpleNamespace(get_oms_scale_out_coordinator=lambda name: coordinator, _call_stdio=Mock())
    handler = object.__new__(OmsHandler.__wrapped__)
    handler._scale_out_coordinator = Mock(return_value=coordinator)
    handler._scale_out_unavailable = Mock(return_value=(None, None))

    assert ObdHome.handle_oms_scale_out(cli, 'demo', 'oms', {}, True) is False
    client.close.assert_called_once()
    command = client.ssh_client.exec_command.call_args.args[0]
    token = base64.b64encode(b'metrics-user:metrics-secret')
    stdin.write.assert_called_once_with(b'header = "Authorization: Basic %s"\n' % token)
    assert '--config -' in command
    assert 'http://metrics.example:8086/ping' in command
    assert '--noproxy' in command and '--max-time' in command
    result = handler.precheck_scale_out('demo', {})
    assert json.loads(cli._call_stdio.call_args.args[1]) == result
    assert result['result'] == 'FAILED'
    assert [item['name'] for item in result['checks'] if item['name'] in ('influxdb', 'container', 'directory')] == [
        'influxdb', 'container', 'directory']
    check = next(item for item in result['checks'] if item.get('name') == 'influxdb')
    assert check['target_ip'] == target and check['cm_location'] == 0
    assert target in check['message'] and 'metrics.example:8086' in check['message']
    for secret in ('metrics-user', 'metrics-secret', token.decode(), 'sensitive error'):
        assert secret not in command + str(result)

    mock_curl(client, 0, b'204')
    assert handler.precheck_scale_out('demo', {})['result'] == 'SUCCESS'
    assert ObdHome.handle_oms_scale_out(cli, 'demo', 'oms', {}, True) is True
    mock_curl(client, 0, b'503')
    with pytest.raises(scale.OmsScaleOutError, match='precheck failed'):
        handler.start_scale_out('demo', {}, check_id='req', topology_version=result['topology_digest'])
    coordinator.start.assert_not_called()


@pytest.mark.parametrize('flag', [False, 'false', None])
def test_disabled_takeover_skips_probe(precheck, flag):
    coordinator, spec, region, clients = precheck
    source, target = region['cm_nodes']
    live = {'tsdb_service': 'INFLUXDB', 'tsdb_url': 'metrics.example:8086'}
    if flag is not None:
        live['tsdb_enabled'] = flag
    clients[source].execute_command.return_value = SshReturn(0, json.dumps(live), '')
    assert coordinator.precheck([region], spec)['result'] == 'SUCCESS'
    clients[target].ssh_client.exec_command.assert_not_called()


def test_influxdb_checks_all_regions_and_rejects_unreadable_source(precheck):
    coordinator, spec, region, clients = precheck
    source, target = region['cm_nodes']
    source2, target2 = '192.0.2.3', '192.0.2.4'
    other = dict(region, cm_nodes=[source2, target2], cm_location=1, cm_is_default=False, drc_cm_heartbeat_db='other')
    config = coordinator.deploy.deploy_config.components['oms']
    config.servers.append(SimpleNamespace(ip=source2))
    config.get_global_conf_with_default()['regions'].append(dict(other, cm_nodes=[source2]))
    spec['servers'].append({'ip': target2, 'cm_location': 1})
    clients[source2] = Mock()
    clients[source2].execute_command.return_value = SshReturn(0, json.dumps({
        'tsdb_service': 'INFLUXDB', 'tsdb_enabled': True, 'tsdb_url': 'https://metrics2.example:8086',
    }), '')
    mock_curl(clients[target], 7, b'000')
    clients[target2] = Mock()
    mock_curl(clients[target2], 0, b'204')
    result = coordinator.precheck([region, other], spec)
    assert result['result'] == 'FAILED'
    assert [(item['target_ip'], item['detail'], item['result']) for item in result['checks']
            if item.get('name') == 'influxdb'] == [
        (target, 'metrics.example:8086', 'FAILED'), (target2, 'metrics2.example:8086', 'PASSED')]
    # The takeover entry node has no TSDB. Only the second region should probe.
    config.get_global_conf_with_default().pop('tsdb_service')
    clients[source].execute_command.return_value = SshReturn(0, 'cm_location: 0', '')
    result = coordinator.precheck([region, other], spec)
    assert result['result'] == 'SUCCESS'
    assert [i['target_ip'] for i in result['checks'] if i.get('name') == 'influxdb'] == [target2]
    config.get_global_conf_with_default()['tsdb_service'] = 'INFLUXDB'
    nodes = scale.prepare_target_configs(config, [region, other])
    assert not set(nodes[0]).intersection(scale.TSDB_KEYS)
    assert nodes[1]['tsdb_url'] == 'https://metrics2.example:8086'
    clients[source].execute_command.side_effect = RuntimeError('sensitive')
    result = coordinator.precheck([region, other], spec)
    assert result['result'] == 'FAILED' and 'sensitive' not in str(result)
    assert any(item.get('message_code') == 'INFLUXDB_SOURCE_CONFIG_FAILED' for item in result['checks'])


@pytest.mark.parametrize('address', [None, 'host:invalid', 'http://user:secret@host:8086', 'host:8086/?token=secret'])
def test_invalid_influxdb_address_is_not_executed_or_echoed(monkeypatch, address):
    connect = Mock()
    monkeypatch.setattr(scale, 'create_target_client', connect)
    config = {'tsdb_url': address, 'tsdb_enabled': True, 'tsdb_service': 'INFLUXDB'}
    check = scale.check_target_influxdb(None, '192.0.2.2', 0, config)
    assert check['result'] == 'FAILED'
    assert check['message_code'] == 'INFLUXDB_INVALID_ADDRESS'
    assert 'secret' not in str(check)
    connect.assert_not_called()


@pytest.mark.parametrize('username, status, output, expected', [
    ('user', 0, b'401', 'INFLUXDB_AUTH_FAILED'),
    ('user', 0, b'403', 'INFLUXDB_AUTH_FAILED'),
    (None, 0, b'401', 'INFLUXDB_AUTH_FAILED'),
    (None, 0, b'204', None),
    ('user', 0, b'200', None),
    ('user', 28, b'000', 'INFLUXDB_TARGET_PROBE_FAILED'),
    ('user', 0, b'503', 'INFLUXDB_TARGET_PROBE_FAILED'),
])
def test_influxdb_ping_auth_and_transport(monkeypatch, username, status, output, expected):
    client = Mock()
    client.is_local.return_value = True
    monkeypatch.setattr(scale, 'create_target_client', Mock(return_value=client))
    run = Mock(return_value=SimpleNamespace(returncode=status, stdout=output))
    monkeypatch.setattr(scale.subprocess, 'run', run)
    password = 'secret:"\n雪'
    config = dict(tsdb_service='INFLUXDB', tsdb_enabled=True, tsdb_url='https://metrics.example:8086',
                  tsdb_username=username, tsdb_password=password)
    check = scale.check_target_influxdb(None, '192.0.2.2', 1, config)
    assert check.get('message_code') == expected
    assert check['result'] == ('FAILED' if expected else 'PASSED')
    assert check['detail'] == 'metrics.example:8086'
    args, = run.call_args.args
    assert args[-1] == 'https://metrics.example:8086/ping'
    token = base64.b64encode(('user:' + password).encode())
    assert run.call_args.kwargs['input'] == (b'header = "Authorization: Basic %s"\n' % token if username else b'')
    assert all(value not in str(args) + str(check) for value in ('secret', token.decode()))
