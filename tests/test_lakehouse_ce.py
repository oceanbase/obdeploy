"""Canonical CE lakehouse identities, packaged plugins and obshell lifecycle."""
import importlib.util
import os
import shutil
import subprocess
import sys
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

import const
from _plugin import PluginManager, PluginType
from _rpm import PackageInfo, Version
from _workflow import ComponentWorkflow, WorkflowManager
from core import ObdHome
from ssh import SshReturn


ROOT = Path(__file__).resolve().parents[1]
Server = namedtuple('Server', 'ip')


def load(relative):
    spec = importlib.util.spec_from_file_location('lakehouse_ce_' + relative.replace('/', '_'),
                                                 ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope='module')
def staged(tmp_path_factory):
    stage = tmp_path_factory.mktemp('lakehouse-ce-package')
    for tree in ('plugins', 'workflows', 'config_parser', 'optimize'):
        shutil.copytree(ROOT / tree, stage / tree)
    subprocess.run(['sh', str(ROOT / 'rpm/lakehouse-ce-aliases.sh'), str(stage)], check=True)
    return stage


def test_canonical_names_are_distinct_from_regular_and_commercial_ob():
    assert const.COMP_OB_AI_CE == 'oceanbase.ai-ce'
    assert const.COMP_OCEANSEEK == 'oceanseek'
    assert const.COMP_OCEANSEEK in const.COMPS_OB_AND_SEEKDB
    assert const.COMP_OCEANSEEK in const.COMPS_OBSHELL
    assert const.COMP_OBLOGSERVICE_CE == 'oblogservice-ce'
    assert const.COMP_OB_AI_CE in const.COMPS_OB_AND_SEEKDB
    assert const.COMP_OBLOGSERVICE_CE in const.COMPS_MULTI_INSTANCE_ON_SAME_HOST
    assert const.COMP_OB_AI not in const.COMPS_OBSHELL
    assert const.COMP_OB_AI_CE in const.COMPS_OBSHELL


@pytest.mark.parametrize('component,version', [('oceanbase.ai-ce', '4.6.3.0'),
                                               ('oceanseek', '4.6.3.1'),
                                               ('oblogservice-ce', '1.3.3')])
def test_packaged_plugin_and_workflow_loaders_keep_ce_identity(staged, component, version):
    plugins = PluginManager(str(staged))
    for name in ('start', 'bootstrap', 'start_check_pre', 'display'):
        plugin = plugins.get_best_py_script_plugin(name, component, version)
        assert plugin is not None, name
        assert plugin.component_name == component
    install = plugins.get_best_plugin(PluginType.INSTALL, component, version)
    assert install is not None
    package = PackageInfo(component, version, '1.al8', 'x86_64', 'test-hash', 1)
    file_map = install.file_map(package)
    assert any('bin/' in path for path in file_map)
    if component in const.COMPS_OB_AI_CE:
        assert file_map['./home/admin/oceanbase/bin/observer'].require == component + '-libs'
    for name in ('start', 'stop', 'restart', 'display'):
        template = WorkflowManager(str(staged)).get_workflow_template(name, component, version)
        assert template is not None
        assert template.component_name == component


def test_alias_install_is_idempotent_and_refuses_existing_data(staged, tmp_path):
    helper = str(ROOT / 'rpm/lakehouse-ce-aliases.sh')
    subprocess.run(['sh', helper, str(staged)], check=True)
    source = tmp_path / 'plugins/oceanbase'
    source.mkdir(parents=True)
    conflict = tmp_path / 'plugins/oceanbase.ai-ce'
    conflict.mkdir()
    marker = conflict / 'keep'
    marker.write_text('user-owned')
    result = subprocess.run(['sh', helper, str(tmp_path)], capture_output=True)
    assert result.returncode != 0
    assert marker.read_text() == 'user-owned'


