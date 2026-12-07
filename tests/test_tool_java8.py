import importlib.util
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from _mirror import LocalMirrorRepository, MirrorRepositoryManager, RemoteMirrorRepository
from _plugin import InstallPlugin, PluginManager, PluginType
from _rpm import PackageInfo
from _tool import ToolManager, find_java8_home
from const import COMP_JRE, TOOL_OMA, TOOL_OB_LOADER_DUMPER
from core import ObdHome


ROOT = Path(__file__).resolve().parents[1]


def make_java(home, version, exit_code=0):
    java = home / 'bin' / 'java'
    java.parent.mkdir(parents=True)
    java.write_text(
        '#!/bin/sh\necho \'openjdk version "%s"\' >&2\nexit %s\n'
        % (version, exit_code))
    java.chmod(0o755)
    return java


@pytest.mark.parametrize('version', [
    '1.8', '1.8.0', '1.8.0_20', '1.8.0_202', '1.8.0_299',
    '1.8.0_300', '1.8.0_322', '1.8.0_422', '1.8.0_202-b08',
])
@pytest.mark.parametrize('source', ['JAVA_HOME', 'PATH'])
def test_any_java8_update_is_accepted(tmp_path, monkeypatch, version, source):
    java = make_java(tmp_path / 'java', version)
    monkeypatch.delenv('JAVA_HOME', raising=False)
    monkeypatch.setenv('PATH', '')
    if source == 'JAVA_HOME':
        monkeypatch.setenv('JAVA_HOME', str(java.parent.parent))
    else:
        monkeypatch.setenv('PATH', str(java.parent))
    assert find_java8_home() == str(java.parent.parent.resolve())


@pytest.mark.parametrize('version,exit_code', [
    ('1.7.0_80', 0), ('1.9.0', 0), ('11.0.20', 0), ('17.0.1', 0),
    ('1.80.0_202', 0), ('1.8garbage', 0), ('1.8.0_202', 1),
])
def test_other_or_unusable_java_is_rejected(tmp_path, monkeypatch, version, exit_code):
    java = make_java(tmp_path / 'java', version, exit_code)
    monkeypatch.setenv('JAVA_HOME', str(java.parent.parent))
    monkeypatch.setenv('PATH', '')
    assert find_java8_home() is None


def make_mirror(tmp_path, mirror_type, packages):
    # Keep the real mirror filtering and version comparison; replace only RPM
    # transport, since the packages below are metadata plus extracted fixtures.
    if mirror_type == 'local':
        mirror = LocalMirrorRepository(str(tmp_path / 'mirror'), stdio=MagicMock())
        mirror.db = {package.md5: package for package in packages}
    else:
        mirror = RemoteMirrorRepository(
            str(tmp_path / 'mirror'),
            {'section_name': 'test', 'baseurl': 'https://example.invalid', 'enabled': '0'},
            stdio=MagicMock())
        mirror._db = {package.md5: package for package in packages}
    mirror.get_rpm_pkg_by_info = lambda package: package
    manager = object.__new__(MirrorRepositoryManager)
    manager.stdio = MagicMock()
    manager.get_mirrors = lambda: [mirror]
    return manager


