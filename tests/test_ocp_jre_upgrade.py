# coding: utf-8
# Copyright (c) 2025 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from contextlib import nullcontext
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import _jre
from _deploy import Deploy
from _jre import JreError, JreUpgrade, Node, compatible, java_version, read_pin


OLD = '17.0.16_8'
NEW = '17.0.21.1_2'


@pytest.mark.parametrize('output,expected', [
    ('openjdk version "1.8.0_422"\nRuntime Environment (build 1.8.0_422-b05)', '1.8.0_422'),
    ('openjdk version "17.0.16"\nRuntime Environment (build 17.0.16+8)', OLD),
    ('openjdk version "17.0.21.1"\nRuntime Environment (build 17.0.21.1+2)', NEW),
])
def test_runtime_build(output, expected):
    assert java_version(output) == expected


@pytest.mark.parametrize('output', ['java version "17.0.16"', 'unknown', 'java version "17.0.16-ea"'])
def test_unverifiable_version(output):
    with pytest.raises(JreError):
        java_version(output)


@pytest.mark.parametrize('preferred,version,allowed', [
    (OLD, NEW, True), (OLD, '18.0.0_1', False), (OLD, '1.8.0_422', False),
    ('1.8.0_322', '1.8.0_161', True), ('1.8.0_322', '1.8.0_160', False),
    ('1.8.0_322', NEW, False), (OLD, '../../17.0.18', False),
])
def test_compatibility(preferred, version, allowed):
    assert compatible(version, SimpleNamespace(version=preferred)) is allowed


def controller(tmp_path):
    deploy = Mock(config_dir=str(tmp_path), write_metadata=Deploy.write_metadata)
    action = JreUpgrade(Mock(), deploy)
    action.component = 'ocp-server-ce'
    action.repo = SimpleNamespace(version='4.4.2')
    action.nodes = [Mock(key=key, home='/ocp', root='/ocp/.jre_versions', live='/ocp/jre') for key in 'abc']
    for node in action.nodes:
        node.run.return_value = node.live
    action.ctx = dict(operation='jre', version=NEW, ocp='4.4.2', package='hash', rollback=False, previous_pin={},
                      nodes={n.key: dict(phase='staged', home=n.home, version=OLD,
                                         old=n.root + '/old', target=n.root + '/new') for n in action.nodes})
    return action


def test_rollback_only_touched_nodes_in_reverse_order(tmp_path):
    action = controller(tmp_path)
    events = []

    def change(node, item, restoring):
        events.append((node.key, restoring))
        if node.key == 'b' and not restoring:
            raise JreError('API never recovered')

    action.change = change
    assert not action.execute()
    assert events == [('a', False), ('b', False), ('b', True), ('a', True)]
    action.deploy.stop_upgrade.assert_called_once()
    assert not read_pin(action.deploy, action.component)


def test_resume_skips_completed_node_and_reconciles_active_link(tmp_path):
    action = controller(tmp_path)
    a, b, c = action.nodes
    action.ctx['nodes']['a']['phase'] = 'done'
    action.ctx['nodes']['b']['phase'] = 'switching'
    b.run.return_value = b.root + '/new'
    c.version.return_value = NEW
    c.process.side_effect = ['old', None]
    action.start = Mock()
    assert action.execute()
    a.stop.assert_not_called()
    a.verify.assert_called_with(NEW)
    b.stop.assert_not_called()
    b.switch.assert_not_called()
    b.verify.assert_called_with(NEW, wait=True)
    c.stop.assert_called_once()
    action.start.assert_called_once_with(c)
    assert read_pin(action.deploy, action.component)['version'] == NEW


def test_failed_restore_keeps_checkpoint_and_both_runtimes(tmp_path):
    action = controller(tmp_path)
    action.change = Mock(side_effect=JreError('unreachable'))
    with pytest.raises(JreError):
        action.execute()
    assert action.ctx['rollback']
    assert action.ctx['nodes']['a']['phase'] == 'switching'
    action.deploy.stop_upgrade.assert_not_called()
    for node in action.nodes:
        node.discard.assert_not_called()


def test_unhealthy_peer_blocks_stop(tmp_path):
    action = controller(tmp_path)
    action.nodes[1].healthy.return_value = False
    node = action.nodes[0]
    node.version.return_value = NEW
    with pytest.raises(JreError, match='unhealthy peer'):
        action.change(node, action.ctx['nodes']['a'], False)
    node.stop.assert_not_called()


def test_refuse_topology_change(tmp_path):
    action = controller(tmp_path)
    action.nodes.pop()
    with pytest.raises(JreError):
        action.check_topology()


def test_reject_external_java():
    node = Node(SimpleNamespace(name='n'), Mock(), dict(home_path='/ocp', port=8080, java_bin='/usr/bin/java'))
    with pytest.raises(JreError, match='external'):
        node.check()
    node.client.execute_command.assert_not_called()


