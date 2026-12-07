from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import const
import core
import _readiness as readiness
from _deploy import DefaultConfigParser, ComponentInnerConfig, DeployStatus, DeployConfigStatus
from _rpm import Version
from core import ObdHome


def config(name='oceanbase', servers=None, **settings):
    defaults = dict(mysql_port=2881, rpc_port=2882, root_password='test-secret', appname='cluster')
    defaults.update(settings)
    result = DefaultConfigParser.to_cluster_config(name, {
        'version': '4.4.2.3', 'servers': servers or ['192.0.2.1'], 'global': defaults})
    result._inner_config = ComponentInnerConfig(name, {})
    return result


def fixture_deploy(**settings):
    cc = config(**settings)
    return SimpleNamespace(components={cc.name: cc}), [SimpleNamespace(name=cc.name, version=Version('4.4.2.3'))]


def options(**values):
    return SimpleNamespace(**dict({'components': '', 'servers': ''}, **values))


def target():
    return dict(component='oceanbase', ip='192.0.2.1', port=2881, user='root@sys',
                password='test-secret', identity=('192.0.2.1', 2882))


def active(**values):
    return dict(dict(SVR_IP='192.0.2.1', SVR_PORT=2882, SQL_PORT=2881,
                     STATUS='ACTIVE', START_SERVICE_TIME='2026-11-04 12:00:00', STOP_TIME=None), **values)


@pytest.mark.parametrize('changes', [
    {'STATUS': 'INACTIVE'}, {'STATUS': 'DELETING'}, {'STATUS': None},
    {'START_SERVICE_TIME': None}, {'START_SERVICE_TIME': 0}, {'START_SERVICE_TIME': '0'},
    {'STOP_TIME': '2026-11-04 12:00:00'}, {'STOP_TIME': 100},
    {'SVR_IP': '192.0.2.2'}, {'SVR_PORT': 3882}, {'SQL_PORT': 3881},
])
def test_process_and_sys_sql_are_not_enough(monkeypatch, changes):
    cursor = MagicMock()
    cursor.fetchone.side_effect = [{'ready': 1}, active(**changes)]
    factory = MagicMock(return_value=cursor)
    monkeypatch.setattr(readiness, 'Cursor', factory)
    assert not readiness._probe(target(), MagicMock(), 6)
    cursor.close.assert_called_once()
    assert factory.call_args.kwargs['read_timeout'] <= 3
    assert cursor.fetchone.call_args.args == (readiness.SERVER_SQL, ('192.0.2.1', 2882))


@pytest.mark.parametrize('row', [False, None, {}, [], {'STATUS': 'ACTIVE'}])
def test_query_error_missing_rows_and_incomplete_metadata_fail_closed(monkeypatch, row):
    cursor = MagicMock()
    cursor.fetchone.side_effect = [{'ready': 1}, row]
    monkeypatch.setattr(readiness, 'Cursor', lambda **kw: cursor)
    assert not readiness._probe(target(), MagicMock(), 3)
    cursor.close.assert_called_once()


@pytest.mark.parametrize('stop', [None, 0, '0'])
def test_active_service_is_ready(monkeypatch, stop):
    cursor = MagicMock()
    cursor.fetchone.side_effect = [{'ready': 1}, active(STOP_TIME=stop)]
    monkeypatch.setattr(readiness, 'Cursor', lambda **kw: cursor)
    assert readiness._probe(target(), MagicMock(), 3)
    cursor.close.assert_called_once()


def test_authentication_failure_is_redacted(monkeypatch):
    def fail(**kwargs):
        raise RuntimeError('password=test-secret')
    monkeypatch.setattr(readiness, 'Cursor', fail)
    io = MagicMock()
    assert not readiness._probe(target(), io, 3)
    assert 'test-secret' not in str(io.mock_calls)


def test_retry_until_ready_and_recheck_previously_ready_targets(monkeypatch):
    deployment, repos = fixture_deploy(servers=['192.0.2.1', '192.0.2.2'])
    statuses = iter([True, False, False, True, True, True])
    probe = MagicMock(side_effect=lambda *args: next(statuses))
    monkeypatch.setattr(readiness, '_probe', probe)
    monkeypatch.setattr(readiness.time, 'sleep', lambda seconds: None)
    assert readiness.check_cluster_readiness(deployment, repos, options(), MagicMock())
    assert probe.call_count == 6


