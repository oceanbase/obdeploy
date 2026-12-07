import json
import io
import os
import shutil
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from _mirror import MirrorRepositoryManager, RemoteMirrorRepository, MirrorRepositoryType
from _skill import SKILL_NAME, SKILLS_CLI_VERSION, SkillBundleError, SkillInstaller


class FakeStdio(object):
    def verbose(self, *args, **kwargs):
        pass


class FakeObd(object):
    def __init__(self, home_path, options=None):
        self.home_path = str(home_path)
        self.options = options or SimpleNamespace(
            agents=['codex'], global_scope=False, project_dir=str(home_path / 'project'), force=False)
        self.stdio = FakeStdio()
        self.messages = []
        self.tool_manager = SimpleNamespace()

    def _call_stdio(self, level, message, *args):
        self.messages.append((level, message % args if args else message))


class CurrentConfig(object):
    def __init__(self, path, version='2.0.3', release='1', source='mirror-rpm'):
        self.version = version
        self.release = release
        self.source = source
        self.source_ref = 'old-ref'
        self.hash = 'old-hash'
        self.paths = [str(path)]
        self.data = {
            'version': version,
            'release': release,
            'source': source,
            'paths': self.paths,
            'resolved_paths': self.paths,
            'scope': 'project',
            'project_root': str(path.parents[2]),
            'agents': ['codex'],
        }


def make_bundle(path, version='2.0.3', marker='new'):
    path.mkdir(parents=True)
    (path / 'package.json').write_text(json.dumps({'name': SKILL_NAME, 'version': version}))
    (path / 'SKILL.md').write_text(marker)
    (path / 'release-manifest.json').write_text(json.dumps({
        'version': version, 'source_commit': 'test-commit'}))
    for directory in (
            'references', 'cluster-management', 'obd-administration', 'tenant-management',
            'testing-and-benchmark', 'obdiag-diagnostics'):
        child = path / directory
        child.mkdir()
        (child / 'SKILL.md').write_text(marker)
    return path


