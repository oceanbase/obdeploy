# coding: utf-8

import json
import os
import tempfile
import unittest
from unittest import mock

from service.common import util
from service.handler.oms_handler import OmsHandler
from ssh import LocalClient


class WebCommandInjectionTest(unittest.TestCase):

    def test_telemetry_passes_web_values_as_literal_argv(self):
        name = "cluster; touch /tmp/obd-telemetry-injected; #"
        data = {"error_messages": "value'$(touch /tmp/obd-data-injected)"}

        with mock.patch.object(
                LocalClient, 'execute_command_background_argv') as execute:
            util.post_telemetry_background(name, data)

        execute.assert_called_once_with([
            'obd', 'telemetry', 'post', name, '--data', json.dumps(data)
        ])

    def test_background_argv_never_invokes_a_shell(self):
        argv = ['obd', 'telemetry', 'post', 'name; touch marker', '--data', '{}']

        with mock.patch('ssh.Popen') as popen:
            ret = LocalClient.execute_command_background_argv(argv)

        self.assertTrue(ret)
        popen.assert_called_once_with(
            argv,
            env=None,
            shell=False,
            stdin=mock.ANY,
            stdout=mock.ANY,
            stderr=mock.ANY,
            start_new_session=True,
        )

    def test_oms_backup_treats_shell_metacharacters_as_path_text(self):
        handler = object.__new__(OmsHandler.__wrapped__)
        with tempfile.TemporaryDirectory() as root:
            marker = os.path.join(root, 'injected')
            backup_path = os.path.join(root, 'backup') + \
                "; touch {0}; #' literal".format(marker)

            with mock.patch('service.handler.oms_handler.shutil.disk_usage') as usage:
                usage.return_value.free = 3 << 30
                result = handler.meta_info_backup(backup_path, pre_check=True)

            self.assertEqual({'error': '', 'success': True}, result)
            self.assertFalse(os.path.exists(marker))
            self.assertFalse(os.path.exists(backup_path))

    def test_oms_backup_ignores_expected_filesystem_entries(self):
        handler = object.__new__(OmsHandler.__wrapped__)
        with tempfile.TemporaryDirectory() as root:
            backup_path = os.path.join(root, 'backup')
            os.makedirs(os.path.join(backup_path, 'lost+found'))
            with open(os.path.join(backup_path, '.DS_Store'), 'w') as f:
                f.write('ignored')

            with mock.patch('service.handler.oms_handler.shutil.disk_usage') as usage:
                usage.return_value.free = 3 << 30
                result = handler.meta_info_backup(backup_path, pre_check=True)

            self.assertEqual({'error': '', 'success': True}, result)
            self.assertFalse(os.path.exists(backup_path))

    def test_oms_backup_cleanup_failure_preserves_previous_success_semantics(self):
        handler = object.__new__(OmsHandler.__wrapped__)
        with tempfile.TemporaryDirectory() as root:
            backup_path = os.path.join(root, 'mount-point')
            os.makedirs(backup_path)

            with mock.patch('service.handler.oms_handler.shutil.disk_usage') as usage, \
                    mock.patch('service.handler.oms_handler.shutil.rmtree',
                               side_effect=PermissionError('protected')):
                usage.return_value.free = 3 << 30
                result = handler.meta_info_backup(backup_path, pre_check=True)

            self.assertEqual({'error': '', 'success': True}, result)
            self.assertTrue(os.path.isdir(backup_path))

    def test_oms_backup_returns_directory_inspection_errors(self):
        handler = object.__new__(OmsHandler.__wrapped__)
        with tempfile.TemporaryDirectory() as root:
            backup_path = os.path.join(root, 'protected')
            os.makedirs(backup_path)

            with mock.patch('service.handler.oms_handler.os.listdir',
                            side_effect=PermissionError('cannot inspect')):
                result = handler.meta_info_backup(backup_path, pre_check=True)

            self.assertIn('cannot inspect', result['error'])
            self.assertFalse(result['success'])
            self.assertTrue(os.path.isdir(backup_path))

    def test_oms_backup_keeps_symlink_target_and_removes_only_link(self):
        handler = object.__new__(OmsHandler.__wrapped__)
        with tempfile.TemporaryDirectory() as root:
            target = os.path.join(root, 'target')
            backup_path = os.path.join(root, 'backup-link')
            os.makedirs(target)
            target_file = os.path.join(target, 'keep.txt')
            with open(target_file, 'w') as f:
                f.write('keep')
            os.symlink(target, backup_path)

            with mock.patch('service.handler.oms_handler.shutil.disk_usage') as usage:
                usage.return_value.free = 3 << 30
                result = handler.meta_info_backup(backup_path, pre_check=True)

            self.assertEqual({'error': '', 'success': True}, result)
            self.assertFalse(os.path.lexists(backup_path))
            self.assertTrue(os.path.exists(target_file))

    def test_oms_backup_reports_low_space_without_running_workflow(self):
        handler = object.__new__(OmsHandler.__wrapped__)
        handler._obd = mock.Mock()
        with tempfile.TemporaryDirectory() as root:
            backup_path = os.path.join(root, 'backup')

            with mock.patch('service.handler.oms_handler.shutil.disk_usage') as usage:
                usage.return_value.free = (2 << 30) - 1
                result = handler.meta_info_backup(backup_path, pre_check=False)

            self.assertEqual(
                'backup_path is not enough space. (need: 2G)', result['error'])
            self.assertFalse(result['success'])
            self.assertTrue(os.path.isdir(backup_path))
            handler.obd.run_workflow.assert_not_called()

    def test_oms_backup_forwards_the_original_path_to_workflow(self):
        handler = object.__new__(OmsHandler.__wrapped__)
        handler._obd = mock.Mock()
        handler.obd.get_workflows.return_value = ['meta-backup']
        handler.obd.run_workflow.return_value = True
        with tempfile.TemporaryDirectory() as root:
            backup_path = os.path.join(root, "backup ' with spaces")

            with mock.patch('service.handler.oms_handler.shutil.disk_usage') as usage:
                usage.return_value.free = 3 << 30
                result = handler.meta_info_backup(backup_path, pre_check=False)

            self.assertEqual({'error': '', 'success': True}, result)
            handler.obd.run_workflow.assert_called_once_with(
                ['meta-backup'], **{'oms-ce': {'backup_path': backup_path}})

    def test_oms_backup_preserves_non_empty_directory_check(self):
        handler = object.__new__(OmsHandler.__wrapped__)
        with tempfile.TemporaryDirectory() as root:
            backup_path = os.path.join(root, 'backup with spaces')
            os.makedirs(backup_path)
            with open(os.path.join(backup_path, 'keep.txt'), 'w') as f:
                f.write('keep')

            result = handler.meta_info_backup(backup_path, pre_check=True)

            self.assertEqual('backup_path is exist and not empty', result['error'])
            self.assertFalse(result['success'])
            self.assertTrue(os.path.exists(os.path.join(backup_path, 'keep.txt')))


if __name__ == '__main__':
    unittest.main()
