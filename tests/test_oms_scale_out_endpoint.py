import json
import shlex
import subprocess
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

import oms_scale_out as scale
from _deploy import ConfigParserManager, Deploy
from core import ObdHome
from service.handler.oms_handler import OmsHandler
from ssh import SshReturn


SOURCE = '192.0.2.1'
TARGET = '192.0.2.2'
OLD = 'http://192.0.2.1:8088'
SHARED = 'http://cm.example.com:8088'


@pytest.fixture
def deployment(tmp_path):
    regions = [
        dict(cm_location=1, cm_url=OLD, cm_is_default=True, cm_nodes=[SOURCE]),
        dict(cm_location=2, cm_url='http://192.0.2.3:8088', cm_nodes=['192.0.2.3']),
    ]
    (tmp_path / 'config.yaml').write_text(yaml.safe_dump({'oms-ce': {
        'servers': [SOURCE, '192.0.2.3'], 'global': {'regions': regions},
    }}))
    deploy = Deploy(str(tmp_path), config_parser_manager=ConfigParserManager(str(tmp_path)))
    coordinator = scale.OmsScaleOutCoordinator(SimpleNamespace(stdio=None), deploy, 'oms-ce')
    spec = {'oms-ce': {
        'servers': [dict(ip=TARGET, cm_location=1, cm_url=SHARED)],
        'scale_out': dict(mode='add_nodes', request_id='request'),
    }}
    return coordinator, deploy.deploy_config.components['oms-ce'], spec


@pytest.mark.parametrize('url', ['', 'ftp://cm.example.com', 'http://localhost:8088',
                                 'http://bad:70000', 'http://user:pass@cm', 'http://192.0.2.3:8088'])
def test_rejects_invalid_or_reused_endpoint(deployment, url):
    coordinator, cluster, spec = deployment
    spec['oms-ce']['servers'][0]['cm_url'] = url
    with pytest.raises(scale.RegionValidationError, match='cm_url'):
        coordinator.inspect_request(spec, precheck_only=True)


@pytest.fixture
def endpoint_precheck(deployment, monkeypatch):
    coordinator, cluster, spec = deployment
    monkeypatch.setattr(scale, 'read_shared_metadata', Mock(return_value={}))
    monkeypatch.setattr(scale, 'source_tsdb_config', Mock(return_value={}))
    monkeypatch.setattr(scale, 'check_target_metadb', Mock(return_value=[{'name': 'metadb', 'result': 'PASSED'}]))
    coordinator.check_target_host = Mock(return_value=[])
    client = Mock()
    connect = Mock(return_value=client)
    monkeypatch.setattr(scale, 'create_target_client', connect)
    return coordinator, cluster, spec, connect, client


@pytest.mark.parametrize('host', [SOURCE, TARGET, '192.0.2.100', 'cm.example.com'])
def test_endpoint_precheck_only_checks_selected_regions(endpoint_precheck, host):
    coordinator, cluster, spec, connect, client = endpoint_precheck
    spec['oms-ce']['servers'][0]['cm_url'] = host + ':8088'
    client.execute_command.return_value = SshReturn(0, '', '')
    old, target, _, normalized = scale.derive_topologies(cluster, spec)
    result = coordinator.precheck(target, normalized)
    assert result['result'] == 'SUCCESS'
    connect.assert_called_once_with(cluster, TARGET, timeout=5)
    assert '/dev/tcp/%s/8088' % host in client.execute_command.call_args.args[0]
    client.close.assert_called_once()
    assert old[0]['cm_url'] == OLD
    assert target[1] == old[1]
    assert target[0]['cm_url'] == 'http://%s:8088' % host
    assert cluster.get_global_conf()['regions'][0]['cm_url'] == OLD


def new_region_spec(url):
    return {'oms-ce': {
        'servers': [TARGET],
        'scale_out': dict(mode='add_region', request_id='request', cm_location=3, cm_region='bj',
                          cm_url=url, drc_cm_heartbeat_db='oms_hb_bj'),
    }}


@pytest.mark.parametrize('url', ['https://6.13.155.1531:8088', 'http://bad:70000', 'ftp://cm',
                                 'http://cm;echo', 'https://[broken'])
def test_invalid_new_region_endpoint_fails_without_connecting(endpoint_precheck, url):
    coordinator, cluster, _, connect, _ = endpoint_precheck
    _, normalized, topology, _, _, _ = coordinator.inspect_request(new_region_spec(url), precheck_only=True)
    result = coordinator.precheck(topology, normalized)
    check, = [item for item in result['checks'] if item['name'] == 'region_endpoint']
    assert result['result'] == check['result'] == 'FAILED'
    assert check['message_code'] == 'CM_URL_INVALID'
    connect.assert_not_called()


