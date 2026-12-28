import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from _deploy import DeployManager, DeployStatus
from _plugin import PluginReturn
from oms_scale_out import OmsScaleOutCoordinator, prepare_target_configs, target_mount_paths, target_server_config
from service.handler import oms_handler
from ssh import SshClient, SshConfig, SshReturn


SOURCE = '192.0.2.1'
SECOND = '192.0.2.2'
TARGET = '192.0.2.3'


@pytest.fixture
def discovery(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        'oms_takeover', Path(__file__).parents[1] / 'plugins/oms/1.0.0/get_takeover_config.py')
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    regions = [dict(code=str(i), region='region%d' % i, region_cn='region%d' % i,
                    cm_url='http://vip%d:8088' % i, is_default_cm=int(i == 0)) for i in range(2)]
    groups = [dict(id=i + 1, name=str(i)) for i in range(2)]
    hosts = {1: [SOURCE], 2: [SECOND]}
    cursor = Mock()

    extra_hosts = []

    def fetch(sql, args=None, raise_exception=False):
        assert raise_exception
        if 'host_status' in sql:
            return [dict(ip=ip) for ip in [SOURCE, SECOND] + extra_hosts]
        if 'cluster_info' in sql:
            return regions
        if 'resource_group;' in sql:
            return groups
        return [dict(ip=ip) for ip in hosts[args[0]]]

    cursor.fetchall.side_effect = fetch
    monkeypatch.setattr(plugin, 'Cursor', Mock(return_value=cursor))
    monkeypatch.setattr(plugin, 'docker_run_sudo_prefix', lambda client: '')
    configs, inspections = {}, {}
    connections = []
    for i, ip in enumerate([SOURCE, SECOND]):
        configs[ip] = dict(oms_meta_host='192.0.2.10', oms_meta_port=3306, oms_meta_user='oms',
                           oms_meta_password='db-secret', drc_rm_db='rm', drc_cm_db='cm',
                           cm_location=i, drc_cm_heartbeat_db='hb%d' % i,
                           ghana_server_port=8090, nginx_server_port=8089, cm_server_port=8088,
                           supervisor_server_port=9000, sshd_server_port=2023)
        inspections[ip] = dict(
            Config={'Image': 'registry.example:5000/oceanbase/oms-ce:4.2.15-ce'},
            Image='sha256:abc', State={'Running': True},
            HostConfig={'Binds': ['/old/' + path.split('/')[-1] + ':' + path for path in
                                  ['/home/admin/conf/config.yaml', '/home/ds/run', '/home/ds/store', '/home/admin/logs']]})

    def connect(host, *args):
        client = Mock()
        connections.append(client)
        client.config.host = host

        def execute(cmd, **kwargs):
            if cmd.startswith('docker image inspect'):
                return SshReturn(0, 'sha256:abc', '')
            if cmd.startswith('docker inspect'):
                return SshReturn(0, json.dumps(inspections[host]), '')
            if cmd.startswith('docker exec'):
                return SshReturn(0, yaml.safe_dump(configs[host]), '')
            return SshReturn(0, 'ok', '')
        client.execute_command.side_effect = execute
        return client

    monkeypatch.setattr(plugin, 'get_clients', connect)

    def run(strict=True):
        result = PluginReturn()
        result.stdio = Mock()
        plugin.get_takeover_config(result, dict(host=SOURCE, username='admin', password=None, port=22),
                                   'oms-prod', for_scale_out=strict)
        return result

    return SimpleNamespace(**locals())


def test_upgrade_preserves_global_mounts_but_scale_out_is_node_specific(discovery):
    upgrade = discovery.run(False).get_return('cluster_config')['oms-ce']
    assert upgrade['global']['run_mount_path'] == '/old/run'
    result = discovery.run()
    assert result and result.get_return('scale_out_validated')
    component = result.get_return('cluster_config')['oms-ce']
    assert component['image_name'] == 'registry.example:5000/oceanbase/oms-ce'
    assert component['tag'] == '4.2.15-ce'
    assert component['servers'] == [SOURCE, SECOND]
    assert [r['cm_location'] for r in component['global']['regions']] == [0, 1]
    assert component[SOURCE]['run_mount_path'] == '/old/run'
    assert 'run_mount_path' not in component['global']
    assert all(client.close.called for client in discovery.connections)


