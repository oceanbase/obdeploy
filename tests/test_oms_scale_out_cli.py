import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

import oms_scale_out
from _deploy import ConfigParserManager, Deploy
from core import ObdHome
from oms_scale_out import OmsScaleOutCoordinator, OmsScaleOutError


def test_scale_out_replay_prints_failed_operation_with_metadb_timestamps():
    timestamp = datetime(2026, 12, 8, 1, 2, 3)
    operation = {
        'status': 'WAITING',
        'regions': [{'phase': 'PRECHECK', 'error': 'Directory is not empty'}],
        'runtime_kwargs': {'metadata': {'rm_cluster_info': [{'gmt_create': timestamp}]}},
        'request_digest': 'internal-digest',
    }
    coordinator = OmsScaleOutCoordinator.__new__(OmsScaleOutCoordinator)
    coordinator.inspect_request = Mock(return_value=(operation, {}, [], [], None, None))
    cli = SimpleNamespace(
        get_oms_scale_out_coordinator=lambda name: coordinator,
        _call_stdio=Mock(),
    )

    assert ObdHome.handle_oms_scale_out(cli, 'test', 'oms', {}, False) is False

    action, output = cli._call_stdio.call_args.args
    assert action == 'print'
    result = json.loads(output)
    assert result['regions'][0]['error'] == 'Directory is not empty'
    assert result['runtime_kwargs']['metadata']['rm_cluster_info'][0]['gmt_create'] == timestamp.isoformat()
    assert 'request_digest' not in result


def test_scale_out_replay_commits_the_durable_operation():
    operation = {'operation_id': 'op', 'request_id': 'test', 'status': 'SUCCESS', 'commit_state': 'READY_TO_COMMIT'}
    topology = [{'cm_nodes': ['192.0.2.1', '192.0.2.2']}]
    component_spec = {
        'scale_out': {'request_id': 'test', 'mode': 'add_nodes', 'cm_location': 1},
        'servers': ['192.0.2.2'],
    }
    coordinator = Mock()
    coordinator.inspect_request.return_value = operation, {}, [], topology, None, None
    coordinator.complete.return_value = dict(operation, commit_state='COMMITTED')
    coordinator.sanitize_operation.return_value = {}
    cli = SimpleNamespace(get_oms_scale_out_coordinator=lambda name: coordinator,
                          _call_stdio=Mock(), deploy=Mock())

    assert ObdHome.handle_oms_scale_out(cli, 'test', 'oms', component_spec, False) is True

    coordinator.complete.assert_called_once_with('op')


@pytest.fixture
def oms_resume_cli(tmp_path, monkeypatch):
    source, target = '192.0.2.1', '192.0.2.2'
    config_path = tmp_path / 'config.yaml'
    config_path.write_text(yaml.safe_dump({'oms': {
        'servers': [source],
        'global': {'regions': [{
            'cm_location': 1, 'cm_url': 'http://oms.example', 'cm_is_default': True, 'cm_nodes': [source],
        }]},
    }}))
    deploy = Deploy(str(tmp_path), config_parser_manager=ConfigParserManager(str(tmp_path)))
    cluster_config = deploy.deploy_config.components['oms']
    coordinator = OmsScaleOutCoordinator(SimpleNamespace(stdio=None, lock_manager=Mock(locks=[])), deploy, 'oms')
    spec = {'oms': {
        'scale_out': {'request_id': 'request', 'mode': 'add_nodes', 'cm_location': 1},
        'servers': [target],
        target: {'mount_path': '/oms-new'},
    }}
    old, topology, _, normalized = oms_scale_out.derive_topologies(cluster_config, spec)
    coordinator.store.update(deploy.name, {
        'operation_id': 'op', 'request_id': 'request', 'status': 'WAITING', 'commit_state': 'PARTIAL',
        'revision': 2, 'timeout': 45, 'old_topology': old, 'baseline_topology': topology,
        'runtime_kwargs': {'node_configs': normalized['node_configs']},
        'regions': [{'cm_location': 1, 'target_ip': target, 'source_ip': source, 'phase': 'START_AND_INIT',
                     'result': 'FAILED', 'registration': 'PENDING',
                     'error': 'Timed out waiting for OMS container initialization.'}],
    })
    coordinator.collect_runtime = Mock(return_value=(cluster_config, {source: {}}, {}))
    branch = Mock(return_value={'passed': True, 'phase': 'COMPLETED', 'checks': [
        {'name': 'health', 'result': 'PASSED'}, {'name': 'registration', 'result': 'PASSED'},
    ]})
    monkeypatch.setattr(oms_scale_out, 'run_region_branch', branch)
    cli = SimpleNamespace(options=SimpleNamespace(resume='op', expected_revision=2),
                          get_oms_scale_out_coordinator=lambda name: coordinator, _call_stdio=Mock())
    return cli, coordinator, branch, config_path