def test_new_region_credentials_are_rejected_before_echoing_topology(endpoint_precheck):
    coordinator, _, _, connect, _ = endpoint_precheck
    with pytest.raises(scale.RegionValidationError, match='cm_url') as error:
        coordinator.inspect_request(new_region_spec('http://user:secret@cm'), precheck_only=True)
    assert 'secret' not in str(error.value)
    connect.assert_not_called()


@pytest.mark.parametrize('url, host, port', [('https://cm.example.com', 'cm.example.com', 443),
                                             ('cm.example.com', 'cm.example.com', 80),
                                             ('http://[2001:db8::50]:8088/', '2001:db8::50', 8088)])
def test_web_and_cli_probe_first_node_and_recheck_before_start(endpoint_precheck, url, host, port):
    coordinator, cluster, _, connect, client = endpoint_precheck
    spec = new_region_spec(url)
    coordinator.deploy_lock = nullcontext
    coordinator.start = Mock()
    handler = object.__new__(OmsHandler.__wrapped__)
    handler._scale_out_coordinator = Mock(return_value=coordinator)
    handler._scale_out_unavailable = Mock(return_value=(None, None))
    cli = SimpleNamespace(get_oms_scale_out_coordinator=lambda name: coordinator, _call_stdio=Mock())
    client.execute_command.return_value = SshReturn(124, '', 'sensitive')
    failed = handler.precheck_scale_out('demo', spec)
    assert failed['result'] == 'FAILED'
    check, = [item for item in failed['checks'] if item['name'] == 'region_endpoint']
    assert check['message_code'] == 'CM_URL_UNREACHABLE'
    assert check['target_ip'] == TARGET and check['cm_location'] == 3
    assert 'sensitive' not in str(check)
    connect.assert_called_once_with(cluster, TARGET, timeout=5)
    command = client.execute_command.call_args.args[0]
    assert 'timeout 5' in command and '/dev/tcp/%s/%d' % (host, port) in command
    client.close.assert_called_once()
    assert ObdHome.handle_oms_scale_out(cli, 'demo', 'oms-ce', spec['oms-ce'], True) is False
    assert json.loads(cli._call_stdio.call_args.args[1]) == failed

    client.execute_command.return_value = SshReturn(0, '', '')
    passed = handler.precheck_scale_out('demo', spec)
    assert passed['result'] == 'SUCCESS'
    assert passed['checks'][-1]['message_code'] == 'CM_PORT_REACHABLE'
    client.execute_command.side_effect = OSError('connection lost')
    with pytest.raises(scale.OmsScaleOutError, match='precheck failed'):
        handler.start_scale_out('demo', spec, check_id='request', topology_version=passed['topology_digest'])
    coordinator.start.assert_not_called()


def test_invalid_endpoint_and_global_metadb_failure_are_both_reported(endpoint_precheck, monkeypatch):
    coordinator, cluster, _, connect, _ = endpoint_precheck
    monkeypatch.setattr(scale, 'read_shared_metadata', Mock(side_effect=OSError('unreachable')))
    spec = new_region_spec('https://6.13.155.1531:8088')
    _, normalized, topology, _, _, _ = coordinator.inspect_request(spec, precheck_only=True)
    result = coordinator.precheck(topology, normalized)
    assert {row['name'] for row in result['checks'] if row['result'] == 'FAILED'} == {'metadb', 'region_endpoint'}
    connect.assert_not_called()


def test_new_region_probes_the_normalized_endpoint(endpoint_precheck):
    coordinator, cluster, _, connect, client = endpoint_precheck
    spec = new_region_spec('  https://cm.example.com:8443  ')
    _, normalized, topology, _, _, _ = coordinator.inspect_request(spec, precheck_only=True)
    assert topology[-1]['cm_url'] == normalized['operation']['cm_url'] == 'https://cm.example.com:8443'
    client.execute_command.return_value = SshReturn(0, '', '')
    assert coordinator.precheck(topology, normalized)['result'] == 'SUCCESS'
    assert '/dev/tcp/cm.example.com/8443' in client.execute_command.call_args.args[0]