@pytest.mark.parametrize('change,code', [
    (lambda d: d.extra_hosts.append(TARGET), 'TOPOLOGY'),
    (lambda d: d.groups.append(dict(id=99, name='0')), 'TOPOLOGY'),
    (lambda d: d.inspections[SECOND]['HostConfig']['Binds'].append('/key:/etc/pki/nginx/oms_server.key:ro'), 'TLS'),
    (lambda d: d.inspections[SOURCE].update(Mounts=[dict(Type='bind', Source='/cert', Destination='/etc/pki/nginx/oms_server.crt')]), 'TLS'),
    (lambda d: d.inspections[SOURCE]['Config'].update(Image='oms-ce:other'), 'IMAGE'),
    (lambda d: d.groups.pop(), 'TOPOLOGY'),
    (lambda d: d.hosts[2].append(SOURCE), 'TOPOLOGY'),
    (lambda d: d.hosts[1].clear(), 'TOPOLOGY'),
    (lambda d: d.regions[1].update(is_default_cm=1), 'TOPOLOGY'),
    (lambda d: d.configs[SECOND].update(cm_location=0), 'TOPOLOGY'),
    (lambda d: d.configs[SECOND].update(drc_cm_heartbeat_db='hb0'), 'TOPOLOGY'),
    (lambda d: d.configs[SECOND].pop('drc_cm_heartbeat_db'), 'TOPOLOGY'),
    (lambda d: d.configs[SECOND].update(drc_cm_db='another'), 'METADB'),
    (lambda d: d.inspections[SECOND]['Config'].update(Image='oms-ce:other'), 'IMAGE'),
    (lambda d: d.inspections[SECOND]['HostConfig']['Binds'].pop(), 'MOUNTS'),
])
def test_invalid_sources_fail_closed(discovery, change, code):
    change(discovery)
    result = discovery.run()
    assert not result and result.get_return('error_code') == code
    assert not result.get_return('cluster_config')
    assert all(client.close.called for client in discovery.connections)
    assert discovery.cursor.close.call_count == discovery.plugin.Cursor.call_count


@pytest.fixture
def takeover(tmp_path, discovery, monkeypatch):
    handler = object.__new__(oms_handler.OmsHandler.__wrapped__)
    obd = Mock(home_path=str(tmp_path), ssh_clients={})
    obd.deploy_manager = DeployManager(str(tmp_path), stdio=obd.stdio)
    repository = SimpleNamespace(name='oms-ce', hash='abc', md5='abc', version='4.2.15-ce')
    obd.repository_manager.get_repository_allow_shadow.return_value = repository
    obd.search_components_from_mirrors_and_install.return_value = [repository], {}
    obd.get_namespace.return_value.get_return.return_value = discovery.run()
    handler._obd = Mock()
    handler._new_precheck_obd = Mock(return_value=obd)
    monkeypatch.setattr(oms_handler, 'RSAHandler', Mock())
    def submit(name='demo', upgrade=False):
        if upgrade:
            return handler.takeover_oms(name, SOURCE, 'oms-prod', 'admin', 'encrypted', 22)
        return handler.takeover_for_scale_out(name, SOURCE, 'oms-prod', 'admin', 'encrypted', 22)
    return submit, obd


