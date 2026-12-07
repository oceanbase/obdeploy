# coding: utf-8
"""Run directly with Python unittest; no OceanBase process is required."""
import importlib.util
from pathlib import Path
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(ROOT / path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Server:
    def __init__(self, name, ip):
        self.name, self.ip = name, ip

    def __str__(self):
        return self.name


class ObshellPortCheckTest(unittest.TestCase):
    def setUp(self):
        self.err = load_module('obshell_test_errno', '_errno.py')
        tool = ModuleType('tool')
        tool.get_port_socket_inode = Mock(return_value=False)
        tool.set_plugin_context_variables = lambda ctx, values: ctx.variables.update(values)
        types = ModuleType('_types')
        types.Capacity = Mock()
        with patch.dict('sys.modules', {'tool': tool, '_errno': self.err, '_types': types}):
            self.plugin = load_module(
                'obshell_port_check', 'plugins/oceanbase/4.2.1.4/obshell_port_check.py')
            self.pre = load_module(
                'start_check_pre', 'plugins/oceanbase/4.0.0.0/start_check_pre.py')
            self.post = load_module(
                'ocp_tenant_check', 'plugins/oceanbase/4.0.0.0/ocp_tenant_check.py')
        self.socket_check = tool.get_port_socket_inode

    def context(self, ports=(2886, 2886), ips=None, registry=True):
        ips = ips or ['192.0.2.1'] * len(ports)
        servers = [Server('node%d' % i, ip) for i, ip in enumerate(ips)]
        configs = {s: {'home_path': '/ob/node%d' % i, 'obshell_port': port}
                   for i, (s, port) in enumerate(zip(servers, ports))}
        cluster = SimpleNamespace(
            servers=servers, get_server_conf_with_default=configs.__getitem__,
            get_original_global_conf=lambda: {}, get_global_conf=lambda: {})
        clients = {s: Mock() for s in servers}
        for client in clients.values():
            client.execute_command.return_value = SimpleNamespace(stdout='')
        variables = {}
        ctx = SimpleNamespace(
            cluster_config=cluster, clients=clients, stdio=Mock(),
            variables=variables, get_variable=lambda key, default=None: variables.get(key, default),
            set_variable=lambda key, value: variables.update({key: value}),
            return_true=Mock(return_value=True), return_false=Mock(return_value=False),
            components=[])
        # Use the real precheck failure collector, not just a mocked critical().
        self.pre.start_check_pre(ctx)
        variables['port_check'] = True
        if registry:
            variables['servers_port'] = {ip: {} for ip in ips}
        return ctx, servers

    def assert_failed(self, ctx, server, template, *message_parts):
        self.assertFalse(ctx.get_variable('get_success')())
        status = ctx.get_variable('start_check_status')[server]['port']
        self.assertEqual(status.status, self.err.CheckStatus.FAIL)
        self.assertEqual(status.error.code, template.code)
        for part in message_parts:
            self.assertIn(str(part), str(status.error))

    def test_duplicate_obshell_ports_fail_precheck_before_any_listener_exists(self):
        ctx, servers = self.context()
        self.plugin.obshell_port_check(ctx)
        self.assert_failed(ctx, servers[1], self.err.EC_CONFIG_CONFLICT_PORT,
                           '2886', 'node0', 'node1', 'obshell_port')

    def test_start_check_final_gate_blocks_duplicate_ports(self):
        ctx, _ = self.context()
        self.plugin.obshell_port_check(ctx)
        self.assertFalse(self.post.ocp_tenant_check(ctx))

    def test_start_check_final_gate_allows_distinct_ports(self):
        ctx, _ = self.context(ports=(2886, 2887))
        self.plugin.obshell_port_check(ctx)
        self.assertTrue(self.post.ocp_tenant_check(ctx))

    def test_upgrade_without_existing_registry_detects_duplicate_ports(self):
        ctx, servers = self.context(registry=False)
        ctx.variables['port_check'] = False
        self.plugin.obshell_port_check(ctx, upgrade_check=True)
        self.assert_failed(ctx, servers[1], self.err.EC_CONFIG_CONFLICT_PORT)

    def test_missing_ip_entry_detects_duplicate_ports(self):
        ctx, servers = self.context()
        ctx.variables['servers_port'] = {}
        self.plugin.obshell_port_check(ctx)
        self.assert_failed(ctx, servers[1], self.err.EC_CONFIG_CONFLICT_PORT)

    def test_string_and_integer_ports_are_the_same_port(self):
        ctx, servers = self.context(ports=('2886', 2886))
        self.plugin.obshell_port_check(ctx)
        self.assert_failed(ctx, servers[1], self.err.EC_CONFIG_CONFLICT_PORT)

    def test_distinct_ports_on_same_ip_pass(self):
        ctx, _ = self.context(ports=(2886, 2887))
        self.plugin.obshell_port_check(ctx)
        self.assertTrue(ctx.get_variable('get_success')())
        self.assertEqual(self.socket_check.call_count, 2)

    def test_same_port_on_distinct_ips_passes(self):
        ctx, _ = self.context(ips=['192.0.2.1', '192.0.2.2'])
        self.plugin.obshell_port_check(ctx)
        self.assertTrue(ctx.get_variable('get_success')())
        self.assertEqual(self.socket_check.call_count, 2)

    def test_conflicts_with_mysql_and_rpc_ports_still_fail(self):
        for key in ('mysql_port', 'rpc_port'):
            with self.subTest(key=key):
                ctx, servers = self.context(ports=(2886,))
                ctx.variables['servers_port'][servers[0].ip][2886] = {
                    'server': servers[0], 'key': key}
                self.plugin.obshell_port_check(ctx)
                self.assert_failed(ctx, servers[0], self.err.EC_CONFIG_CONFLICT_PORT, key)

    def test_existing_socket_still_fails(self):
        ctx, servers = self.context(ports=(2886,))
        self.socket_check.return_value = ['12345']
        self.plugin.obshell_port_check(ctx)
        self.assert_failed(ctx, servers[0], self.err.EC_CONFLICT_PORT, '2886')

    def test_disabled_port_check_preserves_running_cluster_behavior(self):
        ctx, _ = self.context()
        ctx.variables['port_check'] = False
        self.plugin.obshell_port_check(ctx)
        self.assertTrue(ctx.get_variable('get_success')())
        self.socket_check.assert_not_called()
        for client in ctx.clients.values():
            client.execute_command.assert_not_called()

    def test_live_obshell_is_not_reported_as_occupied(self):
        ctx, servers = self.context(ports=(2886,))
        ctx.clients[servers[0]].execute_command.side_effect = [
            SimpleNamespace(stdout='123'), True]
        self.socket_check.return_value = ['12345']
        self.plugin.obshell_port_check(ctx)
        self.assertTrue(ctx.get_variable('get_success')())
        self.socket_check.assert_not_called()

    def test_stale_pid_does_not_hide_duplicate_ports(self):
        ctx, servers = self.context()
        for client in ctx.clients.values():
            client.execute_command.side_effect = [SimpleNamespace(stdout='123'), False]
        self.plugin.obshell_port_check(ctx)
        self.assert_failed(ctx, servers[1], self.err.EC_CONFIG_CONFLICT_PORT)


if __name__ == '__main__':
    unittest.main(verbosity=2)