def test_existing_regions_probe_each_target_independently(endpoint_precheck):
    coordinator, cluster, spec, connect, client = endpoint_precheck
    spec['oms-ce']['servers'].append(dict(ip='192.0.2.4', cm_location=2, cm_url='second.example:8088'))
    other = Mock()
    client.execute_command.return_value = SshReturn(0, '', '')
    other.execute_command.return_value = SshReturn(1, '', 'connection refused')
    connect.side_effect = lambda cluster, ip, timeout: {TARGET: client, '192.0.2.4': other}[ip]
    _, normalized, topology, _, _, _ = coordinator.inspect_request(spec, precheck_only=True)
    result = coordinator.precheck(topology, normalized)
    assert result['result'] == 'FAILED'
    assert [(row['cm_location'], row['target_ip'], row['result']) for row in result['checks']
            if row['name'] == 'region_endpoint'] == [(1, TARGET, 'PASSED'), (2, '192.0.2.4', 'FAILED')]
    assert '/dev/tcp/second.example/8088' in other.execute_command.call_args.args[0]


def test_mixed_type_region_codes_cannot_hide_a_target(deployment):
    coordinator, _, spec = deployment
    spec['oms-ce']['servers'].append(dict(ip='192.0.2.4', cm_location='1'))
    with pytest.raises(scale.OmsScaleOutError, match='at most one node'):
        coordinator.inspect_request(spec, precheck_only=True)


def test_multi_region_endpoints_are_independent(deployment):
    coordinator, cluster, spec = deployment
    spec['oms-ce']['servers'].append(dict(ip='192.0.2.4', cm_location=2, cm_url='second.example:8088'))
    _, target, _, _ = scale.derive_topologies(cluster, spec)
    assert [region['cm_url'] for region in target] == [SHARED, 'http://second.example:8088']
    cluster.get_global_conf_with_default = Mock(return_value={'regions': target})
    spec['oms-ce']['servers'] = [dict(ip='192.0.2.5', cm_location=1, cm_url='new.example:8088')]
    with pytest.raises(scale.RegionValidationError, match='single-node'):
        coordinator.inspect_request(spec)


@pytest.mark.parametrize('location, endpoint', [(2, SHARED), (1, 'http://unexpected:8088')])
def test_conflicting_registration_stops_before_file_update(deployment, monkeypatch, location, endpoint):
    _, cluster, spec = deployment
    old, _, _, _ = scale.derive_topologies(cluster, spec)
    cursor = Mock()
    cursor.fetchall.side_effect = [
        [{'id': 1, 'region_code': 1, 'cm_url': OLD}],
        [{'id': 2, 'region_code': location, 'cm_url': endpoint}],
    ]
    monkeypatch.setattr(scale, 'metadata_cursor', Mock(return_value=cursor))
    with pytest.raises(scale.ConflictError, match='registered cm_url'):
        with scale.change_registered_endpoint(cluster, old[0], SHARED):
            pytest.fail('file change must not run')
    cursor.db.commit.assert_not_called()
    cursor.close.assert_called_once()


