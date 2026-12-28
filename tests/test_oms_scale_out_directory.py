import getpass
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

import oms_scale_out
from _deploy import ConfigParserManager, Deploy
from service.handler.oms_handler import OmsHandler
from ssh import LocalClient, SshClient, SshConfig, SshReturn


TARGET = '192.0.2.2'
CONTAINER = 'oms-demo.4.2.13-ce'


@pytest.fixture
def web_scale_out(tmp_path, monkeypatch):
    source = '192.0.2.1'
    (tmp_path / 'config.yaml').write_text(yaml.safe_dump({'oms-ce': {
        'servers': [source, '192.0.2.3'],
        'global': {'container_name': CONTAINER, 'mount_path': str(tmp_path), 'regions': [{
            'cm_location': 0, 'cm_url': 'http://oms.example', 'cm_is_default': True, 'cm_nodes': [source],
        }, {
            'cm_location': 2, 'cm_url': 'http://second.example', 'cm_nodes': ['192.0.2.3'],
        }]},
    }}))
    deploy = Deploy(str(tmp_path), config_parser_manager=ConfigParserManager(str(tmp_path)))
    coordinator = oms_scale_out.OmsScaleOutCoordinator(SimpleNamespace(stdio=None), deploy, 'oms-ce')
    coordinator.deploy_lock = nullcontext
    coordinator.start = Mock()
    coordinator.check_region_endpoint = Mock(return_value={'name': 'region_endpoint', 'result': 'PASSED'})
    handler = object.__new__(OmsHandler.__wrapped__)
    handler._scale_out_coordinator = Mock(return_value=coordinator)
    handler._scale_out_unavailable = Mock(return_value=(None, None))
    monkeypatch.setattr(oms_scale_out, 'read_shared_metadata', Mock(return_value={}))
    monkeypatch.setattr(oms_scale_out, 'source_tsdb_config', Mock(return_value={}))
    monkeypatch.setattr(oms_scale_out, 'check_target_metadb', Mock(return_value=[{'name': 'metadb', 'result': 'PASSED'}]))

    def execute(command):
        if command == 'docker images':
            return SshReturn(1, '', '')
        if command == 'sudo -n docker ps -a --format "{{.Names}}"':
            return SshReturn(0, 'prefix-' + CONTAINER + '\n' + CONTAINER.replace('.', 'x') + '\n', '')
        if command.startswith('df '):
            return SshReturn(0, '100G', '')
        return LocalClient.execute_command(command, stdio=Mock())

    client = Mock()
    client.execute_command.side_effect = execute
    monkeypatch.setattr(oms_scale_out, 'create_target_client', Mock(return_value=client))
    spec = {'oms-ce': {
        'scale_out': {'request_id': 'request', 'mode': 'add_nodes'},
        'servers': [{'ip': TARGET, 'cm_location': 0}],
        TARGET: {'mount_path': str(tmp_path / "OMS node's data")},
    }}
    return handler, coordinator, spec, client


def test_web_directory_precheck_and_start_recheck(web_scale_out, tmp_path):
    handler, coordinator, spec, client = web_scale_out
    path = tmp_path / "OMS node's data"
    path.mkdir()
    marker = path / '.hidden'
    marker.write_text('keep')

    result = handler.precheck_scale_out('demo', spec)
    assert result['result'] == 'FAILED'
    check, = [item for item in result['checks'] if item['name'] == 'directory']
    assert (check['target_ip'], check['cm_location'], check['result']) == (TARGET, 0, 'FAILED')
    assert check['message_code'] == 'DIRECTORY_NOT_EMPTY'
    assert check['detail'] == str(path)
    assert marker.read_text() == 'keep'
    client.close.assert_called_once()

    marker.unlink()
    result = handler.precheck_scale_out('demo', spec)
    assert result['result'] == 'SUCCESS'
    marker.touch()
    with pytest.raises(oms_scale_out.OmsScaleOutError, match='precheck failed'):
        handler.start_scale_out('demo', spec, check_id='request', topology_version=result['topology_digest'])
    coordinator.start.assert_not_called()
    assert client.close.call_count == 3


