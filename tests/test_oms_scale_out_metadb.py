from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

import oms_scale_out
from service.handler.oms_handler import OmsHandler
from ssh import SshReturn


@pytest.mark.parametrize('revoke_login', [True, False])
def test_web_metadb_precheck_checks_each_target_before_start(monkeypatch, revoke_login):
    allowed, denied = '192.0.2.11', '192.0.2.12'
    targets = [{'ip': denied, 'cm_location': '0'}, {'ip': allowed, 'cm_location': 1}]
    regions = [oms_scale_out._canonical_region({
        'cm_location': item['cm_location'], 'cm_url': 'https://oms.example',
        'cm_is_default': int(item['cm_location']) == 0, 'cm_nodes': [item['ip']],
    }) for item in targets]
    config = Mock()
    config.get_global_conf_with_default.return_value = {
        'oms_meta_host': 'db.example', 'oms_meta_port': 3306,
        'oms_meta_user': 'oms', 'oms_meta_password': 'base',
        'settings': {'oms_meta_password': 'effective-password', 'oms_meta_port': '3307'},
        'regions': [dict(region, cm_nodes=['192.0.2.3']) for region in regions],
    }
    coordinator = object.__new__(oms_scale_out.OmsScaleOutCoordinator)
    coordinator.component_name = 'oms'
    coordinator.deploy = SimpleNamespace(deploy_config=SimpleNamespace(components={'oms': config}))
    coordinator.deploy_lock = nullcontext
    spec = {'servers': targets, 'operation': {'request_id': 'req'}}
    coordinator.inspect_request = Mock(side_effect=[
        (None, spec, regions, None, None, None), (None, spec, regions, None, None, None),
        (None, spec, [], regions, 'digest', None),
    ])
    coordinator.start = Mock()
    coordinator.check_region_endpoint = Mock(return_value={'name': 'region_endpoint', 'result': 'PASSED'})
    coordinator.check_target_host = Mock(return_value=[])
    handler = object.__new__(OmsHandler.__wrapped__)
    handler._scale_out_coordinator = Mock(return_value=coordinator)
    handler._scale_out_unavailable = Mock(return_value=(None, None))
    monkeypatch.setattr(oms_scale_out, 'read_shared_metadata', Mock(return_value={}))
    clients = {ip: MagicMock() for ip in [denied, allowed]}
    monkeypatch.setattr(oms_scale_out, 'source_tsdb_config', Mock(return_value={}))
    monkeypatch.setattr(oms_scale_out, 'running_container_identity', Mock(return_value={'image': 'registry:5000/oms-ce:4.2.16'}))
    monkeypatch.setattr(oms_scale_out, 'create_target_client', lambda cluster, ip, timeout: clients[ip])
    monkeypatch.setattr(oms_scale_out, 'docker_run_sudo_prefix', lambda client: 'sudo ')
    for ip, client in clients.items():
        client.execute_command.return_value = SshReturn(0, 'mirror/oms-ce:4.2.16', '')
        client.is_local.return_value = False
        client.env_str = 'export PATH=/usr/local/bin:$PATH;'
        stdin, stdout = MagicMock(), MagicMock()
        client.ssh_client.exec_command.return_value = (stdin, stdout, None)
        stdout.read.return_value = (b'ERROR 1130 (HY000): untrusted error effective-password' if ip == denied
                                    else b'1\n0\t1\nGRANT ALL PRIVILEGES ON *.* TO oms')
        stdout.channel.recv_exit_status.return_value = int(ip == denied)

    result = handler.precheck_scale_out('deployment', {})
    assert result['result'] == 'FAILED'
    target_checks = [check for check in result['checks'] if check.get('target_ip') and check['name'] == 'metadb']
    assert [(check['target_ip'], check['cm_location'], check['result']) for check in target_checks] == [
        (denied, 0, 'FAILED'), (allowed, 1, 'PASSED'),
    ]
    assert target_checks[0]['detail'] == 'MySQL 1130'
    assert 'effective-password' not in str(result)
    heartbeat, = [c for c in result['checks'] if c['name'] == 'heartbeat_db' and c.get('target_ip')]
    assert (heartbeat['target_ip'], heartbeat['detail'], heartbeat['result']) == (allowed, 'oms_cm_heartbeat_1', 'PASSED')
    for ip, client in clients.items():
        call = client.ssh_client.exec_command
        command = call.call_args.args[0]
        database = 'oms_cm_heartbeat_0' if ip == denied else 'oms_cm_heartbeat_1'
        assert database.encode().hex() in command and 'SHOW GRANTS' in command
        assert command.startswith('export PATH=')
        assert 'mirror/oms-ce:4.2.16' in command
        assert '--network host' in command and 'SELECT 1' in command
        assert 'sudo -n docker' in command and 'db.example 3307 oms' in command
        assert 'effective-password' not in command
        stdin, stdout, _ = call.return_value
        stdin.write.assert_called_once_with(b'effective-password\x00')
        stdout.channel.close.assert_called_once()
        client.close.assert_called_once()

    # The operator grants access, then it is revoked between precheck and start.
    denied_stdout = clients[denied].ssh_client.exec_command.return_value[1]
    denied_stdout.read.return_value = b'1\n0\t0\nGRANT ALL ON `oms_cm_heartbeat_0`.* TO oms'
    denied_stdout.channel.recv_exit_status.return_value = 0
    assert handler.precheck_scale_out('deployment', {})['result'] == 'SUCCESS'
    if revoke_login:
        denied_stdout.read.return_value = b'ERROR 1045 (28000): Access denied'
        denied_stdout.channel.recv_exit_status.return_value = 1
    else:
        denied_stdout.read.return_value = b'1\n0\t1\nGRANT SELECT ON `oms_cm_heartbeat_0`.* TO oms'
    with pytest.raises(oms_scale_out.OmsScaleOutError, match='precheck failed'):
        handler.start_scale_out('deployment', {}, check_id='req', topology_version=result['topology_digest'])
    coordinator.start.assert_not_called()
    assert clients[denied].ssh_client.exec_command.call_count == 3