def test_reload_precedes_start_and_retry_persists_shared_endpoint(deployment, tmp_path, monkeypatch):
    coordinator, cluster, spec = deployment
    _, _, old, topology, digest, _ = coordinator.inspect_request(spec)
    source_path = tmp_path / 'mounted.yaml'
    source_path.write_text('"cm_location": "1"\n"cm_url": "%s"\ncustom: unchanged\n' % OLD)
    inode = source_path.stat().st_ino
    events = []
    cursor = Mock()
    cursor.fetchall.return_value = [{'id': 1, 'region_code': 1, 'cm_url': OLD}]
    monkeypatch.setattr(scale, 'metadata_cursor', Mock(return_value=cursor))
    coordinator.collect_runtime = Mock(return_value=(cluster, {SOURCE: {'source_container_id': 'original'}}, {}))
    client = Mock()

    def execute(command, timeout=None):
        assert 'custom' not in command
        args = shlex.split(command)
        assert args[:3] == ['docker', 'exec', 'original']
        if args[3] == 'cat':
            return SshReturn(0, source_path.read_text(), '')
        if args[-1] == './docker_init.sh':
            events.append('reload')
            assert yaml.safe_load(source_path.read_text()) == dict(cm_location='1', cm_url=SHARED, custom='unchanged')
            return events.count('reload') > 1
        args[args.index('/home/admin/conf/config.yaml')] = str(source_path)
        subprocess.run(args[3:], check=True)
        events.append('write')
        return True

    client.execute_command.side_effect = execute
    monkeypatch.setattr(scale, 'docker_run_sudo_prefix', lambda client: '')
    monkeypatch.setattr(scale, 'create_target_client', Mock(return_value=client))
    monkeypatch.setattr(scale, 'prepare_region_target', Mock())
    monkeypatch.setattr(scale, 'wait_target_health', Mock(return_value={'healthy': True}))
    distribute = Mock(side_effect=lambda *args: events.append('distribute'))
    monkeypatch.setattr(scale, 'distribute_region_config', distribute)
    monkeypatch.setattr(scale, 'start_target_container', Mock(return_value={'init_exit_code': 0}))
    monkeypatch.setattr(scale, 'verify_region_target', Mock(return_value=(True, [], 'READY')))
    operation = dict(operation_id='op', request_id='request', request_digest=digest, revision=1, timeout=60,
                     old_topology=old, baseline_topology=topology, regions=[
                         dict(cm_location=1, source_ip=SOURCE, target_ip=TARGET, phase='STARTED', result='RUNNING')])
    monkeypatch.setattr(scale, 'run_probe_with_stdin', Mock(return_value=(7, b'000')))
    source_tsdb = Mock(return_value={'tsdb_service': 'INFLUXDB', 'tsdb_enabled': True, 'tsdb_url': 'db:8086'})
    monkeypatch.setattr(scale, 'source_tsdb_config', source_tsdb)
    coordinator.run_operation(operation, topology)
    assert events == []
    assert operation['regions'][0]['phase'] == 'PRECHECK'
    assert 'db:8086' in operation['regions'][0]['error']
    assert not operation['regions'][0].get('remote_changes_possible')
    source_tsdb.return_value = {}
    coordinator.run_operation(operation, topology, [1])
    assert events == ['write', 'reload']
    assert operation['status'] == 'WAITING'
    assert operation['regions'][0]['remote_changes_possible']
    assert 'failed to reload' in operation['regions'][0]['error']
    cursor.db.commit.assert_called_once()
    cursor.fetchall.return_value = [{'id': 1, 'region_code': 1, 'cm_url': SHARED}]
    coordinator.run_operation(operation, topology, [1])
    assert operation['status'] == 'SUCCESS'
    coordinator.complete('op')
    assert events == ['write', 'reload', 'reload', 'distribute']
    assert source_path.stat().st_ino == inode
    assert distribute.call_args.args[-1]['cm_url'] == SHARED
    final = yaml.safe_load((tmp_path / 'config.yaml').read_text())['oms-ce']['global']['regions']
    assert final[0]['cm_url'] == SHARED
    assert final[0]['cm_nodes'] == [SOURCE, TARGET]
    assert final[1]['cm_url'] == old[1]['cm_url']


@pytest.mark.parametrize('port', [56989, '56989', 8089])
def test_new_region_config_exposes_nginx_port_to_oms_entrypoint(deployment, port, monkeypatch):
    monkeypatch.setattr(scale, 'source_tsdb_config', Mock(return_value={}))
    coordinator, cluster, spec = deployment
    cluster.set_global_conf(dict(cluster.get_original_global_conf(), nginx_server_port=port))
    spec['oms-ce'].update(servers=[TARGET], scale_out=dict(
        mode='add_region', request_id='request', cm_location=3, cm_region='beijing',
        cm_url='http://bj.example.com:8088', drc_cm_heartbeat_db='oms_hb_bj'))
    _, topology, _, _ = scale.derive_topologies(cluster, spec)
    target = coordinator.merge_branch_servers(cluster, topology[-1], {TARGET: {'mount_path': '/oms'}})
    config = scale.prepare_target_configs(target, topology)[3]
    client = Mock()
    scale.distribute_region_config(target, client, TARGET, config)
    content, path = client.write_file.call_args.args
    assert path == '/oms/run/config.yaml'
    # docker_cmd.sh extracts the second field only on lines starting with the quoted key.
    assert '"nginx_server_port": "%s"' % port in content.splitlines()
    assert yaml.safe_load(content) == dict(config, nginx_server_port=str(port))
    assert config['nginx_server_port'] == port


def test_node_ip_still_requires_a_listening_port(endpoint_precheck):
    coordinator, cluster, spec, _, client = endpoint_precheck
    spec['oms-ce']['servers'][0]['cm_url'] = OLD
    client.execute_command.return_value = SshReturn(1, '', 'refused')
    _, normalized, topology, _, _, _ = coordinator.inspect_request(spec, precheck_only=True)
    result = coordinator.precheck(topology, normalized)
    assert result['result'] == 'FAILED'
    assert result['checks'][-1]['message_code'] == 'CM_URL_UNREACHABLE'
