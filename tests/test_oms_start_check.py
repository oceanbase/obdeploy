import importlib.util
import re
import shlex
from pathlib import Path
from unittest.mock import Mock

import pytest

from _errno import CheckStatus
from ssh import LocalClient, SshReturn


def plugin(name):
    path = Path(__file__).resolve().parents[1] / 'plugins/oms/1.0.0' / (name + '.py')
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pre = plugin('start_check_pre')
resources = plugin('resource_check')
connect = plugin('connect_db_check')
distribute = plugin('distribute_config')
start = plugin('start')
CONTAINER_ID = 'a' * 64
OTHER_ID = 'b' * 64


def docker_client(state):
    def execute(command):
        if command == 'docker images':
            return SshReturn(1, '', '')
        if 'docker ps' in command:
            args = shlex.split(command)
            assert args[:3] == ['sudo', 'docker', 'ps']
            pattern = args[args.index('--filter') + 1].split('=', 1)[1]
            assert re.search(pattern, '/oms.test')
            assert not re.search(pattern, '/omsXtest')
            assert not re.search(pattern, '/oms.test-backup')
            if state == 'error':
                return SshReturn(1, '', 'docker unavailable')
            visible = state and ('-a' in args or state == 'running')
            return SshReturn(0, CONTAINER_ID + ' ' + state if visible else '', '')
        if command.startswith('df '):
            return SshReturn(0, '100G', '')
        return LocalClient.execute_command(command, stdio=Mock())

    return Mock(execute_command=Mock(side_effect=execute))


@pytest.fixture
def context(tmp_path, monkeypatch):
    (tmp_path / 'existing').write_text('keep')
    monkeypatch.setattr(resources, 'get_port_socket_inode', Mock(return_value=False))
    monkeypatch.setattr(connect, 'Cursor', Mock())

    def build(*states):
        servers = [Mock(ip='192.0.2.%d' % i) for i in range(1, len(states) + 1)]
        ctx = Mock(dev_mode=False)
        ctx.clients = dict(zip(servers, map(docker_client, states)))
        variables = {}
        ctx.get_variable.side_effect = lambda name, default=None: variables.get(name, default)
        ctx.set_variable.side_effect = variables.__setitem__
        ctx.return_true.return_value = True
        ctx.return_false.return_value = False
        cluster = ctx.cluster_config
        cluster.servers = servers
        cluster.depends = []
        cluster.get_global_conf.return_value = {'container_name': 'oms.test'}
        cluster.get_original_global_conf.return_value = {'oms_meta_port': 3306}
        cluster.get_server_conf_with_default.return_value = dict(
            mount_path=str(tmp_path), ghana_server_port=8090, nginx_server_port=8089,
            cm_server_port=8088, supervisor_server_port=9000, sshd_server_port=2023)
        return ctx

    return build


def check(ctx, **kwargs):
    assert pre.start_check_pre(ctx, **kwargs)
    assert resources.resource_check(ctx)
    return connect.connect_db_check(ctx)


@pytest.mark.parametrize('split', [False, True])
def test_stopped_node_reuses_data_and_checks_metadb(context, tmp_path, split):
    ctx = context('exited')
    if split:
        config = ctx.cluster_config.get_server_conf_with_default.return_value
        del config['mount_path']
        for name in ('logs', 'store', 'run'):
            path = tmp_path / name
            path.mkdir()
            (path / 'data').touch()
            config[name + '_mount_path'] = str(path)
    assert check(ctx)
    connect.Cursor.assert_called_once()
    assert resources.get_port_socket_inode.call_count == 5
    assert (tmp_path / 'existing').read_text() == 'keep'


@pytest.mark.parametrize('state, options', [
    ('', {}), ('', {'first_start': True}), ('exited', {'precheck': True}), ('created', {}),
])
def test_nonempty_directory_still_rejected(context, state, options):
    ctx = context(state)
    assert not check(ctx, **options)
    status = ctx.get_variable('start_check_status')[ctx.cluster_config.servers[0]]
    assert status['dir_perm'].status == CheckStatus.FAIL
    assert 'OBD-1002' in str(status['dir_perm'].error)


@pytest.mark.parametrize('state', ['running', 'exited'])
def test_first_start_rejects_existing_container(context, state):
    assert not pre.start_check_pre(context(state), first_start=True)


def test_failed_query_blocks_start(context):
    assert not pre.start_check_pre(context('error'))


def test_invalid_container_id_blocks_start(context):
    ctx = context('exited')
    client, = ctx.clients.values()
    client.execute_command.side_effect = [SshReturn(0, '', ''), SshReturn(0, 'bad-id exited', '')]
    assert not pre.start_check_pre(ctx)


def test_running_node_does_not_exempt_other_nodes(context):
    ctx = context('running', 'exited', '')
    assert not check(ctx)
    statuses = ctx.get_variable('start_check_status')
    assert [statuses[s]['dir_perm'].status for s in ctx.cluster_config.servers] == [
        CheckStatus.PASS, CheckStatus.PASS, CheckStatus.FAIL]
    connect.Cursor.assert_called_once()


def test_exited_node_still_checks_port_and_directory_type(context, tmp_path):
    ctx = context('exited')
    resources.get_port_socket_inode.return_value = True
    ctx.cluster_config.get_server_conf_with_default.return_value['mount_path'] = str(tmp_path / 'existing')
    assert not check(ctx)
    status = ctx.get_variable('start_check_status')[ctx.cluster_config.servers[0]]
    assert status['dir_perm'].status == status['port'].status == CheckStatus.FAIL


def test_running_nodes_skip_resource_and_metadb_checks(context):
    assert check(context('running', 'running'))
    resources.get_port_socket_inode.assert_not_called()
    connect.Cursor.assert_not_called()


@pytest.mark.parametrize('state, response', [
    ('exited', ''),
    ('exited', OTHER_ID + ' exited'),
    ('exited', CONTAINER_ID + ' exited\n' + OTHER_ID + ' exited'),
    ('', OTHER_ID + ' running'),
])
@pytest.mark.parametrize('operation', [distribute.distribute_config, start.start])
def test_container_change_aborts_start(context, tmp_path, state, response, operation):
    (tmp_path / 'existing').unlink()
    ctx = context(state)
    assert check(ctx, first_start=not state)
    server, = ctx.cluster_config.servers
    ctx.set_variable('regions_server_map', {'hz': [server]})
    ctx.set_variable('regions_config', {'hz': {}})
    ctx.repositories = [Mock()]
    client = ctx.clients[server]
    client.execute_command.side_effect = [SshReturn(0, '', ''), SshReturn(0, response, '')]
    assert not operation(ctx)
    client.write_file.assert_not_called()