def make_obd(tmp_path, monkeypatch, mirror_type, versions):
    monkeypatch.delenv('JAVA_HOME', raising=False)
    monkeypatch.setenv('PATH', '')
    monkeypatch.setattr('_mirror._ARCH', ['x86_64', 'noarch'])
    packages = [PackageInfo(COMP_JRE, version, '1', 'x86_64', version, 1)
                for version in versions]
    # Newer but wrong-architecture and wrong-component packages must not win.
    packages.extend([
        PackageInfo(COMP_JRE, '1.8.0_999', '1', 'aarch64', 'wrong-arch', 1),
        PackageInfo('other-jre', '1.8.0_999', '1', 'x86_64', 'wrong-name', 1),
    ])
    obd = object.__new__(ObdHome)
    obd._call_stdio = MagicMock(return_value=True)
    obd._mirror_manager = make_mirror(tmp_path, mirror_type, packages)
    obd._plugin_manager = PluginManager(str(ROOT), stdio=MagicMock())
    obd._repository_manager = MagicMock()
    obd._tool_manager = ToolManager(str(tmp_path / '.obd'), MagicMock(), stdio=MagicMock())
    obd.fork = lambda: obd
    obd.set_deploy = MagicMock()
    installed = []

    def repository(name, version, package_hash):
        source = tmp_path / 'extracted' / str(version)
        make_java(source, str(version))
        installed.append(str(version))
        return SimpleNamespace(repository_dir=str(source), load_pkg=lambda package, plugin: True)

    def call_plugin(plugin, repository, **kwargs):
        path = Path(plugin.plugin_path) / 'check_requirement.py'
        spec = importlib.util.spec_from_file_location('java8_requirement_under_test', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        context = SimpleNamespace(return_true=lambda **values: SimpleNamespace(get_return=values.get))
        return module.check_requirement(context, **kwargs)

    obd._repository_manager.create_instance_repository.side_effect = repository
    obd.call_plugin = call_plugin
    return obd, installed


@pytest.mark.parametrize('tool_name', [TOOL_OMA, TOOL_OB_LOADER_DUMPER])
@pytest.mark.parametrize('mirror_type', ['local', 'remote'])
@pytest.mark.parametrize('versions,expected', [
    (['1.8'], '1.8'),
    (['1.8.0_202'], '1.8.0_202'),
    (['1.8.0_322'], '1.8.0_322'),
    (['1.7.0_80', '1.8.0_202', '1.8.0_422', '11.0.20', '17.0.1'], '1.8.0_422'),
    (['1.7.0_80', '1.9', '11.0.20', '17.0.1'], None),
])
def test_tool_dependencies_select_only_available_java8_packages(
        tmp_path, monkeypatch, tool_name, mirror_type, versions, expected):
    obd, installed = make_obd(tmp_path, monkeypatch, mirror_type, versions)
    package = PackageInfo(tool_name, '4.4.2', '1', 'noarch', 'tool', 1)
    plugin = obd.plugin_manager.get_best_plugin(PluginType.INSTALL, tool_name, package.version)
    requirements = plugin.requirement_map(package)
    install_path = tmp_path / tool_name

    result = obd.check_requirement(
        tool_name, MagicMock(), package, plugin.file_map(package), requirements, str(install_path))

    assert result is bool(expected)
    assert installed == ([expected] if expected else [])
    if expected:
        java = install_path / 'lib' / 'jre' / 'bin' / 'java'
        assert expected in subprocess.check_output([str(java), '-version'], stderr=subprocess.STDOUT).decode()
        jre = PackageInfo(COMP_JRE, expected, '1', 'x86_64', expected, 1)
        jre_plugin = obd.plugin_manager.get_best_plugin(PluginType.INSTALL, COMP_JRE, jre.version)
        assert jre_plugin.file_map(jre)['./jre'].target_path == ''
    else:
        assert not (install_path / 'lib' / 'jre').exists()


@pytest.mark.parametrize('tool_name', [TOOL_OMA, TOOL_OB_LOADER_DUMPER])
def test_existing_older_java8_skips_dependency_download(tmp_path, monkeypatch, tool_name):
    obd, installed = make_obd(tmp_path, monkeypatch, 'local', [])
    java = make_java(tmp_path / 'existing-java', '1.8.0_202')
    monkeypatch.setenv('JAVA_HOME', str(java.parent.parent))
    obd._mirror_manager.get_best_pkg = MagicMock(side_effect=AssertionError('must reuse system Java 8'))
    package = PackageInfo(tool_name, '4.4.2', '1', 'noarch', 'tool', 1)
    plugin = obd.plugin_manager.get_best_plugin(PluginType.INSTALL, tool_name, package.version)

    assert obd.check_requirement(
        tool_name, MagicMock(), package, plugin.file_map(package),
        plugin.requirement_map(package), str(tmp_path / tool_name))
    assert installed == []


@pytest.mark.parametrize('tool_name,dependency', [('obclient', COMP_JRE), (TOOL_OMA, 'libexample')])
def test_other_dependency_checks_retain_exact_version_contract(tmp_path, tool_name, dependency):
    obd = object.__new__(ObdHome)
    obd._call_stdio = MagicMock(return_value=True)
    obd._plugin_manager = MagicMock()
    obd._tool_manager = ToolManager(str(tmp_path / '.obd'), MagicMock(), stdio=MagicMock())
    obd.fork = lambda: obd
    obd.set_deploy = MagicMock()
    requirement = InstallPlugin.RequirementItem(dependency, '1.2.3', '1', '2')
    result = {'checked': False, 'requirements': [requirement]}
    obd.call_plugin = MagicMock(return_value=SimpleNamespace(get_return=result.get))
    obd.install_requirement = MagicMock(return_value=True)
    package = PackageInfo(tool_name, '4.4.2', '1', 'noarch', 'tool', 1)

    assert obd.check_requirement(tool_name, MagicMock(), package, {}, {}, str(tmp_path / 'tool'))
    obd.install_requirement.assert_called_once_with(
        dependency, '1.2.3', str(tmp_path / 'tool' / 'lib'), copy_tree=False)


@pytest.mark.parametrize('mirror_type', ['local', 'remote'])
def test_install_requirement_without_range_keeps_exact_version(tmp_path, monkeypatch, mirror_type):
    obd, installed = make_obd(tmp_path, monkeypatch, mirror_type, ['1.8.0_202', '1.8.0_422'])
    assert not obd.install_requirement(COMP_JRE, '1.8.0_322', str(tmp_path / 'java'), copy_tree=True)
    assert installed == []
    assert obd.install_requirement(COMP_JRE, '1.8.0_202', str(tmp_path / 'java'), copy_tree=True)
    assert installed == ['1.8.0_202']
