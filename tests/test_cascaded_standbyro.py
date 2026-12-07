import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def setup_precheck(monkeypatch):
    path = Path(__file__).resolve().parents[1] / 'plugins/oceanbase/4.2.0.0/create_standby_tenant_pre.py'
    spec = importlib.util.spec_from_file_location('standby_precheck', path)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    state = SimpleNamespace(role='STANDBY', mode='mysql', now=0)

    def sleep(seconds):
        state.now += seconds

    monkeypatch.setattr(plugin, 'time', SimpleNamespace(sleep=sleep, monotonic=lambda: state.now))
    options = SimpleNamespace()
    cfg = MagicMock()
    cfg.name = 'oceanbase-ce'
    cfg.deploy_name = 'upstream'
    cfg.get_component_attr.return_value = {'middle': 'saved-password'}
    dest = SimpleNamespace(name='oceanbase-ce', deploy_name='destination')
    ctx = SimpleNamespace(cmds=['destination', 'upstream', 'middle'], stdio=MagicMock(),
                          options=options, cluster_config=dest, set_variable=MagicMock(),
                          return_true=lambda: True)
    system = MagicMock()

    def metadata(sql, *args, **kwargs):
        if 'from oceanbase.__all_tenant' in sql:
            return {'tenant_id': 1002}
        if 'FROM oceanbase.DBA_OB_TENANTS' in sql:
            assert args == (('middle',),)
            row = {'compatibility_mode': state.mode}
            if 'TENANT_ROLE AS tenant_role' in sql:
                row['tenant_role'] = state.role
            return row
        if 'LS_HISTORY' in sql:
            return None
        if 'BEGIN_LSN' in sql:
            return {'max_begin_lsn': 0}
        if 'dba_ob_resource_pools' in sql:
            return {'max_cpu': 2, 'min_cpu': 2, 'unit_count': 1}
        if 'cdb_ob_access_point' in sql:
            return {'ip_list': '192.0.2.1:2881;192.0.2.2:3881'}
        raise AssertionError(sql)

    system.fetchone.side_effect = metadata
    system.fetchall.return_value = [{'SVR_IP': '192.0.2.1', 'SQL_PORT': 2881},
                                    {'SVR_IP': '192.0.2.2', 'SQL_PORT': 3881}]
    connect = MagicMock()
    monkeypatch.setattr(plugin, 'Cursor', connect, raising=False)

    def run():
        return plugin.create_standby_tenant_pre(ctx, {'upstream': system}, {'upstream': cfg},
                                                ob_repository=SimpleNamespace(version='5.0.1.0'))

    return SimpleNamespace(run=run, system=system, cfg=cfg, ctx=ctx, plugin=plugin, state=state, connect=connect)


@pytest.mark.parametrize('mode,ready_at,explicit', [('mysql', 39, False), ('mysql', 0, True), ('oracle', 0, True)])
def test_cascaded_standby_checks_login_and_grants(setup_precheck, mode, ready_at, explicit):
    case = setup_precheck
    case.state.mode = mode
    password = 'supplied-password' if explicit else 'saved-password'
    if explicit:
        case.ctx.options.standbyro_password = password
    sessions = []
    admin = MagicMock()
    admin.fetchone.side_effect = lambda sql, **kw: None if 'user' in sql.lower() else {'ready': 1}
    admin.execute.return_value = False  # CREATE USER on the read-only upstream fails on the baseline.

    def connect(**kwargs):
        if kwargs['user'] in ('root', 'SYS'):
            return admin
        assert (kwargs['tenant'], kwargs['user'], kwargs['password']) == ('middle', 'standbyro', password)
        assert kwargs['mode'] == mode
        if mode == 'mysql' and 'read_timeout' in kwargs:
            assert 0 < kwargs['connect_timeout'] == kwargs['read_timeout'] == kwargs['write_timeout'] <= 3
        if case.state.now < min(ready_at, 10) or kwargs['ip'] == '192.0.2.1':
            if 'read_timeout' in kwargs:
                raise OSError('simulated handshake failure')
            return None
        assert kwargs['port'] == 3881
        session = MagicMock()
        session.fetchone.return_value = {'count': 0} if case.state.now >= ready_at else False
        sessions.append(session)
        return session

    case.system.new_cursor.side_effect = connect
    case.connect.side_effect = connect
    assert case.run() is True, case.ctx.stdio.error.call_args
    admin.execute.assert_not_called()
    assert case.state.now >= ready_at and (ready_at or case.state.now == 0)
    assert len(sessions) >= (2 if ready_at else 1)
    for session in sessions:
        query = session.fetchone.call_args.args[0]
        schema = 'oceanbase' if mode == 'mysql' else 'SYS'
        assert query == 'SELECT COUNT(*) FROM %s.GV$OB_LOG_STAT WHERE 1=0' % schema
        session.close.assert_called_once()
        session.execute.assert_not_called()
    case.ctx.set_variable.assert_any_call('standbyro_password', password)
    case.cfg.update_component_attr.assert_called_once_with('standbyro_password', {'middle': password}, save=True)