def test_controller_upgrade_preserves_shared_component_plugins(staged, tmp_path):
    controller = tmp_path / 'controller'
    meta = controller / '.obd'
    meta.mkdir(parents=True)
    for tree in ('plugins', 'workflows', 'config_parser', 'optimize'):
        shutil.copytree(staged / tree, meta / tree, symlinks=True)
    (meta / 'version').write_text('old-test-version')
    manifest = tmp_path / 'manifest.txt'
    manifest.write_text(' '.join(str(path.relative_to(ROOT))
                                 for tree in ('plugins', 'workflows', 'config_parser', 'optimize')
                                 for path in (ROOT / tree).rglob('*') if path.is_file()))
    code = '''
import sys
from pathlib import Path
import _cmd
_cmd.VERSION = 'new-test-version'
_cmd.REVISION = 'test'
_cmd.BUILD_PLUGIN_LIST = Path(sys.argv[2]).read_text()
_cmd.ObdCommand.OBD_INSTALL_PATH = sys.argv[1]
_cmd.ObdCommand('test', '').init_home()
'''
    result = subprocess.run([sys.executable, '-c', code, str(staged), str(manifest)],
                            env=dict(os.environ, OBD_HOME=str(controller), TELEMETRY_MODE='0'),
                            cwd=str(ROOT), capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr
    for tree in ('plugins', 'workflows'):
        for component, version in [('oblogservice', '1.0.0'), ('oblogservice-ce', '1.0.0'),
                                   ('oceanbase', '3.1.0'), ('oceanseek', '3.1.0')]:
            assert (meta / tree / component / version / 'start.py').is_file()
            assert (staged / tree / component / version / 'start.py').is_file()


@pytest.mark.parametrize('logservice,observer,expected', [
    ('oblogservice', 'oceanbase.ai', True),
    ('oblogservice-ce', 'oceanbase.ai-ce', True),
    ('oblogservice-ce', 'oceanseek', True),
    ('oblogservice', 'oceanseek', False),
    ('oblogservice', 'oceanbase.ai-ce', False),
    ('oblogservice-ce', 'oceanbase.ai', False),
    ('oblogservice-ce', 'oceanbase-ce', False),
    ('oblogservice-ce', 'oceanbase', False),
    ('oblogservice', 'oceanbase-ce', False),
    ('oblogservice-ce', 'oceanbase-standalone', False),
])
def test_core_and_plugin_enforce_matching_editions(logservice, observer, expected):
    components = {logservice: object(), observer: object()}
    repositories = [SimpleNamespace(name=observer, version=Version('4.6.3.0'))]
    home = ObdHome.__new__(ObdHome)
    home._call_stdio = MagicMock()
    assert home._validate_oblogservice_oceanbase_combo(
        SimpleNamespace(components=components), repositories) is expected
    util = load('plugins/oblogservice/1.0.0/oblogservice_util.py')
    assert util.validate_oblogservice_oceanbase_combo(components, repositories, MagicMock()) is expected


@pytest.mark.parametrize('logservice,observer', [('oblogservice', 'oceanbase.ai'),
                                               ('oblogservice-ce', 'oceanbase.ai-ce'),
                                               ('oblogservice-ce', 'oceanseek')])
@pytest.mark.parametrize('version,expected', [('4.6.0.0', False), ('4.6.0.1', True),
                                             ('4.6.3.0', True)])
def test_ce_does_not_bypass_minimum_version(logservice, observer, version, expected):
    components = {logservice: object(), observer: object()}
    repositories = [SimpleNamespace(name=observer, version=Version(version))]
    home = ObdHome.__new__(ObdHome)
    home._call_stdio = MagicMock()
    assert home._validate_oblogservice_oceanbase_combo(
        SimpleNamespace(components=components), repositories) is expected
    util = load('plugins/oblogservice/1.0.0/oblogservice_util.py')
    assert util.validate_oblogservice_oceanbase_combo(components, repositories, MagicMock()) is expected


def context(component):
    ctx = MagicMock()
    server = Server('192.0.2.1')
    cc = ctx.cluster_config
    cc.name = component
    cc.servers = [server]
    cc.original_servers = [server]
    cc.added_servers = [server]
    cc.get_server_conf.return_value = {'home_path': '/test/observer', 'zone': 'zone1',
                                      'rpc_port': 2882, 'mysql_port': 2881}
    cc.get_server_conf_with_default.return_value = dict(cc.get_server_conf.return_value,
                                                       zone_region='test', zone_idc='')
    cc.get_global_conf.return_value = {}
    ctx.get_variable.side_effect = {'clients': {}, 'zones_servers': {'z1': [server]},
                                   'new_clients': None, 'new_deploy_config': None}.get
    ctx.return_true.return_value = True
    ctx.return_false.return_value = False
    return ctx


@pytest.mark.parametrize('mode,sys_slog,local_clog,scale_out,bootstrap,recovery', [
    ('shared_storage', False, False, False, True, False),
    ('shared_storage', True, False, False, False, True),
    ('shared_storage', False, False, True, False, False),
    ('normal', True, False, False, True, False),
    ('normal', False, True, False, False, False),
])
@pytest.mark.parametrize('custom_data', [False, True])
@pytest.mark.parametrize('component', [const.COMP_OCEANSEEK, const.COMP_OB_AI, const.COMP_OB_AI_CE])
def test_start_pre_detects_shared_storage_recovery_without_local_clog(
        tmp_path, component, mode, sys_slog, local_clog, scale_out, bootstrap, recovery, custom_data):
    module = load('plugins/oceanbase/4.6.0.0/start_pre.py')
    ctx = context(component)
    cc = ctx.cluster_config
    server = cc.servers[0]
    cc.added_servers = [server] if scale_out else []
    home = tmp_path / 'observer'
    data = tmp_path / 'data' if custom_data else home / 'store'
    with_parameter = custom_data or not recovery
    cc.get_server_conf.return_value.update(mode=mode, home_path=str(home))
    if custom_data:
        cc.get_server_conf.return_value['data_dir'] = str(data)
    cc.get_global_conf.return_value = {'enable_logservice': True}
    cc.get_global_conf_with_default.return_value = {}
    ctx.get_variable.side_effect = lambda name, default=None: {'clog_sub_dir': 'clog/tenant_1'}.get(name, default)
    ctx.options = SimpleNamespace(with_parameter=with_parameter)
    client = MagicMock()
    ctx.clients = {server: client}

    slog = data / 'sstable/1_0/slog'
    slog.mkdir(parents=True)
    if sys_slog:
        (slog / 'seq1.T11').write_bytes(b'system tenant state')
    if local_clog:
        clog = data / 'clog/tenant_1'
        clog.mkdir(parents=True)
        (clog / '0').touch()
    if not with_parameter:
        (home / 'etc').mkdir()
        (home / 'etc/observer.config.bin').touch()

    def execute(command):
        result = subprocess.run(command, shell=True, capture_output=True, text=True)
        return SshReturn(result.returncode, result.stdout, result.stderr)

    client.execute_command.side_effect = execute
    assert module.start_pre(ctx) is True
    variables = dict(call.args for call in ctx.set_variable.call_args_list)
    assert variables['need_bootstrap'] is bootstrap
    assert variables['shared_storage_recovery'] is recovery
    assert (' -r ' in variables['clusters_cmd'][server]) is bootstrap
    if not with_parameter:
        assert variables['clusters_cmd'][server].endswith('/bin/observer -p 2881')


def test_start_pre_refuses_bootstrap_when_shared_storage_cannot_be_read():
    module = load('plugins/oceanbase/4.6.0.0/start_pre.py')
    ctx = context(const.COMP_OCEANSEEK)
    cc = ctx.cluster_config
    cc.added_servers = []
    cc.get_server_conf.return_value['mode'] = 'shared_storage'
    cc.get_global_conf.return_value = {'enable_logservice': True}
    client = MagicMock()
    client.execute_command.return_value = SshReturn(1, '', 'permission denied')
    ctx.clients = {cc.servers[0]: client}

    assert module.start_pre(ctx) is False
    ctx.set_variable.assert_not_called()


def test_recovery_connect_returns_ready_session_after_transient_empty_login(monkeypatch):
    module = load('plugins/oceanbase/3.1.0/connect.py')
    ctx = context(const.COMP_OCEANSEEK)
    ctx.cluster_config.get_server_conf.return_value['root_password'] = 'configured'
    ctx.get_variable.side_effect = lambda name: name == 'shared_storage_recovery'
    transient, recovered = MagicMock(), MagicMock()
    transient.fetchone.return_value = False
    recovered.fetchone.return_value = {
        'SVR_IP': ctx.cluster_config.servers[0].ip, 'SVR_PORT': 2882, 'SQL_PORT': 2881,
        'STATUS': 'ACTIVE', 'START_SERVICE_TIME': '2026-11-24 10:00:00', 'STOP_TIME': None,
    }
    factory = MagicMock(side_effect=[OSError('Observer is recovering'), transient, recovered])
    monkeypatch.setattr(module, 'Cursor', factory)
    monkeypatch.setattr(module.time, 'sleep', lambda seconds: None)

    assert module.connect(ctx, retry_times=3, check_shared_storage_recovery=True) is True
    assert [call.kwargs['password'] for call in factory.call_args_list] == ['configured', '', 'configured']
    assert all(call.kwargs['read_timeout'] == 3 for call in factory.call_args_list)
    transient.close.assert_called_once()
    recovered.reset_network_timeouts.assert_called_once()
    ctx.return_true.assert_called_once_with(connect=recovered.db, cursor=recovered,
                                            server=ctx.cluster_config.servers[0])


def test_recovery_connect_times_out_if_a_started_observer_is_inactive(monkeypatch):
    module = load('plugins/oceanbase/3.1.0/connect.py')
    ctx = context(const.COMP_OCEANSEEK)
    cc = ctx.cluster_config
    cc.servers = [cc.servers[0], Server('192.0.2.2')]
    ctx.get_variable.side_effect = lambda name: name == 'shared_storage_recovery'
    elapsed = 0
    cursors = []

    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds

    def new_cursor(ip, **kwargs):
        cursor = MagicMock()
        cursor.fetchone.return_value = {
            'SVR_IP': ip, 'SVR_PORT': 2882, 'SQL_PORT': 2881,
            'STATUS': 'ACTIVE' if ip == cc.servers[0].ip else 'INACTIVE',
            'START_SERVICE_TIME': '2026-11-24 10:00:00', 'STOP_TIME': None,
        }
        cursors.append(cursor)
        return cursor

    monkeypatch.setattr(module, 'Cursor', new_cursor)
    monkeypatch.setattr(module, 'DEFAULT_READINESS_TIMEOUT', 4)
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))

    module.connect(ctx, retry_times=10, check_shared_storage_recovery=True)
    ctx.return_true.assert_not_called()
    ctx.return_false.assert_called_once_with(unverified_connection=True)
    assert elapsed == 4 and len(cursors) == 4
    for cursor in cursors:
        cursor.close.assert_called_once()


