"""Protect commercial package selection without aliasing it to obproxy-ce."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from _plugin import InstallPlugin, PluginManager, PluginType
from _rpm import PackageInfo
from _workflow import WorkflowManager
from tool import YamlLoader


ROOT = Path(__file__).resolve().parents[1]
VERSION = '4.4.2.0'


@pytest.mark.parametrize('version', ['4.2.1.0', VERSION])
@pytest.mark.parametrize('component,prefix', [
    ('obproxy', './opt/taobao/install'),
    ('obproxy-ce', './home/admin'),
])
def test_edition_specific_rpm_file_map(component, prefix, version):
    manager = PluginManager(str(ROOT))
    plugin = manager.get_best_plugin(PluginType.INSTALL, component, version)
    package = PackageInfo(component, version, '142026093010.el7', 'x86_64', 'test', 1)

    assert plugin.component_name == component
    mapping = plugin.file_map(package)
    binary = prefix + '/obproxy-' + version + '/bin/obproxy'
    library = prefix + '/obproxy-' + version + '/lib'
    assert set(mapping) == {binary, library}
    assert mapping[binary].target_path == 'bin/obproxy'
    assert mapping[binary].type == InstallPlugin.FileItemType.BIN
    assert mapping[library].target_path == 'lib'
    assert mapping[library].type == InstallPlugin.FileItemType.DIR


@pytest.mark.parametrize('script', [
    'init', 'parameter_pre', 'start_pre', 'start', 'health_check',
    'connect', 'bootstrap', 'stop', 'display', 'reload',
])
def test_commercial_runtime_scripts_resolve_without_ce_alias(script):
    plugin = PluginManager(str(ROOT)).get_best_py_script_plugin(script, 'obproxy', VERSION)
    assert plugin is not None
    assert plugin.component_name == 'obproxy'
    assert (Path(plugin.plugin_path) / (script + '.py')).is_file()


@pytest.mark.parametrize('action', ['start', 'stop', 'restart'])
def test_commercial_lifecycle_workflows_resolve(action):
    workflow = WorkflowManager(str(ROOT)).get_workflow_template(action, 'obproxy', VERSION)
    assert workflow is not None
    assert workflow.component_name == 'obproxy'
    assert (Path(workflow.plugin_path) / (action + '.py')).is_file()


def load_example():
    path = ROOT / 'example/obproxy/obproxy-commercial-only-example.yaml'
    with path.open() as stream:
        return YamlLoader().load(stream)


def test_commercial_example_keeps_edition_and_explicit_backend():
    example = load_example()
    assert set(example) == {'obproxy'}
    config = example['obproxy']
    assert config['version'] == VERSION
    assert config['servers']
    assert not config.get('depends')
    conf = config['global']
    assert conf['rs_list']
    assert conf['cluster_name']
    ports = [conf[key] for key in ('listen_port', 'prometheus_listen_port', 'rpc_listen_port')]
    assert len(set(ports)) == 3
    assert all(1024 < port < 65536 for port in ports)
    # Do not ship literal passwords (including placeholder passwords) in YAML.
    assert 'obproxy_sys_password' not in conf
    assert 'observer_sys_password' not in conf
    params = PluginManager(str(ROOT)).get_best_plugin(PluginType.PARAM, 'obproxy', VERSION)
    assert all(key in params.params for key in (
        'home_path', 'listen_port', 'prometheus_listen_port', 'rpc_listen_port',
        'rs_list', 'cluster_name', 'obproxy_sys_password', 'observer_sys_password',
    ))


@pytest.mark.parametrize('with_parameter', [False, True])
def test_commercial_start_command_uses_installed_binary_and_ports(with_parameter):
    plugin = PluginManager(str(ROOT)).get_best_py_script_plugin('start_pre', 'obproxy', VERSION)
    spec = importlib.util.spec_from_file_location(
        'commercial_obproxy_start_pre', Path(plugin.plugin_path) / 'start_pre.py'
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    config = dict(load_example()['obproxy']['global'])
    config.update(enable_obproxy_rpc_service=True, obproxy_sys_password='test-secret')
    # Server objects are mapping keys in the real context.
    class Server:
        ip = '192.168.1.5'

    server = Server()
    variables = {}
    client = SimpleNamespace(execute_command=lambda command: False)
    context = SimpleNamespace(
        cluster_config=SimpleNamespace(servers=[server], get_server_conf=lambda _: config),
        clients={server: client},
        options=SimpleNamespace(with_parameter=with_parameter),
        get_variable=lambda key: variables.get(key),
        set_variable=lambda key, value: variables.__setitem__(key, value),
        return_true=lambda: True,
    )

    assert module.start_pre(context)
    command = variables['real_cmd'][server]
    assert command.startswith(config['home_path'] + '/bin/obproxy ')
    assert '--listen_port 2883' in command
    assert 'test-secret' not in command
    assert 'obproxy-ce' not in command
    assert variables['need_bootstrap'] is True
    if with_parameter:
        assert '--prometheus_listen_port 2884' in command
        assert '--rpc_listen_port 2885' in command
        assert "--cluster_name 'obcluster'" in command
        assert "--rs_list '" + config['rs_list'] + "'" in command