def test_target_probe_failure_is_reported_without_exception_text(monkeypatch):
    monkeypatch.setattr(oms_scale_out, 'running_container_identity', Mock(side_effect=OSError('sensitive')))
    result, = oms_scale_out.check_target_metadb(None, {'ip': '192.0.2.10', 'cm_location': 0}, {}, '192.0.2.1', 'hb')
    assert result['result'] == 'FAILED'
    assert result['message_code'] == 'METADB_TARGET_PROBE_FAILED'
    assert 'sensitive' not in str(result)


def test_scheduling_refresh_uses_effective_cm_db_and_only_retained_targets(monkeypatch):
    ready, missing, discarded = '192.0.2.2', '192.0.2.3', '192.0.2.4'
    config = Mock()
    config.get_global_conf_with_default.return_value = {
        'oms_meta_host': 'old.example', 'drc_cm_db': 'old_cm',
        'settings': {'oms_meta_host': 'db.example', 'oms_meta_port': 3307, 'drc_cm_db': 'test_cm',
                     'oms_meta_user': 'oms', 'oms_meta_password': 'test-password'},
    }
    cursor = Mock()
    cursor.fetchall.return_value = [{'ip': ready, 'valid_heartbeat': 1}, {'ip': missing, 'valid_heartbeat': 0}]
    connect = Mock(return_value=cursor)
    monkeypatch.setattr('tool.Cursor', connect)
    coordinator = object.__new__(oms_scale_out.OmsScaleOutCoordinator)
    coordinator.component_name = 'oms'
    coordinator.deploy = SimpleNamespace(deploy_config=SimpleNamespace(components={'oms': config}))
    operation = {'regions': [
        {'target_ip': ready, 'result': 'SUCCESS', 'disposition': 'RETAINED'},
        {'target_ip': missing, 'result': 'SUCCESS', 'disposition': 'RETAINED'},
        {'target_ip': discarded, 'result': 'FAILED', 'disposition': 'DISCARDED'},
    ]}
    coordinator.refresh_scheduling(operation)
    assert connect.call_args.kwargs['ip'] == 'db.example'
    assert connect.call_args.kwargs['port'] == 3307
    cursor.execute.assert_called_once_with('use `test_cm`', raise_exception=True)
    cursor.fetchall.assert_called_once()
    sql, ips = cursor.fetchall.call_args.args
    assert ips == [ready, missing]
    assert 'gmt_modified >= NOW() - INTERVAL 5 MINUTE' in sql
    assert 'gmt_modified <= NOW(6)' in sql
    cursor.close.assert_called_once()
    assert [row.get('scheduling') for row in operation['regions']] == ['READY', 'NOT_READY', None]
    warning = operation['scheduling_warning']
    assert missing in warning and ready not in warning and discarded not in warning


