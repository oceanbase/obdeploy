import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from _rpm import PackageInfo, Release, Version
from _tool import TOOL_OB_LOADER_DUMPER, ToolManager


class RepositoryManager:
    def get_repository(self, *args, **kwargs):
        repository = MagicMock()
        repository.arch = 'noarch'
        repository.size = 1024
        return repository


class Repository:
    def __init__(self, path, version, release, package_hash):
        self.repository_dir = str(path)
        self.version = Version(version)
        self.release = Release(release)
        self.hash = package_hash


def create_loader_repository(root, version, default_value, valid=True):
    repository = root / ('repository-' + version)
    (repository / 'bin').mkdir(parents=True)
    (repository / 'conf').mkdir()
    for command in ('obloader', 'obdumper'):
        command_path = repository / 'bin' / command
        exit_code = '0' if valid else '1'
        command_path.write_text(
            '#!/bin/sh\n'
            'if [ "${1:-}" = "--help" ]; then exit %s; fi\n'
            'printf "%%s|%%s\\n" "%s" "${OBD_TOOL_DATA_DIR:-}"\n'
            % (exit_code, version)
        )
        command_path.chmod(0o755)
    (repository / 'conf' / 'session.config.json').write_text(default_value)
    return repository


def test_tool_aliases_resolve_to_one_package(tmp_path):
    manager = ToolManager(str(tmp_path / '.obd'), RepositoryManager())

    assert manager.get_tool_offical_name('obloader') == TOOL_OB_LOADER_DUMPER
    assert manager.get_tool_offical_name('obdumper') == TOOL_OB_LOADER_DUMPER
    assert manager.get_tool_offical_name(TOOL_OB_LOADER_DUMPER) == TOOL_OB_LOADER_DUMPER