def test_takeover_publishes_complete_deployment_once(takeover, tmp_path):
    submit, obd = takeover
    assert submit() == dict(name='demo', success=True, version='4.2.15-ce')
    deploy = obd.deploy_manager.get_deploy_config('demo')
    assert deploy.deploy_info.status == DeployStatus.STATUS_RUNNING
    cluster = deploy.deploy_config.components['oms-ce']
    assert cluster.docker_install
    coordinator = OmsScaleOutCoordinator(obd, deploy, 'oms-ce')
    branch = coordinator.merge_branch_servers(cluster, {'cm_nodes': [SOURCE, TARGET]}, {TARGET: {'mount_path': '/new'}})
    assert target_mount_paths(target_server_config(branch, TARGET)) == (
        ('/new/logs', '/new/run', '/new/store'), '/new/run/config.yaml')
    assert target_mount_paths(target_server_config(branch, SOURCE))[1] == '/old/config.yaml'
    path = tmp_path / 'cluster/demo/config.yaml'
    original = path.read_bytes()
    assert path.stat().st_mode & 0o077 == 0
    assert submit()['error'] == 'NAME_EXISTS'
    assert submit('another')['error'] == 'ALREADY_MANAGED'
    assert path.read_bytes() == original
    assert not (tmp_path / 'cluster/another').exists()


def test_takeover_failure_is_clean_and_retryable(takeover, tmp_path):
    submit, obd = takeover
    obd.search_components_from_mirrors_and_install.side_effect = RuntimeError('db-secret')
    assert submit() == dict(success=False, error='TAKEOVER_FAILED')
    assert not (tmp_path / 'cluster/demo').exists()
    assert not list(tmp_path.glob('.oms-takeover-*'))
    obd.search_components_from_mirrors_and_install.side_effect = None
    assert submit()['success']


def test_invalid_name_and_existing_non_oms_deployment_are_protected(takeover, tmp_path):
    submit, obd = takeover
    assert submit('../other')['error'] == 'INVALID_INPUT'
    (tmp_path / 'cluster/demo').mkdir()
    assert submit()['error'] == 'NAME_EXISTS'
    obd.run_workflow.assert_not_called()


def test_upgrade_accepts_legacy_roots_and_duplicate_group_names(discovery):
    discovery.groups.append(dict(id=99, name='0'))
    discovery.inspections[SECOND]['HostConfig']['Binds'][0] = '/old/run/config.yaml:/home/admin/conf/config.yaml'
    assert discovery.run(False)


def test_different_mounts_in_one_region_and_runtime_settings(discovery, takeover, monkeypatch):
    monkeypatch.setattr('oms_scale_out.create_target_client', lambda cluster, ip, timeout: discovery.connect(ip))
    monkeypatch.setattr('oms_scale_out.docker_run_sudo_prefix', lambda client: '')
    submit, obd = takeover
    discovery.regions.pop()
    discovery.hosts[1].append(SECOND)
    discovery.configs[SECOND].update(cm_location=0, drc_cm_heartbeat_db='hb0')
    discovery.configs[SOURCE].update(tsdb_enabled='true', apsara_audit_sls_endpoint='endpoint')
    discovery.inspections[SECOND]['HostConfig']['Binds'] = [
        path.replace('/old/', '/other/') for path in discovery.inspections[SECOND]['HostConfig']['Binds']]
    obd.get_namespace.return_value.get_return.return_value = discovery.run()
    assert submit()['success']
    deploy = obd.deploy_manager.get_deploy_config('demo')
    cluster = deploy.deploy_config.components['oms-ce']
    coordinator = OmsScaleOutCoordinator(obd, deploy, 'oms-ce')
    region = dict(cluster.get_global_conf_with_default()['regions'][0], cm_nodes=[SOURCE, SECOND, TARGET],
                  health_ca_file=None, health_tls_server_name=None)
    branch = coordinator.merge_branch_servers(cluster, region, {TARGET: {'mount_path': '/new'}})
    paths = [target_mount_paths(target_server_config(branch, ip))[1] for ip in region['cm_nodes']]
    assert paths == ['/old/config.yaml', '/other/config.yaml', '/new/run/config.yaml']
    config = prepare_target_configs(cluster, [region])[0]
    assert config['tsdb_enabled'] == 'true'
    assert config['apsara_audit_sls_endpoint'] == 'endpoint'


@pytest.mark.parametrize('other,code', [('demo', 'NAME_EXISTS'), ('alias', 'ALREADY_MANAGED')])
def test_concurrent_publication_has_one_winner(takeover, tmp_path, other, code):
    submit, obd = takeover
    barrier = Barrier(2)
    obd.run_workflow.side_effect = lambda *a, **kw: barrier.wait(timeout=5) >= 0
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(submit, ['demo', other]))
    assert sum(result['success'] for result in results) == 1
    assert dict(success=False, error=code) in results
    assert len(list((tmp_path / 'cluster').iterdir())) == 1
    obd.search_components_from_mirrors_and_install.assert_called_once()


