"""Regression coverage for shared-storage zone preparation during expansion."""
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('scale_out_plugin', ROOT / 'plugins/oceanbase/3.1.0/scale_out.py')
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)
INFO = 's3://data?host=http://10.0.0.1:9000&access_id=user&access_key=a+b/=&s3_region=region&max_iops=1000&max_bandwidth=1GB'


class Cursor:
    def __init__(self, existing=False, states=None, fail_add=False, inactive=False):
        self.existing = existing
        self.states = [] if states is None else states
        self.fail_add = fail_add
        self.inactive = inactive or not existing
        self.pending_reads = 0
        self.events = []

    def fetchone(self, sql, args=None):
        if '__all_zone' in sql:
            return {'info': 'default_region'} if 'name = "region"' in sql or self.existing else None
        if 'DBA_OB_ZONES' in sql:
            return {'status': 'INACTIVE' if self.inactive else 'ACTIVE'}
        if '__all_server' in sql:
            return None
        raise AssertionError(sql)

    def fetchall(self, sql, args=None):
        if 'DBA_OB_ZONE_STORAGE' in sql:
            self.events.append('storage-query')
            if self.pending_reads:
                self.pending_reads -= 1
                self.events.append('pending')
                return [{'state': 'ADDING'}]
            return [{'state': state} for state in self.states]
        return [{'svr_ip': '10.0.0.2', 'inner_port': 2881}]

    def execute(self, sql, args=None):
        self.events.append((sql, args))
        if 'add shared_storage_dest' in sql:
            if self.fail_add:
                return False
            self.states = ['ADDED']
            self.pending_reads = 1
        return True


def context(shared=True):
    # Server keys in the plugin are hashable.
    server = type('Server', (), {'ip': '10.0.0.2'})()
    conf = {'mode': 'shared_storage', 'shared_storage_info': INFO} if shared else {}
    cluster = SimpleNamespace(name='oceanseek' if shared else 'oceanbase-ce', added_servers=[server],
                              get_global_conf=lambda: conf,
                              get_server_conf_with_default=lambda _: {'zone': 'zone2', 'rpc_port': 2882, 'mysql_port': 2881})
    return SimpleNamespace(cluster_config=cluster, options=SimpleNamespace(scale_out_timeout=5),
                           stdio=MagicMock(), return_true=lambda: True)


class SharedStorageScaleOutTest(unittest.TestCase):
    def run_scale(self, cursor, shared=True):
        with patch.object(plugin.time, 'sleep'):
            return plugin.scale_out(context(shared), cursor=cursor)

    def test_new_zone_prepares_storage_before_start_and_add_server(self):
        cursor = Cursor()
        self.assertTrue(self.run_scale(cursor))
        statements = [e[0] for e in cursor.events if isinstance(e, tuple)]
        self.assertEqual([s.split(' ')[3] for s in statements], ['zone', 'shared_storage_dest', 'zone', 'server'])
        storage = next(e for e in cursor.events if isinstance(e, tuple) and 'shared_storage_dest' in e[0])
        self.assertEqual(storage[1], ('s3://data?host=http://10.0.0.1:9000&s3_region=region',
                                     'access_id=user&access_key=a+b/=', 'max_iops=1000&max_bandwidth=1GB', 'zone2'))
        self.assertLess(cursor.events.index('pending'), cursor.events.index(next(e for e in cursor.events if isinstance(e, tuple) and 'start zone' in e[0])))

    def test_retry_existing_zone_without_storage_is_repaired(self):
        cursor = Cursor(existing=True, inactive=True)
        self.assertTrue(self.run_scale(cursor))
        statements = [e[0] for e in cursor.events if isinstance(e, tuple)]
        self.assertFalse(any('add zone' in s for s in statements))
        self.assertTrue(any('add shared_storage_dest' in s for s in statements))
        self.assertTrue(any('start zone' in s for s in statements))

    def test_same_zone_does_not_add_storage_or_start_active_zone(self):
        cursor = Cursor(existing=True, states=['ADDED'])
        self.assertTrue(self.run_scale(cursor))
        self.assertEqual([e[0].split(' ')[3] for e in cursor.events if isinstance(e, tuple)], ['server'])

    def test_non_shared_cluster_does_not_query_storage(self):
        cursor = Cursor()
        self.assertTrue(self.run_scale(cursor, shared=False))
        self.assertNotIn('storage-query', cursor.events)
        self.assertEqual([e[0].split(' ')[3] for e in cursor.events if isinstance(e, tuple)], ['zone', 'zone', 'server'])

    def test_storage_failure_does_not_start_zone_or_add_server(self):
        cursor = Cursor(fail_add=True)
        self.assertFalse(self.run_scale(cursor))
        self.assertFalse(any('start zone' in e[0] or 'add server' in e[0] for e in cursor.events if isinstance(e, tuple)))

    def test_storage_timeout_does_not_add_again(self):
        cursor = Cursor(existing=True, states=['ADDING'])
        self.assertFalse(plugin._ensure_shared_storage(cursor, 'zone2', INFO, 0, MagicMock()))
        self.assertFalse(any(isinstance(e, tuple) for e in cursor.events))

    def test_unusable_storage_is_rejected(self):
        cursor = Cursor(existing=True, states=['DELETING'])
        self.assertFalse(plugin._ensure_shared_storage(cursor, 'zone2', INFO, 5, MagicMock()))

    def test_ready_storage_does_not_require_config_to_be_reparsed(self):
        cursor = Cursor(existing=True, states=['ROTATED'])
        self.assertTrue(plugin._ensure_shared_storage(cursor, 'zone2', None, 5, MagicMock()))

    def test_default_and_numeric_bandwidth_have_units(self):
        info = 's3://data?host=http://minio&access_id=user&access_key=key'
        self.assertEqual(plugin._shared_storage_arguments(info)[2], 'max_iops=0&max_bandwidth=0B')
        self.assertEqual(plugin._shared_storage_arguments(info+'&max_bandwidth=2048')[2], 'max_iops=0&max_bandwidth=2048B')

    def test_missing_credentials_do_not_leak_config(self):
        with self.assertRaises(ValueError) as raised:
            plugin._shared_storage_arguments('s3://data?host=http://minio&access_key=private-value')
        self.assertNotIn('private-value', str(raised.exception))


if __name__ == '__main__':
    unittest.main()
