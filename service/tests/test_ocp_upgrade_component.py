# coding: utf-8

import unittest
from types import SimpleNamespace
from unittest import mock

from _deploy import DeployStatus
from service.handler.service_info_handler import ServiceInfoHandler
from service.model.database import DatabaseConnection


class OcpUpgradeComponentTest(unittest.TestCase):

    def get_info(self, components=None, status=DeployStatus.STATUS_RUNNING, version='4.6.1'):
        handler = object.__new__(ServiceInfoHandler.__wrapped__)
        handler._context = {'connection_info': {}, 'meta': {}, 'monitor': {}}
        handler._obd = mock.Mock()
        deploy = None
        if components is not None:
            deploy = SimpleNamespace(
                deploy_info=SimpleNamespace(status=status),
                deploy_config=SimpleNamespace(components=components, user=SimpleNamespace(username='admin')))
        get_deploy = handler.obd.deploy_manager.get_deploy_config
        get_deploy.return_value = deploy
        metadb = DatabaseConnection(cluster_name='myocp', user='root@obd_ocp_meta')
        with mock.patch('service.handler.service_info_handler.Cursor') as cursor:
            cursor.return_value.fetchone.side_effect = [
                {'value': 'monitor@obd_ocp_monitor'}, {'value': version}]
            cursor.return_value.fetchall.return_value = [
                {'id': '10.0.0.1:8080'}, {'id': '10.0.0.2:8080'}]
            info = handler.get_component_agent(metadb)
        get_deploy.assert_called_once_with('myocp')
        return info

    def test_enterprise_ocp_with_community_metadb(self):
        info = self.get_info({'ocp-server': {}, 'oceanbase-ce': {}})
        self.assertEqual(len(info.component), 1)
        self.assertEqual(info.component[0].name, 'ocp-server')
        self.assertEqual(info.component[0].ip, ['10.0.0.1', '10.0.0.2'])
        self.assertEqual(info.ocp_version, '4.6.1')
        self.assertEqual(info.user, 'admin')
        self.assertFalse(info.tips)

    def test_upgrading_enterprise_ocp(self):
        info = self.get_info({'ocp-server': {}}, DeployStatus.STATUS_UPRADEING)
        self.assertEqual(info.component[0].name, 'ocp-server')

    def test_community_ocp_with_enterprise_metadb(self):
        info = self.get_info({'ocp-server-ce': {}, 'oceanbase': {}})
        self.assertEqual(info.component[0].name, 'ocp-server-ce')
        self.assertEqual(info.user, 'admin')

    def test_legacy_community_ocp_with_unsuffixed_component(self):
        for version in ('4.0.3', '4.2.0', '4.2.1'):
            with self.subTest(version=version):
                info = self.get_info({'ocp-server': {}}, version=version)
                self.assertEqual(info.component[0].name, 'ocp-server-ce')

    def test_modern_unsuffixed_component(self):
        info = self.get_info({'ocp-server': {}}, version='4.2.2')
        self.assertEqual(info.component[0].name, 'ocp-server')

    def test_stopped_deployment_is_ignored(self):
        info = self.get_info({'ocp-server': {}}, DeployStatus.STATUS_STOPPED)
        self.assertEqual(info.component[0].name, 'ocp-server-ce')
        self.assertEqual(info.user, '')

    def test_no_local_deployment_keeps_previous_response(self):
        info = self.get_info()
        self.assertEqual(info.component[0].name, 'ocp-server-ce')
        self.assertEqual(info.user, '')
