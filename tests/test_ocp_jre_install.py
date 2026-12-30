from pathlib import Path
from unittest.mock import MagicMock

import pytest

from _deploy import ConfigParserManager
from _jre import compatible
from _mirror import LocalMirrorRepository, MirrorRepositoryManager
from _plugin import PluginManager, PluginType
from _rpm import PackageInfo
from const import COMP_JRE
from core import ObdHome


ROOT = str(Path(__file__).resolve().parents[1])
OLD = '17.0.16_8'
NEW = '17.0.21.1_2'
JAVA8 = '1.8.0_322'


def ocp_requirement(version):
    # The RPM build shares the ocp-server plugins with ocp-server-ce.
    package = PackageInfo('ocp-server-ce', version, '1', 'noarch', 'ocp', 1)
    plugin = PluginManager(ROOT, stdio=MagicMock()).get_best_plugin(
        PluginType.INSTALL, 'ocp-server', package.version)
    return plugin.requirement_map(package)[COMP_JRE]


@pytest.mark.parametrize('version', ['4.4.0', '4.4.1', '4.6.0'])
def test_ocp_accepts_java17_updates(version):
    requirement = ocp_requirement(version)
    assert (requirement.version, requirement.min_version, requirement.max_version) == (None, '17', '18')
    assert compatible(OLD, requirement)
    assert compatible(NEW, requirement)
    assert not compatible(JAVA8, requirement)
    assert not compatible('18.0.1', requirement)


def test_legacy_ocp_keeps_java8_requirement():
    assert ocp_requirement('4.2.1').version == JAVA8


@pytest.mark.parametrize('available,cached,expected', [
    ([NEW], [], NEW),
    ([OLD], [], OLD),
    (['17'], [], '17'),
    ([OLD], [NEW], NEW),
    ([JAVA8, OLD, NEW, '18'], ['21.0.1'], NEW),
    ([JAVA8, '18.0.1'], ['21.0.1'], None),
    ([], [JAVA8, NEW, '21.0.1'], NEW),
])
def test_offline_ocp_jre_install(tmp_path, monkeypatch, available, cached, expected):
    def jre(version):
        return PackageInfo(COMP_JRE, version, '1', 'x86_64', version, 1)

    monkeypatch.setattr('_mirror._ARCH', ['x86_64'])
    obd = object.__new__(ObdHome)
    obd.set_stdio(MagicMock())
    obd._deploy_manager = MagicMock(config_parser_manager=ConfigParserManager(ROOT, obd.stdio))
    obd._repository_manager = MagicMock()
    obd.repository_manager.get_repository.return_value = None
    obd.repository_manager.get_repositories.return_value = [jre(v) for v in cached]
    for repo in obd.repository_manager.get_repositories.return_value:
        repo.hash = repo.md5
    mirror = LocalMirrorRepository(str(tmp_path), stdio=obd.stdio)
    mirror.db = {v: jre(v) for v in available}
    mirror.get_rpm_pkg_by_info = lambda pkg: pkg
    obd._mirror_manager = object.__new__(MirrorRepositoryManager)
    obd.mirror_manager.stdio = obd.stdio
    obd.mirror_manager.get_mirrors = lambda: [mirror]

    def install(repositories, packages):
        repositories.extend(packages)
        return {repo: object() for repo in repositories}

    obd.get_install_plugin_and_install = install
    requirement = ocp_requirement('4.6.0')
    # The upgrade precheck must see the same compatible runtimes as deployment.
    images = obd.search_images(COMP_JRE, min_version=requirement.min_version,
                               max_version=requirement.max_version, print_match=False)
    assert {str(pkg.version) for pkg in images} == {v for v in available + cached if v.split('.')[0] == '17'}
    result = obd.install_lib_for_repositories([{'repository': 'ocp', 'requirement': [requirement]}])
    if expected:
        assert result['ocp']['repositories'].version == expected
    else:
        assert result is False
        assert 'No such package' in obd.stdio.error.call_args.args[0]