def test_new_region_checks_explicit_mounts_without_creating_directories(web_scale_out, tmp_path):
    handler, _, spec, _ = web_scale_out
    component = spec['oms-ce']
    component['scale_out'].update(mode='add_region', cm_location=1, cm_region='new',
                                  cm_url='https://new.example', drc_cm_heartbeat_db='new_db')
    component['servers'] = [TARGET]
    component[TARGET] = {key + '_mount_path': str(tmp_path / key) for key in ('logs', 'run', 'store')}
    assert handler.precheck_scale_out('demo', spec)['result'] == 'SUCCESS'
    assert not any((tmp_path / key).exists() for key in ('logs', 'run', 'store'))
    (tmp_path / 'store').mkdir()
    (tmp_path / 'store' / 'old').touch()
    result = handler.precheck_scale_out('demo', spec)
    assert result['result'] == 'FAILED'
    check, = [item for item in result['checks'] if item['name'] == 'directory']
    assert check['cm_location'] == 1
    assert check['detail'] == str(tmp_path / 'store')


@pytest.mark.parametrize('failure', [OSError('sensitive'), SshReturn(255, '', 'sensitive'), SshReturn(1, '', '')])
def test_directory_probe_failure_blocks_start_without_leaking_error(web_scale_out, failure):
    handler, _, spec, client = web_scale_out
    execute = client.execute_command.side_effect

    def fail_once(command):
        if 'docker ' in command:
            return execute(command)
        client.execute_command.side_effect = execute
        if isinstance(failure, Exception):
            raise failure
        return failure

    client.execute_command.side_effect = fail_once
    result = handler.precheck_scale_out('demo', spec)
    assert result['result'] == 'FAILED'
    assert any(check.get('message_code') == 'DIRECTORY_PROBE_FAILED' for check in result['checks'])
    assert 'sensitive' not in str(result)
    client.close.assert_called_once()


@pytest.mark.parametrize('space, expected', [('49G', 'FAILED'), ('50G', 'SUCCESS')])
def test_directory_free_space_boundary(web_scale_out, tmp_path, space, expected):
    handler, _, spec, client = web_scale_out
    execute = client.execute_command.side_effect
    client.execute_command.side_effect = lambda cmd: SshReturn(0, space, '') if cmd.startswith('df ') else execute(cmd)
    result = handler.precheck_scale_out('demo', spec)
    assert result['result'] == expected
    if expected == 'FAILED':
        check, = [item for item in result['checks'] if item['name'] == 'directory']
        assert check['message_code'] == 'DIRECTORY_CAPACITY'
        assert check['detail'] == str(tmp_path)


def test_each_region_checks_its_own_target(web_scale_out, tmp_path):
    handler, _, spec, _ = web_scale_out
    other = '192.0.2.4'
    spec['oms-ce']['servers'].append({'ip': other, 'cm_location': 2})
    spec['oms-ce'][other] = {'mount_path': str(tmp_path)}
    result = handler.precheck_scale_out('demo', spec)
    assert result['result'] == 'FAILED'
    assert [(c['target_ip'], c['cm_location'], c['result']) for c in result['checks'] if c['name'] == 'directory'] == [
        (TARGET, 0, 'PASSED'), (other, 2, 'FAILED')]


def test_forced_ssh_connects_and_closes_even_for_local_target(monkeypatch):
    transport = Mock()
    monkeypatch.setattr('ssh.SSHClient', Mock(return_value=transport))
    config = SshConfig('127.0.0.1', getpass.getuser())
    assert SshClient(config).is_local()
    client = SshClient(config, force_ssh=True)
    assert not client.is_local()
    assert client.connect(stdio_func='error')
    transport.connect.assert_called_once()
    client.close()
    transport.close.assert_called_once()