def test_timeout_is_nonzero_and_does_not_log_password(monkeypatch):
    deployment, repos = fixture_deploy()
    monkeypatch.setattr(readiness.time, 'monotonic', MagicMock(side_effect=[0, 1, 301]))
    monkeypatch.setattr(readiness, '_probe', lambda *args: False)
    io = MagicMock()
    assert not readiness.check_cluster_readiness(deployment, repos, options(), io)
    assert 'test-secret' not in str(io.mock_calls)
    assert '192.0.2.1:2881' in str(io.error.mock_calls)


@pytest.mark.parametrize('token', ['192.0.2.2', 'node2'])
def test_scope_is_exact_and_does_not_mutate_original_servers(token):
    deployment, repos = fixture_deploy(servers=[{'name': 'node1', 'ip': '192.0.2.1'},
                                               {'name': 'node2', 'ip': '192.0.2.2'}])
    cc = deployment.components['oceanbase']
    targets = readiness._targets(deployment, repos, options(servers=token), MagicMock())
    assert [t['ip'] for t in targets] == ['192.0.2.2']
    assert len(cc.original_servers) == len(cc.servers) == 2


def test_invalid_scope_is_not_vacuously_ready():
    deployment, repos = fixture_deploy()
    assert not readiness.check_cluster_readiness(deployment, repos, options(servers='absent'), MagicMock())


def test_non_database_server_selector_remains_valid():
    deployment, repos = fixture_deploy()
    deployment.components['prometheus'] = config('prometheus', servers=['192.0.2.2'])
    repos.append(SimpleNamespace(name='prometheus', version=Version('2.37.1')))
    assert readiness._targets(deployment, repos, options(servers='192.0.2.2'), MagicMock()) == []


def test_old_oceanbase_and_seekdb_do_not_use_v4_catalog(monkeypatch):
    deployment, _ = fixture_deploy()
    repos = [SimpleNamespace(name='oceanbase', version=Version('3.1.0')),
             SimpleNamespace(name='seekdb', version=Version('1.4.0'))]
    factory = MagicMock()
    monkeypatch.setattr(readiness, 'Cursor', factory)
    assert readiness.check_cluster_readiness(deployment, repos, options(), MagicMock())
    factory.assert_not_called()


def test_standalone_uses_database_identity_not_management_ip():
    deployment, repos = fixture_deploy(name=const.COMP_OB_STANDALONE, local_ip='127.0.0.1')
    result = readiness._targets(deployment, repos, options(), MagicMock())
    assert result[0]['ip'] == '192.0.2.1'
    assert result[0]['identity'] == ('127.0.0.1', 2882)


def proxy_fixture(password=None):
    deployment, repos = fixture_deploy()
    proxy = config('obproxy', listen_port=2883, cluster_name='cluster', observer_root_password=password)
    proxy.add_depend('oceanbase', deployment.components['oceanbase'])
    deployment.components['obproxy'] = proxy
    repos.append(SimpleNamespace(name='obproxy', version=Version('4.3.1.20')))
    return deployment, repos


@pytest.fixture
def readiness_clock(monkeypatch):
    class Clock:
        now = 0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    clock = Clock()
    monkeypatch.setattr(readiness, 'time', clock)
    return clock


def test_timeout_during_retry_sleep_reports_only_unready_proxy(monkeypatch, readiness_clock):
    deployment, repos = proxy_fixture()
    probe = MagicMock(side_effect=lambda target, *_: target['component'] == 'oceanbase')
    monkeypatch.setattr(readiness, '_probe', probe)
    io = MagicMock()

    assert not readiness.check_cluster_readiness(deployment, repos, options(), io, timeout=1)
    assert probe.call_count == 2
    io.stop_loading.assert_called_once_with('fail')
    io.error.assert_called_once()
    assert 'obproxy 192.0.2.1:2883' in io.error.call_args.args[0]