@pytest.mark.parametrize('ready_to_commit', [False, True])
def test_scale_out_resume_persists_verified_members_before_success(oms_resume_cli, ready_to_commit):
    cli, coordinator, branch, config_path = oms_resume_cli
    operation = coordinator.load_operation('op')
    if ready_to_commit:
        operation.update({'status': 'SUCCESS', 'commit_state': 'READY_TO_COMMIT'})
        operation['regions'][0].update({'result': 'SUCCESS', 'phase': 'COMPLETED', 'error': None})
        coordinator.store.update(coordinator.deploy.name, operation)
        config_before = config_path.read_bytes()
        assert coordinator.resume('op', operation['revision'], defer=True) == operation
        assert coordinator.load_operation('op') == operation
        assert config_path.read_bytes() == config_before

    assert ObdHome.handle_oms_scale_out_action(cli, coordinator.deploy.name) is True

    action, output = cli._call_stdio.call_args.args
    assert action == 'print'
    result = json.loads(output)
    assert (result['status'], result['commit_state'], result['revision']) == (
        'SUCCESS', 'COMMITTED', 3 if ready_to_commit else 5,
    )
    assert result == coordinator.get_status('op')
    assert result['final_topology'] == operation['baseline_topology']
    config = yaml.safe_load(config_path.read_text())['oms']
    assert config['servers'] == ['192.0.2.1', '192.0.2.2']
    assert config['global']['regions'][0]['cm_nodes'] == config['servers']
    assert config['192.0.2.2']['mount_path'] == '/oms-new'
    if ready_to_commit:
        branch.assert_not_called()
    else:
        branch.assert_called_once()
        assert branch.call_args.args[5] == 'START_AND_INIT'


def test_scale_out_resume_retries_failed_topology_commit(oms_resume_cli, monkeypatch):
    cli, coordinator, branch, config_path = oms_resume_cli
    config = config_path.read_bytes()
    with monkeypatch.context() as failed_commit:
        failed_commit.setattr(oms_scale_out.transaction, 'publish', Mock(side_effect=OmsScaleOutError('Commit failed.')))

        assert ObdHome.handle_oms_scale_out_action(cli, coordinator.deploy.name) is False

    cli._call_stdio.assert_called_once_with('error', 'Commit failed.')
    assert config_path.read_bytes() == config
    result = coordinator.get_status('op')
    assert result['commit_state'] == 'READY_TO_COMMIT'
    assert result['allowed_actions'] == ['resume']

    deploy = Deploy(coordinator.deploy.config_dir, config_parser_manager=coordinator.deploy.config_parser_manager)
    retry = OmsScaleOutCoordinator(coordinator.obd, deploy, 'oms')
    cli.get_oms_scale_out_coordinator = lambda name: retry
    cli.options.expected_revision = result['revision']

    assert ObdHome.handle_oms_scale_out_action(cli, deploy.name) is True

    result = json.loads(cli._call_stdio.call_args.args[1])
    assert result['commit_state'] == 'COMMITTED'
    assert yaml.safe_load(config_path.read_text())['oms']['servers'] == ['192.0.2.1', '192.0.2.2']
    branch.assert_called_once()


