"""Recover an uninitialized proxy after first start failed and stop was called."""
import hashlib
import importlib.util
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
Server = namedtuple('Server', 'ip')


@pytest.fixture(params=('3.1.0', '4.2.3', '4.3.0'))
def plugin(request):
    spec = importlib.util.spec_from_file_location(
        'obproxy_start_pre_' + request.param.replace('.', '_'),
        ROOT / 'plugins/obproxy' / request.param / 'start_pre.py',
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Config:
    def __init__(self, servers, **overrides):
        self.servers = servers
        self.configs = {
            server: dict(
                home_path='/proxy/' + server.ip, listen_port=2883,
                prometheus_listen_port=2884, cluster_name='recovery-test',
                rs_list='127.0.0.10:2881', obproxy_sys_password='test-only-secret',
                observer_sys_password='observer-test-secret',
                observer_root_password='root-test-secret',
                enable_obproxy_rpc_service=False, **overrides
            ) for server in servers
        }

    def get_server_conf(self, server):
        return self.configs[server].copy()

    get_server_conf_with_default = get_server_conf


class Client:
    def __init__(self, exists):
        self.exists = exists

    def execute_command(self, cmd):
        assert '/etc/obproxy_config.bin' in cmd
        return self.exists


def context(exists, with_parameter=False):
    servers = [Server('127.0.0.' + str(i + 1)) for i in range(len(exists))]
    variables = {}
    ctx = SimpleNamespace(
        cluster_config=Config(servers),
        clients={s: Client(e) for s, e in zip(servers, exists)},
        options=SimpleNamespace(with_parameter=with_parameter),
        get_variable=variables.get,
        set_variable=variables.__setitem__,
        return_true=lambda: True,
    )
    return ctx, servers, variables


def assert_initialization(command):
    assert "--cluster_name 'recovery-test'" in command
    assert "--rs_list '127.0.0.10:2881'" in command
    assert '--listen_port 2883' in command
    assert '--prometheus_listen_port 2884' in command
    digest = hashlib.sha1(b'test-only-secret').hexdigest()
    assert "obproxy_sys_password='%s'" % digest in command
    for secret in ('test-only-secret', 'observer-test-secret', 'root-test-secret'):
        assert secret not in command


def test_missing_persisted_config_initializes_without_wp(plugin):
    ctx, servers, values = context([False])
    plugin.start_pre(ctx)
    assert_initialization(values['real_cmd'][servers[0]])
    assert values['need_bootstrap'] is True


def test_existing_config_ordinary_start_keeps_persisted_values(plugin):
    ctx, servers, values = context([True])
    plugin.start_pre(ctx)
    assert values['real_cmd'][servers[0]] == '/proxy/127.0.0.1/bin/obproxy --listen_port 2883'
    assert values['need_bootstrap'] is False


@pytest.mark.parametrize('exists', ([False, True], [True, False]))
def test_initialization_is_per_node(plugin, exists):
    ctx, servers, values = context(exists)
    plugin.start_pre(ctx)
    for server, persisted in zip(servers, exists):
        command = values['real_cmd'][server]
        if persisted:
            assert command == '/proxy/%s/bin/obproxy --listen_port 2883' % server.ip
        else:
            assert_initialization(command)
    assert values['need_bootstrap'] is True


@pytest.mark.parametrize('with_parameter', (False, True))
def test_missing_config_with_new_yaml_uses_full_config(plugin, with_parameter):
    ctx, servers, values = context([False], with_parameter)
    new_config = Config(servers)
    new_config.configs[servers[0]]['prometheus_listen_port'] = 2886
    plugin.start_pre(ctx, new_cluster_config=new_config)
    command = values['real_cmd'][servers[0]]
    assert_initialization(command.replace('--prometheus_listen_port 2886', '--prometheus_listen_port 2884'))
    assert '--prometheus_listen_port 2886' in command
    assert values['need_bootstrap'] is True


def test_existing_config_wp_with_new_yaml_preserves_delta(plugin):
    ctx, servers, values = context([True], True)
    new_config = Config(servers)
    new_config.configs[servers[0]]['prometheus_listen_port'] = 2886
    plugin.start_pre(ctx, new_cluster_config=new_config)
    command = values['real_cmd'][servers[0]]
    assert '--prometheus_listen_port 2886' in command
    assert '--listen_port 2883' in command
    assert '--cluster_name' not in command
    assert '--rs_list' not in command
    assert 'obproxy_sys_password' not in command
    assert values['need_bootstrap'] is True


def test_explicit_wp_still_sends_full_parameters(plugin):
    ctx, servers, values = context([True], True)
    plugin.start_pre(ctx)
    assert_initialization(values['real_cmd'][servers[0]])
    assert values['need_bootstrap'] is True


def test_bootstrap_requested_by_caller_is_preserved(plugin):
    ctx, _, values = context([True])
    plugin.start_pre(ctx, need_bootstrap=True)
    assert values['need_bootstrap'] is True


def test_missing_config_with_empty_admin_password(plugin):
    ctx, servers, values = context([False])
    ctx.cluster_config.configs[servers[0]]['obproxy_sys_password'] = ''
    plugin.start_pre(ctx)
    assert "obproxy_sys_password=''" in values['real_cmd'][servers[0]]
    assert values['need_bootstrap'] is True


@pytest.mark.parametrize('persisted_file', ('obproxy_config.bin', 'proxyconfig_v1.db'))
def test_real_persisted_config_formats_keep_sql_settings(plugin, tmp_path, persisted_file):
    import subprocess

    ctx, servers, values = context([True])
    server = servers[0]
    (tmp_path / 'etc').mkdir()
    (tmp_path / 'etc' / persisted_file).write_bytes(b'persisted')
    ctx.cluster_config.configs[server]['home_path'] = str(tmp_path)

    class ShellClient:
        def execute_command(self, command):
            return subprocess.call(command, shell=True) == 0

    ctx.clients[server] = ShellClient()
    plugin.start_pre(ctx)
    assert values['real_cmd'][server] == str(tmp_path / 'bin/obproxy') + ' --listen_port 2883'
    assert values['need_bootstrap'] is False


def test_real_missing_config_formats_trigger_initialization(plugin, tmp_path):
    import subprocess

    ctx, servers, values = context([False])
    server = servers[0]
    (tmp_path / 'etc').mkdir()
    ctx.cluster_config.configs[server]['home_path'] = str(tmp_path)

    class ShellClient:
        def execute_command(self, command):
            return subprocess.call(command, shell=True) == 0

    ctx.clients[server] = ShellClient()
    plugin.start_pre(ctx)
    assert_initialization(values['real_cmd'][server])
    assert values['need_bootstrap'] is True


@pytest.mark.parametrize('empty_file', ('obproxy_config.bin', 'proxyconfig_v1.db'))
def test_empty_persisted_config_still_needs_initialization(plugin, tmp_path, empty_file):
    import subprocess

    ctx, servers, values = context([False])
    server = servers[0]
    (tmp_path / 'etc').mkdir()
    (tmp_path / 'etc' / empty_file).touch()
    ctx.cluster_config.configs[server]['home_path'] = str(tmp_path)

    class ShellClient:
        def execute_command(self, command):
            return subprocess.call(command, shell=True) == 0

    ctx.clients[server] = ShellClient()
    plugin.start_pre(ctx)
    assert_initialization(values['real_cmd'][server])
    assert values['need_bootstrap'] is True