@pytest.mark.parametrize('first_upgrade', [True, False])
def test_upgrade_and_scale_out_share_registration(takeover, discovery, first_upgrade):
    submit, obd = takeover
    result = obd.get_namespace.return_value.get_return
    result.return_value = discovery.run(not first_upgrade)
    first = submit(upgrade=first_upgrade)
    assert first['success']
    if first_upgrade:
        assert first['nodes'] == SOURCE + ',' + SECOND
        assert first['version'] == '4.2.15-ce'
    result.return_value = discovery.run(first_upgrade)
    for name in ('demo', 'other'):
        assert not submit(name, upgrade=not first_upgrade)['success']
    obd.search_components_from_mirrors_and_install.assert_called_once()


def test_metadata_identity_includes_tenant_but_not_login(takeover, discovery):
    submit, obd = takeover
    for config in discovery.configs.values():
        config['oms_meta_user'] = 'admin@tenant1'
    result = obd.get_namespace.return_value.get_return
    result.return_value = discovery.run()
    assert submit()['success']
    component = discovery.run().get_return('cluster_config')['oms-ce']
    component['servers'] = [TARGET]
    component['global']['oms_meta_user'] = 'other@tenant1'
    assert oms_handler.OmsHandler.__wrapped__._oms_already_managed(obd, component)
    component['global']['oms_meta_user'] = 'other@tenant2'
    assert not oms_handler.OmsHandler.__wrapped__._oms_already_managed(obd, component)


def test_ssh_login_never_logs_password():
    stdio = Mock()
    client = SshClient(SshConfig(SOURCE, 'admin', 'sample, secret tail'), stdio=stdio)
    client.ssh_client = Mock()
    assert client._login(stdio=stdio)
    logged = str(stdio.verbose.call_args_list)
    assert SOURCE in logged
    assert 'sample' not in logged and 'secret tail' not in logged


def test_scale_out_api_forwards_encrypted_credentials_and_reports_conflicts(monkeypatch):
    from service.api.v1 import oms_deployments
    handler = Mock()
    handler.takeover_for_scale_out.return_value = dict(success=False, error='ALREADY_MANAGED')
    monkeypatch.setattr(oms_deployments.handler_utils, 'new_oms_handler', lambda: handler)
    response = oms_deployments.takeover_oms_for_scale_out('demo', SOURCE, 'oms', 'admin', 'encrypted', 2222)
    handler.takeover_for_scale_out.assert_called_once_with('demo', SOURCE, 'oms', 'admin', 'encrypted', 2222)
    assert response.success and response.data == dict(success=False, error='ALREADY_MANAGED')


def test_unassigned_host_prevents_publication(takeover, discovery, tmp_path):
    submit, obd = takeover
    discovery.extra_hosts.append(TARGET)
    obd.get_namespace.return_value.get_return.return_value = discovery.run()
    obd.run_workflow.return_value = False
    assert submit() == dict(success=False, error='TOPOLOGY')
    assert not (tmp_path / 'cluster/demo').exists()
    obd.search_components_from_mirrors_and_install.assert_not_called()


@pytest.mark.parametrize('strict', [True, False])
def test_equivalent_yaml_ports_are_accepted_but_different_ports_are_rejected(discovery, strict):
    discovery.configs[SOURCE].update(ghana_server_port='8090', nginx_server_port='8089')
    assert discovery.run(strict)
    discovery.configs[SECOND].update(ghana_server_port=8091)
    assert not discovery.run(strict)


def test_takeover_accepts_same_tag_with_different_image_ids(discovery):
    discovery.inspections[SECOND].update(Image='sha256:other')
    discovery.inspections[SECOND]['Config']['Image'] = 'mirror/oms-ce:4.2.15-ce'
    assert discovery.run().get_return('scale_out_validated')
