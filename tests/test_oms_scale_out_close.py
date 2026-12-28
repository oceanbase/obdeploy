from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import oms_scale_out
from oms_scale_out import ConflictError, OmsScaleOutCoordinator


@pytest.fixture
def partial_operation(tmp_path):
    old = [
        {'cm_location': 1, 'cm_nodes': ['192.0.2.1']},
        {'cm_location': 2, 'cm_nodes': ['192.0.2.2']},
    ]
    target = deepcopy(old)
    target[0]['cm_nodes'].append('192.0.2.11')
    target[1]['cm_nodes'].append('192.0.2.12')
    deploy = SimpleNamespace(name='oms-test', config_dir=str(tmp_path),
                             deploy_config=SimpleNamespace(components={'oms': object()}))
    coordinator = OmsScaleOutCoordinator(SimpleNamespace(stdio=None), deploy, 'oms')
    coordinator.deploy_lock = nullcontext
    coordinator.persist_operation_topology = Mock(side_effect=lambda op, *_: coordinator.store.update(deploy.name, op))
    coordinator.merge_branch_servers = Mock()
    operation = {
        'operation_id': 'operation',
        'request_id': 'request',
        'request_digest': 'request-digest',
        'status': 'WAITING',
        'commit_state': 'PARTIAL',
        'revision': 2,
        'old_topology': old,
        'baseline_topology': target,
        'regions': [
            {'cm_location': 1, 'result': 'SUCCESS', 'phase': 'COMPLETED', 'target_ip': '192.0.2.11'},
            {'cm_location': 2, 'result': 'FAILED', 'phase': 'PRECHECK', 'target_ip': '192.0.2.12'},
        ],
        'runtime_kwargs': {'node_configs': {
            '192.0.2.11': {'mount_path': '/first'}, '192.0.2.12': {'mount_path': '/second'},
        }},
    }
    coordinator.store.update(deploy.name, operation)
    return coordinator, operation


def test_partially_close_pristine_failed_target(partial_operation, monkeypatch):
    coordinator, operation = partial_operation
    monkeypatch.setattr(oms_scale_out, 'read_shared_metadata', lambda cfg, ip: dict(
        target_registered=False, target_heartbeat=ip != '192.0.2.12', cm_hosts=[]))
    monkeypatch.setattr(oms_scale_out, 'target_server_config', Mock(return_value={}))
    monkeypatch.setattr(oms_scale_out, 'wait_target_health', Mock(return_value={'healthy': True}))
    preview = coordinator.close_preview('operation', 2, [1])
    assert preview['final_topology'] == [operation['baseline_topology'][0], operation['old_topology'][1]]
    args = ('operation', 2, [1], preview['final_topology_digest'], 'change-1')
    result = coordinator.close(*args)
    assert result['status'] == 'PARTIALLY_COMPLETED'
    assert result['commit_state'] == 'COMMITTED'
    assert result['final_topology_digest'] == preview['final_topology_digest']
    assert [branch['disposition'] for branch in result['regions']] == ['RETAINED', 'DISCARDED']
    assert coordinator.close(*args) == result
    coordinator.persist_operation_topology.assert_called_once()
    assert coordinator.persist_operation_topology.call_args.args[1:] == (preview['final_topology'], [1])
    assert coordinator.load_operation('operation')['request_digest'] == 'request-digest'
    assert coordinator.find_pending() is None


@pytest.mark.parametrize('key', ['target_registered', 'target_heartbeat'])
def test_partially_close_refuses_registered_or_reporting_target(partial_operation, monkeypatch, key):
    coordinator, _ = partial_operation
    monkeypatch.setattr(oms_scale_out, 'read_shared_metadata', Mock(return_value=dict({'target_registered': False, 'target_heartbeat': False}, **{key: True})))
    preview = coordinator.close_preview('operation', 2, [1])
    with pytest.raises(ConflictError, match='registered or reported'):
        coordinator.close('operation', 2, [1], preview['final_topology_digest'], 'change-1')
    coordinator.persist_operation_topology.assert_not_called()


def test_close_refuses_uncertain_initialization_and_omitting_success(partial_operation):
    coordinator, operation = partial_operation
    with pytest.raises(ConflictError, match='Retain all'):
        coordinator.close_preview('operation', 2, [])
    operation['regions'][1]['phase'] = 'START_AND_INIT'
    coordinator.store.update(coordinator.deploy.name, operation)
    with pytest.raises(ConflictError, match='untouched'):
        coordinator.close_preview('operation', 2, [1])
    assert coordinator.get_status('operation')['allowed_actions'] == ['resume']