@pytest.mark.parametrize('proxy_recovers', [False, True])
def test_timeout_mid_round_preserves_skipped_observer_result(monkeypatch, readiness_clock, proxy_recovers):
    deployment, repos = proxy_fixture()
    repos.reverse()  # Probe the proxy first so its retry can exhaust the budget.

    def probe(target, stdio, remaining):
        if target['component'] == 'oceanbase':
            return True
        if remaining == 1:
            readiness_clock.sleep(remaining)
            return proxy_recovers
        return False

    monkeypatch.setattr(readiness, '_probe', probe)
    io = MagicMock()
    assert not readiness.check_cluster_readiness(deployment, repos, options(), io, timeout=2)
    io.error.assert_called_once()
    message = io.error.call_args.args[0]
    if proxy_recovers:
        assert 'same round' in message
    else:
        assert 'obproxy 192.0.2.1:2883' in message


def test_timeout_before_first_probe_reports_each_unverified_endpoint(monkeypatch):
    deployment, repos = proxy_fixture()
    probe = MagicMock()
    monkeypatch.setattr(readiness, '_probe', probe)
    io = MagicMock()
    assert not readiness.check_cluster_readiness(deployment, repos, options(), io, timeout=0)
    probe.assert_not_called()
    errors = [call.args[0].split(' service readiness')[0] for call in io.error.call_args_list]
    assert errors == ['oceanbase 192.0.2.1:2881', 'obproxy 192.0.2.1:2883']


@pytest.mark.parametrize('password,expected', [(None, 'test-secret'), ('', ''), ('override', 'override')])
def test_proxy_probe_uses_database_credentials_not_management_credentials(password, expected):
    deployment, repos = proxy_fixture(password)
    targets = readiness._targets(deployment, repos, options(components='obproxy'), MagicMock())
    assert len(targets) == 1
    assert targets[0]['user'] == 'root@sys#cluster'
    assert targets[0]['password'] == expected
    assert targets[0]['identity'] is None


def test_external_proxy_without_credentials_is_explicitly_unverified():
    deployment, repos = proxy_fixture()
    deployment.components['obproxy']._depends.clear()
    io = MagicMock()
    assert readiness._targets(deployment, repos, options(components='obproxy'), io) == []
    assert 'unverified' in str(io.warn.call_args)


def test_proxy_probe_executes_real_sql_and_closes_connection(monkeypatch):
    deployment, repos = proxy_fixture()
    job = readiness._targets(deployment, repos, options(components='obproxy'), MagicMock())[0]
    cursor = MagicMock()
    cursor.fetchone.return_value = {'ready': 1}
    monkeypatch.setattr(readiness, 'Cursor', lambda **kw: cursor)
    assert readiness._probe(job, MagicMock(), 3)
    cursor.fetchone.assert_called_once_with('SELECT 1 AS ready', exc_level='verbose')
    cursor.close.assert_called_once()


def lifecycle_fixture(status=DeployStatus.STATUS_RUNNING, **settings):
    cc = config(servers=[{'name': 'node1', 'ip': '192.0.2.1'},
                         {'name': 'node2', 'ip': '192.0.2.2'}])
    deploy_config = SimpleNamespace(components={'oceanbase': cc}, sorted_components=['oceanbase'],
                                    dump=MagicMock(return_value=True), user=SimpleNamespace(username='test'))
    info = SimpleNamespace(status=status, components={'oceanbase': {}}, config_status=DeployConfigStatus.UNCHNAGE)
    deploy = SimpleNamespace(name='readiness-test', deploy_config=deploy_config, deploy_info=info,
                             update_deploy_status=MagicMock(return_value=True),
                             apply_temp_deploy_config=MagicMock(return_value=True))
    repos = [SimpleNamespace(name='oceanbase', version=Version('4.4.2.3'), repository_dir='/test/repository')]
    home = SimpleNamespace(
        options=options(**settings), stdio=MagicMock(), _call_stdio=MagicMock(), enable_encrypt=False,
        home_path='/test/controller', load_local_repositories=MagicMock(return_value=repos),
        search_param_plugin_and_apply=MagicMock(), cluster_status_check=MagicMock(return_value=1),
        get_clients=MagicMock(return_value={}), get_workflows=MagicMock(side_effect=lambda name, *a, **kw: name),
        run_workflow=MagicMock(return_value=True), sort_repositories_by_depends=MagicMock(return_value=repos),
        set_repositories=MagicMock(), install_utils_to_servers=MagicMock(), get_repositories_utils=MagicMock())
    return home, deploy, repos