def test_versioned_update_preserves_user_data_and_switches_current(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    obd_home = home / '.obd'
    prefix = home / 'tools'
    install_path = prefix / TOOL_OB_LOADER_DUMPER
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    stdio = MagicMock()
    manager = ToolManager(str(obd_home), RepositoryManager(), stdio=stdio)
    tool = manager.create_tool_config(TOOL_OB_LOADER_DUMPER)

    first_source = create_loader_repository(tmp_path, '4.3.7', 'default-v1')
    first_repository = Repository(first_source, '4.3.7', '1', 'hash-v1')
    first_version = manager.stage_versioned_tool(tool, first_repository, str(install_path))

    assert manager.validate_versioned_tool(tool.name, first_version)
    assert manager.activate_versioned_tool(tool, str(install_path), first_version)
    assert tool.save_config('4.3.7', 'hash-v1', str(install_path), release='1')
    assert tool.config.release == '1'

    user_config = obd_home / 'tool-data' / tool.name / 'conf' / 'session.config.json'
    user_config.write_text('user-customized')

    second_source = create_loader_repository(tmp_path, '4.3.8', 'default-v2')
    second_repository = Repository(second_source, '4.3.8', '2', 'hash-v2')
    second_version = manager.stage_versioned_tool(tool, second_repository, str(install_path))

    assert manager.validate_versioned_tool(tool.name, second_version)
    assert manager.activate_versioned_tool(tool, str(install_path), second_version)
    assert os.path.realpath(install_path / 'current') == os.path.realpath(second_version)
    assert Path(first_version).is_dir()
    assert user_config.read_text() == 'user-customized'
    assert (
        obd_home / 'tool-data' / tool.name / 'defaults' / '4.3.8-2' /
        'conf' / 'session.config.json'
    ).read_text() == 'default-v2'

    output = subprocess.check_output(
        [str(obd_home / 'bin' / 'obloader')], text=True
    ).strip()
    assert output == '4.3.8|%s' % (obd_home / 'tool-data' / tool.name)


def test_failed_validation_does_not_change_active_version(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    manager = ToolManager(str(home / '.obd'), RepositoryManager(), stdio=MagicMock())
    tool = manager.create_tool_config(TOOL_OB_LOADER_DUMPER)
    install_path = home / 'tools' / tool.name

    valid_source = create_loader_repository(tmp_path, '4.3.7', 'default-v1')
    valid_version = manager.stage_versioned_tool(
        tool, Repository(valid_source, '4.3.7', '1', 'hash-v1'), str(install_path)
    )
    assert manager.validate_versioned_tool(tool.name, valid_version)
    assert manager.activate_versioned_tool(tool, str(install_path), valid_version)

    invalid_source = create_loader_repository(tmp_path, '4.3.8', 'default-v2', valid=False)
    invalid_version = manager.stage_versioned_tool(
        tool, Repository(invalid_source, '4.3.8', '1', 'hash-v2'), str(install_path)
    )
    assert not manager.validate_versioned_tool(tool.name, invalid_version)
    assert os.path.realpath(install_path / 'current') == os.path.realpath(valid_version)


def test_existing_version_release_is_never_overwritten(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    manager = ToolManager(str(home / '.obd'), RepositoryManager(), stdio=MagicMock())
    tool = manager.create_tool_config(TOOL_OB_LOADER_DUMPER)
    install_path = home / 'tools' / tool.name
    source = create_loader_repository(tmp_path, '4.3.7', 'default-v1')
    repository = Repository(source, '4.3.7', '1', 'hash-v1')
    version_path = manager.stage_versioned_tool(tool, repository, str(install_path))
    marker = Path(version_path) / 'installed-marker'
    marker.write_text('keep')

    replacement_source = create_loader_repository(tmp_path, '4.3.7-rebuilt', 'changed')
    replacement = Repository(replacement_source, '4.3.7', '1', 'different-hash')

    assert manager.stage_versioned_tool(tool, replacement, str(install_path)) is None
    assert marker.read_text() == 'keep'


def test_restore_switches_back_after_post_activation_failure(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    manager = ToolManager(str(home / '.obd'), RepositoryManager(), stdio=MagicMock())
    tool = manager.create_tool_config(TOOL_OB_LOADER_DUMPER)
    install_path = home / 'tools' / tool.name
    first_source = create_loader_repository(tmp_path, '4.3.7', 'default-v1')
    first_version = manager.stage_versioned_tool(
        tool, Repository(first_source, '4.3.7', '1', 'hash-v1'), str(install_path)
    )
    assert manager.activate_versioned_tool(tool, str(install_path), first_version)

    second_source = create_loader_repository(tmp_path, '4.3.8', 'default-v2')
    second_version = manager.stage_versioned_tool(
        tool, Repository(second_source, '4.3.8', '1', 'hash-v2'), str(install_path)
    )
    previous_version = manager.get_active_version_path(str(install_path))
    assert manager.activate_versioned_tool(tool, str(install_path), second_version)

    assert manager.restore_versioned_tool(tool, str(install_path), previous_version)
    assert os.path.realpath(install_path / 'current') == os.path.realpath(first_version)
    assert subprocess.check_output(
        [str(home / '.obd' / 'bin' / 'obloader')], text=True
    ).startswith('4.3.7|')


def test_uninstall_preserves_data_unless_purge_is_requested(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    manager = ToolManager(str(home / '.obd'), RepositoryManager(), stdio=MagicMock())
    tool = manager.create_tool_config(TOOL_OB_LOADER_DUMPER)
    install_path = home / 'tools' / tool.name
    source = create_loader_repository(tmp_path, '4.3.7', 'default-v1')
    version_path = manager.stage_versioned_tool(
        tool, Repository(source, '4.3.7', '1', 'hash-v1'), str(install_path)
    )
    assert manager.activate_versioned_tool(tool, str(install_path), version_path)
    assert tool.save_config('4.3.7', 'hash-v1', str(install_path), release='1')
    data_path = Path(manager.get_tool_data_path(tool.name))

    assert manager.uninstall_tool(tool)
    assert data_path.is_dir()
    install_path.mkdir(parents=True)
    assert manager.uninstall_tool(tool, purge_data=True)
    assert not data_path.exists()


def test_launcher_quotes_obd_home_path(tmp_path, monkeypatch):
    home = tmp_path / "home with $dollar ' quote"
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    manager = ToolManager(str(home / '.obd'), RepositoryManager(), stdio=MagicMock())
    tool = manager.create_tool_config(TOOL_OB_LOADER_DUMPER)
    install_path = tmp_path / 'tools' / tool.name
    source = create_loader_repository(tmp_path, '4.3.7', 'default-v1')
    version_path = manager.stage_versioned_tool(
        tool, Repository(source, '4.3.7', '1', 'hash-v1'), str(install_path)
    )

    assert manager.activate_versioned_tool(tool, str(install_path), version_path)
    output = subprocess.check_output(
        [str(home / '.obd' / 'bin' / 'obloader')], text=True
    ).strip()
    assert output == '4.3.7|%s' % (home / '.obd' / 'tool-data' / tool.name)


def test_update_detects_new_rpm_release_and_ignores_same_package(tmp_path):
    manager = ToolManager(str(tmp_path / '.obd'), RepositoryManager(), stdio=MagicMock())
    tool = manager.create_tool_config(TOOL_OB_LOADER_DUMPER)
    assert tool.save_config('4.3.7', 'hash-v1', str(tmp_path / 'tool'), release='1')

    same = PackageInfo(tool.name, '4.3.7', '1', 'noarch', 'hash-v1', 1)
    repackaged = PackageInfo(tool.name, '4.3.7', '2', 'noarch', 'hash-v2', 1)

    assert not manager.check_if_avaliable_update(tool, same)
    assert manager.check_if_avaliable_update(tool, repackaged)


def make_core_home(tmp_path, monkeypatch):
    from core import ObdHome
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    obd = object.__new__(ObdHome)
    obd._call_stdio = MagicMock(return_value=True)
    obd.print_tools = MagicMock()
    obd._tool_manager = ToolManager(str(home / '.obd'), RepositoryManager(), stdio=MagicMock())
    obd._mirror_manager = MagicMock()
    obd._plugin_manager = MagicMock()
    obd._repository_manager = MagicMock()
    obd.check_requirement = MagicMock(return_value=True)
    return obd, home


def set_core_package(obd, tmp_path, version, release='1', valid=True):
    source = create_loader_repository(tmp_path, version, 'default-' + version, valid=valid)
    repo = Repository(source, version, release, 'hash-' + version + '-' + release)
    repo.load_pkg = MagicMock(return_value=True)
    pkg = PackageInfo(TOOL_OB_LOADER_DUMPER, version, release, 'noarch', repo.hash, 1)
    obd._mirror_manager.get_best_pkg.return_value = pkg
    obd._repository_manager.create_instance_repository.return_value = repo
    plugin = obd._plugin_manager.get_best_plugin.return_value
    plugin.file_map.return_value = {'tool': object()}
    plugin.requirement_map.return_value = {'jre': object()}
    return repo


def test_core_install_failure_can_be_retried(tmp_path, monkeypatch):
    obd, home = make_core_home(tmp_path, monkeypatch)
    install_path = str(home / 'tools' / TOOL_OB_LOADER_DUMPER)
    set_core_package(obd, tmp_path, '4.3.7')
    obd.check_requirement.return_value = False
    assert not obd._install_tool(TOOL_OB_LOADER_DUMPER, '4.3.7', False, install_path)
    assert not obd.tool_manager.is_tool_install(TOOL_OB_LOADER_DUMPER)
    assert not (Path(install_path) / 'current').exists()
    obd.check_requirement.return_value = True
    assert obd._install_tool(TOOL_OB_LOADER_DUMPER, '4.3.7', False, install_path)
    assert (Path(install_path) / 'current').is_dir()


def test_core_update_failures_preserve_config_current_and_all_launchers(tmp_path, monkeypatch):
    from _tool import Tool
    from unittest.mock import patch

    for failure in ('profile', 'config', 'dependency', 'validation'):
        for move_prefix in (False, True):
            case = tmp_path / ('%s-%s' % (failure, move_prefix))
            case.mkdir()
            obd, home = make_core_home(case, monkeypatch)
            manager = obd.tool_manager
            old_install = str(home / 'tools' / TOOL_OB_LOADER_DUMPER)
            set_core_package(obd, case, '4.3.7')
            assert obd._install_tool(TOOL_OB_LOADER_DUMPER, '4.3.7', False, old_install)
            tool = manager.get_tool_config_by_name(TOOL_OB_LOADER_DUMPER)
            old_config = Path(tool.config_path).read_bytes()
            old_current = manager.get_active_version_path(old_install)
            central_link = home / '.obd/bin/obloader'
            old_launcher = os.readlink(central_link)
            target = str(home / ('new-tools' if move_prefix else 'tools') / tool.name)
            set_core_package(obd, case, '4.3.8', valid=failure != 'validation')
            if failure == 'profile':
                profile = home / '.bash_profile'
                profile.unlink()
                profile.mkdir()
            elif failure == 'dependency':
                obd.check_requirement.return_value = False
            with patch.object(Tool, 'save_config', return_value=False) if failure == 'config' else patch.object(obd, 'print_tools'):
                assert not obd._update_tool(tool, '4.3.8', False, target)
            assert Path(tool.config_path).read_bytes() == old_config
            assert manager.get_active_version_path(old_install) == old_current
            assert os.readlink(central_link) == old_launcher
            assert subprocess.check_output([str(central_link)], text=True).startswith('4.3.7|')
            assert not Path(manager.get_tool_version_path(target, '4.3.8', '1')).exists()


def test_release_update_never_downgrades_or_replaces_same_release(tmp_path):
    manager = ToolManager(str(tmp_path / '.obd'), RepositoryManager(), stdio=MagicMock())
    tool = manager.create_tool_config(TOOL_OB_LOADER_DUMPER)
    assert tool.save_config('4.3.7', 'installed', str(tmp_path / 'tool'), release='2')
    for version, release in [('4.3.7', '1'), ('4.3.7', '2'), ('4.3.6', '99')]:
        pkg = PackageInfo(tool.name, version, release, 'noarch', 'different-hash', 1)
        assert not manager.check_if_avaliable_update(tool, pkg)


def test_legacy_tool_without_release_keeps_version_only_update(tmp_path):
    manager = ToolManager(str(tmp_path / '.obd'), RepositoryManager(), stdio=MagicMock())
    tool = manager.create_tool_config('obclient')
    assert tool.save_config('2.2.6', 'installed', str(tmp_path / 'obclient'))
    assert not manager.check_if_avaliable_update(
        tool, PackageInfo('obclient', '2.2.6', '9', 'x86_64', 'other', 1))
    assert manager.check_if_avaliable_update(
        tool, PackageInfo('obclient', '2.2.7', '1', 'x86_64', 'other', 1))


def test_oma_config_is_preserved_across_upgrade(tmp_path, monkeypatch):
    from _tool import TOOL_OMA
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    manager = ToolManager(str(home / '.obd'), RepositoryManager(), stdio=MagicMock())
    tool = manager.create_tool_config(TOOL_OMA)
    for version, value in [('4.4.2', 'original'), ('4.4.3', 'new-default')]:
        source = tmp_path / version
        (source / 'config').mkdir(parents=True)
        (source / 'config/OracleCheckerConfig.json').write_text(value)
        version_path = manager.stage_versioned_tool(
            tool, Repository(source, version, '1', version), str(home / 'tools/oma'))
        if version == '4.4.2':
            (Path(version_path) / 'config/OracleCheckerConfig.json').write_text('user-value')
        else:
            assert (Path(version_path) / 'config/OracleCheckerConfig.json').read_text() == 'user-value'
            assert (home / '.obd/tool-data/oma/defaults/4.4.3-1/config/OracleCheckerConfig.json').read_text() == value


def test_private_jre_copy_and_execution_environment(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setattr('_tool.find_java8_home', lambda: None)
    manager = ToolManager(str(home / '.obd'), RepositoryManager(), stdio=MagicMock())
    tool = manager.create_tool_config(TOOL_OB_LOADER_DUMPER)
    install = str(home / 'tools' / tool.name)
    source = create_loader_repository(tmp_path, '4.3.7', 'default')
    for command in ('obloader', 'obdumper'):
        (source / 'bin' / command).write_text(
            '#!/bin/sh\n[ -x "$JAVA_HOME/bin/java" ] || exit 3\n"$JAVA_HOME/bin/java" -version\n')
    version_path = manager.stage_versioned_tool(
        tool, Repository(source, '4.3.7', '1', 'hash'), install)
    jre_source = tmp_path / 'jre'
    (jre_source / 'bin').mkdir(parents=True)
    java = jre_source / 'bin/java'
    java.write_text('#!/bin/sh\necho \'openjdk version "1.8.0_422"\'\n')
    java.chmod(0o755)
    assert manager.install_requirement(
        Repository(jre_source, '1.8.0_422', '1', 'java'),
        str(Path(version_path) / 'lib/jre'), copy_tree=True)
    assert manager.validate_versioned_tool(tool.name, version_path)
    assert manager.activate_versioned_tool(tool, install, version_path)
    assert '1.8.0_422' in subprocess.check_output([str(home / '.obd/bin/obloader')], text=True)


def test_java_selection_checks_java_home_and_sets_runtime_env(tmp_path, monkeypatch):
    from _tool import find_java8_home
    java8 = tmp_path / 'java8'
    java17 = tmp_path / 'java17'
    for java_home, version in [(java8, '1.8.0_422'), (java17, '17.0.1')]:
        (java_home / 'bin').mkdir(parents=True)
        command = java_home / 'bin/java'
        command.write_text('#!/bin/sh\necho \'openjdk version "%s"\' >&2\n' % version)
        command.chmod(0o755)
    monkeypatch.setenv('JAVA_HOME', str(java17))
    monkeypatch.setenv('PATH', str(java8 / 'bin') + os.pathsep + os.environ['PATH'])
    assert find_java8_home() == str(java8)
    monkeypatch.setenv('JAVA_HOME', str(java8))
    monkeypatch.setenv('PATH', str(java17 / 'bin'))
    assert find_java8_home() == str(java8)


def test_launchers_preserve_relative_input_and_output_paths(tmp_path, monkeypatch):
    from _tool import TOOL_OMA, VERSIONED_TOOLS
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setattr('_tool.find_java8_home', lambda: None)
    caller = tmp_path / 'caller'
    caller.mkdir()
    (caller / 'input.txt').write_text('input-from-caller')
    for name in (TOOL_OMA, TOOL_OB_LOADER_DUMPER):
        manager = ToolManager(str(home / '.obd'), RepositoryManager(), stdio=MagicMock())
        tool = manager.create_tool_config(name)
        source = tmp_path / name
        (source / 'bin').mkdir(parents=True)
        (source / 'lib').mkdir()
        (source / 'lib/resource.txt').write_text('app-resource\n')
        for relative_command in VERSIONED_TOOLS[name]['commands'].values():
            command = source / relative_command
            command.write_text(
                '#!/bin/sh\n'
                'APP=$(dirname "$0")/..\n'
                'cat "$APP/lib/resource.txt"\n'
                '[ "${1:-}" = "--help" ] && exit 0\n'
                'cat "$1"\n'
                'printf caller-output > "$2"\n')
            command.chmod(0o755)
        install = str(home / 'tools' / name)
        version_path = manager.stage_versioned_tool(
            tool, Repository(source, '9.0.0', '1', name), install)
        assert manager.validate_versioned_tool(name, version_path)
        assert manager.activate_versioned_tool(tool, install, version_path)
        for command in VERSIONED_TOOLS[name]['commands']:
            output = subprocess.check_output(
                [str(home / '.obd/bin' / command), './input.txt', './output.txt'],
                cwd=str(caller), text=True)
            assert output == 'app-resource\ninput-from-caller'
            assert (caller / 'output.txt').read_text() == 'caller-output'


def test_vendor_logs_directory_survives_update_and_uninstall(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setattr('_tool.find_java8_home', lambda: None)
    manager = ToolManager(str(home / '.obd'), RepositoryManager(), stdio=MagicMock())
    tool = manager.create_tool_config(TOOL_OB_LOADER_DUMPER)
    install = str(home / 'tools' / tool.name)
    for version in ('4.3.6', '4.3.7'):
        source = create_loader_repository(tmp_path, version, 'defaults')
        (source / 'bin/obloader').write_text(
            '#!/bin/sh\n'
            'APP=$(dirname "$0")/..\n'
            'mkdir -p "$APP/logs"\n'
            'printf "log-from-%s\\n" >> "$APP/logs/obloader.log"\n' % version)
        version_path = manager.stage_versioned_tool(
            tool, Repository(source, version, '1', version), install)
        assert manager.activate_versioned_tool(tool, install, version_path)
        assert tool.save_config(version, version, install, release='1')
        subprocess.check_call([str(home / '.obd/bin/obloader')])
    log = home / '.obd/tool-data/ob-loader-dumper/logs/obloader.log'
    assert log.read_text() == 'log-from-4.3.6\nlog-from-4.3.7\n'
    assert manager.uninstall_tool(tool)
    assert log.is_file()


def test_vendor_oma_logs_survive_upgrade_reinstall_and_purge(tmp_path, monkeypatch):
    from _tool import TOOL_OMA
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setattr('_tool.find_java8_home', lambda: None)
    manager = ToolManager(str(home / '.obd'), RepositoryManager(), stdio=MagicMock())
    tool = manager.create_tool_config(TOOL_OMA)
    install = str(home / 'tools' / tool.name)
    for version in ('4.4.2', '4.4.3'):
        source = tmp_path / version
        (source / 'bin').mkdir(parents=True)
        (source / 'logs').mkdir()
        (source / 'logs/packaged.log').write_text('vendor-' + version)
        command = source / 'bin/start.sh'
        command.write_text(
            '#!/bin/sh\n'
            'APP=$(dirname "$0")/..\n'
            'printf "log-from-%s\\n" >> "$APP/logs/oma.log"\n' % version)
        command.chmod(0o755)
        version_path = manager.stage_versioned_tool(
            tool, Repository(source, version, '1', version), install)
        assert manager.activate_versioned_tool(tool, install, version_path)
        assert tool.save_config(version, version, install, release='1')
        subprocess.check_call([str(home / '.obd/bin/oma')])

    logs = home / '.obd/tool-data/oma/logs'
    assert (logs / 'oma.log').read_text() == 'log-from-4.4.2\nlog-from-4.4.3\n'
    assert (logs / 'packaged.log').read_text() == 'vendor-4.4.2'
    assert (home / '.obd/tool-data/oma/defaults/4.4.3-1/logs/packaged.log').read_text() == 'vendor-4.4.3'
    assert manager.uninstall_tool(tool)
    assert (logs / 'oma.log').is_file()

    version_path = manager.stage_versioned_tool(
        tool, Repository(source, '4.4.3', '1', 'reinstall'), install)
    assert manager.activate_versioned_tool(tool, install, version_path)
    assert tool.save_config('4.4.3', 'reinstall', install, release='1')
    subprocess.check_call([str(home / '.obd/bin/oma')])
    assert (logs / 'oma.log').read_text() == 'log-from-4.4.2\nlog-from-4.4.3\nlog-from-4.4.3\n'
    assert manager.uninstall_tool(tool, purge_data=True)
    assert not logs.exists()


@pytest.mark.parametrize('name', ['oma', TOOL_OB_LOADER_DUMPER])
@pytest.mark.parametrize('suffix', ['space path', "quote'path", '$variable', 'semi;colon', '中文', 'newline\npath'])
def test_vendor_paths_reject_unsupported_prefix_even_with_force(tmp_path, monkeypatch, name, suffix):
    monkeypatch.setattr('_tool.find_java8_home', lambda: None)
    manager = ToolManager(str(tmp_path / '.obd'), RepositoryManager(), stdio=MagicMock())
    tool = manager.create_tool_config(name)
    install = str(tmp_path / suffix / name)
    source = create_loader_repository(tmp_path, '4.3.7', 'defaults')
    assert not manager.check_versioned_tool_host(name, install, force=True)
    assert manager.stage_versioned_tool(
        tool, Repository(source, '4.3.7', '1', 'hash'), install) is None
    assert not Path(install).exists()


@pytest.mark.parametrize('name', ['oma', TOOL_OB_LOADER_DUMPER])
def test_vendor_paths_reject_symlink_resolving_to_unsafe_prefix(tmp_path, monkeypatch, name):
    monkeypatch.setattr('_tool.find_java8_home', lambda: None)
    manager = ToolManager(str(tmp_path / '.obd'), RepositoryManager(), stdio=MagicMock())
    unsafe = tmp_path / 'unsafe target'
    unsafe.mkdir()
    alias = tmp_path / 'safe-alias'
    alias.symlink_to(unsafe, target_is_directory=True)
    install = str(alias / name)
    assert not manager.check_versioned_tool_host(name, install, force=True)
    tool = manager.create_tool_config(name)
    source = create_loader_repository(tmp_path, '4.3.7', 'defaults')
    assert manager.stage_versioned_tool(
        tool, Repository(source, '4.3.7', '1', 'hash'), install) is None
    assert list(unsafe.iterdir()) == []


@pytest.mark.parametrize('name', ['oma', TOOL_OB_LOADER_DUMPER])
@pytest.mark.parametrize('symlink', [False, True])
def test_vendor_paths_reject_unsafe_selected_java_home(tmp_path, monkeypatch, name, symlink):
    unsafe_java = tmp_path / 'java home'
    unsafe_java.mkdir()
    selected_java = unsafe_java
    if symlink:
        selected_java = tmp_path / 'safe-java'
        selected_java.symlink_to(unsafe_java, target_is_directory=True)
    monkeypatch.setattr('_tool.find_java8_home', lambda: str(selected_java))
    manager = ToolManager(str(tmp_path / '.obd'), RepositoryManager(), stdio=MagicMock())
    install = str(tmp_path / 'tools' / name)
    assert not manager.check_versioned_tool_host(name, install, force=True)
    tool = manager.create_tool_config(name)
    source = create_loader_repository(tmp_path, '4.3.7', 'defaults')
    assert manager.stage_versioned_tool(
        tool, Repository(source, '4.3.7', '1', 'hash'), install) is None
    assert not Path(install).exists()


def test_vendor_oma_generated_data_survives_upgrade_and_pdf_templates_update(tmp_path, monkeypatch):
    from _tool import TOOL_OMA
    monkeypatch.setattr('_tool.find_java8_home', lambda: None)
    manager = ToolManager(str(tmp_path / '.obd'), RepositoryManager(), stdio=MagicMock())
    tool = manager.create_tool_config(TOOL_OMA)
    install = str(tmp_path / 'tools' / tool.name)
    for version in ('4.4.2', '4.4.3'):
        source = tmp_path / version
        source.mkdir()
        (source / 'pdf/template').mkdir(parents=True)
        (source / 'pdf/template/layout.html').write_text('template-' + version)
        for name in ('convert', 'upload', 'pdf/jpg'):
            (source / name).mkdir(parents=True)
            (source / name / 'default.txt').write_text('vendor-' + version)
        staged = manager.stage_versioned_tool(
            tool, Repository(source, version, '1', version), install)
        for name in ('convert', 'upload', 'pdf/jpg', 'work/db'):
            state = Path(staged) / name
            if version == '4.4.2':
                state.mkdir(parents=True, exist_ok=True)
                (state / 'generated.sql').write_text('user-generated-' + name)
            else:
                assert (state / 'generated.sql').read_text() == 'user-generated-' + name
                if name != 'work/db':
                    assert (state / 'default.txt').read_text() == 'vendor-4.4.2'
        assert (Path(staged) / 'pdf/template/layout.html').read_text() == 'template-' + version
        assert tool.save_config(version, version, install, release='1')
    assert manager.uninstall_tool(tool)
    for name in ('convert', 'upload', 'pdf/jpg', 'work/db'):
        assert (tmp_path / '.obd/tool-data/oma' / name / 'generated.sql').is_file()