def test_deferred_resume_reserves_revision_and_only_redispatches_failed_region(partial_operation):
    coordinator, _ = partial_operation
    pending = coordinator.resume('operation', 2, defer=True)
    assert pending['status'] == 'RUNNING'
    assert pending['revision'] == 3
    with pytest.raises(ConflictError, match='revision changed'):
        coordinator.resume('operation', 2, defer=True)
    with pytest.raises(ConflictError, match='cannot be resumed'):
        coordinator.resume('operation', 3, defer=True)
    coordinator.run_operation = Mock()
    coordinator.run_pending('operation')
    args = coordinator.run_operation.call_args.args
    assert args[2] == [2]
    assert args[0]['regions'][0]['result'] == 'SUCCESS'


@pytest.mark.parametrize('previous', ['PENDING', 'FAILED'])
def test_retry_replaces_previous_registration_for_selected_region(partial_operation, monkeypatch, previous):
    coordinator, operation = partial_operation
    operation['timeout'] = 45
    completed, failed = operation['regions']
    completed.update(registration='PASSED')
    failed.update(source_ip='192.0.2.2', phase='VERIFY', init_execution={'init_exit_code': 0},
                  registration=previous, checks=[{'name': 'registration', 'result': 'FAILED'}])
    coordinator.store.update(coordinator.deploy.name, operation)
    assert coordinator.get_status('operation')['regions'][1]['registration'] == 'FAILED'
    coordinator.collect_runtime = Mock(return_value=(object(), {'192.0.2.2': {}}, {}))

    def retry(*args):
        retained, running = coordinator.get_status('operation')['regions']
        assert retained == completed
        assert running['result'] == 'RUNNING'
        assert running['registration'] == 'PENDING'
        assert 'checks' not in running
        return {'passed': True, 'phase': 'COMPLETED', 'checks': [{'name': 'registration', 'result': 'PASSED'}]}

    monkeypatch.setattr(oms_scale_out, 'run_region_branch', retry)
    coordinator.resume('operation', 2, defer=True)
    coordinator.run_pending('operation')
    assert [region['registration'] for region in coordinator.load_operation('operation')['regions']] == ['PASSED', 'PASSED']


def test_resume_clears_previous_error_while_region_runs(partial_operation, monkeypatch):
    coordinator, operation = partial_operation
    operation['timeout'] = 45
    operation['regions'][1].update(source_ip='192.0.2.2', error='Directory is not empty')
    coordinator.store.update(coordinator.deploy.name, operation)
    coordinator.collect_runtime = Mock(return_value=(object(), {'192.0.2.2': {}}, {}))

    def retry(config, target_ip, source, metadata, timeout, previous, init, checkpoint, verify_existing_only):
        for phase in ('PRECHECK', 'DISTRIBUTE_CONFIG', 'START_AND_INIT'):
            if phase != 'PRECHECK':
                checkpoint(phase, None)
            completed, running = coordinator.get_status('operation')['regions']
            assert completed == operation['regions'][0]
            assert running['phase'] == phase
            assert running['result'] == 'RUNNING'
            assert running.get('error') is None
        return {'passed': False, 'phase': 'START_AND_INIT', 'error': 'Initialization timed out'}

    monkeypatch.setattr(oms_scale_out, 'run_region_branch', retry)
    coordinator.resume('operation', 2, defer=True)
    coordinator.run_pending('operation')
    failed = coordinator.get_status('operation')['regions'][1]
    assert failed['result'] == 'FAILED'
    assert failed['error'] == 'Initialization timed out'
    assert failed['registration'] == 'PENDING'


@pytest.mark.parametrize('fault', ['metadb', 'missing_member', 'unhealthy'])
def test_close_requires_current_evidence_for_the_entire_final_topology(partial_operation, monkeypatch, fault):
    coordinator, _ = partial_operation

    def evidence(config, ip):
        if fault == 'metadb' and ip.endswith('.12'):
            raise oms_scale_out.OmsScaleOutError('MetaDB unavailable')
        return dict(target_registered=False, cm_hosts=[], target_heartbeat=not (
            ip.endswith('.12') or fault == 'missing_member' and ip.endswith('.2')))

    monkeypatch.setattr(oms_scale_out, 'read_shared_metadata', evidence)
    monkeypatch.setattr(oms_scale_out, 'target_server_config', Mock(return_value={}))
    monkeypatch.setattr(oms_scale_out, 'wait_target_health', Mock(return_value={'healthy': fault != 'unhealthy'}))
    preview = coordinator.close_preview('operation', 2, [1])
    with pytest.raises(oms_scale_out.OmsScaleOutError):
        coordinator.close('operation', 2, [1], preview['final_topology_digest'], 'change-1')
    assert coordinator.load_operation('operation')['revision'] == 2
    coordinator.persist_operation_topology.assert_not_called()