def test_apply_target_topology_persists_region_members():
    from _deploy import DefaultConfigParser

    cluster = DefaultConfigParser.to_cluster_config('oms', {
        'servers': ['192.0.2.1', '192.0.2.2'],
        'global': {'regions': [{'cm_location': 1, 'cm_nodes': ['192.0.2.1'], 'cm_region': 'hz'}]},
    })
    coordinator = OmsScaleOutCoordinator.__new__(OmsScaleOutCoordinator)

    coordinator.apply_target_topology(cluster, [
        {'cm_location': 1, 'cm_nodes': ['192.0.2.1', '192.0.2.2']},
    ])

    config = DefaultConfigParser.from_cluster_config(cluster)['config']
    assert config['global']['regions'] == [
        {'cm_location': 1, 'cm_nodes': ['192.0.2.1', '192.0.2.2'], 'cm_region': 'hz'},
    ]


def test_add_region_selects_a_source_from_the_old_topology():
    coordinator = OmsScaleOutCoordinator.__new__(OmsScaleOutCoordinator)
    old_topology = [
        {'cm_location': 1, 'cm_nodes': ['192.0.2.1']},
        {'cm_location': 2, 'cm_nodes': ['192.0.2.2']},
    ]

    assert coordinator.find_old_source_ip(old_topology, {'cm_location': 2, 'ip': '192.0.2.22'}) == '192.0.2.2'
    assert coordinator.find_old_source_ip(old_topology, {'cm_location': 3, 'ip': '192.0.2.33'}) == '192.0.2.1'


def test_health_fallback_probes_loopback_only_via_target_ssh(monkeypatch):
    import requests

    import oms_scale_out

    config = object()
    http = Mock(side_effect=requests.ConnectionError('target is unreachable from controller'))
    ssh_probe = Mock(return_value={'healthy': True})
    monkeypatch.setattr(requests, 'get', http)
    monkeypatch.setattr(oms_scale_out, 'remote_target_health', ssh_probe)

    assert oms_scale_out.wait_target_health('192.0.2.2', cluster_config=config)['healthy'] is True

    http.assert_called_once_with('http://192.0.2.2:8089/oms/health', timeout=4)
    ssh_probe.assert_called_once_with(config, '192.0.2.2', 'http://127.0.0.1:8089/oms/health', 4)


@pytest.mark.parametrize('member, reported, heartbeat, passed, scheduling', [
    (True, False, False, True, 'NOT_READY'),
    (True, True, True, True, 'READY'),
    (False, True, True, True, 'READY'),
    (False, True, False, True, 'NOT_READY'),  # Future timestamps only prove registration.
    (False, False, False, False, 'NOT_REGISTERED'),
])
def test_scheduling_requires_a_recent_target_heartbeat(monkeypatch, member, reported, heartbeat, passed, scheduling):
    ip = '192.0.2.2'
    monkeypatch.setattr(oms_scale_out, 'target_server_config', Mock(return_value={}))
    monkeypatch.setattr(oms_scale_out, 'wait_target_health', Mock(return_value={'healthy': True}))
    monkeypatch.setattr(oms_scale_out, 'read_shared_metadata', Mock(return_value={
        'cm_hosts': [{'ip': ip}] if member else [], 'target_heartbeat': reported, 'scheduling_heartbeat': heartbeat,
    }))

    ok, checks, state = oms_scale_out.verify_region_target(None, ip, {}, {})
    assert (ok, state) == (passed, scheduling)
    assert checks[1]['evidence'] == {'resource_group_assigned': member, 'recent_heartbeat': heartbeat}


@pytest.mark.parametrize('health, registration', [
    ('PASSED', 'FAILED'),
    ('FAILED', 'PASSED'),
])
def test_failed_verification_persists_registration_independently(oms_resume_cli, health, registration):
    _, coordinator, branch, _ = oms_resume_cli
    branch.return_value.update(passed=False, phase='VERIFY', scheduling='UNKNOWN', checks=[
        {'name': 'health', 'result': health},
        {'name': 'registration', 'result': registration},
        {'name': 'VERIFY', 'result': 'FAILED'},
    ])
    coordinator.resume('op', 2)
    region = coordinator.load_operation('op')['regions'][0]
    assert region['result'] == 'FAILED'
    assert region['registration'] == registration
    assert coordinator.get_status('op')['regions'][0]['registration'] == registration