@pytest.mark.parametrize('exists, grants, code', [
    (0, 'GRANT ALL PRIVILEGES ON `other`.* TO oms', 'CREATE_DENIED'),
    (0, 'GRANT CREATE ON `hb_east`.* TO oms', 'PRIVILEGES_MISSING'),
    (0, 'GRANT ALL ON `hb_east`.* TO oms', 'CREATABLE'),
    (1, 'GRANT SELECT ON *.* TO oms', 'PRIVILEGES_MISSING'),
    (1, 'GRANT ALL PRIVILEGES ON `hb_east`.`one_table` TO oms', 'PRIVILEGES_MISSING'),
    (1, 'GRANT CREATE, ALTER, INSERT, UPDATE, DELETE ON *.* TO oms\nGRANT SELECT ON `hb_east`.* TO oms', 'AVAILABLE'),
    (1, 'GRANT ALL PRIVILEGES ON *.* TO oms\nREVOKE UPDATE ON `hb_east`.* FROM oms', 'PRIVILEGES_MISSING'),
    (1, r'GRANT ALL PRIVILEGES ON `hb\\_east`.* TO oms', 'AVAILABLE'),
    (1, 'GRANT ALL PRIVILEGES ON `hb_%`.* TO oms', 'AVAILABLE'),
    (1, 'GRANT ALL PRIVILEGES ON `HB_EAST`.* TO oms', 'PRIVILEGES_MISSING'),
])
def test_heartbeat_privileges(exists, grants, code):
    output = ('1\n0\t%s\n%s IDENTIFIED BY PASSWORD "private"\n' % (exists, grants)).encode()
    check = oms_scale_out.check_heartbeat_db({'ip': '192.0.2.1', 'cm_location': '2'}, 'hb_east', output)
    assert check['result'] == ('PASSED' if code in ('AVAILABLE', 'CREATABLE') else 'FAILED')
    assert check['message_code'] == 'HEARTBEAT_' + code
    assert 'hb_east' in check['detail'] and 'private' not in str(check)
    if code == 'PRIVILEGES_MISSING':
        assert 'UPDATE' in check['detail']


@pytest.mark.parametrize('missing', oms_scale_out.HEARTBEAT_PRIVILEGES)
def test_existing_heartbeat_reports_exact_missing_privilege(missing):
    grants = ', '.join(p for p in oms_scale_out.HEARTBEAT_PRIVILEGES if p != missing)
    output = ('1\n0\t1\nGRANT %s ON `hb`.* TO oms' % grants).encode()
    check = oms_scale_out.check_heartbeat_db({'ip': '192.0.2.1', 'cm_location': 2}, 'hb', output)
    assert check['result'] == 'FAILED'
    assert check['detail'] == 'hb (%s)' % missing


def test_heartbeat_probe_is_read_only_and_fails_closed():
    database = "hb`'; DROP DATABASE oms; --"
    sql = oms_scale_out.heartbeat_probe_sql(database)
    assert database.encode().hex() in sql
    assert 'DROP' not in sql and 'CREATE' not in sql
    check = oms_scale_out.check_heartbeat_db({'ip': '192.0.2.1', 'cm_location': 0}, 'hb', b'1\nsecret')
    assert check['result'] == 'FAILED'
    assert check['message_code'] == 'HEARTBEAT_PROBE_FAILED'
    assert 'secret' not in str(check)