def test_interrupted_worker_preserves_completed_region_and_fences_initializer(partial_operation):
    coordinator, operation = partial_operation
    operation['status'] = 'RUNNING'
    operation['regions'][1].update(phase='START_AND_INIT', result='RUNNING')
    coordinator.recover_worker(operation)
    result = coordinator.get_status('operation')
    assert result['allowed_actions'] == ['resume']
    assert result['regions'][0]['result'] == 'SUCCESS'
    assert result['regions'][1]['verify_existing_only']
    assert result['status'] == 'WAITING'
    assert result['revision'] == 3


def test_retry_precheck_after_remote_write_is_ineligible_for_close(partial_operation):
    coordinator, operation = partial_operation
    operation['regions'][1]['remote_changes_possible'] = True
    assert not coordinator.can_partially_close(operation)


@pytest.mark.parametrize('success', [True, False])
def test_live_progress_is_bounded_sanitized_and_keeps_revision(partial_operation, monkeypatch, success):
    from _deploy import ClusterConfig
    from ssh import SshReturn

    coordinator, operation = partial_operation
    operation['timeout'] = 45
    operation['old_topology'][1]['cm_url'] = 'http://example.com'
    retained, failed = operation['regions']
    failed.update(source_ip='192.0.2.2', probe='INIT_FAILED', last_probe_at=1, finished_at=2)
    coordinator.store.update(coordinator.deploy.name, operation)
    coordinator.collect_runtime = Mock(return_value=(object(), {'192.0.2.2': {'image': 'oms:4'}}, {}))
    config = Mock(spec=ClusterConfig, scale_out_region=operation['old_topology'][1])
    coordinator.merge_branch_servers.return_value = config
    client = Mock()
    monkeypatch.setattr(oms_scale_out, 'prepare_region_target', Mock(return_value=client))
    monkeypatch.setattr(oms_scale_out, 'prepare_target_configs', Mock(return_value={2: {}}))
    monkeypatch.setattr(oms_scale_out, 'check_target_influxdb', Mock(return_value=None))
    monkeypatch.setattr(oms_scale_out, 'distribute_region_config', Mock())
    monkeypatch.setattr(oms_scale_out, 'target_server_config', Mock(return_value={'container_name': 'oms'}))
    monkeypatch.setattr(oms_scale_out, 'docker_run_sudo_prefix', Mock(return_value=''))
    monkeypatch.setattr(oms_scale_out, 'verify_region_target', Mock(return_value=(True, [], 'READY')))
    marker = 'OMS service start successfully' if success else 'init failed!'
    noisy = 'password=private-value\nnginx: started\noms_console: started token=private-value'
    client.execute_command.side_effect = [
        SshReturn(0, 'oms:4', ''), SshReturn(0, 'id', ''),
        *([SshReturn(0, 'true', ''), SshReturn(0, noisy, '')] * 4),
        SshReturn(0, 'true', ''), SshReturn(0, noisy + '\n' + marker, ''),
    ]
    snapshots = []
    now = 100

    def advance(seconds):
        nonlocal now
        snapshots.append(coordinator.get_status('operation'))
        now += seconds

    monkeypatch.setattr(oms_scale_out, 'time', SimpleNamespace(
        time=lambda: now, monotonic=lambda: now, sleep=advance))
    coordinator.resume('operation', 2, defer=True)
    # Losing a progress-only write must not turn a successful startup into a failure.
    update = coordinator.store.update
    coordinator.obd.stdio = Mock()

    def fail_one_observation(name, record):
        if record['regions'][1].get('probe') == 'INIT_SUCCESS' and record['regions'][1]['phase'] == 'START_AND_INIT':
            raise OSError('temporary write failure')
        update(name, record)

    monkeypatch.setattr(coordinator.store, 'update', fail_one_observation)
    coordinator.run_pending('operation')
    assert coordinator.obd.stdio.warn.call_count == int(success)
    assert len(snapshots) == 4
    assert [s['regions'][1]['last_probe_at'] for s in snapshots] == [100, 100, 100, 106]
    for snapshot in snapshots:
        assert snapshot['revision'] == 3
        assert snapshot['regions'][0] == retained
        node = snapshot['regions'][1]
        assert node['phase'] == 'START_AND_INIT' and node['probe'] == 'CONTAINER_RUNNING'
        assert 'finished_at' not in node and 'init_execution' not in node
        assert 'private-value' not in str(snapshot)
    final = coordinator.get_status('operation')
    assert final['status'] == ('SUCCESS' if success else 'WAITING')
    events = final['regions'][1]['events']
    assert [e['code'] for e in events] == [
        'RESUMED', 'PRECHECK', 'DISTRIBUTE_CONFIG', 'START_AND_INIT', 'SERVICE_LOG', 'CONTAINER_RUNNING',
    ] + (['INIT_SUCCESS', 'VERIFY', 'COMPLETED'] if success else ['INIT_FAILED', 'FAILED'])
    assert events[4]['message'] == 'nginx: started'
    assert 'private-value' not in str(coordinator.store.load())