def test_cascaded_standby_unavailable_gives_retry_without_writes(setup_precheck):
    case = setup_precheck
    case.connect.side_effect = OSError('simulated connection failure with saved-password')
    assert not case.run()
    assert 39 <= case.state.now <= 60
    assert case.connect.call_count and all(call.kwargs['user'] == 'standbyro' for call in case.connect.call_args_list)
    case.system.new_cursor.assert_not_called()
    assert 'retry' in case.ctx.stdio.error.call_args.args[0]
    assert 'saved-password' not in str(case.ctx.stdio.mock_calls)
    case.cfg.update_component_attr.assert_not_called()
    case.system.execute.assert_not_called()


@pytest.mark.parametrize('mode', ['mysql', 'oracle'])
def test_unverified_password_or_missing_replication_grant_is_retryable(setup_precheck, mode):
    case = setup_precheck
    case.state.mode = mode
    case.ctx.options.standbyro_password = 'rotated-password'
    session = MagicMock()
    session.fetchone.return_value = False
    factory = case.connect if mode == 'mysql' else case.system.new_cursor
    factory.return_value = session
    assert not case.run()
    assert case.state.now == 0
    assert factory.call_count == session.close.call_count == 2
    assert all(call.kwargs['user'] == 'standbyro' for call in factory.call_args_list)
    assert 'retry' in case.ctx.stdio.error.call_args.args[0]
    case.cfg.update_component_attr.assert_not_called()


def test_probe_budget_stops_before_next_endpoint(setup_precheck):
    case = setup_precheck

    def timeout(**kwargs):
        case.state.now += 60
        raise OSError('timeout')

    case.connect.side_effect = timeout
    assert not case.run()
    case.connect.assert_called_once()
    assert 'retry' in case.ctx.stdio.error.call_args.args[0]


@pytest.mark.parametrize('role', ['STANDBY', 'RESTORE', None])
def test_missing_standby_credentials_or_unknown_role_stops_before_login(setup_precheck, role):
    case = setup_precheck
    case.state.role = role
    case.cfg.get_component_attr.return_value = {'another-tenant': 'other-password'}
    assert not case.run()
    case.system.new_cursor.assert_not_called()
    case.connect.assert_not_called()
    case.cfg.update_component_attr.assert_not_called()
    if role == 'STANDBY':
        assert '--standbyro-password' in case.ctx.stdio.error.call_args.args[0]


def test_primary_still_creates_account_and_grants_access(setup_precheck, monkeypatch):
    case = setup_precheck
    case.state.role = 'PRIMARY'
    case.cfg.get_component_attr.return_value = {}
    statements = []

    def execute(sql, *args, **kwargs):
        statements.append(sql)
        if '__all_user' in sql or 'show databases' in sql:
            return None
        return True

    monkeypatch.setattr(case.plugin, 'exec_sql_in_tenant', execute)
    assert case.run() is True
    assert any(sql.startswith('CREATE USER') for sql in statements)
    assert any(sql.startswith('GRANT SELECT') for sql in statements)
    assert case.state.now == 0
    case.cfg.update_component_attr.assert_called_once()