@pytest.mark.parametrize('metadata, grants, code', [
    ('0\t0', 'partial_revokes\tON\nGRANT ALL ON `hb%`.* TO oms', 'CREATE_DENIED'),
    ('1\t1', 'GRANT ALL ON `HB_EAST`.* TO oms', 'AVAILABLE'),
    ('0\t1', 'GRANT CREATE, ALTER, SELECT ON `hb%`.* TO oms\nGRANT INSERT, UPDATE, DELETE ON `%east`.* TO oms',
     'PRIVILEGES_MISSING'),
])
def test_heartbeat_server_grant_semantics(metadata, grants, code):
    output = ('1\n%s\n%s\n' % (metadata, grants)).encode()
    check = oms_scale_out.check_heartbeat_db({'ip': '192.0.2.1', 'cm_location': 2}, 'hb_east', output)
    assert check['message_code'] == 'HEARTBEAT_' + code


@pytest.mark.parametrize('role_result, expected', [
    ((0, b'1\n0\t1\nGRANT ALL ON `hb`.* TO oms'), 'HEARTBEAT_AVAILABLE'),
    ((0, b'1\n0\t1\nGRANT SELECT ON `hb`.* TO oms'), 'HEARTBEAT_PRIVILEGES_MISSING'),
    ((1, b'ERROR 1064: private'), 'HEARTBEAT_PROBE_FAILED'),
    (TimeoutError('private'), 'HEARTBEAT_PROBE_FAILED'),
])
def test_oceanbase_heartbeat_uses_only_active_roles(monkeypatch, role_result, expected):
    config = dict(oms_meta_host='db', oms_meta_port=2881, oms_meta_user='oms@test', oms_meta_password='private')
    monkeypatch.setattr(oms_scale_out, 'running_container_identity', Mock(return_value={'image': 'oms:4.2'}))
    client = MagicMock()
    client.execute_command.return_value = SshReturn(0, 'oms:4.2', '')
    monkeypatch.setattr(oms_scale_out, 'create_target_client', Mock(return_value=client))
    monkeypatch.setattr(oms_scale_out, 'docker_run_sudo_prefix', Mock(return_value=''))
    probe = Mock(side_effect=[
        (0, b'1\n0\t1\nOceanBase\nGRANT USAGE ON *.* TO oms\nGRANT `hb_role`@`%` TO `oms`@`%`'),
        role_result,
    ])
    monkeypatch.setattr(oms_scale_out, 'run_probe_with_stdin', probe)
    login, check = oms_scale_out.check_target_metadb(
        None, {'ip': '192.0.2.1', 'cm_location': 2}, config, '192.0.2.2', 'hb')
    assert login['result'] == 'PASSED'
    assert check['message_code'] == expected
    assert 'CURRENT_ROLE()' in probe.call_args.args[1][-1]
    assert 'private' not in str(check)


@pytest.mark.parametrize('images, missing', [
    (SshReturn(0, 'oms-ce:4.2.15', ''), True),
    (SshReturn(0, 'other-product:4.2.16', ''), True),
    (SshReturn(1, '', 'permission denied: sensitive'), False),
    (SshReturn(1, '', 'Cannot connect to the Docker daemon'), False),
])
def test_missing_image_is_distinct_from_docker_failure(monkeypatch, images, missing):
    client = Mock()
    client.execute_command.return_value = images
    monkeypatch.setattr(oms_scale_out, 'running_container_identity', Mock(return_value={'image': 'registry:5000/oms-ce:4.2.16'}))
    monkeypatch.setattr(oms_scale_out, 'create_target_client', Mock(return_value=client))
    monkeypatch.setattr(oms_scale_out, 'docker_run_sudo_prefix', Mock(return_value='sudo '))
    check, = oms_scale_out.check_target_metadb(
        None, {'ip': '192.0.2.2', 'cm_location': 1}, {}, '192.0.2.1', 'hb')
    assert check['result'] == 'FAILED'
    assert check['message_code'] == ('METADB_TARGET_IMAGE_MISSING' if missing else 'METADB_TARGET_PROBE_FAILED')
    if missing:
        assert check['detail'] == 'registry:5000/oms-ce:4.2.16' and check['detail'] in check['message']
    assert 'sensitive' not in str(check)
    client.ssh_client.exec_command.assert_not_called()
    client.close.assert_called_once()