def test_progress_keeps_only_recent_events():
    branch = {}
    for _ in range(50):
        oms_scale_out.record_progress(branch, 'PRECHECK')
    oms_scale_out.record_progress(branch, 'FAILED')
    assert len(branch['events']) == 40
    assert branch['events'][-1]['code'] == 'FAILED'


@pytest.mark.parametrize('success', [True, False])
def test_live_retry_observes_only_the_new_init_command(partial_operation, monkeypatch, success):
    from _deploy import ClusterConfig

    coordinator, operation = partial_operation
    operation['timeout'] = 60
    operation['regions'][1].update(source_ip='192.0.2.2', phase='START_AND_INIT', probe='INIT_FAILED',
                                   events=[{'at': 1, 'code': 'INIT_FAILED'}])
    coordinator.store.update(coordinator.deploy.name, operation)
    coordinator.collect_runtime = Mock(return_value=(object(), {'192.0.2.2': {'image': 'oms:4'}}, {}))
    coordinator.merge_branch_servers.return_value = Mock(spec=ClusterConfig)
    client = Mock()
    client.execute_command.side_effect = [False, True, success]
    monkeypatch.setattr(oms_scale_out, 'create_target_client', Mock(return_value=client))
    monkeypatch.setattr(oms_scale_out, 'target_server_config', Mock(return_value={'container_name': 'oms'}))
    monkeypatch.setattr(oms_scale_out, 'docker_run_sudo_prefix', Mock(return_value=''))
    monkeypatch.setattr(oms_scale_out, 'running_container_identity',
                        Mock(return_value={'image': 'oms:4', 'operation_id': 'operation'}))
    monkeypatch.setattr(oms_scale_out, 'verify_region_target', Mock(return_value=(True, [], 'READY')))
    snapshots = []

    def observe(futures, timeout):
        snapshots.append(coordinator.get_status('operation')['regions'][1])
        return SimpleNamespace(done=len(snapshots) == 2)

    monkeypatch.setattr(oms_scale_out, 'wait', observe)
    coordinator.resume('operation', 2, defer=True)
    coordinator.run_pending('operation')
    result = coordinator.get_status('operation')['regions'][1]
    assert [r['probe'] for r in snapshots] == ['RETRY_RUNNING', 'RETRY_RUNNING']
    assert snapshots[1]['last_probe_at'] >= snapshots[0]['last_probe_at']
    assert sum('docker_init.sh' in call.args[0] for call in client.execute_command.call_args_list) == 1
    assert [e['code'] for e in result['events']] == [
        'INIT_FAILED', 'RESUMED', 'START_AND_INIT', 'RETRY_RUNNING',
    ] + (['RETRY_SUCCESS', 'VERIFY', 'COMPLETED'] if success else ['RETRY_FAILED', 'FAILED'])


@pytest.mark.parametrize('line, expected', [
    ("2026-12-25 17:45:23,460 INFO spawned: 'nginx' with pid 100", 'nginx: starting'),
    ('2026-12-25 17:45:33,472 INFO success: oms_console entered RUNNING state, '
     'process has stayed up for > than 10 seconds (startsecs)', 'oms_console: RUNNING'),
    ('supervisord start success', 'supervisord start success'),
    ("2026-12-25 17:45:23,460 INFO spawned: 'private-value' with pid 100", None),
    ("2026-12-25 17:45:23,460 INFO spawned: 'nginx' with pid 100 token=private-value", None),
    ('supervisord start success password=private-value', None),
])
def test_safe_service_log_matches_oms_supervisor_output(line, expected):
    assert oms_scale_out.safe_service_log(line) == expected