def test_web_container_precheck_and_start_recheck(web_scale_out):
    handler, coordinator, spec, client = web_scale_out
    execute = client.execute_command.side_effect
    available = handler.precheck_scale_out('demo', spec)
    assert available['result'] == 'SUCCESS'
    assert any(c['name'] == 'container' and c['result'] == 'PASSED' for c in available['checks'])

    def occupied(command):
        if command == 'sudo -n docker ps -a --format "{{.Names}}"':
            return SshReturn(0, 'other\n' + CONTAINER + '\n', '')
        return execute(command)

    client.execute_command.side_effect = occupied
    result = handler.precheck_scale_out('demo', spec)
    assert result['result'] == 'FAILED'
    conflict, = [c for c in result['checks'] if c['result'] == 'FAILED']
    assert (conflict['name'], conflict['cm_location'], conflict['target_ip']) == ('container', 0, TARGET)
    assert conflict['message_code'] == 'CONTAINER_NAME_OCCUPIED'
    assert conflict['detail'] == CONTAINER and CONTAINER in conflict['message']
    with pytest.raises(oms_scale_out.OmsScaleOutError, match='precheck failed'):
        handler.start_scale_out('demo', spec, check_id='request', topology_version=available['topology_digest'])
    coordinator.start.assert_not_called()
    assert client.close.call_count == 3


@pytest.mark.parametrize('failure', [OSError('sensitive'), SshReturn(1, '', 'sensitive')])
def test_container_probe_failure_blocks_start_without_leaking_error(web_scale_out, failure):
    handler, _, spec, client = web_scale_out
    execute = client.execute_command.side_effect

    def failed(command):
        if 'docker ps' in command:
            if isinstance(failure, Exception):
                raise failure
            return failure
        return execute(command)

    client.execute_command.side_effect = failed
    result = handler.precheck_scale_out('demo', spec)
    assert result['result'] == 'FAILED'
    check, = [c for c in result['checks'] if c['result'] == 'FAILED']
    assert check['message_code'] == 'CONTAINER_PROBE_FAILED'
    assert 'sensitive' not in str(result)
    client.close.assert_called_once()


def test_target_container_override_blocks_execution_before_writes(web_scale_out, monkeypatch):
    handler, coordinator, spec, client = web_scale_out
    override = '/oms.override'
    spec['oms-ce'][TARGET]['container_name'] = override
    execute = client.execute_command.side_effect

    def probe(command):
        if command == 'docker images' or command.startswith('docker info') or command.startswith('ss '):
            return SshReturn(0, '', '')
        if command.startswith('docker image ls'):
            return SshReturn(0, 'oms-ce:4.2.16', '')
        if command == 'docker ps -a --format "{{.Names}}"':
            return SshReturn(0, 'oms.override\n', '')
        return execute(command)

    client.execute_command.side_effect = probe
    result = handler.precheck_scale_out('demo', spec)
    conflict, = [c for c in result['checks'] if c['result'] == 'FAILED']
    assert conflict['detail'] == override
    cluster = coordinator.deploy.deploy_config.components['oms-ce']
    branch = coordinator.merge_branch_servers(cluster, result['target_topology'][0], spec['oms-ce'])
    branch.scale_out_node_configs[TARGET].update(dict.fromkeys(
        ('ghana_server_port', 'nginx_server_port', 'cm_server_port', 'supervisor_server_port', 'sshd_server_port'), 8080))
    distribute, start = Mock(), Mock()
    monkeypatch.setattr(oms_scale_out, 'distribute_region_config', distribute)
    monkeypatch.setattr(oms_scale_out, 'start_target_container', start)
    outcome = oms_scale_out.run_region_branch(branch, TARGET, {'image': 'oms-ce:4.2.16'}, {}, 10)
    assert not outcome['passed'] and outcome['phase'] == 'PRECHECK'
    assert TARGET in outcome['error'] and override in outcome['error']
    distribute.assert_not_called()
    start.assert_not_called()