@pytest.mark.parametrize('already_running', [True, False])
@pytest.mark.parametrize('ready', [True, False])
def test_start_completion_requires_readiness_before_success_or_persistence(monkeypatch, already_running, ready):
    status = DeployStatus.STATUS_RUNNING if already_running else DeployStatus.STATUS_STOPPED
    home, deploy, repos = lifecycle_fixture(status=status)

    def check(*args):
        # No success, display or persistent status is allowed before this gate.
        deploy.update_deploy_status.assert_not_called()
        deploy.deploy_config.dump.assert_not_called()
        assert all(call.args[0] != 'print' for call in home._call_stdio.call_args_list)
        assert not any(call.args[0] == 'display' for call in home.run_workflow.call_args_list)
        return ready

    gate = MagicMock(side_effect=check)
    monkeypatch.setattr(core, 'check_cluster_readiness', gate)
    assert ObdHome._start_cluster(home, deploy, repos) is ready
    gate.assert_called_once_with(deploy.deploy_config, repos, home.options, home.stdio)
    if not ready or already_running:
        deploy.update_deploy_status.assert_not_called()
        deploy.deploy_config.dump.assert_not_called()
    else:
        deploy.update_deploy_status.assert_called_once_with(DeployStatus.STATUS_RUNNING)
        deploy.deploy_config.dump.assert_called_once()
    if not ready:
        assert not any(call.args[0] == 'print' for call in home._call_stdio.call_args_list)
    if already_running:
        home.run_workflow.assert_not_called()
    elif ready:
        assert [call.args[0] for call in home.run_workflow.call_args_list] == ['start_check', 'start', 'display']
    else:
        assert [call.args[0] for call in home.run_workflow.call_args_list] == ['start_check', 'start']


@pytest.mark.parametrize('scoped', [False, True])
@pytest.mark.parametrize('ready', [True, False])
def test_restart_completion_requires_readiness_before_success_or_persistence(monkeypatch, scoped, ready):
    home, deploy, repos = lifecycle_fixture(servers='node2' if scoped else '')

    def check(*args):
        deploy.update_deploy_status.assert_not_called()
        deploy.apply_temp_deploy_config.assert_not_called()
        assert not any(call.args[0] == 'print' for call in home._call_stdio.call_args_list)
        return ready

    gate = MagicMock(side_effect=check)
    monkeypatch.setattr(core, 'check_cluster_readiness', gate)
    assert ObdHome._restart_cluster(home, deploy, repos) is ready
    gate.assert_called_once_with(deploy.deploy_config, repos, home.options, home.stdio)
    assert [call.args[0] for call in home.run_workflow.call_args_list] == ['restart_pre', 'restart']
    if not ready or scoped:
        deploy.update_deploy_status.assert_not_called()
    else:
        deploy.update_deploy_status.assert_called_once_with(DeployStatus.STATUS_RUNNING)
    if not ready:
        assert not any(call.args[0] == 'print' for call in home._call_stdio.call_args_list)


@pytest.mark.parametrize('ready', [True, False])
def test_restart_with_parameter_checks_new_configuration_before_applying_it(monkeypatch, ready):
    home, deploy, repos = lifecycle_fixture(with_parameter=True)
    deploy.deploy_info.config_status = DeployConfigStatus.NEED_RESTART
    new_observer = config(root_password='new-test-secret')
    deploy.temp_deploy_config = SimpleNamespace(components={'oceanbase': new_observer},
                                              user=SimpleNamespace(username='test'))

    def check(deploy_config, *args):
        assert deploy_config is deploy.temp_deploy_config
        deploy.apply_temp_deploy_config.assert_not_called()
        deploy.update_deploy_status.assert_not_called()
        return ready

    gate = MagicMock(side_effect=check)
    monkeypatch.setattr(core, 'check_cluster_readiness', gate)
    assert ObdHome._restart_cluster(home, deploy, repos) is ready
    gate.assert_called_once_with(deploy.temp_deploy_config, repos, home.options, home.stdio)
    if ready:
        deploy.apply_temp_deploy_config.assert_called_once()
        deploy.update_deploy_status.assert_called_once_with(DeployStatus.STATUS_RUNNING)
    else:
        deploy.apply_temp_deploy_config.assert_not_called()
        deploy.update_deploy_status.assert_not_called()
