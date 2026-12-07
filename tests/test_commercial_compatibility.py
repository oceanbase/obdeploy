import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core import _resolve_obproxy_root_password
from tool import resolve_tenant_zones, validate_time_zone_offset
from _rpm import Version

ROOT = Path(__file__).resolve().parents[1]


def plugin(version, name):
    spec = importlib.util.spec_from_file_location('commercial_' + version.replace('.', '_') + '_' + name,
        ROOT / 'plugins/oceanbase' / version / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def context():
    ctx = MagicMock()
    ctx.return_true.return_value = True
    ctx.return_false.return_value = False
    ctx.values = {}
    ctx.get_variable.side_effect = lambda key, default=None: ctx.values.get(key, default)
    ctx.set_variable.side_effect = lambda key, value: ctx.values.update({key: value})
    return ctx


@pytest.mark.parametrize('old,new,dependent,expected', [
    ('old', 'old', None, 'old'),
    ('old', 'old', '', ''),
    ('old', 'new', None, 'new'),
    ('old', 'new', 'old', 'new'),
    ('old', 'new', 'different', 'new'),
    ('old', 'old', 'different', 'different'),
    ('', '', None, ''),
])
def test_dependent_password_inheritance(old, new, dependent, expected):
    assert _resolve_obproxy_root_password(old, new, dependent) == expected


@pytest.mark.parametrize('zones,expected,count', [
    ('zone1', ['zone1'], 2),
    ('zone1; zone2', ['zone1', 'zone2'], 1),
    (['zone1'], ['zone1'], 2),
    (None, ['zone1', 'zone2', 'zone3'], 1),
])
def test_unit_count_uses_only_selected_zones(zones, expected, count):
    assert resolve_tenant_zones({'zone1': 2, 'zone2': 1, 'zone3': 1}, zones) == (expected, count)


@pytest.mark.parametrize('counts,zones', [({}, None), ({'zone1': 2}, 'absent'), ({'zone1': 2}, ',;')])
def test_invalid_zones_rejected(counts, zones):
    with pytest.raises(ValueError):
        resolve_tenant_zones(counts, zones)


@pytest.mark.parametrize('zone', ['Asia/Shanghai', None, ''])
def test_named_time_zone_not_validated_against_sys_module_data(zone):
    cursor = MagicMock()
    assert validate_time_zone_offset(cursor, zone)
    cursor.execute.assert_not_called()


@pytest.mark.parametrize('valid', [True, False])
def test_offset_validation_restores_sys_session(valid):
    cursor = MagicMock()
    cursor.fetchone.return_value = {'time_zone': '+08:00'}
    cursor.execute.side_effect = [valid, True]
    assert validate_time_zone_offset(cursor, '+05:30') is valid
    assert cursor.execute.call_args_list[-1].args == ('SET SESSION time_zone=%s', ['+08:00'])


@pytest.mark.parametrize('mode', ['mysql', 'oracle'])
def test_invalid_charset_creates_no_resource_unit_or_pool(mode):
    module = plugin('4.0.0.0', 'create_tenant')
    ctx = context()
    ctx.options = SimpleNamespace(tenant_name='sample', mode=mode, charset='bad_charset')
    cursor = MagicMock()
    cursor.fetchone.return_value = None
    cursor.fetchall.side_effect = [[], [{'Charset': 'utf8mb4'}]]
    assert module.create_tenant(ctx, cursor=cursor) is False
    cursor.execute.assert_not_called()


@pytest.mark.parametrize('charset,collate,expected', [
    ('UTF8MB4', '', True),
    ('utf8', '', True),
    ('UTF8', 'utf8mb4_bin', True),
    ('utf8mb3', 'utf8mb4_bin', True),
    ('utf8', 'latin1_bin', False),
    ('not_a_charset', '', False),
    ('utf8mb4', 'utf8mb4_bin', True),
    ('utf8mb4', 'latin1_bin', False),
    ('', 'not_a_collation', False),
])
def test_charset_and_collation_validation(charset, collate, expected):
    module = plugin('4.0.0.0', 'create_tenant')
    cursor = MagicMock()
    cursor.fetchall.side_effect = lambda sql: ([{'Charset': 'utf8mb4'}, {'Charset': 'latin1'}]
        if sql == 'SHOW CHARACTER SET' else [{'Collation': 'utf8mb4_bin', 'Charset': 'utf8mb4'},
                                             {'Collation': 'latin1_bin', 'Charset': 'latin1'}])
    assert module.validate_charset(cursor, charset, collate, 'mysql', MagicMock()) is expected


@pytest.mark.parametrize('mode', ['mysql', 'oracle'])
@pytest.mark.parametrize('version', ['4.6.0.1', '4.2.0.0'])
def test_timezone_applied_in_both_import_paths(mode, version, monkeypatch):
    module = plugin('4.0.0.0', 'import_time_zone')
    ctx = context()
    server = MagicMock(ip='192.0.2.1')
    ctx.cluster_config.name = 'oceanbase'
    ctx.cluster_config.servers = [server]
    ctx.cluster_config.get_global_conf.return_value = {}
    ctx.clients = {server: MagicMock()}
    ctx.options = SimpleNamespace(tenant_name='sample', mode=mode, time_zone='+05:30')
    ctx.repositories = [SimpleNamespace(name='oceanbase', version=Version(version), repository_dir='/repo')]
    statements = []
    def execute(**kwargs):
        statements.append(kwargs)
        module.tenant_cursor = SimpleNamespace(ip='192.0.2.1', port=2881, user='user', password='')
        return True
    monkeypatch.setattr(module, 'exec_sql_in_tenant', execute)
    monkeypatch.setattr(module, 'Exector', MagicMock())
    assert module.import_time_zone(ctx, config_encrypted=False, cursor=MagicMock()) is True
    setting = [entry for entry in statements if entry['sql'].startswith('SET GLOBAL time_zone')]
    assert len(setting) == 1
    assert setting[0]['args'] == ['+05:30']
    assert setting[0]['sql'] == ('SET GLOBAL time_zone=:1' if mode == 'oracle' else 'SET GLOBAL time_zone=%s')


@pytest.mark.parametrize('mode', ['mysql', 'oracle'])
@pytest.mark.parametrize('setting_succeeds', [True, False])
def test_legacy_named_timezone_is_set_after_import(mode, setting_succeeds, monkeypatch):
    module = plugin('4.0.0.0', 'import_time_zone')
    ctx = context()
    server = MagicMock(ip='192.0.2.1')
    ctx.cluster_config.name = 'oceanbase'
    ctx.cluster_config.servers = [server]
    ctx.cluster_config.get_global_conf.return_value = {}
    ctx.clients = {server: MagicMock()}
    ctx.options = SimpleNamespace(tenant_name='sample', mode=mode, time_zone='Asia/Shanghai')
    ctx.repositories = [SimpleNamespace(name='oceanbase', version=Version('4.2.0.0'), repository_dir='/repo')]
    events = []
    def execute(**kwargs):
        module.tenant_cursor = SimpleNamespace(ip='192.0.2.1', port=2881, user='user', password='')
        if kwargs['sql'].startswith('SET GLOBAL time_zone'):
            events.append('set')
            assert kwargs['args'] == ['Asia/Shanghai']
            return 'import_time_zone_info.py' in events and setting_succeeds
        assert kwargs['sql'] == ('select 1 from DUAL' if mode == 'oracle' else 'select 1')
        events.append('connect')
        return True
    loader = MagicMock()
    loader.exec_script.side_effect = lambda script, *a, **kw: events.append(script) or True
    monkeypatch.setattr(module, 'exec_sql_in_tenant', execute)
    monkeypatch.setattr(module, 'Exector', MagicMock(return_value=loader))
    assert module.import_time_zone(ctx, config_encrypted=False, cursor=MagicMock()) is setting_succeeds
    assert events.index('import_time_zone_info.py') < events.index('set')
    assert events.index('connect') < events.index('import_time_zone_info.py')


@pytest.mark.parametrize('failures', [1, 5, 10])
def test_named_timezone_retries_only_until_mysql_cache_is_ready(failures, monkeypatch):
    import pymysql
    module = plugin('4.0.0.0', 'import_time_zone')
    result = object()
    execute = MagicMock(side_effect=[pymysql.err.OperationalError(1298, 'Unknown time zone')] * failures + [result])
    sleeper = MagicMock()
    monkeypatch.setattr(module, 'exec_sql_in_tenant', execute)
    monkeypatch.setattr(module.time, 'sleep', sleeper)
    stdio = MagicMock()
    assert module.set_tenant_time_zone(MagicMock(), 'sample', 'mysql', 'Asia/Shanghai', stdio=stdio) is result
    assert execute.call_count == failures + 1
    assert sleeper.call_count == failures
    assert all(call.args == (1,) for call in sleeper.call_args_list)
    for call in execute.call_args_list:
        assert call.kwargs['sql'] == 'SET GLOBAL time_zone=%s'
        assert call.kwargs['args'] == ['Asia/Shanghai']
        assert call.kwargs['raise_exception'] is True
        assert call.kwargs['stdio'] is stdio


def test_invalid_named_timezone_eventually_fails_without_infinite_retries(monkeypatch):
    import pymysql
    module = plugin('4.0.0.0', 'import_time_zone')
    execute = MagicMock(side_effect=pymysql.err.OperationalError(1298, 'Unknown time zone'))
    sleeper = MagicMock()
    monkeypatch.setattr(module, 'exec_sql_in_tenant', execute)
    monkeypatch.setattr(module.time, 'sleep', sleeper)
    assert module.set_tenant_time_zone(MagicMock(), 'sample', 'mysql', 'Invalid/Zone', stdio=MagicMock()) is False
    assert execute.call_count == 11
    assert sleeper.call_count == 10


@pytest.mark.parametrize('mode,zone,errno', [
    ('mysql', 'Asia/Shanghai', 1045),
    ('mysql', 'Asia/Shanghai', 2013),
    ('mysql', '+99:99', 1298),
    ('oracle', 'Asia/Shanghai', 1298),
])
def test_timezone_does_not_retry_auth_transport_offset_or_unconfirmed_oracle_errors(mode, zone, errno, monkeypatch):
    import pymysql
    module = plugin('4.0.0.0', 'import_time_zone')
    execute = MagicMock(side_effect=pymysql.err.OperationalError(errno, 'Failure'))
    sleeper = MagicMock()
    monkeypatch.setattr(module, 'exec_sql_in_tenant', execute)
    monkeypatch.setattr(module.time, 'sleep', sleeper)
    assert module.set_tenant_time_zone(MagicMock(), 'sample', mode, zone, stdio=MagicMock()) is False
    execute.assert_called_once()
    sleeper.assert_not_called()


@pytest.mark.parametrize('code', [1882, 1298])
def test_oracle_native_timezone_error_structure_retries_until_ready(code, monkeypatch):
    import sys
    module = plugin('4.0.0.0', 'import_time_zone')
    class DatabaseError(Exception):
        pass
    monkeypatch.setitem(sys.modules, 'cx_Oracle', SimpleNamespace(DatabaseError=DatabaseError))
    failure = DatabaseError(SimpleNamespace(code=code, message='Unknown timezone region'))
    result = object()
    execute = MagicMock(side_effect=[failure, failure, result])
    sleeper = MagicMock()
    monkeypatch.setattr(module, 'exec_sql_in_tenant', execute)
    monkeypatch.setattr(module.time, 'sleep', sleeper)
    assert module.set_tenant_time_zone(MagicMock(), 'sample', 'oracle', 'Asia/Shanghai', stdio=MagicMock()) is result
    assert execute.call_count == 3
    assert sleeper.call_count == 2
    assert execute.call_args.kwargs['sql'] == 'SET GLOBAL time_zone=:1'
    assert execute.call_args.kwargs['args'] == ['Asia/Shanghai']


@pytest.mark.parametrize('code', [1882, 1298])
def test_oracle_unknown_timezone_failure_is_bounded(code, monkeypatch):
    import sys
    module = plugin('4.0.0.0', 'import_time_zone')
    class DatabaseError(Exception):
        pass
    monkeypatch.setitem(sys.modules, 'cx_Oracle', SimpleNamespace(DatabaseError=DatabaseError))
    execute = MagicMock(side_effect=DatabaseError(SimpleNamespace(code=code)))
    sleeper = MagicMock()
    monkeypatch.setattr(module, 'exec_sql_in_tenant', execute)
    monkeypatch.setattr(module.time, 'sleep', sleeper)
    assert module.set_tenant_time_zone(MagicMock(), 'sample', 'oracle', 'Invalid/Zone', stdio=MagicMock()) is False
    assert execute.call_count == 11
    assert sleeper.call_count == 10


@pytest.mark.parametrize('code,native,zone', [
    (602, True, 'Asia/Shanghai'),
    (1017, True, 'Asia/Shanghai'),
    (3113, True, 'Asia/Shanghai'),
    (1882, False, 'Asia/Shanghai'),
    (1298, False, 'Asia/Shanghai'),
    (1882, True, '+99:99'),
])
def test_oracle_timezone_does_not_retry_unrelated_errors_or_offsets(code, native, zone, monkeypatch):
    import sys
    module = plugin('4.0.0.0', 'import_time_zone')
    class DatabaseError(Exception):
        pass
    monkeypatch.setitem(sys.modules, 'cx_Oracle', SimpleNamespace(DatabaseError=DatabaseError))
    error_type = DatabaseError if native else RuntimeError
    execute = MagicMock(side_effect=error_type(SimpleNamespace(code=code)))
    sleeper = MagicMock()
    monkeypatch.setattr(module, 'exec_sql_in_tenant', execute)
    monkeypatch.setattr(module.time, 'sleep', sleeper)
    assert module.set_tenant_time_zone(MagicMock(), 'sample', 'oracle', zone, stdio=MagicMock()) is False
    execute.assert_called_once()
    sleeper.assert_not_called()


def test_mysql_timezone_path_never_imports_oracle_driver(monkeypatch):
    import builtins
    import pymysql
    module = plugin('4.0.0.0', 'import_time_zone')
    original_import = builtins.__import__
    def import_without_oracle(name, *args, **kwargs):
        assert name != 'cx_Oracle'
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', import_without_oracle)
    monkeypatch.setattr(module, 'exec_sql_in_tenant', MagicMock(side_effect=[pymysql.err.OperationalError(1298, 'Unknown timezone'), True]))
    monkeypatch.setattr(module.time, 'sleep', lambda seconds: None)
    assert module.set_tenant_time_zone(MagicMock(), 'sample', 'mysql', 'Asia/Shanghai', stdio=MagicMock()) is True


def test_timezone_helper_preserves_exception_and_stdio_through_connection_retry(monkeypatch):
    import pymysql
    module = plugin('4.0.0.0', 'import_time_zone')
    system, tenant, stdio = MagicMock(), MagicMock(), MagicMock()
    system.fetchall.return_value = [{'SVR_IP': '192.0.2.1', 'SQL_PORT': 2881}]
    system.new_cursor.side_effect = [None, tenant]
    tenant.execute.side_effect = pymysql.err.OperationalError(1298, 'Unknown time zone')
    monkeypatch.setattr(module.time, 'sleep', lambda seconds: None)
    with pytest.raises(pymysql.err.OperationalError):
        module.exec_sql_in_tenant('SET GLOBAL time_zone=%s', system, 'sample', 'mysql',
            args=['Asia/Shanghai'], retries=1, stdio=stdio, raise_exception=True)
    assert tenant.execute.call_args.kwargs['raise_exception'] is True
    assert tenant.execute.call_args.kwargs['stdio'] is stdio


class Cluster:
    name = 'oceanbase'
    added_servers = []
    def __init__(self, server, extra):
        self.servers = self.original_servers = [server]
        self.explicit = dict(mysql_port=2881, rpc_port=2882, zone='zone1', home_path='/fixture/observer', data_dir='/fixture/data', **extra)
    def get_server_conf(self, server):
        return dict(self.explicit)
    def get_server_conf_with_default(self, server):
        return dict({'stack_size': '1M', 'syslog_level': 'INFO'}, **self.explicit)
    def get_global_conf(self):
        return {}
    def get_global_conf_with_default(self):
        return {'scenario': 'htap'}
    def get_temp_conf_item(self, key):
        return SimpleNamespace(need_restart=False, need_redeploy=False, modify_limit=lambda old, new: None)
    def update_global_conf(self, *args):
        pass


@pytest.mark.parametrize('version', ['3.1.0', '4.0.0.0', '4.2.0.0', '4.2.5.0', '4.6.0.0'])
def test_new_explicit_default_is_passed_to_observer_on_restart(version):
    module = plugin(version, 'start_pre')
    server = MagicMock(ip='192.0.2.1')
    old, new = Cluster(server, {}), Cluster(server, {'stack_size': '1M'})
    ctx = context()
    ctx.cluster_config = old
    ctx.options = SimpleNamespace(with_parameter=True)
    ctx.repositories = []
    client = MagicMock()
    client.execute_command.return_value.stdout = ''
    ctx.clients = {server: client}
    assert module.start_pre(ctx, new_cluster_config=new) is True
    assert "stack_size='1M'" in ctx.values['clusters_cmd'][server]


@pytest.mark.parametrize('version', ['3.1.0', '4.0.0.0', '4.2.0.0', '4.2.5.0', '4.6.0.0'])
@pytest.mark.parametrize('key,old_value,expected', [
    ('stack_size', '2M', "stack_size='1M'"),
    ('syslog_level', 'WARN', "-l 'INFO'"),
])
def test_removed_override_renders_effective_default_without_changing_explicit_config(version, key, old_value, expected):
    module = plugin(version, 'start_pre')
    server = MagicMock(ip='192.0.2.1')
    old, new = Cluster(server, {key: old_value}), Cluster(server, {})
    original = dict(new.explicit)
    ctx = context()
    ctx.cluster_config = old
    ctx.options = SimpleNamespace(with_parameter=True)
    ctx.repositories = []
    client = MagicMock()
    client.execute_command.return_value.stdout = ''
    ctx.clients = {server: client}
    assert module.start_pre(ctx, new_cluster_config=new) is True
    assert expected in ctx.values['clusters_cmd'][server]
    assert new.explicit == original


@pytest.mark.parametrize('version', ['3.1.0', '4.0.0.0', '4.2.0.0', '4.2.5.0', '4.6.0.0'])
def test_start_options_use_parameter_values_and_preserve_explicit_config(version):
    module = plugin(version, 'start_pre')
    explicit = {'mysql_port': 2881, 'stack_size': '2M'}
    parameters = {'mysql_port': 3306, 'stack_size': '1M', 'syslog_level': 'INFO'}
    command = []
    module.construct_opts(explicit, parameters, '', '', command, False)
    assert "stack_size='1M'" in ' '.join(command)
    assert "-l 'INFO'" in ' '.join(command)
    assert '-p 2881' in ' '.join(command)
    assert explicit == {'mysql_port': 2881, 'stack_size': '2M'}


@pytest.mark.parametrize('explicit,should_set', [(True, True), (False, False)])
def test_reload_distinguishes_explicit_default_from_omission(explicit, should_set):
    module = plugin('3.1.0', 'reload')
    server = MagicMock(ip='192.0.2.1')
    old, new = Cluster(server, {}), Cluster(server, {'syslog_level': 'INFO'} if explicit else {})
    ctx = context()
    ctx.cluster_config = old
    cursor = MagicMock()
    cursor.usable_cursor = cursor.raise_cursor = cursor
    ctx.get_return.return_value.get_return.return_value = cursor
    assert module.reload(ctx, new_cluster_config=new) is True
    updates = [call for call in cursor.execute.call_args_list if call.args[0] == 'alter system set syslog_level = %s']
    assert bool(updates) is should_set
    if should_set:
        assert updates[0].args[1] == ['INFO']


@pytest.mark.parametrize('locality,full,logonly', [
    ('F@zone1,F@zone2,L@zone3', ['zone1', 'zone2'], ['zone3']),
    (' FULL{1} @ zone1, L{1}@zone2,F{1}@zone3 ', ['zone1', 'zone3'], ['zone2']),
    ('', ['zone1', 'zone2'], ['zone3']),
])
def test_logonly_pool_placement(locality, full, logonly):
    module = plugin('4.0.0.0', 'create_tenant')
    assert module.logonly_pool_zones(['zone3', 'zone1', 'zone2'], locality, 1, 3) == (full, logonly)


@pytest.mark.parametrize('locality,logonly,replicas', [
    ('F@zone1,F@zone2,L@missing', 1, 3),
    ('F{2}@zone1,L@zone2', 1, 3),
    ('F@zone1,F@zone2,L@zone3', 2, 3),
    ('', 3, 3), ('', -1, 3), ('', 1, 2),
])
def test_invalid_logonly_placement_rejected(locality, logonly, replicas):
    module = plugin('4.0.0.0', 'create_tenant')
    with pytest.raises(ValueError):
        module.logonly_pool_zones(['zone1', 'zone2', 'zone3'], locality, logonly, replicas)


@pytest.mark.parametrize('mode', ['mysql', 'oracle'])
@pytest.mark.parametrize('logonly', [0, 1])
@pytest.mark.parametrize('explicit_locality', [False, True])
@pytest.mark.parametrize('variables', [' ', "ob_tcp_invited_nodes='%'"])
def test_create_tenant_builds_typed_pools_only_for_logonly(mode, logonly, explicit_locality, variables):
    module = plugin('4.0.0.0', 'create_tenant')
    ctx = context()
    ctx.options = SimpleNamespace(tenant_name='sample', mode=mode, memory_size='2G', log_disk_size='2G',
        max_cpu=1, max_iops=10000, min_iops=1024, iops_weight=1, unit_num=1,
        logonly_replica_num=logonly, replica_num=3, locality='F@zone1,L@zone2,F@zone3' if logonly and explicit_locality else '', variables=variables)
    cursor = MagicMock()
    cursor.fetchone.side_effect = lambda sql, *args, **kw: {'num': 3} if 'count(*)' in sql else None
    resource = dict(CPU_CAPACITY_MAX=16, CPU_ASSIGNED_MAX=0, MEM_CAPACITY=32 << 30, MEM_ASSIGNED=0,
        DATA_DISK_CAPACITY=100 << 30, DATA_DISK_IN_USE=0, LOG_DISK_CAPACITY=32 << 30, LOG_DISK_ASSIGNED=0)
    def fetch(sql, *args, **kwargs):
        if 'DBA_OB_UNIT_CONFIGS' in sql: return []
        if 'group by zone' in sql: return [{'zone': z, 'num': 1} for z in ['zone3', 'zone1', 'zone2']]
        if 'GV$OB_SERVERS' in sql: return [resource]
        raise AssertionError(sql)
    cursor.fetchall.side_effect = fetch
    cursor.execute.return_value = True
    assert module.create_tenant(ctx, cursor=cursor) is True
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    pools = [sql for sql in statements if sql.startswith('create resource pool')]
    assert len(pools) == (2 if logonly else 1)
    tenant = next(sql for sql in statements if sql.startswith('create tenant'))
    assert " set " in tenant
    if logonly and not explicit_locality:
        assert ", locality = 'F@zone1,F@zone2,L@zone3' set " in tenant
    if not variables.strip():
        assert " set ob_compatibility_mode = " in tenant
    if logonly:
        full_zones="('zone1','zone3')" if explicit_locality else "('zone1','zone2')"
        logonly_zones="('zone2')" if explicit_locality else "('zone3')"
        assert "replica_type='FULL'" in pools[0] and full_zones in pools[0]
        assert "replica_type='LOGONLY'" in pools[1] and logonly_zones in pools[1]
        if explicit_locality:
            assert ", locality = 'F@zone1,L@zone2,F@zone3' set " in tenant
        tenant = next(sql for sql in statements if sql.startswith('create tenant'))
        assert "resource_pool_list=('sample_pool','sample_logonly_pool')" in tenant
    else:
        assert 'replica_type' not in pools[0]


@pytest.mark.parametrize('errno', [2003, 2013, 4012])
def test_creation_timeout_never_triggers_destructive_cleanup(errno):
    module = plugin('4.0.0.0', 'create_tenant')
    cursor = MagicMock()
    module.cleanup_rejected_creation(cursor, 'sample', 'unit', True, ['pool'], Exception(errno, 'timeout'), MagicMock())
    cursor.execute.assert_not_called()
    cursor.fetchone.assert_not_called()


def test_rejected_creation_cleans_only_new_unassigned_pools():
    module = plugin('4.0.0.0', 'create_tenant')
    cursor = MagicMock()
    def fetch(sql, *args, **kw):
        if 'DBA_OB_TENANTS' in sql: return None
        if 'COUNT(*)' in sql: return {'num': 0}
        return {'TENANT_ID': None}
    cursor.fetchone.side_effect = fetch
    cursor.execute.return_value = True
    module.cleanup_rejected_creation(cursor, 'sample', 'unit', True, ['full', 'log'], Exception(4179, 'replica mismatch'), MagicMock())
    assert [call.args[0] for call in cursor.execute.call_args_list] == [
        'DROP RESOURCE POOL log', 'DROP RESOURCE POOL full', 'DROP RESOURCE UNIT unit']


@pytest.mark.parametrize('tenant,pool', [(False, None), ({'TENANT_ID': 42}, None), (None, {'TENANT_ID': 42}), (None, False)])
def test_uncertain_or_assigned_resources_preserved(tenant, pool):
    module = plugin('4.0.0.0', 'create_tenant')
    cursor = MagicMock()
    cursor.fetchone.side_effect = [tenant, pool]
    module.cleanup_rejected_creation(cursor, 'sample', 'unit', True, ['new_pool'], Exception(4179, 'mismatch'), MagicMock())
    cursor.execute.assert_not_called()


def test_existing_pool_collision_does_not_delete_existing_pool():
    module = plugin('4.0.0.0', 'create_tenant')
    cursor = MagicMock()
    cursor.fetchone.side_effect = [None, {'num': 0}]
    module.cleanup_rejected_creation(cursor, 'sample', 'new_unit', True, [], Exception(4651, 'exists'), MagicMock())
    assert [call.args[0] for call in cursor.execute.call_args_list] == ['DROP RESOURCE UNIT new_unit']


@pytest.mark.parametrize('shared', [False, True])
def test_drop_tenant_removes_all_its_pools_and_preserves_shared_unit(shared):
    module = plugin('4.0.0.0', 'drop_tenant')
    ctx = context()
    ctx.cluster_config.deploy_name = 'fixture'
    ctx.options = SimpleNamespace(tenant_name='sample')
    cursor = MagicMock()
    cursor.fetchall.return_value = [{'NAME': 'full_pool', 'UNIT_CONFIG_ID': 7}, {'NAME': 'log_pool', 'UNIT_CONFIG_ID': 7}]
    def fetch(sql, *args, **kw):
        if 'DBA_OB_TENANTS' in sql: return {'TENANT_ID': 42}
        if 'COUNT(*)' in sql: return {'num': int(shared)}
        return {'NAME': 'unit'}
    cursor.fetchone.side_effect = fetch
    cursor.execute.return_value = True
    assert module.drop_tenant(ctx, cursors={'fixture': cursor}) is True
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert statements[:3] == ['drop tenant sample FORCE', 'drop resource pool full_pool', 'drop resource pool log_pool']
    assert statements.count('drop resource unit unit') == (0 if shared else 1)


def test_drop_failure_has_message_without_error_handler_typeerror():
    module = plugin('4.0.0.0', 'drop_tenant')
    ctx = context()
    ctx.cluster_config.deploy_name = 'fixture'
    ctx.options = SimpleNamespace(tenant_name='sample')
    cursor = MagicMock()
    cursor.fetchone.return_value = {'TENANT_ID': 42}
    cursor.fetchall.return_value = [{'NAME': 'pool', 'UNIT_CONFIG_ID': 7}]
    cursor.execute.return_value = False
    module.drop_tenant(ctx, cursors={'fixture': cursor})
    assert ctx.stdio.error.call_args.args[0]


def test_mysql_handshake_timeout_with_real_accepting_socket():
    import socket, threading, time, pymysql
    from tool import Cursor
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    finished = threading.Event()
    def accept():
        peer, _ = listener.accept()
        with peer: finished.wait(2)
    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    start = time.monotonic()
    try:
        with pytest.raises(pymysql.err.OperationalError) as error:
            Cursor('127.0.0.1', listener.getsockname()[1], stdio=MagicMock(),
                   connect_timeout=1, read_timeout=0.2, write_timeout=0.2)
        assert error.value.args[0] == 2013
        assert time.monotonic() - start < 1.5
    finally:
        finished.set(); thread.join(2); listener.close()


def test_probe_timeouts_do_not_limit_subsequent_lifecycle_sql(monkeypatch):
    import tool
    database = MagicMock()
    connect = MagicMock(return_value=database)
    monkeypatch.setattr(tool.mysql, 'connect', connect)
    cursor = tool.Cursor('192.0.2.1', 2881, stdio=MagicMock(), connect_timeout=5, read_timeout=5, write_timeout=5)
    assert connect.call_args.kwargs['read_timeout'] == 5
    cursor.reset_network_timeouts()
    assert cursor._network_timeouts == {}
    assert database._read_timeout is None and database._write_timeout is None


@pytest.mark.parametrize('errno,unverified', [(2013, True), (1045, True), (2003, False)])
def test_health_connection_failure_classification(errno, unverified, monkeypatch):
    import pymysql
    module = plugin('3.1.0', 'connect')
    ctx = context()
    server = MagicMock(ip='192.0.2.1')
    ctx.cluster_config = Cluster(server, {})
    monkeypatch.setattr(module, 'Cursor', MagicMock(side_effect=pymysql.err.OperationalError(errno, 'test error')))
    monkeypatch.setattr(module.time, 'sleep', lambda seconds: None)
    module.connect(ctx, retry_times=1, connection_timeouts={'connect_timeout': 5, 'read_timeout': 5, 'write_timeout': 5})
    assert ctx.return_false.call_args.kwargs['unverified_connection'] is unverified


def test_failover_stops_on_unverified_database_health():
    from _plugin import PluginReturn
    module = plugin('4.2.0.0', 'get_deployment_connections')
    ctx = context()
    server = MagicMock(ip='192.0.2.1')
    primary, standby = Cluster(server, {}), Cluster(server, {})
    primary.deploy_name, standby.deploy_name = 'primary', 'standby'
    ctx.cluster_config = standby
    ctx.cmds = ['standby', 'sample']
    connect = MagicMock(return_value=PluginReturn(False, unverified_connection=True))
    manager = MagicMock()
    manager.get_best_py_script_plugin.return_value = connect
    result = module.get_deployment_connections(ctx, relation_deploy_names=['primary'],
        cluster_configs={'primary': primary}, plugin_manager=manager,
        repository=SimpleNamespace(name='oceanbase', version=Version('4.6.0.1')),
        option_mode='failover_decouple_tenant')
    assert result is False
    assert 'refusing failover' in ctx.stdio.error.call_args.args[0]
    assert connect.call_args.kwargs['connection_timeouts']['read_timeout'] == 5


@pytest.mark.parametrize('sql_healthy', [True, False])
def test_failover_keeps_timeouts_through_secondary_sql_probe(sql_healthy):
    from _plugin import PluginReturn
    module = plugin('4.2.0.0', 'get_deployment_connections')
    ctx = context()
    server = MagicMock(ip='192.0.2.1')
    primary, standby = Cluster(server, {}), Cluster(server, {})
    primary.deploy_name, standby.deploy_name = 'primary', 'standby'
    ctx.cluster_config = standby
    ctx.cmds = ['standby', 'sample']
    cursors = {}
    observed = []
    def connect(*args, **kwargs):
        name = args[7].deploy_name
        assert kwargs['preserve_connection_timeouts'] is True
        cursor = MagicMock()
        def execute(sql, **kw):
            cursor.reset_network_timeouts.assert_not_called()
            observed.append(name)
            return sql_healthy if name == 'primary' else True
        cursor.execute.side_effect = execute
        cursors[name] = cursor
        return PluginReturn(True, cursor=cursor)
    manager = MagicMock()
    manager.get_best_py_script_plugin.return_value = connect
    result = module.get_deployment_connections(ctx, relation_deploy_names=['primary'],
        cluster_configs={'primary': primary}, plugin_manager=manager,
        repository=SimpleNamespace(name='oceanbase', version=Version('4.6.0.1')),
        option_mode='failover_decouple_tenant')
    assert result is sql_healthy
    if sql_healthy:
        assert observed == ['primary', 'standby']
        for cursor in cursors.values():
            cursor.reset_network_timeouts.assert_called_once()
    else:
        assert observed == ['primary']
        assert 'refusing failover' in ctx.stdio.error.call_args.args[0]
        ctx.set_variable.assert_not_called()


@pytest.mark.parametrize('preserve', [True, False])
def test_connect_can_retain_timeouts_for_following_health_checks(preserve, monkeypatch):
    module = plugin('3.1.0', 'connect')
    ctx = context()
    server = MagicMock(ip='192.0.2.1')
    ctx.cluster_config = Cluster(server, {})
    cursor = MagicMock()
    cursor.execute.return_value = True
    monkeypatch.setattr(module, 'Cursor', MagicMock(return_value=cursor))
    assert module.connect(ctx, retry_times=1, connection_timeouts={'read_timeout': 5},
                          preserve_connection_timeouts=preserve) is True
    assert cursor.reset_network_timeouts.called is (not preserve)


def test_failover_second_query_stall_is_bounded_with_real_pymysql_socket(monkeypatch):
    import socket
    import threading
    import time
    import pymysql
    import tool
    from _plugin import PluginReturn
    connector = plugin('3.1.0', 'connect')
    collector = plugin('4.2.0.0', 'get_deployment_connections')
    peer, endpoint = socket.socketpair()
    finished = threading.Event()
    queries = []
    def serve():
        with endpoint, endpoint.makefile('rb') as stream:
            header = stream.read(4)
            queries.append(stream.read(int.from_bytes(header[:3], 'little')))
            payload = b'\x00\x00\x00\x02\x00\x00\x00'
            endpoint.sendall(len(payload).to_bytes(3, 'little') + b'\x01' + payload)
            header = stream.read(4)
            queries.append(stream.read(int.from_bytes(header[:3], 'little')))
            # Accept the second query but send no response. The client must
            # time out; the wait only guarantees cleanup if the test regresses.
            finished.wait(2)
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    database = pymysql.connect(defer_connect=True, read_timeout=0.1, write_timeout=0.1)
    database._sock = peer
    database._rfile = peer.makefile('rb')
    monkeypatch.setattr(tool.mysql, 'connect', MagicMock(return_value=database))
    server = MagicMock(ip='192.0.2.1')
    primary, standby = Cluster(server, {}), Cluster(server, {})
    primary.deploy_name, standby.deploy_name = 'primary', 'standby'
    ctx = context()
    ctx.cluster_config = standby
    ctx.cmds = ['standby', 'sample']
    created = []
    def connect(*args, **kwargs):
        probe = context()
        probe.cluster_config = args[7]
        assert connector.connect(probe, **kwargs) is True
        cursor = probe.values['cursor']
        created.append(cursor)
        return PluginReturn(True, cursor=cursor)
    manager = MagicMock()
    manager.get_best_py_script_plugin.return_value = connect
    started = time.monotonic()
    try:
        assert collector.get_deployment_connections(ctx, relation_deploy_names=['primary'],
            cluster_configs={'primary': primary}, plugin_manager=manager,
            repository=SimpleNamespace(name='oceanbase', version=Version('4.6.0.1')),
            option_mode='failover_decouple_tenant') is False
        assert time.monotonic() - started < 1
        assert queries == [b'\x03select 1', b'\x03show databases']
        assert 'refusing failover' in ctx.stdio.error.call_args.args[0]
    finally:
        finished.set()
        for cursor in created:
            cursor.close()
        if not created:
            database.close()
        thread.join(2)


@pytest.mark.parametrize('mode,heap_sent', [('oracle', False), ('mysql', True)])
def test_olap_heap_option_applicability_is_reported(mode, heap_sent, tmp_path):
    import json
    module = plugin('4.2.5.0', 'tenant_optimize')
    repo = tmp_path / 'etc'; repo.mkdir()
    (repo / 'default_parameter.json').write_text(json.dumps([{'scenario': 'olap', 'parameters': {'tenant': [
        {'name': 'default_table_organization', 'value': 'HEAP'}, {'name': 'other_parameter', 'value': '1'}]}}]))
    ctx = context()
    ctx.options = SimpleNamespace(tenant_name='sample')
    ctx.cluster_config.name = 'oceanbase'
    ctx.cluster_config.get_global_conf_with_default.return_value = {'scenario': 'htap'}
    ctx.repositories = [SimpleNamespace(name='oceanbase', repository_dir=str(tmp_path))]
    system = MagicMock()
    system.fetchone.return_value = {'COMPATIBILITY_MODE': mode.upper()}
    ctx.get_return.return_value.get_return.return_value = system
    tenant = MagicMock()
    assert module.tenant_optimize(ctx, tenant_cursor=[tenant], scenario='olap') is True
    statements = [call.args[0] for call in tenant.execute.call_args_list]
    assert any('default_table_organization' in sql for sql in statements) is heap_sent
    assert any('other_parameter' in sql for sql in statements)
    assert ctx.stdio.warn.called is (not heap_sent)


@pytest.mark.parametrize('raw,expected', [(None, 'original'), ('', ''), (12345, '12345')])
def test_password_intent_survives_real_config_type_conversion(raw, expected):
    from _deploy import ClusterConfig
    from _plugin import ParamPlugin
    from _types import String
    config = ClusterConfig([], 'obproxy', Version('4.3.6.4'), None, None, None, 'rpm', None)
    config._original_global_conf = {'observer_root_password': raw}
    config._temp_conf = {'observer_root_password': ParamPlugin.ConfigItem('observer_root_password', param_type=String)}
    parsed = config.get_global_conf()['observer_root_password']
    untyped = config.get_untyped_global_conf()['observer_root_password']
    assert untyped is raw
    assert _resolve_obproxy_root_password('original', 'original', parsed, proxy_password_is_null=untyped is None) == expected


def test_raw_config_reader_preserves_global_section_type_validation():
    from _deploy import ClusterConfig
    config = ClusterConfig([], 'obproxy', Version('4.3.6.4'), None, None, None, 'rpm', None)
    with pytest.raises(Exception, match='global config is not a dictionary'):
        config.set_global_conf(None)
    assert config.get_global_conf() == {}
    assert config.get_untyped_global_conf() == {}