def test_target_paths_cover_canonical_and_agent_locations(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    project = tmp_path / 'project'
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.delenv('CODEX_HOME', raising=False)
    monkeypatch.delenv('CLAUDE_CONFIG_DIR', raising=False)
    installer = SkillInstaller(FakeObd(tmp_path))

    project_paths = installer._target_paths({
        'global': False, 'project_root': str(project), 'agents': ['codex', 'claude-code']})
    assert project_paths == [
        str(project / '.agents' / 'skills' / SKILL_NAME),
        str(project / '.claude' / 'skills' / SKILL_NAME),
    ]

    global_paths = installer._target_paths({
        'global': True, 'project_root': str(project), 'agents': ['codex']})
    assert global_paths == [
        str(home / '.agents' / 'skills' / SKILL_NAME),
    ]

    custom_codex_home = tmp_path / 'custom-codex'
    monkeypatch.setenv('CODEX_HOME', str(custom_codex_home))
    assert installer._target_paths({
        'global': True, 'project_root': str(project), 'agents': ['codex']}) == [
        str(home / '.agents' / 'skills' / SKILL_NAME)]


def test_global_target_paths_match_skills_cli_agent_locations(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    custom_claude_home = tmp_path / 'custom-claude'
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(custom_claude_home))
    installer = SkillInstaller(FakeObd(tmp_path))

    paths = installer._target_paths({
        'global': True,
        'project_root': str(tmp_path / 'project'),
        'agents': ['codex', 'cursor', 'gemini-cli', 'claude-code', 'windsurf'],
    })

    assert paths == [
        str(home / '.agents' / 'skills' / SKILL_NAME),
        str(custom_claude_home / 'skills' / SKILL_NAME),
        str(home / '.codeium' / 'windsurf' / 'skills' / SKILL_NAME),
    ]


def test_global_codex_official_install_validates_skills_cli_path(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    options = SimpleNamespace(
        agents=['codex'], global_scope=True, project_dir=None, force=False, skill_rpm=None)
    installer = SkillInstaller(FakeObd(tmp_path, options))
    context = installer._context()
    paths = installer._target_paths(context)
    target = home / '.agents' / 'skills' / SKILL_NAME

    def run_cli(command, cwd, context=None):
        make_bundle(target)
        return True, json.dumps([{
            'name': SKILL_NAME,
            'path': str(target),
            'hash': 'official-hash',
        }]), ''

    installer._run_cli = run_cli
    installed, error = installer._install_official(context, paths)

    assert error is None
    result, snapshot = installed
    assert result['paths'] == [str(target)]
    assert result['source'] == 'skills-cli'
    installer._discard_snapshot(snapshot)


def test_global_cli_cwd_does_not_depend_on_original_working_directory(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    missing_install_cwd = tmp_path / 'deleted-install-cwd'
    context = {
        'global': True,
        'project_root': str(missing_install_cwd),
        'agents': ['codex'],
        'cli_path_env': {'HOME': str(home)},
    }

    assert SkillInstaller(FakeObd(tmp_path))._cli_cwd(context) == str(home)


def test_skills_cli_is_pinned_and_preserves_telemetry_environment(tmp_path, monkeypatch):
    captured = {}

    class Process(object):
        returncode = 0

        def __init__(self, command, **kwargs):
            captured['command'] = command
            captured['env'] = kwargs['env']

        def communicate(self, timeout=None):
            return '[]', ''

    monkeypatch.setenv('DISABLE_TELEMETRY', '1')
    monkeypatch.setenv('DO_NOT_TRACK', 'true')
    monkeypatch.setattr('shutil.which', lambda name: '/usr/bin/%s' % name)
    monkeypatch.setattr('subprocess.Popen', Process)
    installer = SkillInstaller(FakeObd(tmp_path))

    success, _, _ = installer._run_cli(['add', 'oceanbase/oceanbase-skills'], str(tmp_path))

    assert success
    assert captured['command'][:3] == ['/usr/bin/npx', '--yes', 'skills@%s' % SKILLS_CLI_VERSION]
    assert captured['env']['DISABLE_TELEMETRY'] == '1'
    assert captured['env']['DO_NOT_TRACK'] == 'true'


def test_skills_cli_uses_persisted_path_environment(tmp_path, monkeypatch):
    captured = {}

    class Process(object):
        returncode = 1

        def __init__(self, command, **kwargs):
            captured['env'] = kwargs['env']

        def communicate(self, timeout=None):
            return '', 'offline'

    for key in ('HOME', 'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'XDG_STATE_HOME'):
        monkeypatch.setenv(key, '/new/%s' % key.lower())
    monkeypatch.setattr('shutil.which', lambda name: '/usr/bin/%s' % name)
    monkeypatch.setattr('subprocess.Popen', Process)
    context = {'cli_path_env': {
        'HOME': '/old/home',
        'CODEX_HOME': '/old/codex',
        'CLAUDE_CONFIG_DIR': None,
        'XDG_STATE_HOME': '/old/state',
    }}

    success, _, _ = SkillInstaller(FakeObd(tmp_path))._run_cli([], str(tmp_path), context)

    assert not success
    assert captured['env']['HOME'] == '/old/home'
    assert captured['env']['CODEX_HOME'] == '/old/codex'
    assert 'CLAUDE_CONFIG_DIR' not in captured['env']
    assert captured['env']['XDG_STATE_HOME'] == '/old/state'


def test_missing_cli_dependency_is_reported_without_installing_it(tmp_path, monkeypatch):
    monkeypatch.setattr('shutil.which', lambda name: None if name == 'npx' else '/usr/bin/git')
    success, _, error = SkillInstaller(FakeObd(tmp_path))._run_cli([], str(tmp_path))
    assert not success
    assert error == 'missing required command(s): npx'


def test_prepared_install_rolls_back_when_metadata_save_fails(tmp_path):
    project = tmp_path / 'project'
    target = project / '.agents' / 'skills' / SKILL_NAME
    old_bundle = make_bundle(target, version='1.0.0', marker='old')
    source = make_bundle(tmp_path / 'source', version='2.0.3', marker='new')
    obd = FakeObd(tmp_path)
    installer = SkillInstaller(obd)
    context = {'scope': 'project', 'global': False, 'project_root': str(project), 'agents': ['codex']}

    result, snapshot = installer._install_prepared(
        str(source), [str(target)], context, 'mirror-rpm', '2.0.3', '1')
    installer._save = lambda value: False
    obd.tool_manager.remove_tool_config = lambda name: None

    assert not installer._commit_result(result, snapshot, new_install=True)
    assert (old_bundle / 'package.json').read_text() == json.dumps({'name': SKILL_NAME, 'version': '1.0.0'})
    assert (old_bundle / 'SKILL.md').read_text() == 'old'


def test_snapshot_restores_skills_cli_lock_file(tmp_path):
    lock = tmp_path / 'project' / 'skills-lock.json'
    lock.parent.mkdir()
    lock.write_text('{"old": true}\n')
    installer = SkillInstaller(FakeObd(tmp_path))

    snapshot = installer._snapshot([str(lock)])
    lock.write_text('{"new": true}\n')
    installer._restore_snapshot(snapshot)

    assert lock.read_text() == '{"old": true}\n'


def test_official_result_records_source_ref_from_lock_file(tmp_path):
    project = tmp_path / 'project'
    target = make_bundle(project / '.agents' / 'skills' / SKILL_NAME)
    lock = project / 'skills-lock.json'
    lock.write_text(json.dumps({
        'skills': {SKILL_NAME: {'computedHash': 'upstream-commit'}}}))
    installer = SkillInstaller(FakeObd(tmp_path))
    context = {'scope': 'project', 'global': False, 'project_root': str(project), 'agents': ['codex']}

    result = installer._official_result('', [str(target)], context)

    assert result['source_ref'] == 'upstream-commit'


def test_install_fails_when_cli_and_mirror_have_no_skill(tmp_path):
    project = tmp_path / 'project'
    obd = FakeObd(tmp_path, SimpleNamespace(
        agents=['codex'], global_scope=False, project_dir=str(project), force=False))
    installer = SkillInstaller(obd)
    calls = []

    installer._install_official = lambda context, paths: (None, 'offline')
    installer._prepare_mirror = lambda version=None: calls.append('mirror')

    assert not installer.install()
    assert calls == ['mirror']
    assert not (project / '.agents' / 'skills' / SKILL_NAME).exists()
    assert 'no usable OceanBase mirror RPM' in obd.messages[-1][1]


def test_obd_rpm_build_does_not_bundle_skill():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assert not os.path.exists(os.path.join(root, 'builtin-skills'))
    for relative in ('rpm/build.sh', 'rpm/ob-deploy.spec'):
        with open(os.path.join(root, relative), 'r') as stream:
            content = stream.read()
        assert 'builtin-skills' not in content
        assert 'oceanbase-deploy-skill' not in content


def test_explicit_local_rpm_does_not_fall_back_to_remote_channels(tmp_path):
    project = tmp_path / 'project'
    bundle = make_bundle(tmp_path / 'local-rpm')
    options = SimpleNamespace(
        agents=['codex'], global_scope=False, project_dir=str(project), force=False,
        skill_rpm=str(tmp_path / 'skill.rpm'))
    installer = SkillInstaller(FakeObd(tmp_path, options))
    package = SimpleNamespace(version='2.0.3', release='1')
    installer._prepare_local_rpm = lambda path, version=None: (
        str(bundle), package, 'local-commit', 'rpm-sha256')
    remote_calls = []
    installer._install_official = lambda *args: remote_calls.append('official')
    installer._prepare_mirror = lambda *args: remote_calls.append('mirror')
    installer._commit_result = lambda result, snapshot, new_install=False: (
        installer._discard_snapshot(snapshot) or True)

    assert installer.install()
    assert remote_calls == []
    assert (project / '.agents' / 'skills' / SKILL_NAME).is_dir()


def test_prepare_mirror_distinguishes_no_candidate_from_download_failure(tmp_path):
    obd = FakeObd(tmp_path)
    installer = SkillInstaller(obd)
    obd.mirror_manager = SimpleNamespace(get_best_pkg=lambda **kwargs: None)

    assert installer._prepare_mirror() is None

    info = SimpleNamespace(version='2.0.3')
    obd.mirror_manager = SimpleNamespace(
        get_best_pkg=lambda **kwargs: info if kwargs.get('only_info') else None)
    obd.plugin_manager = SimpleNamespace(get_best_plugin=lambda *args: object())
    with pytest.raises(RuntimeError, match='failed to download'):
        installer._prepare_mirror()


def test_prepare_mirror_reports_extraction_failure(tmp_path):
    obd = FakeObd(tmp_path)
    installer = SkillInstaller(obd)
    package = SimpleNamespace(
        name='oceanbase-deploy-skill', version='2.0.3', release='1', arch='noarch', md5='md5')
    obd.mirror_manager = SimpleNamespace(get_best_pkg=lambda **kwargs: package)
    obd.plugin_manager = SimpleNamespace(get_best_plugin=lambda *args: object())
    repository = SimpleNamespace(load_pkg=lambda package, plugin: False)
    obd.repository_manager = SimpleNamespace(create_instance_repository=lambda *args: repository)

    with pytest.raises(RuntimeError, match='failed to extract'):
        installer._prepare_mirror()


def test_prepare_mirror_extracts_verified_noarch_bundle(tmp_path):
    source = make_bundle(tmp_path / 'source')
    repository_dir = tmp_path / 'repository'
    package = SimpleNamespace(
        name='oceanbase-deploy-skill', version='2.0.3', release='1', arch='noarch', md5='rpm-md5')
    queries = []
    plugin = object()

    def get_best_pkg(**kwargs):
        queries.append(kwargs)
        return package

    def load_pkg(selected, selected_plugin):
        assert selected is package
        assert selected_plugin is plugin
        plugin_file = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            'plugins', 'oceanbase-deploy-skill', '1.0.0', 'file_map.yaml')
        assert os.path.isfile(plugin_file)
        shutil.copytree(str(source), str(repository_dir))
        return True

    obd = FakeObd(tmp_path)
    obd.mirror_manager = SimpleNamespace(get_best_pkg=get_best_pkg)
    obd.plugin_manager = SimpleNamespace(get_best_plugin=lambda *args: plugin)
    obd.repository_manager = SimpleNamespace(create_instance_repository=lambda *args: SimpleNamespace(
        repository_dir=str(repository_dir), load_pkg=load_pkg))

    bundle, selected, source_ref = SkillInstaller(obd)._prepare_mirror()

    assert bundle == str(repository_dir)
    assert selected is package
    assert source_ref == 'test-commit'
    assert len(queries) == 2
    assert all(query['arch'] == 'noarch' for query in queries)


def test_prepare_local_rpm_extracts_and_hashes_verified_bundle(tmp_path):
    source = make_bundle(tmp_path / 'source')
    repository_dir = tmp_path / 'repository'
    rpm_path = tmp_path / 'oceanbase-deploy-skill.rpm'
    rpm_path.write_bytes(b'test-rpm-content')
    package = SimpleNamespace(
        name='oceanbase-deploy-skill', version='2.0.3', release='1', arch='noarch', md5='rpm-md5')
    plugin = object()

    def load_pkg(selected, selected_plugin):
        assert selected is package
        assert selected_plugin is plugin
        shutil.copytree(str(source), str(repository_dir))
        return True

    obd = FakeObd(tmp_path)
    obd.plugin_manager = SimpleNamespace(get_best_plugin=lambda *args: plugin)
    obd.repository_manager = SimpleNamespace(create_instance_repository=lambda *args: SimpleNamespace(
        repository_dir=str(repository_dir), load_pkg=load_pkg))
    installer = SkillInstaller(obd)

    with patch('_skill.Package', return_value=package):
        bundle, selected, source_ref, package_hash = installer._prepare_local_rpm(
            str(rpm_path), version='2.0.3')

    assert bundle == str(repository_dir)
    assert selected is package
    assert source_ref == 'test-commit'
    assert package_hash == installer._file_sha256(str(rpm_path))


def test_prepare_mirror_rejects_non_noarch_package(tmp_path):
    package = SimpleNamespace(
        name='oceanbase-deploy-skill', version='2.0.3', release='1', arch='x86_64', md5='rpm-md5')
    obd = FakeObd(tmp_path)
    obd.mirror_manager = SimpleNamespace(get_best_pkg=lambda **kwargs: package)
    obd.plugin_manager = SimpleNamespace(get_best_plugin=lambda *args: object())

    with pytest.raises(ValueError, match='must use noarch'):
        SkillInstaller(obd)._prepare_mirror()


@pytest.mark.parametrize(
    'version,release,current_version,current_release,current_source,expected',
    [
        ('2.0.4', '1', '2.0.3', '9', 'skills-cli', True),
        ('2.0.3', '2', '2.0.3', '1', 'mirror-rpm', True),
        ('2.0.3', '2', '2.0.3', '1', 'local-rpm', True),
        ('2.0.3', '2', '2.0.3', '1', 'skills-cli', False),
        ('2.0.2', '9', '2.0.3', '1', 'mirror-rpm', False),
    ],
)
def test_update_version_and_release_rules(
        version, release, current_version, current_release, current_source, expected):
    current = SimpleNamespace(
        version=current_version, release=current_release, source=current_source)
    assert SkillInstaller._is_newer(version, release, current) is expected


def make_update_installer(tmp_path, source='mirror-rpm'):
    target = make_bundle(tmp_path / 'project' / '.agents' / 'skills' / SKILL_NAME)
    obd = FakeObd(tmp_path)
    config = CurrentConfig(target, source=source)
    obd.tool_manager.get_tool_config_by_name = lambda name: SimpleNamespace(config=config)
    installer = SkillInstaller(obd)
    installer._lock_path = lambda context: str(tmp_path / 'state' / '.skill-lock.json')
    installer._paths_are_unmodified = lambda value: True
    return installer, obd, config


def test_update_uses_mirror_when_official_channel_is_unavailable(tmp_path):
    installer, _, _ = make_update_installer(tmp_path)
    candidate = make_bundle(tmp_path / 'candidate', version='2.0.4')
    package = SimpleNamespace(version='2.0.4', release='1', md5='package-hash')
    committed = []
    installer._run_cli = lambda command, cwd, context=None: (False, '', 'offline')
    installer._prepare_mirror = lambda version=None: (str(candidate), package, 'mirror-commit')
    installer._commit_result = lambda result, snapshot: (
        committed.append(result) or installer._discard_snapshot(snapshot) or True)

    assert installer.update()
    assert committed[0]['source'] == 'mirror-rpm'
    assert committed[0]['version'] == '2.0.4'


def test_update_reports_no_update_when_mirror_check_succeeds_without_package(tmp_path):
    installer, obd, _ = make_update_installer(tmp_path)
    installer._run_cli = lambda command, cwd, context=None: (False, '', 'npx unavailable')
    installer._prepare_mirror = lambda version=None: None

    assert installer.update()
    assert obd.messages[-1][0] == 'print'
    assert 'No Skill update is available' in obd.messages[-1][1]
    assert not any('mirror RPM: no compatible package' in message for _, message in obd.messages)


def test_update_preserves_current_version_when_all_checks_fail(tmp_path):
    installer, obd, config = make_update_installer(tmp_path)
    original_hash = installer._tree_hash(config.paths[0])
    installer._run_cli = lambda command, cwd, context=None: (False, '', 'npx unavailable')

    def mirror_failure(version=None):
        raise RuntimeError('mirror unavailable')

    installer._prepare_mirror = mirror_failure

    assert not installer.update()
    assert installer._tree_hash(config.paths[0]) == original_hash
    assert 'current version 2.0.3 was preserved' in obd.messages[-1][1]


def mirror_manager_with_metadata(databases):
    manager = object.__new__(MirrorRepositoryManager)
    manager.stdio = FakeStdio()
    local = SimpleNamespace(
        mirror_type=MirrorRepositoryType.LOCAL, get_exact_pkg_info=lambda **kwargs: None)
    mirrors = [local]
    for database in databases:
        remote = object.__new__(RemoteMirrorRepository)
        remote.stdio = FakeStdio()
        remote._db = database
        remote._str = 'test remote'
        # Exercise the real remote lookup, including its swallowed metadata failure.
        remote._get_repomd_by_type = lambda kind: None
        mirrors.append(remote)
    manager.get_mirrors = lambda: mirrors
    return manager


@pytest.mark.parametrize('databases,official_ok,expected', [
    ([None], False, False), ([None, None], False, False),
    ([], False, False), ([{}], False, True),
    ([None, {}], False, True), ([None], True, True),
])
def test_update_real_mirror_lookup_status(tmp_path, databases, official_ok, expected):
    installer, obd, config = make_update_installer(tmp_path)
    obd.mirror_manager = mirror_manager_with_metadata(databases)
    original_hash = installer._tree_hash(config.paths[0])
    installer._run_cli = lambda *args: (official_ok, '[]', '' if official_ok else 'npx unavailable')
    installer._official_result = lambda stdout, paths, context: {
        'version': config.version, 'release': '0', 'source': 'skills-cli',
        'hash': config.hash, 'paths': paths,
    }
    assert installer.update() is expected
    assert installer._tree_hash(config.paths[0]) == original_hash
    assert any('No Skill update is available' in msg for _, msg in obd.messages) is expected
    if not expected:
        assert obd.messages[-1][0] == 'error'
        assert 'Failed to check Skill updates' in obd.messages[-1][1]


def test_default_mirror_lookup_retains_none_on_metadata_failure():
    manager = mirror_manager_with_metadata([None])
    assert manager.get_best_pkg(name='oceanbase-deploy-skill', arch='noarch', only_info=True) is None


@pytest.mark.parametrize('xml,expected', [
    (b'<metadata><broken>', False),
    (b'<metadata packages="0"></metadata>', True),
])
def test_remote_metadata_parse_status(tmp_path, monkeypatch, xml, expected):
    from tool import FileUtil
    installer, obd, _ = make_update_installer(tmp_path)
    manager = mirror_manager_with_metadata([None])
    remote = manager.get_mirrors()[1]
    remote._get_repomd_by_type = lambda kind: object()
    remote._get_repomd_data_file = lambda repomd: str(tmp_path / 'broken-primary.xml')
    remote._load_db_cache = lambda path: None
    remote._dump_db_cache = lambda: None
    remote.stdio = SimpleNamespace(verbose=lambda *args: None, critical=lambda *args: None)
    monkeypatch.setattr(FileUtil, 'unzip', lambda *args, **kwargs: io.BytesIO(xml))
    monkeypatch.setattr(FileUtil, 'rm', lambda *args, **kwargs: None)
    obd.mirror_manager = manager
    installer._run_cli = lambda *args: (False, '', 'npx unavailable')
    assert installer.update() is expected
    assert remote._db == ({} if expected else None)
    assert installer.update() is expected  # no partially parsed cache on a subsequent check
    if not expected:
        assert 'Failed to check Skill updates' in obd.messages[-1][1]


def test_local_candidate_is_usable_when_remote_metadata_fails():
    from _rpm import PackageInfo
    manager = mirror_manager_with_metadata([None])
    candidate = PackageInfo('oceanbase-deploy-skill', '2.0.3', '1', 'noarch', 'test-hash', 1)
    manager.get_mirrors()[0].get_exact_pkg_info = lambda **kwargs: candidate
    assert manager.get_best_pkg(
        name='oceanbase-deploy-skill', arch='noarch', only_info=True, require_checked=True) is candidate


def test_invalid_official_result_and_unavailable_mirror_is_check_failure(tmp_path):
    installer, obd, _ = make_update_installer(tmp_path)
    installer._run_cli = lambda command, cwd, context=None: (True, '[]', '')
    installer._official_result = lambda stdout, paths, context: (_ for _ in ()).throw(
        SkillBundleError('incomplete official content'))
    installer._prepare_mirror = lambda version=None: (_ for _ in ()).throw(
        RuntimeError('mirror unavailable'))

    assert not installer.update()
    assert 'Failed to check Skill updates' in obd.messages[-1][1]


def test_update_restores_invalid_official_result_before_no_mirror_result(tmp_path):
    installer, _, config = make_update_installer(tmp_path)
    target = config.paths[0]
    lock = tmp_path / 'state' / '.skill-lock.json'
    lock.parent.mkdir(parents=True)
    lock.write_text('{"old": true}\n')

    def corrupt_with_official_result(command, cwd, context=None):
        shutil.rmtree(target)
        os.makedirs(target)
        with open(os.path.join(target, 'SKILL.md'), 'w') as stream:
            stream.write('incomplete')
        lock.write_text('{"new": true}\n')
        return True, '[]', ''

    def no_mirror(version=None):
        assert json.load(open(os.path.join(target, 'package.json')))['version'] == '2.0.3'
        assert lock.read_text() == '{"old": true}\n'
        return None

    installer._run_cli = corrupt_with_official_result
    installer._prepare_mirror = no_mirror

    assert installer.update()
    assert json.load(open(os.path.join(target, 'package.json')))['version'] == '2.0.3'
    assert lock.read_text() == '{"old": true}\n'


def test_update_restores_invalid_official_result_before_mirror_upgrade(tmp_path):
    installer, _, config = make_update_installer(tmp_path)
    target = config.paths[0]
    lock = tmp_path / 'state' / '.skill-lock.json'
    lock.parent.mkdir(parents=True)
    lock.write_text('{"old": true}\n')
    candidate = make_bundle(tmp_path / 'candidate', version='2.0.4')
    package = SimpleNamespace(version='2.0.4', release='1', md5='package-hash')

    def corrupt_with_official_result(command, cwd, context=None):
        shutil.rmtree(target)
        os.makedirs(target)
        with open(os.path.join(target, 'SKILL.md'), 'w') as stream:
            stream.write('incomplete')
        lock.write_text('{"new": true}\n')
        return True, '[]', ''

    def mirror_after_restore(version=None):
        assert json.load(open(os.path.join(target, 'package.json')))['version'] == '2.0.3'
        assert lock.read_text() == '{"old": true}\n'
        return str(candidate), package, 'mirror-commit'

    installer._run_cli = corrupt_with_official_result
    installer._prepare_mirror = mirror_after_restore
    installer._commit_result = lambda result, snapshot: (
        installer._discard_snapshot(snapshot) or True)

    assert installer.update()
    assert json.load(open(os.path.join(target, 'package.json')))['version'] == '2.0.4'
    assert lock.read_text() == '{"old": true}\n'


def test_official_same_version_with_new_ref_is_committed(tmp_path):
    installer, _, config = make_update_installer(tmp_path, source='skills-cli')
    installer._run_cli = lambda command, cwd, context=None: (True, '[]', '')
    installer._official_result = lambda stdout, paths, context: {
        'version': config.version, 'release': '0', 'source': 'skills-cli',
        'source_ref': 'new-ref', 'hash': config.hash, 'paths': paths,
    }
    committed = []
    installer._commit_result = lambda result, snapshot: (
        committed.append(result) or installer._discard_snapshot(snapshot) or True)

    assert installer.update()
    assert committed[0]['source_ref'] == 'new-ref'


def test_official_same_version_does_not_replace_rpm_release():
    current = SimpleNamespace(
        version='2.0.3', release='2', source='mirror-rpm',
        source_ref='source-commit', hash='tree-hash')
    result = {
        'version': '2.0.3', 'release': '0', 'source': 'skills-cli',
        'source_ref': 'different-hash-type', 'hash': 'different-tree-hash',
    }

    assert not SkillInstaller._official_is_newer(result, current)


def test_official_validation_failure_rolls_back_and_uses_mirror_fallback(tmp_path):
    project = tmp_path / 'project'
    obd = FakeObd(tmp_path, SimpleNamespace(
        agents=['codex'], global_scope=False, project_dir=str(project), force=False,
        skill_rpm=None))
    installer = SkillInstaller(obd)
    installer._lock_path = lambda context: str(tmp_path / 'state' / '.skill-lock.json')
    installer._run_cli = lambda command, cwd, context=None: (True, '[]', '')
    mirror_calls = []
    installer._prepare_mirror = lambda version=None: mirror_calls.append(True)

    assert not installer.install()
    assert mirror_calls == [True]


def test_uninstall_removes_managed_paths_and_only_its_lock_entry(tmp_path):
    project = tmp_path / 'project'
    first = make_bundle(project / '.agents' / 'skills' / SKILL_NAME)
    second = make_bundle(project / '.claude' / 'skills' / SKILL_NAME)
    obd = FakeObd(tmp_path, SimpleNamespace(force=False))
    config = CurrentConfig(first)
    config.paths = [str(first), str(second)]
    config.data.update({
        'agents': ['codex', 'claude-code'],
        'paths': config.paths,
        'resolved_paths': config.paths,
        'path_hashes': {str(first): SkillInstaller._tree_hash(str(first)),
                        str(second): SkillInstaller._tree_hash(str(second))},
    })
    obd.tool_manager.get_tool_config_by_name = lambda name: SimpleNamespace(config=config)
    obd.tool_manager.remove_tool_config = lambda name: True
    installer = SkillInstaller(obd)
    lock = tmp_path / 'state' / '.skill-lock.json'
    lock.parent.mkdir()
    lock.write_text(json.dumps({'skills': {SKILL_NAME: {}, 'other': {'ref': 'keep'}}}))
    installer._lock_path = lambda context: str(lock)

    assert installer.uninstall()
    assert not first.exists() and not second.exists()
    assert json.loads(lock.read_text())['skills'] == {'other': {'ref': 'keep'}}


def test_uninstall_rolls_back_paths_and_lock_on_lock_failure(tmp_path):
    target = make_bundle(tmp_path / 'project' / '.agents' / 'skills' / SKILL_NAME)
    obd = FakeObd(tmp_path, SimpleNamespace(force=False))
    config = CurrentConfig(target)
    config.data['path_hashes'] = {str(target): SkillInstaller._tree_hash(str(target))}
    obd.tool_manager.get_tool_config_by_name = lambda name: SimpleNamespace(config=config)
    installer = SkillInstaller(obd)
    lock = tmp_path / 'state' / '.skill-lock.json'
    lock.parent.mkdir()
    lock.write_text('{"skills": {"oceanbase-deploy": {}}}')
    installer._lock_path = lambda context: str(lock)
    installer._remove_lock_entry = lambda value: (_ for _ in ()).throw(OSError('lock failure'))

    assert not installer.uninstall()
    assert target.is_dir()
    assert json.loads(lock.read_text())['skills'] == {SKILL_NAME: {}}


def test_uninstall_restores_paths_lock_and_metadata_when_metadata_removal_fails(tmp_path):
    target = make_bundle(tmp_path / 'project' / '.agents' / 'skills' / SKILL_NAME)
    lock = tmp_path / 'project' / 'skills-lock.json'
    lock.write_text(json.dumps({'skills': {SKILL_NAME: {'ref': 'old'}}}))
    metadata = tmp_path / 'tool' / 'skill' / '.config'
    metadata.parent.mkdir(parents=True)
    metadata.write_text('version: 2.0.3\n')
    obd = FakeObd(tmp_path, SimpleNamespace(force=False))
    config = CurrentConfig(target)
    config.config_path = str(metadata)
    config.data.update({
        'lock_path': str(lock),
        'path_hashes': {str(target): SkillInstaller._tree_hash(str(target))},
    })
    obd.tool_manager.get_tool_config_by_name = lambda name: SimpleNamespace(config=config)
    obd.tool_manager.remove_tool_config = lambda name: False
    installer = SkillInstaller(obd)

    assert not installer.uninstall()
    assert target.is_dir()
    assert json.loads(lock.read_text())['skills'][SKILL_NAME] == {'ref': 'old'}
    assert metadata.read_text() == 'version: 2.0.3\n'


def test_command_builders_pin_agents_scope_and_copy_mode(tmp_path):
    installer = SkillInstaller(FakeObd(tmp_path))
    context = {'global': True, 'project_root': str(tmp_path), 'agents': ['codex', 'claude-code']}
    command = installer._add_command(context)

    assert command[:4] == ['add', 'oceanbase/oceanbase-skills', '--skill', SKILL_NAME]
    assert '--copy' in command and '--json' in command and '--global' in command
    assert command.count('--agent') == 2


def test_managed_paths_must_match_recorded_scope_and_agents(tmp_path):
    target = make_bundle(tmp_path / 'unrelated' / SKILL_NAME)
    installer = SkillInstaller(FakeObd(tmp_path))
    config = CurrentConfig(target)
    config.data['resolved_paths'] = [str(tmp_path / 'project' / '.agents' / 'skills' / SKILL_NAME)]
    context = installer._context(config)

    with pytest.raises(ValueError, match='do not match'):
        installer._validated_managed_paths(config, context)


def test_managed_paths_are_recomputed_from_scope_even_if_metadata_paths_agree(tmp_path):
    unrelated = make_bundle(tmp_path / 'unrelated' / SKILL_NAME)
    installer = SkillInstaller(FakeObd(tmp_path))
    config = CurrentConfig(unrelated)
    config.paths = [str(unrelated)]
    config.data.update({
        'paths': [str(unrelated)],
        'resolved_paths': [str(unrelated)],
        'project_root': str(tmp_path / 'project'),
        'agents': ['codex'],
        'scope': 'project',
    })
    context = installer._context(config)

    with pytest.raises(ValueError, match='do not match'):
        installer._validated_managed_paths(config, context)


def test_persisted_paths_and_lock_survive_environment_drift(tmp_path, monkeypatch):
    target = make_bundle(tmp_path / 'old-home' / '.agents' / 'skills' / SKILL_NAME)
    config = CurrentConfig(target)
    config.data.update({
        'scope': 'global',
        'resolved_paths': [str(target)],
        'lock_path': str(tmp_path / 'old-state' / 'skills' / '.skill-lock.json'),
        'cli_path_env': {
            'HOME': str(tmp_path / 'old-home'),
            'CODEX_HOME': str(tmp_path / 'old-codex-home'),
            'CLAUDE_CONFIG_DIR': None,
            'XDG_STATE_HOME': str(tmp_path / 'old-state'),
        },
    })
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'new-codex-home'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'new-state'))
    installer = SkillInstaller(FakeObd(tmp_path))
    context = installer._context(config)

    assert installer._validated_managed_paths(config, context) == [str(target)]
    assert installer._lock_path(context) == config.data['lock_path']


def make_legacy_global_installer(tmp_path, source='mirror-rpm'):
    home = tmp_path / 'home'
    codex_home = tmp_path / 'legacy-codex'
    target = make_bundle(codex_home / 'skills' / SKILL_NAME)
    config = CurrentConfig(target, source=source)
    config.paths = [str(target)]
    config.data.update({
        'scope': 'global',
        'project_root': str(tmp_path / 'project'),
        'agents': ['codex'],
        'paths': config.paths,
        'resolved_paths': config.paths,
        'path_hashes': {str(target): SkillInstaller._tree_hash(str(target))},
        'lock_path': str(home / '.agents' / '.skill-lock.json'),
        'cli_path_env': {
            'HOME': str(home),
            'CODEX_HOME': str(codex_home),
            'CLAUDE_CONFIG_DIR': None,
            'XDG_STATE_HOME': None,
        },
    })
    obd = FakeObd(tmp_path, SimpleNamespace(force=False))
    obd.tool_manager.get_tool_config_by_name = lambda name: SimpleNamespace(config=config)
    installer = SkillInstaller(obd)
    return installer, obd, config, target, home / '.agents' / 'skills' / SKILL_NAME


def test_legacy_global_path_can_be_uninstalled(tmp_path):
    installer, obd, _, target, _ = make_legacy_global_installer(tmp_path)
    obd.tool_manager.remove_tool_config = lambda name: True

    assert installer.uninstall()
    assert not target.exists()


def test_legacy_global_update_restores_old_path_when_no_update_exists(tmp_path):
    installer, _, config, legacy_target, current_target = make_legacy_global_installer(tmp_path)

    def run_cli(command, cwd, context=None):
        make_bundle(current_target, version=config.version)
        return True, json.dumps([{
            'name': SKILL_NAME,
            'path': str(current_target),
            'hash': 'same-version-official',
        }]), ''

    installer._run_cli = run_cli
    installer._prepare_mirror = lambda version=None: None

    assert installer.update()
    assert legacy_target.is_dir()
    assert not current_target.exists()


def test_legacy_global_official_update_migrates_to_current_path(tmp_path):
    installer, _, _, legacy_target, current_target = make_legacy_global_installer(
        tmp_path, source='skills-cli')
    committed = []

    def run_cli(command, cwd, context=None):
        make_bundle(current_target, version='2.0.4')
        return True, json.dumps([{
            'name': SKILL_NAME,
            'path': str(current_target),
            'hash': 'new-official',
        }]), ''

    def commit_result(result, snapshot):
        assert not legacy_target.exists()
        assert current_target.is_dir()
        committed.append(result)
        installer._discard_snapshot(snapshot)
        return True

    installer._run_cli = run_cli
    installer._commit_result = commit_result

    assert installer.update()
    assert committed[0]['paths'] == [str(current_target)]
    assert committed[0]['version'] == '2.0.4'
    assert not legacy_target.exists()
    assert current_target.is_dir()


def test_legacy_global_update_rejects_unmanaged_current_target(tmp_path):
    installer, obd, _, legacy_target, current_target = make_legacy_global_installer(tmp_path)
    make_bundle(current_target, marker='unmanaged')
    installer._run_cli = lambda *args, **kwargs: pytest.fail('skills CLI must not run')

    assert not installer.update()
    assert legacy_target.is_dir()
    assert (current_target / 'SKILL.md').read_text() == 'unmanaged'
    assert 'outside OBD management' in obd.messages[-1][1]


def test_legacy_global_force_update_can_replace_current_target(tmp_path):
    installer, _, _, legacy_target, current_target = make_legacy_global_installer(
        tmp_path, source='skills-cli')
    installer.options.force = True
    make_bundle(current_target, version='1.0.0', marker='unmanaged')
    committed = []

    def run_cli(command, cwd, context=None):
        shutil.rmtree(str(current_target))
        make_bundle(current_target, version='2.0.4', marker='managed')
        return True, json.dumps([{
            'name': SKILL_NAME,
            'path': str(current_target),
            'hash': 'new-official',
        }]), ''

    def commit_result(result, snapshot):
        committed.append(result)
        installer._discard_snapshot(snapshot)
        return True

    installer._run_cli = run_cli
    installer._commit_result = commit_result

    assert installer.update()
    assert committed[0]['paths'] == [str(current_target)]
    assert not legacy_target.exists()
    assert (current_target / 'SKILL.md').read_text() == 'managed'


def test_legacy_global_force_update_restores_both_paths_when_metadata_save_fails(tmp_path):
    installer, obd, config, legacy_target, current_target = make_legacy_global_installer(
        tmp_path, source='skills-cli')
    installer.options.force = True
    legacy_hash = installer._tree_hash(str(legacy_target))
    make_bundle(current_target, version='1.0.0', marker='unmanaged')
    unmanaged_hash = installer._tree_hash(str(current_target))

    def run_cli(command, cwd, context=None):
        shutil.rmtree(str(current_target))
        make_bundle(current_target, version='2.0.4', marker='managed')
        return True, json.dumps([{
            'name': SKILL_NAME,
            'path': str(current_target),
            'hash': 'new-official',
        }]), ''

    installer._run_cli = run_cli
    installer._save = lambda result: False

    assert not installer.update()
    assert installer._tree_hash(str(legacy_target)) == legacy_hash
    assert installer._tree_hash(str(current_target)) == unmanaged_hash
    assert (current_target / 'SKILL.md').read_text() == 'unmanaged'
    assert config.paths == [str(legacy_target)]
    assert not list(tmp_path.glob('skill-backup-*'))
    assert 'previous state was restored' in obd.messages[-1][1]


def test_legacy_global_symlink_alias_is_not_conflict_or_removed(tmp_path):
    home = tmp_path / 'home'
    agents_home = home / '.agents'
    agents_home.mkdir(parents=True)
    legacy_codex_home = tmp_path / 'legacy-codex'
    legacy_codex_home.symlink_to(agents_home, target_is_directory=True)
    legacy_target = make_bundle(legacy_codex_home / 'skills' / SKILL_NAME)
    current_target = home / '.agents' / 'skills' / SKILL_NAME
    config = CurrentConfig(legacy_target, source='skills-cli')
    config.paths = [str(legacy_target)]
    config.data.update({
        'scope': 'global',
        'project_root': str(tmp_path / 'project'),
        'agents': ['codex'],
        'paths': config.paths,
        'resolved_paths': config.paths,
        'path_hashes': {str(legacy_target): SkillInstaller._tree_hash(str(legacy_target))},
        'lock_path': str(home / '.agents' / '.skill-lock.json'),
        'cli_path_env': {
            'HOME': str(home),
            'CODEX_HOME': str(legacy_codex_home),
            'CLAUDE_CONFIG_DIR': None,
            'XDG_STATE_HOME': None,
        },
    })
    obd = FakeObd(tmp_path, SimpleNamespace(force=False))
    obd.tool_manager.get_tool_config_by_name = lambda name: SimpleNamespace(config=config)
    installer = SkillInstaller(obd)
    committed = []

    def run_cli(command, cwd, context=None):
        shutil.rmtree(str(current_target))
        make_bundle(current_target, version='2.0.4', marker='managed')
        return True, json.dumps([{
            'name': SKILL_NAME,
            'path': str(current_target),
            'hash': 'new-official',
        }]), ''

    def commit_result(result, snapshot):
        assert legacy_target.is_dir()
        assert current_target.is_dir()
        committed.append(result)
        installer._discard_snapshot(snapshot)
        return True

    installer._run_cli = run_cli
    installer._commit_result = commit_result

    assert installer.update()
    assert committed[0]['paths'] == [str(current_target)]
    assert legacy_target.is_dir()
    assert current_target.is_dir()
    assert installer._path_key(str(legacy_target)) == installer._path_key(str(current_target))


def test_legacy_global_leaf_symlink_is_removed_after_migration_and_uninstall(tmp_path):
    installer, obd, config, legacy_target, current_target = make_legacy_global_installer(
        tmp_path, source='skills-cli')
    shutil.rmtree(str(legacy_target))
    make_bundle(current_target, version=config.version, marker='current')
    legacy_target.symlink_to(current_target, target_is_directory=True)
    config.data['path_hashes'] = {
        str(legacy_target): installer._tree_hash(str(legacy_target)),
    }
    saved = {}

    def run_cli(command, cwd, context=None):
        shutil.rmtree(str(current_target))
        make_bundle(current_target, version='2.0.4', marker='updated')
        return True, json.dumps([{
            'name': SKILL_NAME,
            'path': str(current_target),
            'hash': 'new-official',
        }]), ''

    def save(result):
        saved.update(result)
        return True

    installer._run_cli = run_cli
    installer._save = save

    assert installer.update()
    assert not os.path.lexists(str(legacy_target))
    assert (current_target / 'SKILL.md').read_text() == 'updated'
    assert saved['paths'] == [str(current_target)]

    installed = CurrentConfig(current_target, version=saved['version'], source=saved['source'])
    installed.paths = saved['paths']
    installed.data.update(saved)
    obd.tool_manager.get_tool_config_by_name = lambda name: SimpleNamespace(config=installed)
    obd.tool_manager.remove_tool_config = lambda name: True

    assert installer.uninstall()
    assert not current_target.exists()
    assert not os.path.lexists(str(legacy_target))


def test_legacy_global_leaf_symlink_is_restored_when_no_update_exists(tmp_path):
    installer, _, config, legacy_target, current_target = make_legacy_global_installer(
        tmp_path, source='skills-cli')
    current_target.parent.mkdir(parents=True)
    current_target.symlink_to(legacy_target, target_is_directory=True)

    def run_cli(command, cwd, context=None):
        current_target.unlink()
        make_bundle(current_target, version=config.version, marker='cli-copy')
        return True, json.dumps([{
            'name': SKILL_NAME,
            'path': str(current_target),
            'hash': config.source_ref,
        }]), ''

    installer._run_cli = run_cli
    installer._prepare_mirror = lambda version=None: None

    assert installer.update()
    assert current_target.is_symlink()
    assert current_target.resolve() == legacy_target.resolve()
    assert (legacy_target / 'SKILL.md').read_text() == 'new'


def test_legacy_global_leaf_symlink_is_restored_when_metadata_save_fails(tmp_path):
    installer, obd, config, legacy_target, current_target = make_legacy_global_installer(
        tmp_path, source='skills-cli')
    current_target.parent.mkdir(parents=True)
    current_target.symlink_to(legacy_target, target_is_directory=True)
    legacy_hash = installer._tree_hash(str(legacy_target))

    def run_cli(command, cwd, context=None):
        current_target.unlink()
        make_bundle(current_target, version='2.0.4', marker='cli-copy')
        return True, json.dumps([{
            'name': SKILL_NAME,
            'path': str(current_target),
            'hash': 'new-official',
        }]), ''

    installer._run_cli = run_cli
    installer._save = lambda result: False

    assert not installer.update()
    assert current_target.is_symlink()
    assert current_target.resolve() == legacy_target.resolve()
    assert installer._tree_hash(str(legacy_target)) == legacy_hash
    assert config.paths == [str(legacy_target)]
    assert not list(tmp_path.glob('skill-backup-*'))
    assert 'previous state was restored' in obd.messages[-1][1]


def test_update_passes_persisted_cli_environment(tmp_path, monkeypatch):
    installer, _, config = make_update_installer(tmp_path)
    saved = {
        'HOME': '/old/home',
        'CODEX_HOME': '/old/codex',
        'CLAUDE_CONFIG_DIR': None,
        'XDG_STATE_HOME': '/old/state',
    }
    config.data['cli_path_env'] = saved
    monkeypatch.setenv('HOME', '/new/home')
    monkeypatch.setenv('CODEX_HOME', '/new/codex')
    captured = {}

    def run_cli(command, cwd, context=None):
        captured['context'] = context
        return False, '', 'offline'

    installer._run_cli = run_cli
    installer._prepare_mirror = lambda version=None: None

    assert installer.update()
    assert captured['context']['cli_path_env'] == saved


def test_missing_checksum_metadata_fails_closed(tmp_path):
    target = make_bundle(tmp_path / 'project' / '.agents' / 'skills' / SKILL_NAME)
    installer = SkillInstaller(FakeObd(tmp_path))
    config = CurrentConfig(target)

    assert not installer._paths_are_unmodified(config)
    assert 'checksum metadata is missing' in installer.obd.messages[-1][1]


def test_modified_managed_skill_requires_force(tmp_path):
    bundle = make_bundle(tmp_path / 'project' / '.agents' / 'skills' / SKILL_NAME)
    obd = FakeObd(tmp_path)
    installer = SkillInstaller(obd)
    original_hash = installer._tree_hash(str(bundle))
    config = SimpleNamespace(
        data={'path_hashes': {str(bundle): original_hash}}, paths=[str(bundle)])
    (bundle / 'SKILL.md').write_text('user edit')

    assert not installer._paths_are_unmodified(config)
    assert 'Use --force' in obd.messages[-1][1]


def test_atomic_install_restores_all_targets_on_second_commit_failure(tmp_path, monkeypatch):
    source = make_bundle(tmp_path / 'source', marker='new')
    first = make_bundle(tmp_path / 'one' / SKILL_NAME, version='1.0.0', marker='old-one')
    second = make_bundle(tmp_path / 'two' / SKILL_NAME, version='1.0.0', marker='old-two')
    installer = SkillInstaller(FakeObd(tmp_path))
    real_rename = os.rename

    def fail_second_staged_rename(source_path, destination_path):
        if destination_path == str(second) and os.path.basename(source_path) == 'new':
            raise OSError('simulated commit failure')
        return real_rename(source_path, destination_path)

    monkeypatch.setattr(os, 'rename', fail_second_staged_rename)
    with pytest.raises(OSError, match='simulated commit failure'):
        installer._install_bundle(str(source), [str(first), str(second)])

    assert (first / 'SKILL.md').read_text() == 'old-one'
    assert (second / 'SKILL.md').read_text() == 'old-two'
