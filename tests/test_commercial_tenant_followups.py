"""Regression coverage for Dima 2026102100119954372 / 2026102100119954617."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import tool


ROOT = Path(__file__).resolve().parents[1]


def load_plugin(version, name, directory='plugins'):
    spec = importlib.util.spec_from_file_location(
        'followup_' + directory + '_' + name,
        ROOT / directory / 'oceanbase' / version / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def context(mode='availability'):
    ctx = MagicMock()
    ctx.options = SimpleNamespace(sync_mode=mode, net_timeout=None, health_check_time=None,
                                  tenant_name='replica', type='SERVICE')
    ctx.cmds = ['secondary', 'primary', 'source']
    ctx.cluster_config.deploy_name = 'secondary'
    ctx.return_true.return_value = True
    ctx.return_false.return_value = False
    return ctx


def capable_cursor():
    cursor = MagicMock()
    cursor.fetchall.return_value = [{'COLUMN_NAME': 'TENANT_ID'}, {'COLUMN_NAME': 'VALUE'},
                                   {'COLUMN_NAME': 'PROTECTION_MODE'}]
    cursor.fetchone.side_effect = lambda sql, *a, **k: (
        {'TENANT_ROLE': 'PRIMARY'} if 'TENANT_ROLE' in sql else
        {'PROTECTION_MODE': 'MAXIMUM PERFORMANCE'})
    return cursor


@pytest.mark.parametrize('errno', [1193, 1210])
@pytest.mark.parametrize('mode', ['mysql', 'oracle'])
@pytest.mark.parametrize('sensitive', [False, True])
def test_rejected_create_removes_owned_resources_and_allows_same_name_retry(monkeypatch, errno, mode, sensitive):
    module = load_plugin('4.0.0.0', 'create_tenant')
    ctx = context()
    ctx.options = SimpleNamespace(tenant_name='sample', mode=mode, memory_size='2G',
                                  log_disk_size='6G', max_cpu=1, zone_list='zone1',
                                  primary_zone='missing_zone' if errno == 1210 else 'zone1',
                                  variables=('invalid_password_setting=1' if sensitive else 'not_a_real_sys_variable=1'))
    state = {'unit': False, 'pool': False, 'tenant': False, 'reject': True}
    cursor = MagicMock()

    def fetchall(sql, *args, **kwargs):
        if 'DBA_OB_UNIT_CONFIGS' in sql:
            return [{'NAME': 'sample_unit'}] if state['unit'] else []
        if 'group by zone' in sql:
            return [{'zone': 'zone1', 'num': 1}]
        if 'GV$OB_SERVERS' in sql:
            return [dict(CPU_CAPACITY_MAX=16, CPU_ASSIGNED_MAX=0, MEM_CAPACITY=32 << 30,
                         MEM_ASSIGNED=0, DATA_DISK_CAPACITY=100 << 30, DATA_DISK_IN_USE=0,
                         LOG_DISK_CAPACITY=32 << 30, LOG_DISK_ASSIGNED=0)]
        raise AssertionError(sql)

    def fetchone(sql, *args, **kwargs):
        if 'DBA_OB_TENANTS' in sql:
            return {'TENANT_ID': 1002} if state['tenant'] else None
        if 'COUNT(*)' in sql:
            return {'num': int(state['pool'])}
        if 'DBA_OB_RESOURCE_POOLS' in sql:
            return {'TENANT_ID': None} if state['pool'] else None
        if 'count(*)' in sql:
            return {'num': 1}
        raise AssertionError(sql)

    def execute(sql, *args, **kwargs):
        if sql.startswith('create resource unit'):
            assert not state['unit'], 'unit leaked from rejected creation'
            state['unit'] = True
        elif sql.startswith('create resource pool'):
            assert not state['pool'], 'pool leaked from rejected creation'
            state['pool'] = True
        elif sql.startswith('create tenant'):
            if state['reject']:
                raise Exception(errno, 'deterministic server rejection')
            state['tenant'] = True
        elif sql == 'DROP RESOURCE POOL sample_pool':
            assert not state['tenant']
            state['pool'] = False
        elif sql == 'DROP RESOURCE UNIT sample_unit':
            assert not state['pool']
            state['unit'] = False
        else:
            raise AssertionError(sql)
        return True

    cursor.fetchall.side_effect = fetchall
    cursor.fetchone.side_effect = fetchone
    # Exercise the production SQL exception/redaction layer, not a mock that
    # propagates the driver error unchanged.
    monkeypatch.setattr(tool.Cursor, '_connect', lambda self: None)
    sql_cursor = tool.Cursor('127.0.0.1', 2881, stdio=MagicMock())
    sql_cursor.cursor = MagicMock()
    sql_cursor.cursor.execute.side_effect = execute
    cursor.execute.side_effect = sql_cursor.execute
    assert module.create_tenant(ctx, cursor=cursor) is False
    assert not any(state[k] for k in ('unit', 'pool', 'tenant'))
    state['reject'] = False
    ctx.options.variables = ''
    ctx.options.primary_zone = 'zone1'
    assert module.create_tenant(ctx, cursor=cursor) is True
    assert all(state[k] for k in ('unit', 'pool', 'tenant'))


@pytest.mark.parametrize('errno', [1193, 1210])
@pytest.mark.parametrize('tenant,pool', [(False, None), ({'TENANT_ID': 1002}, None),
                                      (None, False), (None, {'TENANT_ID': 1002})])
def test_new_rejection_codes_preserve_unknown_or_assigned_resources(errno, tenant, pool):
    module = load_plugin('4.0.0.0', 'create_tenant')
    cursor = MagicMock()
    cursor.fetchone.side_effect = [tenant, pool]
    module.cleanup_rejected_creation(cursor, 'sample', 'unit', True, ['pool'],
                                     Exception(errno, 'rejected'), MagicMock())
    cursor.execute.assert_not_called()


@pytest.mark.parametrize('errno', [1193, 1210])
def test_new_rejection_codes_preserve_shared_unit(errno):
    module = load_plugin('4.0.0.0', 'create_tenant')
    cursor = MagicMock()
    cursor.fetchone.side_effect = [None, {'TENANT_ID': None}, {'num': 1}]
    cursor.execute.return_value = True
    module.cleanup_rejected_creation(cursor, 'sample', 'unit', True, ['pool'],
                                     Exception(errno, 'rejected'), MagicMock())
    assert [call.args[0] for call in cursor.execute.call_args_list] == ['DROP RESOURCE POOL pool']


@pytest.mark.parametrize('missing_side', ['primary', 'secondary'])
@pytest.mark.parametrize('mode', ['availability', 'protection'])
def test_strong_standby_preflight_checks_both_kernels(missing_side, mode):
    module = load_plugin('4.4.2.1', 'set_tenant_sync_mode_pre')
    ctx = context(mode)
    cursors = {name: capable_cursor() for name in ('primary', 'secondary')}
    cursors[missing_side].fetchall.return_value = []
    assert module.set_tenant_sync_mode_pre(ctx, cursors=cursors) is False
    for cursor in cursors.values():
        cursor.execute.assert_not_called()
    assert 'not supported' in str(ctx.stdio.error.call_args)


def test_async_standby_creation_does_not_require_strong_sync_catalog():
    module = load_plugin('4.4.2.1', 'set_tenant_sync_mode_pre')
    ctx = context('performance')
    cursors = {name: capable_cursor() for name in ('primary', 'secondary')}
    assert module.set_tenant_sync_mode_pre(ctx, cursors=cursors) is True
    for cursor in cursors.values():
        cursor.fetchall.assert_not_called()


def test_capable_strong_sync_preflight_is_read_only():
    module = load_plugin('4.4.2.1', 'set_tenant_sync_mode_pre')
    ctx = context()
    cursors = {name: capable_cursor() for name in ('primary', 'secondary')}
    assert module.set_tenant_sync_mode_pre(ctx, cursors=cursors) is True
    for cursor in cursors.values():
        assert cursor.fetchall.call_count >= 2
        cursor.execute.assert_not_called()


@pytest.mark.parametrize('failure', [False, Exception(2013, 'connection lost'),
                                    Exception(1142, 'access denied')])
def test_capability_query_failure_is_not_reported_as_unsupported(failure):
    cursor = capable_cursor()
    if isinstance(failure, Exception):
        cursor.fetchall.side_effect = failure
    else:
        cursor.fetchall.return_value = failure
    stdio = MagicMock()
    assert tool.check_tenant_sync_mode_support(cursor, 'fixture', stdio) is False
    assert 'Cannot verify' in str(stdio.error.call_args)
    assert 'not supported' not in str(stdio.error.call_args)
    cursor.execute.assert_not_called()


def test_sync_capability_gate_precedes_account_and_resource_creation():
    module = load_plugin('4.4.2.1', 'create_standby_tenant', 'workflows')
    workflow = MagicMock()
    module.create_standby_tenant(context(), workflow)
    steps = [step for call in workflow.add.call_args_list for step in call.args[1:]]
    assert steps.index('set_tenant_sync_mode_pre') < steps.index('create_standby_tenant_pre')
    assert steps.index('set_tenant_sync_mode_pre') < steps.index('create_standby_tenant')


@pytest.mark.parametrize('mode', ['performance', 'availability', 'protection'])
def test_set_sync_mode_rejects_missing_capability_before_any_alter(mode):
    module = load_plugin('4.4.2.1', 'set_sync_mode')
    ctx = context(mode)
    ctx.cmds = ['secondary', 'replica']
    ctx.get_variable.side_effect = lambda name: {'primary_deploy_name': 'primary',
                                               'primary_tenant_name': 'source'}.get(name)
    cursors = {name: capable_cursor() for name in ('primary', 'secondary')}
    cursors['primary'].fetchall.return_value = []
    assert module.set_sync_mode(ctx, cursors=cursors, cluster_configs={}) is False
    for cursor in cursors.values():
        cursor.execute.assert_not_called()
    assert 'not supported' in str(ctx.stdio.error.call_args)


@pytest.mark.parametrize('result', [False, RuntimeError('unexpected failure')])
def test_post_create_failure_explicitly_reports_partial_standby(monkeypatch, result):
    module = load_plugin('4.4.2.1', 'set_tenant_sync_mode')
    inner = MagicMock(return_value=result)
    if isinstance(result, Exception):
        inner.side_effect = result
    monkeypatch.setattr(module, '_set_tenant_sync_mode', inner)
    ctx = context()
    if isinstance(result, Exception):
        with pytest.raises(RuntimeError):
            module.set_tenant_sync_mode(ctx)
    else:
        assert module.set_tenant_sync_mode(ctx) is False
    warning = str(ctx.stdio.warn.call_args)
    assert 'already' in warning and 'secondary' in warning and 'replica' in warning
    assert 'set-sync-mode' in warning


def test_successful_sync_setup_does_not_warn_about_partial_state(monkeypatch):
    module = load_plugin('4.4.2.1', 'set_tenant_sync_mode')
    monkeypatch.setattr(module, '_set_tenant_sync_mode', MagicMock(return_value=True))
    ctx = context()
    assert module.set_tenant_sync_mode(ctx) is True
    ctx.stdio.warn.assert_not_called()


@pytest.mark.parametrize('errno', [1193, 1210, 2013, 4012])
def test_real_cursor_redaction_preserves_only_recovery_errno(monkeypatch, errno):
    monkeypatch.setattr(tool.Cursor, '_connect', lambda self: None)
    stdio = MagicMock()
    cursor = tool.Cursor('127.0.0.1', 2881, stdio=stdio)
    cursor.cursor = MagicMock()
    cursor.cursor.execute.side_effect = Exception(errno, 'private-marker must not appear')
    with pytest.raises(RuntimeError) as caught:
        cursor.execute('CREATE TENANT password_test SET password_history=1', raise_exception=True)
    error = caught.value
    assert error.sql_errno == errno
    assert error.args == ('Sensitive SQL execution failed; details omitted.',)
    assert error.__suppress_context__
    assert 'private-marker' not in str(stdio.mock_calls)
    assert 'password_history' not in str(stdio.mock_calls)
    cleanup_cursor = MagicMock()
    cleanup_cursor.fetchone.side_effect = [None, {'TENANT_ID': None}, {'num': 0}]
    cleanup_cursor.execute.return_value = True
    module = load_plugin('4.0.0.0', 'create_tenant')
    module.cleanup_rejected_creation(cleanup_cursor, 'password_test', 'unit', True, ['pool'], error, stdio)
    assert cleanup_cursor.execute.call_count == (2 if errno in (1193, 1210) else 0)


@pytest.mark.parametrize('name', ['set_tenant_sync_mode', 'set_sync_mode'])
@pytest.mark.parametrize('mode', ['availability', 'protection'])
@pytest.mark.parametrize('fail_at', [None, 'primary_dest', 'standby_dest', 'mode', 'verify'])
def test_real_sync_setup_body_reports_success_or_partial(monkeypatch, name, mode, fail_at):
    module = load_plugin('4.4.2.1', name)
    monkeypatch.setattr(module, '_externalize_service_list', lambda config, service: service)
    monkeypatch.setattr(module.time, 'sleep', lambda seconds: None)
    ctx = context(mode)
    ctx.options.standbyro_password = 'fixture-password'
    if name == 'set_sync_mode':
        ctx.cmds = ['secondary', 'replica']
    ctx.get_variable.side_effect = lambda key: {'primary_deploy_name': 'primary',
                                              'primary_tenant_name': 'source',
                                              'cluster_configs': {}}.get(key)
    expected = 'MAXIMUM ' + mode.upper()
    cursors = {key: capable_cursor() for key in ('primary', 'secondary')}
    writes = []

    def fetchone(sql, *args, **kwargs):
        if 'group_concat' in sql:
            return {'TENANT_ID': 1002, 'ip_list': '192.0.2.1:2881'}
        if 'MAX(schema_version)' in sql:
            return {'max_schema': 10}
        if 'COUNT(*)' in sql:
            return {'cnt': 0}
        if 'SELECT sync_scn' in sql:
            return {'sync_scn': 100}
        if 'PROTECTION_MODE' in sql:
            return {'PROTECTION_MODE': 'MAXIMUM PERFORMANCE' if fail_at == 'verify' else expected}
        raise AssertionError(sql)

    def execute(side, sql, *args, **kwargs):
        step = ('primary_dest' if side == 'primary' else 'standby_dest') if 'SYNC_STANDBY_DEST' in sql else 'mode'
        writes.append(step)
        return step != fail_at

    for side, cursor in cursors.items():
        cursor.fetchone.side_effect = fetchone
        cursor.execute.side_effect = lambda sql, *a, _side=side, **k: execute(_side, sql, *a, **k)
    call = getattr(module, name)
    result = call(ctx, cursors=cursors, cluster_configs={}, standbyro_password='fixture-password')
    assert result is (fail_at is None)
    expected_writes = ['primary_dest', 'standby_dest', 'mode']
    if fail_at in expected_writes:
        expected_writes = expected_writes[:expected_writes.index(fail_at) + 1]
    assert writes == expected_writes
    if name == 'set_tenant_sync_mode':
        assert ctx.stdio.warn.called is (fail_at is not None)


@pytest.mark.parametrize('success', [False, True])
def test_sync_wrapper_uses_real_plugin_return_protocol(monkeypatch, success):
    from _plugin import PluginContext, PluginReturn
    module = load_plugin('4.4.2.1', 'set_tenant_sync_mode')
    ctx = context()
    ctx._return = PluginReturn()
    ctx.return_true.side_effect = lambda: PluginContext.return_true(ctx)
    ctx.return_false.side_effect = lambda: PluginContext.return_false(ctx)
    monkeypatch.setattr(module, '_set_tenant_sync_mode', lambda *args, **kwargs: success)
    assert module.set_tenant_sync_mode(ctx) is None
    assert bool(ctx._return) is success