WORKFLOWS = [
    ('4.2.1.4', 'start', 'obshell_bootstrap'),
    ('4.2.5.0', 'start', 'obshell_bootstrap'),
    ('4.2.1.4', 'start_check', 'obshell_port_check'),
    ('4.2.5.0', 'start_check', 'obshell_port_check'),
    ('4.2.1.4', 'stop', 'obshell_stop'),
    ('4.2.1.4', 'restart', 'obshell_bootstrap'),
    ('4.2.1.4', 'reload', 'obshell_password_reload'),
    ('4.2.1.4', 'display', 'obshell_dashboard'),
    ('4.2.1.4', 'reinstall', 'obshell_start'),
    ('4.2.1.4', 'obshell_take_over', 'obshell_bootstrap'),
    ('4.2.1.4', 'obshell_port_check', 'obshell_port_check'),
    ('4.2.1.4', 'scale_out', 'obshell_bootstrap'),
    ('4.3.0.0', 'scale_out', 'obshell_bootstrap'),
]


@pytest.mark.parametrize('component,has_obshell', [('oceanbase.ai-ce', True),
                                                  ('oceanseek', True),
                                                  ('oceanbase-ce', True),
                                                  ('oceanbase.ai', False),
                                                  ('oceanbase', False)])
@pytest.mark.parametrize('version,name,expected_plugin', WORKFLOWS)
def test_obshell_lifecycle_is_enabled_only_for_supported_editions(
        component, has_obshell, version, name, expected_plugin):
    ctx = context(component)
    workflow = ComponentWorkflow(name, component)
    module = load('workflows/oceanbase/%s/%s.py' % (version, name))
    getattr(module, name)(ctx, workflow,
                          component_kwargs={'new_clients': {'server': MagicMock()}},
                          repository=SimpleNamespace(name=component, repository_dir='/test'))
    plugins = [p.name for stage in workflow.stages for p in workflow[stage]]
    assert (expected_plugin in plugins) is has_obshell
    if name == 'start' and has_obshell:
        assert plugins.index('bootstrap') < plugins.index('obshell_start') < plugins.index('obshell_bootstrap')
    if name == 'start' and version == '4.2.5.0':
        connect = next(p for p in workflow[const.STAGE_FIRST] if p.name == 'connect')
        assert connect.kwargs['check_shared_storage_recovery'] is (component in const.COMPS_OB_AI)
        assert plugins.index('health_check') < plugins.index('connect') < plugins.index('bootstrap')