def test_deploy_metadata_survives_failed_replace(tmp_path, monkeypatch):
    path = str(tmp_path / 'checkpoint')
    Deploy.write_metadata(path, {'phase': 'switching'})
    monkeypatch.setattr(_jre.os, 'replace', Mock(side_effect=OSError('disk full')))
    with pytest.raises(OSError):
        Deploy.write_metadata(path, {'phase': 'done'})
    assert (tmp_path / 'checkpoint').read_text().strip() == 'phase: switching'


def test_compare_patch_before_build():
    assert _jre.version_key('17.0.21_12') < _jre.version_key(NEW)
    assert _jre.version_key('17.0.21_2') < _jre.version_key('17.0.21_12')
    assert _jre.version_key('1.8.0_322') < _jre.version_key('1.8.0_422')


def test_resume_interrupted_first_directory_migration(tmp_path):
    node = Node(SimpleNamespace(name='n'), Mock(), dict(home_path=str(tmp_path), port=8080))
    node.run = lambda command: subprocess.run(command, shell=True, check=True)
    old = tmp_path / 'jre'
    versions = tmp_path / '.jre_versions'
    backup = versions / ('a' * 32)
    target = versions / ('b' * 32)
    for directory in [old, target]:
        (directory / 'bin').mkdir(parents=True)
        (directory / 'bin/java').touch(mode=0o755)
    old.rename(backup)
    node.switch(str(target), str(backup))
    assert old.resolve() == target
    node.switch(str(backup), str(backup))
    assert old.resolve() == backup
    node.discard(str(target))
    assert not target.exists()
    assert (old / 'bin/java').exists()


def test_precheck_failure_cleans_staged_nodes_without_stop(tmp_path, monkeypatch):
    action = controller(tmp_path)
    action.pin = {}
    action.check_security_files = Mock()
    a, b, c = action.nodes
    a.run.return_value = a.live
    b.run.return_value = b.live
    b.stage.side_effect = JreError('disk full')
    _mock_archive(monkeypatch)
    with pytest.raises(JreError, match='disk full'):
        action.prepare(NEW, {n.key: OLD for n in action.nodes})
    a.discard.assert_called_once_with(a.stage.call_args[0][0])
    c.stage.assert_not_called()
    for node in action.nodes:
        node.stop.assert_not_called()


def _mock_archive(monkeypatch):
    archive = Mock(return_value=nullcontext((Mock(md5='hash'), ('archive',))))
    monkeypatch.setattr(_jre, 'runtime_archive', archive)
    return archive


def test_scale_out_uses_pinned_package_for_new_node_only(tmp_path, monkeypatch):
    action = controller(tmp_path)
    obd = action.obd
    obd.deploy = action.deploy
    pin = dict(version=NEW, package='hash')
    Deploy.write_metadata(_jre.pin_path(obd.deploy, action.component), pin)
    cluster = Mock(servers=['old', 'new'], added_servers=['new'])
    obd.deploy.deploy_config.components = {action.component: cluster}
    obd.get_clients.return_value = {'new': Mock()}
    node = Mock(java='java', root='/ocp/.jre_versions', live='/ocp/jre')
    node.run.return_value = ''
    monkeypatch.setattr(_jre, 'Node', Mock(return_value=node))
    archive = _mock_archive(monkeypatch)
    assert _jre.inherit_runtime(obd, SimpleNamespace(name=action.component),
                                    {_jre.const.COMP_JRE: SimpleNamespace(version=OLD)})
    archive.assert_called_once_with(obd, NEW, 'hash')
    node.stage.assert_called_once()
    assert node.run.call_args[0][0] == 'ln -sT %s /ocp/jre' % node.stage.call_args[0][0]


def test_restore_retry_does_not_repeat_completed_restores(tmp_path):
    action = controller(tmp_path)
    action.ctx['rollback'] = True
    for key, phase in zip('abc', ['done', 'switching', 'restored']):
        action.ctx['nodes'][key]['phase'] = phase
    action.change = Mock()
    assert action.execute()
    assert [call[0][0].key for call in action.change.call_args_list] == ['b', 'a']
    assert all(call[0][2] for call in action.change.call_args_list)


def test_resume_refuses_unexpected_link_before_stop(tmp_path):
    action = controller(tmp_path)
    node = action.nodes[0]
    node.run.return_value = '/changed'
    with pytest.raises(JreError, match='link changed'):
        action.change(node, action.ctx['nodes']['a'], False)
    node.stop.assert_not_called()
    node.switch.assert_not_called()


def test_customized_trust_store_fails_before_stop(tmp_path):
    from io import BytesIO
    from unittest.mock import MagicMock
    action = controller(tmp_path)
    action.pin = {}
    rpm = MagicMock()
    action.obd.mirror_manager.get_best_pkg.return_value = rpm
    rpm.version = OLD
    rpm.open.return_value.__enter__.return_value.extractfile.return_value = BytesIO(b'original')
    node = action.nodes[0]
    node.run.return_value = 'changed /ocp/jre/lib/security/cacerts'
    with pytest.raises(JreError, match='customized lib/security/cacerts'):
        action.check_security_files(node, OLD)
    node.stop.assert_not_called()
