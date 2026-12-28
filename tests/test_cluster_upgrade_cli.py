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

from unittest.mock import Mock

import pytest

from _cmd import ClusterMajorCommand, CLusterUpgradeCommand
from _deploy import DeployConfigStatus, DeployStatus
from _jre import JreError, JreUpgrade
from core import ObdHome


def upgrade(args):
    command = CLusterUpgradeCommand().init('obd cluster upgrade', args.split())
    command.background_telemetry_task = Mock()
    command.parse_command()
    return command


def test_upgrade_help_and_registration():
    cluster = ClusterMajorCommand()
    assert 'upgrade-jre' not in cluster.commands
    help_text = cluster.commands['upgrade'].init('obd cluster upgrade', [])._mk_usage()
    for flag in ('--dependency', '--dep=NAME', '--list', '--check', '--resume', '--rollback', '--skip-check'):
        assert flag in help_text


@pytest.mark.parametrize('selector', ['--dep openjdk-jre', '--dependency=openjdk-jre'])
@pytest.mark.parametrize('action', ['--list', '-V 17.0.21.1_2 --check', '-V 17.0.21.1_2', '--resume', '--rollback'])
def test_dependency_actions_do_not_upgrade_component(selector, action):
    command = upgrade('lab -c ocp-server-ce %s %s' % (selector, action))
    obd = Mock()
    assert command._do_command(obd) == obd.upgrade_jre.return_value
    assert command.opts.component == 'ocp-server-ce'
    assert command.opts.dependency == 'openjdk-jre'
    assert bool(command.opts.version) == ('-V' in action)
    for flag in ('list_versions', 'check', 'resume', 'rollback'):
        assert bool(getattr(command.opts, flag)) == ('--' + flag.split('_')[0] in action)
    obd.upgrade_jre.assert_called_once_with('lab')
    obd.upgrade_cluster.assert_not_called()


@pytest.mark.parametrize('args', [
    '--list', '--check', '--resume', '--rollback', '--dep', '--dependency=',
    '--dep openssl', '--dep openjdk-jre --chekc', '--dependecy=openjdk-jre',
    '--dep openjdk-jre --skip-check', '--dep openjdk-jre --tag latest',
    '--dep openjdk-jre online', '--dep openjdk-jre --disable-oms-backup',
    '--dep openjdk-jre --usable=abc', '--dep openjdk-jre --script-query-timeout 30',
])
def test_invalid_options_cannot_fall_through_to_component_upgrade(args):
    with pytest.raises(SystemExit) as error:
        upgrade('lab -c ocp-server -V 17.0.21.1_2 ' + args)
    assert error.value.code == 2


@pytest.mark.parametrize('action', ['', '--list --check', '--resume --rollback', '--check', '--resume -V 17.0.16_8'])
def test_dependency_mode_validation_before_deployment_changes(action):
    command = upgrade('lab -c ocp-server --dep openjdk-jre ' + action)
    with pytest.raises(JreError, match='Specify -V'):
        JreUpgrade(Mock(), Mock()).run(command.opts)


@pytest.mark.parametrize('args,mode', [
    ('', None),
    ('-c ocp-server -V 4.4.2', None),
    ('-c oceanbase-ce -V 4.3.5.0 --usable=first --disable=second --skip-check --igs -t 90 -e /opt/bin', None),
    ('-c oms --tag v1 -i test-image --dob online', 'online'),
    ('offline -c oms -V 4.3.0 --oms-backup-path /tmp/meta', 'offline'),
])
def test_legacy_upgrade_dispatch_and_options(args, mode):
    command = upgrade('lab ' + args)
    obd = Mock()
    assert command._do_command(obd) == obd.upgrade_cluster.return_value
    obd.upgrade_cluster.assert_called_once_with('lab', mode)
    obd.upgrade_jre.assert_not_called()
    command.background_telemetry_task.assert_called_once_with(obd)
    assert command.cmds == ['lab']
    opts = command.opts
    assert not set(vars(opts)).intersection(command.dependency_options)
    if '--usable' in args:
        assert opts.skip_check and opts.ignore_standby
        assert (opts.usable, opts.disable, opts.script_query_timeout, opts.executer_path) == ('first', 'second', '90', '/opt/bin')
    elif mode == 'online':
        assert opts.disable_oms_backup and (opts.tag, opts.image_name) == ('v1', 'test-image')
    elif mode == 'offline':
        assert opts.oms_backup_path == '/tmp/meta'
    else:
        assert opts.usable == opts.disable == ''
        assert opts.script_query_timeout == ''


def test_component_upgrade_cannot_resume_jre_checkpoint():
    obd = Mock()
    deploy = obd.deploy_manager.get_deploy_config.return_value
    deploy.deploy_info.status = DeployStatus.STATUS_UPRADEING
    deploy.upgrading_component = 'ocp-server-ce'
    deploy.upgrade_ctx = {'operation': 'jre'}
    assert ObdHome.upgrade_cluster(obd, 'lab', None) is False
    obd.load_local_repositories.assert_not_called()
    message = obd._call_stdio.call_args[0][1]
    assert 'obd cluster upgrade lab -c ocp-server-ce --dep openjdk-jre --resume' in message
    assert 'upgrade-jre' not in message


def test_jre_resume_cannot_take_over_component_upgrade():
    command = upgrade('lab -c ocp-server --dep openjdk-jre --resume')
    deploy = Mock()
    deploy.deploy_info.status = DeployStatus.STATUS_UPRADEING
    deploy.deploy_info.config_status = DeployConfigStatus.UNCHNAGE
    deploy.upgrade_ctx = {'upgrade_repositories': []}
    with pytest.raises(JreError, match='matching resume command'):
        JreUpgrade(Mock(), deploy).run(command.opts)
    deploy.update_upgrade_ctx.assert_not_called()
