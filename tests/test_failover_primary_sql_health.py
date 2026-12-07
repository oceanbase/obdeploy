"""Dima 2026103000120207463: preserve primary probes after SYS SQL stalls."""

import errno
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import const
from _deploy import ServerConfig
from _plugin import PluginReturn
from _rpm import Version


ROOT = Path(__file__).resolve().parents[1]
ENDPOINTS = '192.0.2.1:2881;192.0.2.2:2881;192.0.2.3:2881'


def load_plugin(version, name, directory='plugins'):
    spec = importlib.util.spec_from_file_location(
        'primary_health_' + directory + '_' + name,
        ROOT / directory / 'oceanbase' / version / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Config:
    def __init__(self, name, deploy_name, ip, version='4.4.2.1'):
        self.name = name
        self.version = Version(version)
        self.deploy_name = deploy_name
        self.servers = [ServerConfig(ip, deploy_name)]
        self.attrs = {}
        self.attr_writes = []

    def get_server_conf(self, server):
        return {'mysql_port': 2881, 'root_password': 'fixture-sys-password'}

    def get_global_conf(self):
        return {}

    def get_component_attr(self, name):
        return self.attrs.get(name)

    def update_component_attr(self, name, value, save=True):
        self.attrs[name] = value
        self.attr_writes.append((name, value, save))
        return True


class Context:
    def __init__(self, cluster_config):
        self.cluster_config = cluster_config
        self.namespace = self.namespaces = None
        self.deploy_name = cluster_config.deploy_name
        self.deploy_status = None
        self.repositories = self.components = self.clients = []
        self.options = SimpleNamespace(
            tenant_name='replica', tenant_root_password='',
            skip_cluster_status_check=False)
        self.cmds = ['standby', 'replica', 'failover']
        self.stdio = MagicMock()
        self.values = {'relation_tenants': [('primary', 'source')]}
        self.result_values = {}

    def get_variable(self, name, default=None):
        return self.values.get(name, default)

    def set_variable(self, name, value):
        self.values[name] = value

    def return_true(self, **kwargs):
        self.result_values = kwargs
        return True

    def return_false(self, **kwargs):
        self.result_values = kwargs
        return False


class Scenario:
    """Run real workflow, connection and pre-check code with deterministic I/O."""

    def __init__(self, monkeypatch, name=const.COMP_OB_CE, version='4.4.2.1'):
        self.collector = load_plugin('4.2.0.0', 'get_deployment_connections')
        self.connector = load_plugin('3.1.0', 'connect')
        self.pre = load_plugin('4.4.2.1', 'failover_decouple_tenant_pre')
        self.primary = Config(name, 'primary', '192.0.2.1', version)
        self.standby = Config(name, 'standby', '192.0.2.4', version)
        self.standby.attrs['primary_tenant'] = {'replica': [('primary', 'source')]}
        self.ctx = Context(self.standby)
        self.configs = {'primary': self.primary, 'standby': self.standby}
        self.source_type = const.SERVICE_MODE
        self.source_user = 'standbyro@source'
        self.tenant_mode = 'MYSQL'
        self.tenant_status = 'NORMAL'
        self.tenant_role = 'STANDBY'
        self.tenant_type = 'USER'
        self.endpoints = ENDPOINTS
        self.leader_count = 0
        self.events = []
        self.sys_cursors = {}
        self.connection_errors = {}
        self.query_results = {'primary': False, 'standby': True}
        self.tenant_results = [RuntimeError(4012, 'tenant query timed out')]
        self.socket_results = [
            OSError(errno.ECONNREFUSED, 'unreachable'),
            OSError(errno.ECONNREFUSED, 'unreachable'), MagicMock()]
        self.tenant_cursors = []

        for deploy_name in self.configs:
            cursor = MagicMock()
            cursor.execute.side_effect = self.sys_execute(deploy_name)
            cursor.fetchone.side_effect = self.fetchone
            cursor.fetchall.return_value = [{'svr_ip': '192.0.2.4'}]
            self.sys_cursors[deploy_name] = cursor

        def new_sys_cursor(**kwargs):
            name = 'primary' if kwargs['ip'] == '192.0.2.1' else 'standby'
            self.events.append((name, 'connect', kwargs))
            if name in self.connection_errors:
                raise self.connection_errors[name]
            assert kwargs['read_timeout'] == kwargs['write_timeout'] == 5
            return self.sys_cursors[name]

        def connect(*args, **kwargs):
            context = Context(args[7])
            result = self.connector.connect(context, **kwargs)
            values = context.result_values.copy()
            if result:
                values.update(context.values)
            return PluginReturn(bool(result), **values)

        def new_tenant_cursor(**kwargs):
            self.events.append(('tenant', 'connect', kwargs))
            if self.ctx.values.get('deferred_primary_sql_health'):
                assert kwargs['connect_timeout'] == kwargs['write_timeout'] == 5
                assert kwargs['read_timeout'] == 15
            else:
                assert not {'connect_timeout', 'read_timeout', 'write_timeout'}.intersection(kwargs)
            cursor = MagicMock()

            def execute(sql, **execute_kwargs):
                self.events.append(('tenant', sql, execute_kwargs))
                assert execute_kwargs['raise_exception'] is True
                result = self.tenant_results.pop(0)
                if isinstance(result, Exception):
                    raise result
                return result

            cursor.execute.side_effect = execute
            self.tenant_cursors.append(cursor)
            return cursor

        def socket_connect(endpoint, **kwargs):
            result = self.socket_results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        self.manager = MagicMock()
        self.manager.get_best_py_script_plugin.return_value = connect
        monkeypatch.setattr(self.connector, 'Cursor', new_sys_cursor)
        monkeypatch.setattr(self.connector.time, 'sleep', lambda seconds: None)
        monkeypatch.setattr(self.pre, 'Cursor', new_tenant_cursor)
        monkeypatch.setattr(self.pre.socket, 'create_connection', socket_connect)

    def sys_execute(self, name):
        def execute(sql, **kwargs):
            self.events.append((name, sql, kwargs))
            self.sys_cursors[name].reset_network_timeouts.assert_not_called()
            if sql == 'select 1':
                return True
            assert sql == 'show databases'
            return self.query_results[name]
        return execute

    def fetchone(self, sql, args=None, **kwargs):
        self.events.append(('standby', sql, kwargs))
        if 'TENANT_ROLE' in sql:
            return dict(TENANT_ID=1002, TENANT_ROLE=self.tenant_role,
                        TENANT_TYPE=self.tenant_type, STATUS=self.tenant_status,
                        COMPATIBILITY_MODE=self.tenant_mode)
        if 'SELECT TYPE' in sql:
            return {'TYPE': self.source_type}
        if 'log_restore_source as a' in sql:
            return {'VALUE': 'IP_LIST={},USER={},PASSWORD=fixture-password'.format(self.endpoints, self.source_user)}
        if 'COUNT(1)' in sql:
            return {'count': self.leader_count}
        raise AssertionError(sql)

    def collect(self, workflow_version='4.4.2.1', **overrides):
        workflow = MagicMock()
        load_plugin(workflow_version, 'failover_decouple_tenant', 'workflows').failover_decouple_tenant(
            self.ctx, workflow)
        calls = [call for call in workflow.add_with_kwargs.call_args_list
                 if 'get_deployment_connections' in call.args[2:]]
        assert len(calls) == 1
        options = dict(calls[0].args[1])
        options.update(overrides)
        return self.collector.get_deployment_connections(
            self.ctx, relation_deploy_names=['primary'], cluster_configs=self.configs,
            plugin_manager=self.manager,
            repository=SimpleNamespace(name=self.standby.name, version=self.standby.version),
            **options)

    def precheck(self):
        return self.pre.failover_decouple_tenant_pre(
            self.ctx, cursors=self.ctx.values['cursors'], cluster_configs=self.configs)


def test_minor_primary_sys_sql_failure_reaches_direct_tenant_probe(monkeypatch):
    scenario = Scenario(monkeypatch)
    assert scenario.collect() is True
    assert scenario.ctx.values['deferred_primary_sql_health'] == {'primary'}
    assert set(scenario.ctx.values['cursors']) == {'standby'}
    scenario.sys_cursors['primary'].close.assert_called_once()
    scenario.sys_cursors['primary'].reset_network_timeouts.assert_not_called()
    scenario.sys_cursors['standby'].reset_network_timeouts.assert_called_once()
    assert [(name, sql) for name, sql, _ in scenario.events if sql in ('select 1', 'show databases')] == [
        ('primary', 'select 1'), ('primary', 'show databases'),
        ('standby', 'select 1'), ('standby', 'show databases')]
    assert scenario.precheck() is True
    assert not scenario.socket_results and not scenario.tenant_results
    scenario.tenant_cursors[0].close.assert_called_once()
    assert any('COUNT(1)' in sql for _, sql, _ in scenario.events)
    scenario.ctx.stdio.error.assert_not_called()


@pytest.mark.parametrize('result', [True, RuntimeError(1045, 'authentication failed'),
                                   RuntimeError(2013, 'connection lost'), RuntimeError('unexpected SQL failure')])
def test_deferred_sys_health_does_not_allow_healthy_or_unverified_tenant(monkeypatch, result):
    scenario = Scenario(monkeypatch)
    scenario.tenant_results = [result]
    assert scenario.collect() is True
    assert not scenario.precheck()
    scenario.ctx.stdio.error.assert_called()
    assert not any('COUNT(1)' in sql for _, sql, _ in scenario.events)


@pytest.mark.parametrize('reachable_count', [2, 3])
def test_deferred_sys_health_rejects_unverified_majority(monkeypatch, reachable_count):
    scenario = Scenario(monkeypatch)
    scenario.socket_results = ([MagicMock() for _ in range(reachable_count)] +
                               [OSError(errno.ECONNREFUSED, 'unreachable')] * (3 - reachable_count))
    scenario.tenant_results = [RuntimeError(4012, 'tenant query timed out') for _ in range(reachable_count)]
    assert scenario.collect() is True
    assert not scenario.precheck()
    assert 'majority' in str(scenario.ctx.stdio.error.call_args).lower()


def test_later_healthy_endpoint_still_rejects_after_minority_timeout(monkeypatch):
    scenario = Scenario(monkeypatch)
    scenario.socket_results = [MagicMock(), MagicMock()]
    scenario.tenant_results = [RuntimeError(4012, 'tenant query timed out'), True]
    assert scenario.collect() is True
    assert not scenario.precheck()
    assert 'alive' in str(scenario.ctx.stdio.error.call_args)


@pytest.mark.parametrize('stage', ['show databases', 'authentication'])
def test_deferral_never_skips_standby_sql_health(monkeypatch, stage):
    import pymysql
    scenario = Scenario(monkeypatch)
    if stage == 'show databases':
        scenario.query_results['standby'] = False
    else:
        scenario.connection_errors['standby'] = pymysql.err.OperationalError(1045, 'denied')
    assert scenario.collect() is False
    assert 'cursors' not in scenario.ctx.values
    assert not scenario.tenant_cursors
    assert 'standby' in str(scenario.ctx.stdio.error.call_args)


@pytest.mark.parametrize('code', [1045, 2013])
def test_primary_unverified_connection_is_not_sql_deferral(monkeypatch, code):
    import pymysql
    scenario = Scenario(monkeypatch)
    scenario.connection_errors['primary'] = pymysql.err.OperationalError(code, 'unverified connection')
    assert scenario.collect() is False
    assert not scenario.ctx.values.get('deferred_primary_sql_health')
    assert not scenario.tenant_cursors


@pytest.mark.parametrize('source_type,mode,endpoints', [
    ('LOCATION', 'MYSQL', ENDPOINTS),
    (const.SERVICE_MODE, 'ORACLE', ENDPOINTS),
    (const.SERVICE_MODE, 'MYSQL', '192.0.2.1:2881'),
    (const.SERVICE_MODE, 'MYSQL', '192.0.2.1:2881+2882;192.0.2.1:2881+3882'),
    (const.SERVICE_MODE, 'MYSQL', '127.0.0.1:2881;192.0.2.2:2881;192.0.2.3:2881'),
])
def test_sys_sql_deferral_requires_supported_primary_source(monkeypatch, source_type, mode, endpoints):
    scenario = Scenario(monkeypatch)
    scenario.source_type, scenario.tenant_mode, scenario.endpoints = source_type, mode, endpoints
    assert scenario.collect() is True
    assert not scenario.precheck()
    scenario.ctx.stdio.error.assert_called()
    assert not any('COUNT(1)' in sql for _, sql, _ in scenario.events)


@pytest.mark.parametrize('mapping', [[], [('primary', 'source'), ('other', 'source')],
                                   [('primary', 'source'), ('primary', 'source')]])
def test_sys_health_is_not_deferred_without_unique_primary_mapping(monkeypatch, mapping):
    scenario = Scenario(monkeypatch)
    scenario.standby.attrs['primary_tenant']['replica'] = mapping
    assert scenario.collect() is False
    assert not scenario.ctx.values.get('deferred_primary_sql_health')
    assert not scenario.tenant_cursors


@pytest.mark.parametrize('name,operation,workflow_version', [
    (const.COMP_OB_CE, 'failover', '4.2.0.0'),
    (const.COMP_OB, 'failover', '4.4.2.1'),
    (const.COMP_OB_STANDALONE, 'failover', '4.4.2.1'),
    (const.COMP_OB_AI, 'failover', '4.4.2.1'),
    (const.COMP_OB_CE, 'decouple', '4.4.2.1'),
])
def test_existing_workflow_and_product_health_policy_is_unchanged(monkeypatch, name, operation, workflow_version):
    version = '4.4.2.0' if workflow_version == '4.2.0.0' else '4.4.2.1'
    scenario = Scenario(monkeypatch, name=name, version=version)
    scenario.ctx.cmds[2] = operation
    assert scenario.collect(workflow_version=workflow_version) is False
    assert not scenario.ctx.values.get('deferred_primary_sql_health')
    assert not scenario.tenant_cursors


def test_healthy_primary_sys_cursor_is_preserved_for_existing_precheck(monkeypatch):
    scenario = Scenario(monkeypatch)
    scenario.query_results['primary'] = True
    scenario.socket_results = [MagicMock()]
    scenario.tenant_results = [True]
    assert scenario.collect() is True
    assert set(scenario.ctx.values['cursors']) == {'primary', 'standby'}
    assert not scenario.ctx.values.get('deferred_primary_sql_health')
    scenario.sys_cursors['primary'].close.assert_not_called()
    assert not scenario.precheck()
    assert 'alive' in str(scenario.ctx.stdio.error.call_args)


def test_deferred_primary_still_requires_healthy_standby_log_streams(monkeypatch):
    scenario = Scenario(monkeypatch)
    scenario.leader_count = 1
    assert scenario.collect() is True
    assert not scenario.precheck()
    assert 'no leader' in str(scenario.ctx.stdio.error.call_args)


@pytest.mark.parametrize('field,value', [('tenant_status', 'CREATING'),
                                       ('tenant_role', 'PRIMARY'),
                                       ('tenant_type', 'META')])
def test_deferred_primary_does_not_bypass_standby_state_validation(monkeypatch, field, value):
    scenario = Scenario(monkeypatch)
    setattr(scenario, field, value)
    assert scenario.collect() is True
    assert not scenario.precheck()
    scenario.ctx.stdio.error.assert_called()


def test_healthy_collection_clears_previous_deferred_primary_marker(monkeypatch):
    scenario = Scenario(monkeypatch)
    scenario.ctx.values['deferred_primary_sql_health'] = {'primary'}
    scenario.query_results['primary'] = True
    assert scenario.collect() is True
    assert not scenario.ctx.values['deferred_primary_sql_health']


def test_all_unreachable_primary_endpoints_still_allow_failover_precheck(monkeypatch):
    scenario = Scenario(monkeypatch)
    scenario.socket_results = [OSError(errno.ECONNREFUSED, 'unreachable')] * 3
    scenario.tenant_results = []
    assert scenario.collect() is True
    assert scenario.precheck() is True
    assert not scenario.tenant_cursors


def test_failed_primary_cursor_cleanup_refuses_deferral(monkeypatch):
    scenario = Scenario(monkeypatch)
    scenario.sys_cursors['primary'].close.side_effect = RuntimeError('cleanup failed')
    assert scenario.collect() is False
    assert not scenario.ctx.values.get('deferred_primary_sql_health')
    assert not scenario.tenant_cursors


@pytest.mark.parametrize('source_user,allowed', [
    ('standbyro', False), ('standbyro@other_tenant', False),
    ('standbyro@', False), ('standbyro@source', True),
])
def test_deferred_sys_health_requires_source_user_to_identify_mapped_tenant(monkeypatch, source_user, allowed):
    scenario = Scenario(monkeypatch)
    scenario.source_user = source_user
    assert scenario.collect() is True
    assert bool(scenario.precheck()) is allowed
    if allowed:
        assert len(scenario.tenant_cursors) == 1
        scenario.ctx.stdio.error.assert_not_called()
    else:
        assert not scenario.tenant_cursors
        assert 'mapped primary tenant' in str(scenario.ctx.stdio.error.call_args)


def test_cli_default_standby_mapping_can_be_used_by_failover(monkeypatch):
    from _cmd import ClusterTenantCreateStandByCommand

    scenario = Scenario(monkeypatch)
    options, args = ClusterTenantCreateStandByCommand().parser.parse_args([])
    assert args == [] and options.tenant_name == '' and options.type == const.SERVICE_MODE
    scenario.ctx.options = options
    scenario.ctx.cmds = ['standby', 'primary', 'source']
    scenario.standby.attrs.clear()
    writer = load_plugin('4.2.1.4', 'dump_standby_relation')
    assert writer.dump_standby_relation(
        scenario.ctx, cluster_configs=scenario.configs,
        primary_tenant_info={'primary_deploy_name': 'primary', 'primary_tenant': 'source'}) is True
    assert scenario.standby.attrs['primary_tenant'] == {'source': [['primary', 'source']]}
    assert scenario.standby.attr_writes[-1][0] == 'primary_tenant'
    assert scenario.standby.attr_writes[-1][2] is True
    assert options.tenant_name == ''

    scenario.ctx.options.tenant_name = 'source'
    scenario.ctx.cmds = ['standby', 'source', 'failover']
    assert scenario.collect() is True
    assert scenario.ctx.values['deferred_primary_sql_health'] == {'primary'}
    assert scenario.precheck() is True


@pytest.mark.parametrize('source_type', [const.SERVICE_MODE, const.LOCATION_MODE])
@pytest.mark.parametrize('tenant_option,expected_name', [
    ({}, 'source'), ({'tenant_name': ''}, 'source'), ({'tenant_name': 'alias'}, 'alias'),
])
def test_relation_writer_matches_actual_default_or_explicit_standby_name(source_type, tenant_option, expected_name):
    standby = Config(const.COMP_OB_CE, 'standby', '192.0.2.4')
    primary = Config(const.COMP_OB_CE, 'primary', '192.0.2.1')
    ctx = Context(standby)
    ctx.options = SimpleNamespace(type=source_type, **tenant_option)
    ctx.values[expected_name] = {'tenant_exists': False}
    writer = load_plugin('4.2.1.4', 'dump_standby_relation')
    assert writer.dump_standby_relation(
        ctx, relation_tenants=[], cluster_configs={'primary': primary, 'standby': standby},
        primary_tenant_info={'primary_deploy_name': 'primary', 'primary_tenant': 'source'}) is True
    assert standby.attrs['primary_tenant'] == {expected_name: [['primary', 'source']]}
    assert '' not in standby.attrs['primary_tenant']
    assert standby.attr_writes[-1][2] is True
    if source_type == const.LOCATION_MODE:
        assert standby.attrs['standby_relation'] == {expected_name: [['primary', 'source']]}
        assert primary.attrs['standby_relation'] == {'source': [['standby', expected_name]]}
    else:
        assert 'standby_relation' not in standby.attrs


@pytest.mark.parametrize('source_type', [const.SERVICE_MODE, const.LOCATION_MODE])
def test_relation_writer_resolves_each_option_and_preserves_other_tenant_mappings(source_type):
    standby = Config(const.COMP_OB_CE, 'standby', '192.0.2.4')
    primary = Config(const.COMP_OB_CE, 'primary', '192.0.2.1')
    standby.attrs['primary_tenant'] = {'unrelated': [['other', 'other_source']]}
    ctx = Context(standby)
    ctx.options = SimpleNamespace(type=source_type, tenant_name='must_not_replace_each_option')
    ctx.values.update({'source': {'tenant_exists': False}, 'alias': {'tenant_exists': False}})
    writer = load_plugin('4.2.1.4', 'dump_standby_relation')
    assert writer.dump_standby_relation(
        ctx, create_tenant_options=[SimpleNamespace(tenant_name=''), SimpleNamespace(tenant_name='alias')],
        relation_tenants=[], cluster_configs={'primary': primary, 'standby': standby},
        primary_tenant_info={'primary_deploy_name': 'primary', 'primary_tenant': 'source'}) is True
    assert standby.attrs['primary_tenant'] == {
        'unrelated': [['other', 'other_source']],
        'source': [['primary', 'source']], 'alias': [['primary', 'source']]}
    assert '' not in standby.attrs['primary_tenant']
    assert ctx.options.tenant_name == 'must_not_replace_each_option'