def test_scale_out_starts_local_tag_and_preserves_operation_ownership(monkeypatch):
    client = Mock()
    client.execute_command.side_effect = [
        SshReturn(0, 'mirror/oms-ce:4.2\nmirror/oms-ce:4.1', ''),
        SshReturn(0, 'container-id', ''),
        SshReturn(0, 'true', ''),
        SshReturn(0, 'OMS service start successfully', ''),
    ]
    monkeypatch.setattr(oms_scale_out, 'target_server_config', Mock(return_value={'container_name': 'oms'}))
    monkeypatch.setattr(oms_scale_out, 'docker_run_sudo_prefix', Mock(return_value=''))
    cluster = SimpleNamespace(scale_out_operation_id='task1')
    result = oms_scale_out.start_target_container(cluster, client, '192.0.2.2', {'image': 'original/oms-ce:4.2'})
    assert result['init_exit_code'] == 0
    command = client.execute_command.call_args_list[1].args[0]
    assert '--label obd.oms.operation=task1' in command
    assert command.endswith('--name oms mirror/oms-ce:4.2')


@pytest.mark.parametrize('target_tag, operation, passed', [
    ('4.2', 'task1', True), ('4.1', 'task1', False), ('4.2', 'other-task', False),
])
def test_resume_checks_tag_and_ownership(monkeypatch, target_tag, operation, passed):
    from _deploy import ClusterConfig
    cluster = Mock(spec=ClusterConfig, scale_out_operation_id='task1')
    identity = {'image': 'mirror/oms-ce:' + target_tag, 'operation_id': operation}
    monkeypatch.setattr(oms_scale_out, 'running_container_identity', Mock(return_value=identity))
    verify = Mock(return_value=(True, [], 'READY'))
    monkeypatch.setattr(oms_scale_out, 'verify_region_target', verify)
    result = oms_scale_out.run_region_branch(
        cluster, '192.0.2.2', {'image': 'source:5000/oms-ce:4.2'}, {}, 10,
        previous_phase='VERIFY', init_execution={'init_exit_code': 0})
    assert result['passed'] is passed
    assert verify.called is passed


def test_legacy_container_started_by_id_resolves_tag():
    client = Mock()
    client.execute_command.return_value = SshReturn(0, '["registry:5000/oms-ce:4.2"]', '')
    data = {'Config': {'Image': 'sha256:abcd'}, 'Image': 'sha256:abcd'}
    assert oms_scale_out.container_image_ref(client, '', data) == 'registry:5000/oms-ce:4.2'
    client.execute_command.return_value = SshReturn(0, 'null', '')
    with pytest.raises(oms_scale_out.RemoteRuntimeError, match='image tag'):
        oms_scale_out.container_image_ref(client, '', data)


def test_match_oms_tag_prefers_source_reference_and_handles_mirrors():
    client = Mock()
    source = 'registry:5000/oms-ce:4.2'
    client.execute_command.return_value = SshReturn(0, 'other:4.2\nmirror/oms:4.2\n' + source, '')
    assert oms_scale_out.target_image_ref(client, '', source) == source
    client.execute_command.return_value = SshReturn(0, 'other:4.2\nmirror/oms:4.2', '')
    assert oms_scale_out.target_image_ref(client, '', source) == 'mirror/oms:4.2'
    client.execute_command.return_value = SshReturn(0, 'a/oms-ce:4.2\nb/oms-ce:4.2', '')
    with pytest.raises(oms_scale_out.RemoteRuntimeError, match='Multiple'):
        oms_scale_out.target_image_ref(client, '', source)