@pytest.mark.parametrize('component,logservice', [('oceanbase.ai', 'oblogservice'),
                                                ('oceanbase.ai-ce', 'oblogservice-ce'),
                                                ('oceanseek', 'oblogservice-ce'),
                                                ('oceanbase-ce', 'oblogservice-ce')])
def test_bootstrap_generates_lakehouse_clauses_for_both_ai_editions(component, logservice):
    ctx = context(component)
    cc = ctx.cluster_config
    cc.get_deploy_added_components.return_value = [component]
    cc.get_deploy_changed_components.return_value = []
    cc.be_depends = []
    cc.depends = [logservice]
    cc.get_depend_config.return_value = {'object_store_url': 's3://log-bucket?host=http://minio',
                                        'cluster_id': 42}
    cc.get_global_conf.return_value = {'enable_logservice': True,
                                      'shared_storage_info': 's3://data-bucket?host=http://minio'}
    ctx.get_variable.side_effect = lambda name, default=None: True if name == 'need_bootstrap' else default
    cursor = MagicMock()
    cursor.raise_cursor = cursor
    cursor.db = SimpleNamespace(_read_timeout=None, _write_timeout=None)
    cursor.fetchall.return_value = [{'status': 'active'}]
    ctx.get_return.return_value.get_return.return_value = cursor
    module = load('plugins/oceanbase/4.6.0.0/bootstrap.py')
    assert module.bootstrap(ctx) is True
    sql = next(call.args[0] for call in cursor.execute.call_args_list
               if call.args[0].startswith('alter system bootstrap'))
    assert ('LOGSERVICE_ACCESS_POINT' in sql) is (component in const.COMPS_OB_AI)
    assert ('SHARED_STORAGE_INFO' in sql) is (component in const.COMPS_OB_AI)
    if component in const.COMPS_OB_AI:
        assert 'logservice_cluster_id=42' in sql
        cc.get_depend_config.assert_called_once_with(logservice)


def test_ambiguous_logservice_dependency_is_not_silently_selected():
    module = load('plugins/oceanbase/4.6.0.0/bootstrap.py')
    cc = SimpleNamespace(depends=['oblogservice', 'oblogservice-ce'])
    assert module._build_logservice_access_point(cc, MagicMock()) is False


def test_ce_example_uses_only_canonical_components():
    data = yaml.safe_load((ROOT / 'example/oblogservice/oceanbase-ai-ce-with-oblogservice-ce-example.yaml').read_text())
    assert set(data) == {'oceanbase.ai-ce', 'oblogservice-ce'}
    assert data['oceanbase.ai-ce']['depends'] == ['oblogservice-ce']
    assert data['oceanbase.ai-ce']['global']['enable_logservice'] is True


def test_oceanseek_example_uses_new_rpm_identity():
    data = yaml.safe_load((ROOT / "example/oblogservice/oceanseek-with-oblogservice-ce-example.yaml").read_text())
    assert set(data) == {"oceanseek", "oblogservice-ce"}
    assert data["oceanseek"]["depends"] == ["oblogservice-ce"]
    assert data["oceanseek"]["version"] == "4.6.3.1"
