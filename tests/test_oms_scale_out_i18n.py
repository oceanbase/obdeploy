from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import oms_scale_out
from _deploy import DeployConfigStatus, DeployStatus
from service.handler.oms_handler import OmsHandler


@pytest.mark.parametrize(
    'running, config_pending, pending, reason_code, reason',
    [
        (True, False, None, None, None),
        (False, False, None, 'DEPLOYMENT_NOT_RUNNING', '仅运行中的 OMS 部署支持扩容。'),
        (True, True, None, 'DEPLOYMENT_CONFIG_PENDING', '请先使待生效的部署配置生效。'),
        (False, True, {'operation_id': 'task-1'}, 'OPERATION_PENDING', '扩容任务 task-1 正在处理。'),
    ],
)
def test_scale_out_context_reason(running, config_pending, pending, reason_code, reason):
    component = Mock()
    component.get_global_conf.return_value = {'regions': []}
    deploy = SimpleNamespace(
        deploy_info=SimpleNamespace(
            status=DeployStatus.STATUS_RUNNING if running else DeployStatus.STATUS_STOPPED,
            config_status=DeployConfigStatus.NEED_RELOAD if config_pending else DeployConfigStatus.UNCHNAGE,
        ),
        deploy_config=SimpleNamespace(components={'oms': component}),
    )
    coordinator = Mock(deploy=deploy, component_name='oms')
    coordinator.find_pending.return_value = pending
    handler = object.__new__(OmsHandler.__wrapped__)
    handler._scale_out_coordinator = Mock(return_value=coordinator)

    context = handler.get_scale_out_context('example')
    assert context['reason'] == reason
    assert context['reason_code'] == reason_code
    assert context['can_start'] == (reason is None)
    assert context['operation_id'] == (pending['operation_id'] if pending else None)


@pytest.mark.parametrize(
    'host, expected_code, expected_detail',
    [
        ('127.0.0.1', 'METADB_REMOTE_ADDRESS_REQUIRED',
         'Configure a MetaDB address reachable from the new OMS nodes.'),
        ('192.0.2.11', None, 'Connection timed out'),
    ],
)
def test_scale_out_metadb_precheck_error_context(monkeypatch, host, expected_code, expected_detail):
    component = Mock()
    component.get_global_conf_with_default.return_value = {'oms_meta_host': host}
    deploy = SimpleNamespace(deploy_config=SimpleNamespace(components={'oms': component}))
    coordinator = oms_scale_out.OmsScaleOutCoordinator.__new__(oms_scale_out.OmsScaleOutCoordinator)
    coordinator.deploy = deploy
    coordinator.component_name = 'oms'
    monkeypatch.setattr(oms_scale_out, 'read_shared_metadata', Mock(side_effect=RuntimeError('Connection timed out')))

    result = coordinator.precheck([], {'operation': {}, 'servers': [{'ip': '192.0.2.12'}]})
    metadb = next(check for check in result['checks'] if check['name'] == 'metadb')
    assert metadb['result'] == 'FAILED'
    assert metadb['message'] == 'MetaDB is unreachable: ' + expected_detail
    assert metadb['detail'] == expected_detail
    assert metadb['message_code'] == expected_code
