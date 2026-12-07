"""Bootstrap failures must terminate through the real Cursor error contract."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import tool


ROOT = Path(__file__).resolve().parents[1]


def load(name='bootstrap'):
    spec = importlib.util.spec_from_file_location(
        'bootstrap_failure_' + name, ROOT / 'plugins/oceanbase/4.6.0.0' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def setup(monkeypatch):
    module = load()
    monkeypatch.setattr(tool.Cursor, '_connect', lambda self: None)
    cursor = tool.Cursor('192.0.2.1', 2881, stdio=MagicMock())
    cursor.db = SimpleNamespace(_read_timeout=None, _write_timeout=None)
    cursor.cursor = MagicMock()
    cursor.cursor.fetchall.return_value = [{'status': 'active'}]
    cursor.cursor.fetchone.return_value = {'column_value': '1'}
    ctx = MagicMock()
    ctx.return_true.return_value = True
    ctx.return_false.return_value = False
    ctx.get_variable.return_value = True
    ctx.get_return.return_value.get_return.return_value = cursor
    cc = ctx.cluster_config
    cc.name = 'oceanseek'
    cc.added_servers = []
    cc.servers = [SimpleNamespace(ip='192.0.2.1')]
    cc.get_server_conf.return_value = {'zone': 'zone1', 'rpc_port': 2882}
    cc.get_server_conf_with_default.return_value = {'zone_region': 'region1', 'zone_idc': 'idc1'}
    cc.get_deploy_added_components.return_value = ['oceanseek']
    cc.get_global_conf.return_value = {'enable_logservice': True,
                                      'shared_storage_info': 's3://data?host=minio',
                                      'root_password': 'test-password'}
    cc.depends = ['oblogservice-ce']
    cc.get_depend_config.return_value = {'object_store_url': 's3://log?host=minio', 'cluster_id': 1}
    # A virtual clock makes a formerly infinite loop fail deterministically.
    ticks = [0]
    def now():
        ticks[0] += 1
        if ticks[0] > 1100:
            raise AssertionError('bootstrap did not terminate within its budget')
        return ticks[0]
    module.time = SimpleNamespace(monotonic=now, time=now, sleep=lambda seconds: now())
    return module, ctx, cursor


@pytest.mark.parametrize('failure', ['set session', 'alter system bootstrap',
                                    'alter system modify zone', 'alter user',
                                    'select * from oceanbase.__all_server'])
def test_sql_errors_stop_before_any_subsequent_statement(setup, failure):
    module, ctx, cursor = setup
    statements = []
    def execute(sql, *args):
        statements.append(sql)
        if sql.startswith(failure):
            raise RuntimeError(4012, 'server rejected the request')
    cursor.cursor.execute.side_effect = execute
    assert module.bootstrap(ctx) is False
    assert statements[-1].startswith(failure)
    assert cursor.db._read_timeout is None
    assert cursor.db._write_timeout is None


def test_add_server_failure_does_not_configure_zones(setup):
    module, ctx, cursor = setup
    ctx.cluster_config.servers.append(SimpleNamespace(ip='192.0.2.2'))
    def execute(sql, *args):
        if sql.startswith('alter system add server'):
            raise RuntimeError('add server failed')
    cursor.cursor.execute.side_effect = execute
    assert module.bootstrap(ctx) is False
    assert not any('modify zone' in c.args[0] for c in cursor.cursor.execute.call_args_list)


@pytest.mark.parametrize('dependencies', [[], ['unrelated'], ['oblogservice', 'oblogservice-ce']])
def test_missing_or_ambiguous_logservice_fails_before_sql(setup, dependencies):
    module, ctx, cursor = setup
    ctx.cluster_config.depends = dependencies
    assert module.bootstrap(ctx) is False
    cursor.cursor.execute.assert_not_called()


@pytest.mark.parametrize('rows', [[], [{'status': 'inactive'}], [{'status': None}],
                                 [{'status': 'active'}, {'status': 'inactive'}]])
def test_server_wait_has_deadline_and_requires_active_status(setup, rows):
    module, ctx, cursor = setup
    ctx.cluster_config.get_global_conf.return_value['bootstrap_timeout'] = 20
    cursor.cursor.fetchall.return_value = rows
    assert module.bootstrap(ctx) is False
    assert 'timed out' in str(ctx.stdio.error.call_args_list)
    assert cursor.cursor.fetchall.call_count < 20


def test_inactive_servers_can_become_ready(setup):
    module, ctx, cursor = setup
    cursor.cursor.fetchall.side_effect = [[{'status': 'inactive'}], [{'status': 'ACTIVE'}]]
    assert module.bootstrap(ctx) is True
    assert cursor.cursor.fetchall.call_count == 2
    assert cursor.password == 'test-password'


def test_network_operations_share_budget_and_restore_prior_limits(setup):
    module, ctx, cursor = setup
    limits = []
    cursor.db._read_timeout = 2000
    cursor.db._write_timeout = 2
    cursor.cursor.execute.side_effect = lambda *a: limits.append(
        (cursor.db._read_timeout, cursor.db._write_timeout))
    assert module.bootstrap(ctx) is True
    assert all(0 < read <= 1000 and write == 2 for read, write in limits)
    assert all(limits[i][0] > limits[i + 1][0] for i in range(len(limits) - 1))
    assert (cursor.db._read_timeout, cursor.db._write_timeout) == (2000, 2)


@pytest.mark.parametrize('timeout', [0, -1, True, '1000', 1.5])
def test_invalid_timeout_fails_before_sql(setup, timeout):
    module, ctx, cursor = setup
    ctx.cluster_config.get_global_conf.return_value['bootstrap_timeout'] = timeout
    assert module.bootstrap(ctx) is False
    cursor.cursor.execute.assert_not_called()


def test_restart_recovers_password_without_repeating_bootstrap(setup):
    module, ctx, cursor = setup
    ctx.get_variable.return_value = False
    assert module.bootstrap(ctx) is True
    assert cursor.password == 'test-password'
    assert not any('alter system bootstrap' in c.args[0] for c in cursor.cursor.execute.call_args_list)


def test_scale_out_keeps_early_return(setup):
    module, ctx, cursor = setup
    ctx.get_variable.return_value = False
    ctx.cluster_config.added_servers = ctx.cluster_config.servers
    assert module.bootstrap(ctx) is True
    cursor.cursor.execute.assert_not_called()


def test_timeout_is_not_forwarded_to_observer():
    module = load('start_pre')
    commands = []
    config = {'mysql_port': 2881, 'rpc_port': 2882}
    module.construct_opts(config, dict(config, bootstrap_timeout=60), '', '', commands, False)
    assert 'bootstrap_timeout' not in ' '.join(commands)


def test_late_success_is_reported_as_timeout(setup):
    module, ctx, cursor = setup
    ticks = [0]
    module.time = SimpleNamespace(monotonic=lambda: ticks[0], time=lambda: ticks[0])
    def delayed_result():
        ticks[0] = 1001
        return [{'status': 'active'}]
    cursor.cursor.fetchall.side_effect = delayed_result
    assert module.bootstrap(ctx) is False
    assert 'timed out' in str(ctx.stdio.error.call_args_list)


def test_reload_does_not_send_timeout_to_observer():
    spec = importlib.util.spec_from_file_location(
        'bootstrap_timeout_reload', ROOT / 'plugins/oceanbase/3.1.0/reload.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ctx = MagicMock()
    ctx.return_true.return_value = True
    cc = ctx.cluster_config
    server = type('Server', (), {'ip': '192.0.2.1'})()
    cc.servers = [server]
    cc.get_server_conf.return_value = {'rpc_port': 2882, 'bootstrap_timeout': 1000}
    cc.get_server_conf_with_default.return_value = cc.get_server_conf.return_value
    new = MagicMock()
    new.get_server_conf.return_value = {'rpc_port': 2882, 'bootstrap_timeout': 2000}
    new.get_server_conf_with_default.return_value = new.get_server_conf.return_value
    cursor = ctx.get_return.return_value.get_return.return_value.usable_cursor
    cursor.raise_cursor = cursor
    assert module.reload(ctx, new) is True
    assert not any('bootstrap_timeout' in c.args[0] for c in cursor.execute.call_args_list)


@pytest.mark.parametrize('response', ['silent', 'fragmented'])
def test_real_pymysql_socket_timeout_and_late_response(setup, response):
    import socket
    import threading
    import time
    import pymysql

    module, ctx, cursor = setup
    module.time = time
    ctx.cluster_config.get_global_conf.return_value['bootstrap_timeout'] = 1
    client, server = socket.socketpair()
    connection = pymysql.connect(defer_connect=True)
    connection._sock = client
    connection._rfile = client.makefile('rb')
    connection.server_status = 0
    cursor.db = connection
    cursor.cursor = connection.cursor()
    statements = []
    errors = []
    stop = threading.Event()
    ok = b'\x07\x00\x00\x01\x00\x00\x00\x02\x00\x00\x00'

    def receive(size):
        result = b''
        while len(result) < size:
            chunk = server.recv(size - len(result))
            if not chunk:
                return result
            result += chunk
        return result

    def serve():
        try:
            while not stop.is_set():
                header = receive(4)
                if len(header) != 4:
                    break
                packet = receive(int.from_bytes(header[:3], 'little'))
                if not packet or packet[0] != 3:
                    break
                sql = packet[1:].decode()
                statements.append(sql)
                if sql.startswith('alter system bootstrap'):
                    if response == 'silent':
                        stop.wait(4)
                        break
                    # Each read arrives within the socket idle timeout, but the
                    # complete response arrives after the stage deadline.
                    if stop.wait(0.6):
                        break
                    server.sendall(ok[:4])
                    if stop.wait(0.6):
                        break
                    server.sendall(ok[4:])
                else:
                    server.sendall(ok)
        except OSError as error:
            if not stop.is_set():
                errors.append(error)
        finally:
            # Also terminate a broken implementation with no client timeout.
            server.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    started = time.monotonic()
    try:
        assert module.bootstrap(ctx) is False
        elapsed = time.monotonic() - started
        assert 0.8 <= elapsed < 3
        assert len(statements) == 2
        assert statements[-1].startswith('alter system bootstrap')
        assert not errors
    finally:
        stop.set()
        try:
            connection.close()
        except Exception:
            pass
        server.close()
        thread.join(timeout=2)
    assert not thread.is_alive()