def test_committed_heartbeat_refresh_in_cli_and_web(oms_resume_cli, monkeypatch):
    from service.handler.oms_handler import OmsHandler

    cli, coordinator, branch, config_path = oms_resume_cli
    branch.return_value.update(scheduling='NOT_READY')
    branch.return_value['checks'][1]['evidence'] = {'resource_group_assigned': True, 'recent_heartbeat': False}
    cursor = Mock()
    cursor.fetchall.return_value = []
    monkeypatch.setattr(oms_scale_out, 'metadata_cursor', Mock(return_value=cursor))
    assert ObdHome.handle_oms_scale_out_action(cli, coordinator.deploy.name)
    result = json.loads(cli._call_stdio.call_args.args[1])
    assert result['commit_state'] == 'COMMITTED'
    assert result['regions'][0]['registration'] == 'PASSED'
    assert result['regions'][0]['scheduling'] == 'NOT_READY'
    assert '拓扑已提交，新增节点调度未就绪' in result['scheduling_warning']
    assert '192.0.2.2' in result['scheduling_warning'] and '无调度心跳' in result['scheduling_warning']
    config = config_path.read_bytes()
    receipt = coordinator.load_operation('op')
    assert receipt['regions'][0]['registration'] == 'PASSED'

    # Simulate a committed receipt from a version that never updated registration.
    receipt['regions'][0]['registration'] = 'PENDING'
    coordinator.store.update(coordinator.deploy.name, receipt)
    handler = object.__new__(OmsHandler.__wrapped__)
    handler._scale_out_coordinator = Mock(return_value=coordinator)
    assert handler.get_scale_out_operation('test', 'op') == result
    cursor.fetchall.return_value = [{'ip': '192.0.2.2', 'valid_heartbeat': 1}]
    ready = handler.get_scale_out_operation('test', 'op')
    assert ready['regions'][0]['scheduling'] == 'READY'
    assert 'scheduling_warning' not in ready
    cli.options = SimpleNamespace(status='op')
    assert ObdHome.handle_oms_scale_out_action(cli, coordinator.deploy.name)
    assert json.loads(cli._call_stdio.call_args.args[1]) == ready

    cursor.fetchall.side_effect = OSError('unreachable')
    unknown = handler.get_scale_out_operation('test', 'op')
    assert unknown['regions'][0]['registration'] == 'PASSED'
    assert unknown['regions'][0]['scheduling'] == 'UNKNOWN'
    assert '无法核实' in unknown['scheduling_warning']
    assert coordinator.load_operation('op') == receipt
    assert config_path.read_bytes() == config
    branch.assert_called_once()


def test_initial_scale_out_and_replay_print_committed_warning():
    coordinator = Mock()
    target = {'cm_location': 1, 'ip': '192.0.2.2'}
    normalized = {'operation': {'mode': 'add_nodes', 'targets': [target]}}
    topology = [{'cm_location': 1, 'cm_nodes': ['192.0.2.1', target['ip']]}]
    receipt = {'operation_id': 'op', 'status': 'SUCCESS', 'commit_state': 'COMMITTED'}
    result = dict(receipt, scheduling_warning='拓扑已提交，新增节点调度未就绪。192.0.2.2 无调度心跳')
    coordinator.inspect_request.side_effect = [
        (existing, normalized, [], topology, 'digest', None) for existing in (None, receipt)]
    coordinator.precheck.return_value = {'result': 'SUCCESS'}
    coordinator.start.return_value = {'operation_id': 'op'}
    coordinator.load_operation.return_value = dict(receipt, commit_state='READY_TO_COMMIT')
    coordinator.complete.return_value = coordinator.get_status.return_value = result
    coordinator.sanitize_operation.side_effect = lambda data: data
    cli = SimpleNamespace(get_oms_scale_out_coordinator=lambda name: coordinator, options=SimpleNamespace(),
                          _call_stdio=Mock())
    for _ in range(2):
        assert ObdHome.handle_oms_scale_out(cli, 'test', 'oms', {}, False)
        assert json.loads(cli._call_stdio.call_args.args[1]) == result
    coordinator.start.assert_called_once()
    coordinator.complete.assert_called_once_with('op')
    coordinator.get_status.assert_called_once_with('op')
