# coding: utf-8

from __future__ import absolute_import, division, print_function

import importlib.util
import os
import shutil
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from _plugin import InstallPlugin


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_PATH = PROJECT_ROOT / 'plugins' / 'general' / '0.1' / 'install_repo.py'


def load_plugin():
    spec = importlib.util.spec_from_file_location(
        'general_install_repo_under_test', str(PLUGIN_PATH))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeResult(object):

    def __init__(self, stdout='', stderr='', success=True):
        self.stdout = stdout
        self.stderr = stderr
        self.success = success

    def __bool__(self):
        return self.success

    __nonzero__ = __bool__


class FakeStdio(object):

    def __init__(self):
        self.errors = []
        self.loading_results = []

    def start_loading(self, *args, **kwargs):
        pass

    def stop_loading(self, *args, **kwargs):
        self.loading_results.append(args[0])

    def verbose(self, *args, **kwargs):
        pass

    def exception(self, *args, **kwargs):
        pass

    def error(self, message):
        self.errors.append(message)

    def sub_io(self):
        return self


class FakeClient(object):

    def __init__(self, remote_obd_home='/remote/.obd',
                 fail_home_install=False, fail_data_upload=False,
                 fail_payload_upload=False, fail_dir_upload=False,
                 local_host=False,
                 repository_data=None):
        self.remote_obd_home = remote_obd_home
        self.fail_home_install = fail_home_install
        self.fail_data_upload = fail_data_upload
        self.fail_payload_upload = fail_payload_upload
        self.fail_dir_upload = fail_dir_upload
        self.local_host = local_host
        self._is_local = local_host
        self.config = SimpleNamespace(
            host='server1', username='deploy-user')
        self.repository_data = repository_data or (
            'version: 4.6.2.0\nhash: controller-package-hash\n')
        self.put_files = []
        self.put_dirs = []
        self.env = {}
        self.commands = []

    def execute_command(self, command):
        self.commands.append(command)
        if command.startswith('echo ${OBD_HOME'):
            return FakeResult(self.remote_obd_home + '\n')
        if command.startswith('cat '):
            return FakeResult(self.repository_data)
        if command.startswith('mkdir -p ${_home_path}'):
            return FakeResult(success=not self.fail_home_install)
        return FakeResult()

    def add_env(self, name, value, save=False):
        self.env[name] = value

    def is_local(self):
        return self.local_host

    def is_localhost(self):
        return self.local_host

    def put_file(self, source, target, stdio=None):
        self.put_files.append((source, target))
        if self.fail_data_upload and source.endswith('/.data'):
            return False
        if self.fail_payload_upload and not source.endswith('/.data'):
            return False
        return True

    def put_dir(self, source, target, stdio=None):
        self.put_dirs.append((source, target))
        if self.fail_dir_upload:
            return False
        return True


class FilesystemClient(FakeClient):

    def __init__(self, *args, **kwargs):
        self.fail_swap = kwargs.pop('fail_swap', False)
        self.swap_failure_injected = False
        super(FilesystemClient, self).__init__(*args, **kwargs)

    def execute_command(self, command):
        self.commands.append(command)
        if command.startswith('echo ${OBD_HOME'):
            return FakeResult(self.remote_obd_home + '\n')
        if command.startswith('cat '):
            return FakeResult(self.repository_data)
        if command.startswith('mkdir -p ${_home_path}'):
            if self.fail_home_install:
                return FakeResult(success=False)
            home_path = Path(self.env['_home_path'])
            repository_path = Path(self.env['_repo_dir'])
            home_path.mkdir(parents=True, exist_ok=True)
            for directory in repository_path.rglob('*'):
                if directory.is_dir():
                    (home_path / directory.relative_to(repository_path)).mkdir(
                        parents=True, exist_ok=True)
            return FakeResult()
        if command.startswith('ls -1 ${source}'):
            return FakeResult(success=os.path.isdir(self.env['source']))
        if command.startswith('cd ${source} && find -type'):
            return FakeResult()

        if (self.fail_swap and not self.swap_failure_injected and
                '_obd_backup_path' in command):
            self.swap_failure_injected = True
            staged_path = self.env['_obd_staged_path']
            if os.path.isdir(staged_path):
                shutil.rmtree(staged_path)
            elif os.path.lexists(staged_path):
                os.unlink(staged_path)

        command_env = os.environ.copy()
        command_env.update(self.env)
        process = subprocess.run(
            command, shell=True, env=command_env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True)
        return FakeResult(
            process.stdout, process.stderr, process.returncode == 0)

    def put_file(self, source, target, stdio=None):
        self.put_files.append((source, target))
        if self.fail_data_upload and source.endswith('/.data'):
            return False
        if self.fail_payload_upload and not source.endswith('/.data'):
            return False
        target_path = Path(target)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        return True

    def put_dir(self, source, target, stdio=None):
        self.put_dirs.append((source, target))
        if self.fail_payload_upload or self.fail_dir_upload:
            return False
        shutil.copytree(source, target, dirs_exist_ok=True)
        return True


class FakeRepository(object):

    def __init__(self, repository_dir):
        self.name = 'oceanbase.ai'
        self.version = '4.6.2.0'
        self.hash = 'controller-package-hash'
        self.repository_dir = str(repository_dir)
        self.data_file_path = os.path.join(self.repository_dir, '.data')

    def __eq__(self, other):
        if isinstance(other, dict):
            return (other.get('version') == self.version and
                    other.get('hash') == self.hash)
        return self is other

    def __str__(self):
        return '%s-%s-%s' % (self.name, self.version, self.hash)


class FakeClusterConfig(object):

    def __init__(self, server, home_path='/remote/oceanbase.ai'):
        self.servers = [server]
        self.home_path = home_path

    def get_server_conf(self, server):
        assert server in self.servers
        return {'home_path': self.home_path}

    @staticmethod
    def get_global_conf():
        return {}

    @staticmethod
    def is_ln_install_mode():
        return True


class FakeInstallPlugin(object):

    def __init__(self, file_items):
        self.file_items = file_items

    def file_map(self, repository):
        return self.file_items


def make_install_case(tmp_path, remote_obd_home='/remote/.obd',
                      fail_home_install=False, fail_data_upload=False,
                      fail_payload_upload=False, fail_dir_upload=False,
                      include_directory=False, local_host=False,
                      remote_home_path='/remote/oceanbase.ai'):
    repository_dir = (
        tmp_path / '.obd' / 'repository' / 'oceanbase.ai' /
        '4.6.2.0' / 'controller-package-hash')
    binary_path = repository_dir / 'bin' / 'observer'
    binary_path.parent.mkdir(parents=True)
    binary_path.write_bytes(b'controller package')
    repository = FakeRepository(repository_dir)
    Path(repository.data_file_path).write_text(
        'version: 4.6.2.0\nhash: controller-package-hash\n')

    server = 'server1'
    client = FakeClient(
        remote_obd_home=remote_obd_home,
        fail_home_install=fail_home_install,
        fail_data_upload=fail_data_upload,
        fail_payload_upload=fail_payload_upload,
        fail_dir_upload=fail_dir_upload,
        local_host=local_host)
    stdio = FakeStdio()
    context = SimpleNamespace(
        cluster_config=FakeClusterConfig(server, remote_home_path),
        clients={server: client},
        stdio=stdio,
        return_true=lambda **kwargs: kwargs,
    )
    file_items = {
        'observer': InstallPlugin.FileItem(
            'bin/observer', 'bin/observer', InstallPlugin.FileItemType.BIN,
            InstallPlugin.InstallMethod.ANY, None)
    }
    if include_directory:
        etc_path = repository_dir / 'etc'
        etc_path.mkdir()
        (etc_path / 'observer.conf').write_text('controller config')
        file_items['etc'] = InstallPlugin.FileItem(
            'etc', 'etc', InstallPlugin.FileItemType.DIR,
            InstallPlugin.InstallMethod.ANY, None)

    return SimpleNamespace(
        binary_path=binary_path,
        client=client,
        context=context,
        file_items=file_items,
        repository=repository,
        stdio=stdio,
    )


def make_stateful_install_case(tmp_path, fail_data_upload=False,
                               fail_payload_upload=False, fail_swap=False,
                               include_directory=False,
                               fail_dir_upload=False):
    remote_obd_home = tmp_path / 'remote' / '.obd'
    remote_home_path = tmp_path / 'remote' / 'oceanbase.ai'
    case = make_install_case(
        tmp_path, remote_obd_home=str(remote_obd_home),
        fail_data_upload=fail_data_upload,
        fail_payload_upload=fail_payload_upload,
        fail_dir_upload=fail_dir_upload,
        include_directory=include_directory,
        remote_home_path=str(remote_home_path))
    client = FilesystemClient(
        remote_obd_home=str(remote_obd_home),
        fail_data_upload=fail_data_upload,
        fail_payload_upload=fail_payload_upload,
        fail_dir_upload=fail_dir_upload,
        fail_swap=fail_swap)
    case.client = client
    case.context.clients['server1'] = client

    remote_repository = (
        remote_obd_home / 'repository' / 'oceanbase.ai' /
        '4.6.2.0' / 'controller-package-hash')
    remote_binary = remote_repository / 'bin' / 'observer'
    remote_binary.parent.mkdir(parents=True)
    remote_binary.write_bytes(b'dirty remote package')
    (remote_repository / '.data').write_text(client.repository_data)
    (remote_repository / 'old-repository-marker').write_text('keep me')
    case.remote_repository = remote_repository
    case.remote_home_path = remote_home_path
    return case


def assert_old_repository_is_intact(case):
    assert (case.remote_repository / 'bin' / 'observer').read_bytes() == (
        b'dirty remote package')
    assert (case.remote_repository / 'old-repository-marker').read_text() == (
        'keep me')
    assert not list(case.remote_repository.parent.glob(
        case.remote_repository.name + '.obd-backup-*'))
    assert not list(case.remote_repository.parent.glob(
        case.remote_repository.name + '.obd-upload-*'))


def install_case(tmp_path, case):
    return load_plugin().install_repo(
        case.context,
        str(tmp_path / '.obd'),
        case.repository,
        FakeInstallPlugin(case.file_items),
        case.repository,
        {},
        {},
        'error',
    )


def test_matching_remote_metadata_does_not_reuse_remote_package(tmp_path):
    case = make_install_case(tmp_path)

    assert case.client.repository_data == Path(
        case.repository.data_file_path).read_text()

    result = install_case(tmp_path, case)

    assert result['checked'] is True
    assert case.stdio.errors == []
    payload_upload = next(
        upload for upload in case.client.put_files
        if upload[0] == str(case.binary_path))
    staged_repository = payload_upload[1].rsplit('/bin/observer', 1)[0]
    final_repository = (
        '/remote/.obd/repository/oceanbase.ai/4.6.2.0/'
        'controller-package-hash')
    assert staged_repository.startswith(final_repository + '.obd-upload-')
    assert payload_upload[1] != str(case.binary_path)
    assert (case.repository.data_file_path,
            staged_repository + '/.data') in case.client.put_files
    assert case.client.env['_obd_staged_path'] == staged_repository
    assert case.client.env['_obd_target_path'] == final_repository


def test_successful_swap_activates_complete_controller_repository(tmp_path):
    case = make_stateful_install_case(tmp_path, include_directory=True)

    result = install_case(tmp_path, case)

    assert result['checked'] is True
    assert (case.remote_repository / 'bin' / 'observer').read_bytes() == (
        b'controller package')
    assert (case.remote_repository / 'etc' / 'observer.conf').read_text() == (
        'controller config')
    assert (case.remote_repository / '.data').read_text() == Path(
        case.repository.data_file_path).read_text()
    assert not (case.remote_repository / 'old-repository-marker').exists()
    assert not list(case.remote_repository.parent.glob(
        case.remote_repository.name + '.obd-backup-*'))
    assert not list(case.remote_repository.parent.glob(
        case.remote_repository.name + '.obd-upload-*'))
    installed_binary = case.remote_home_path / 'bin' / 'observer'
    assert installed_binary.is_symlink()
    assert installed_binary.resolve() == (
        case.remote_repository / 'bin' / 'observer')


def test_controller_upload_fails_when_install_to_home_fails(tmp_path):
    case = make_install_case(tmp_path, fail_home_install=True)

    result = install_case(tmp_path, case)

    assert result is False
    assert case.stdio.errors == [
        'Failed to install repository '
        'oceanbase.ai-4.6.2.0-controller-package-hash '
        'to /remote/oceanbase.ai'
    ]
    assert case.stdio.loading_results == ['fail']


def test_matching_local_repository_path_avoids_self_copy(tmp_path):
    controller_obd_home = str(tmp_path / '.obd')
    case = make_install_case(
        tmp_path, remote_obd_home=controller_obd_home,
        include_directory=True, local_host=True)

    result = install_case(tmp_path, case)

    assert result['checked'] is True
    assert case.client.put_files == []
    assert case.client.put_dirs == []
    assert '_obd_staged_path' not in case.client.env


def test_local_address_with_remote_transport_still_uploads(tmp_path):
    controller_obd_home = str(tmp_path / '.obd')
    case = make_install_case(
        tmp_path, remote_obd_home=controller_obd_home, local_host=False)
    case.client.is_localhost = lambda: True
    case.client.config.host = '127.0.0.1'

    result = install_case(tmp_path, case)

    assert result['checked'] is True
    payload_upload = next(
        upload for upload in case.client.put_files
        if upload[0] == str(case.binary_path))
    final_repository = case.repository.repository_dir
    assert payload_upload[1].startswith(
        final_repository + '.obd-upload-')
    assert case.client.env['_obd_target_path'] == final_repository


def test_matching_local_repository_path_rejects_missing_directory(tmp_path):
    controller_obd_home = str(tmp_path / '.obd')
    case = make_install_case(
        tmp_path, remote_obd_home=controller_obd_home,
        include_directory=True, local_host=True)
    controller_directory = Path(case.repository.repository_dir) / 'etc'
    shutil.rmtree(controller_directory)

    result = install_case(tmp_path, case)

    assert result is False
    assert case.client.put_files == []
    assert case.client.put_dirs == []
    assert case.stdio.errors == [
        'Repository directory {} does not exist'.format(
            controller_directory)
    ]
    assert case.stdio.loading_results == ['fail']


def test_matching_local_repository_path_rejects_missing_file(tmp_path):
    controller_obd_home = str(tmp_path / '.obd')
    case = make_install_case(
        tmp_path, remote_obd_home=controller_obd_home, local_host=True)
    case.binary_path.unlink()

    result = install_case(tmp_path, case)

    assert result is False
    assert case.client.put_files == []
    assert case.client.put_dirs == []
    assert case.stdio.errors == [
        'Repository file {} does not exist'.format(case.binary_path)
    ]
    assert case.stdio.loading_results == ['fail']


def test_remote_directory_is_staged_with_complete_repository(tmp_path):
    case = make_install_case(tmp_path, include_directory=True)

    result = install_case(tmp_path, case)

    assert result['checked'] is True
    final_repository = (
        '/remote/.obd/repository/oceanbase.ai/4.6.2.0/'
        'controller-package-hash')
    assert len(case.client.put_dirs) == 1
    source, target = case.client.put_dirs[0]
    assert source == os.path.join(case.repository.repository_dir, 'etc')
    assert target.startswith(final_repository + '.obd-upload-')
    assert case.client.env['_obd_target_path'] == final_repository


def test_data_upload_failure_keeps_existing_repository(tmp_path):
    case = make_stateful_install_case(tmp_path, fail_data_upload=True)

    result = install_case(tmp_path, case)

    assert result is False
    assert '_obd_target_path' not in case.client.env
    assert not any('_obd_backup_path' in command
                   for command in case.client.commands)
    assert_old_repository_is_intact(case)
    assert case.stdio.loading_results == ['fail']


def test_payload_upload_failure_keeps_existing_repository(tmp_path):
    case = make_stateful_install_case(tmp_path, fail_payload_upload=True)

    result = install_case(tmp_path, case)

    assert result is False
    assert '_obd_target_path' not in case.client.env
    assert not any('_obd_backup_path' in command
                   for command in case.client.commands)
    assert_old_repository_is_intact(case)
    assert case.stdio.loading_results == ['fail']


def test_directory_upload_failure_keeps_existing_repository(tmp_path):
    case = make_stateful_install_case(
        tmp_path, include_directory=True, fail_dir_upload=True)

    result = install_case(tmp_path, case)

    assert result is False
    assert len(case.client.put_files) == 1
    assert len(case.client.put_dirs) == 1
    assert '_obd_target_path' not in case.client.env
    assert not any('_obd_backup_path' in command
                   for command in case.client.commands)
    assert_old_repository_is_intact(case)
    assert case.stdio.loading_results == ['fail']


def test_swap_failure_restores_existing_repository(tmp_path):
    case = make_stateful_install_case(tmp_path, fail_swap=True)

    result = install_case(tmp_path, case)

    assert result is False
    assert case.client.swap_failure_injected is True
    assert_old_repository_is_intact(case)
    assert case.stdio.errors == [
        'Failed to replace repository '
        'oceanbase.ai-4.6.2.0-controller-package-hash on server1'
    ]
    assert case.stdio.loading_results == ['fail']


def test_missing_controller_directory_keeps_existing_repository(tmp_path):
    case = make_stateful_install_case(tmp_path, include_directory=True)
    shutil.rmtree(Path(case.repository.repository_dir) / 'etc')

    result = install_case(tmp_path, case)

    assert result is False
    assert_old_repository_is_intact(case)
    assert case.stdio.errors == [
        'Repository directory {}/etc does not exist'.format(
            case.repository.repository_dir)
    ]
    assert case.stdio.loading_results == ['fail']


def test_controller_directory_replaced_by_file_keeps_existing_repository(
        tmp_path):
    case = make_stateful_install_case(tmp_path, include_directory=True)
    controller_directory = Path(case.repository.repository_dir) / 'etc'
    shutil.rmtree(controller_directory)
    controller_directory.write_text('not a directory')

    result = install_case(tmp_path, case)

    assert result is False
    assert_old_repository_is_intact(case)
    assert case.stdio.errors == [
        'Repository directory {} does not exist'.format(controller_directory)
    ]
    assert case.stdio.loading_results == ['fail']


@pytest.mark.parametrize('repository_mode,bin_mode', [(0o755, 0o751), (0o2750, 0o2751)])
def test_replacement_preserves_existing_directory_permissions(
        tmp_path, repository_mode, bin_mode):
    case = make_stateful_install_case(tmp_path, include_directory=True)
    os.chmod(case.remote_repository, repository_mode)
    os.chmod(case.remote_repository / 'bin', bin_mode)
    original = {
        path.relative_to(case.remote_repository): path.stat()
        for path in (case.remote_repository, case.remote_repository / 'bin')
    }
    mask = os.umask(0o077)
    try:
        result = install_case(tmp_path, case)
    finally:
        os.umask(mask)

    assert result['checked'] is True
    for relative, before in original.items():
        after = (case.remote_repository / relative).stat()
        assert stat.S_IMODE(after.st_mode) == stat.S_IMODE(before.st_mode)
        assert (after.st_uid, after.st_gid) == (before.st_uid, before.st_gid)
    assert (case.remote_repository / 'bin' / 'observer').read_bytes() == b'controller package'


def test_directory_metadata_failure_preserves_existing_repository(tmp_path):
    case = make_stateful_install_case(tmp_path)
    execute_command = case.client.execute_command

    def fail_metadata(command):
        if command.startswith('find ') and '_obd_staged_path' in command:
            return FakeResult(success=False)
        return execute_command(command)

    case.client.execute_command = fail_metadata
    result = install_case(tmp_path, case)

    assert result is False
    assert_old_repository_is_intact(case)


def test_first_install_without_existing_repository(tmp_path):
    case = make_stateful_install_case(tmp_path)
    shutil.rmtree(case.remote_repository)

    result = install_case(tmp_path, case)

    assert result['checked'] is True
    assert (case.remote_repository / 'bin' / 'observer').read_bytes() == b'controller package'


@pytest.mark.parametrize('payload', ['bin/observer', 'etc/observer.conf', 'etc/nested/child.conf'])
def test_upload_inherits_existing_setgid_group(tmp_path, payload):
    groups = [group for group in os.getgroups() if group != os.getgid()]
    if not groups:
        pytest.skip('requires a supplementary group different from the primary group')
    group = groups[0]
    case = make_stateful_install_case(tmp_path, include_directory=True)
    source = Path(case.repository.repository_dir) / payload
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b'controller package')
    binary_directory = (case.remote_repository / payload).parent
    binary_directory.mkdir(parents=True, exist_ok=True)
    os.chown(binary_directory, -1, group)
    os.chmod(binary_directory, 0o2750)
    os.chmod(source, 0o750)

    mask = os.umask(0o077)
    try:
        result = install_case(tmp_path, case)
    finally:
        os.umask(mask)

    assert result['checked'] is True
    binary = case.remote_repository / payload
    assert binary.stat().st_gid == group
    assert stat.S_IMODE(binary.stat().st_mode) == 0o750
    assert stat.S_IMODE(binary_directory.stat().st_mode) == 0o2750


def test_payload_group_failure_preserves_existing_repository(tmp_path):
    case = make_stateful_install_case(tmp_path)
    execute_command = case.client.execute_command

    def fail_metadata(command):
        if command.startswith('find ') and '_obd_staged_path' in command:
            command = command.replace('chgrp ', 'false ')
        return execute_command(command)

    groups = [group for group in os.getgroups() if group != os.getgid()]
    if not groups:
        pytest.skip('requires a supplementary group')
    os.chown(case.remote_repository / 'bin', -1, groups[0])
    os.chmod(case.remote_repository / 'bin', 0o2750)
    case.client.execute_command = fail_metadata
    assert install_case(tmp_path, case) is False
    assert_old_repository_is_intact(case)


@pytest.mark.parametrize('payload', ['bin/observer', 'etc/nested/child.conf'])
def test_real_rsync_preserves_shared_payload_group(tmp_path, payload):
    rsync = shutil.which('rsync')
    groups = [group for group in os.getgroups() if group != os.getgid()]
    if not rsync or not groups:
        pytest.skip('requires rsync and a supplementary group')
    case = make_stateful_install_case(tmp_path, include_directory=True)
    source = Path(case.repository.repository_dir) / payload
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b'controller package')
    os.chmod(source, 0o750)
    directory = (case.remote_repository / payload).parent
    directory.mkdir(parents=True, exist_ok=True)
    os.chown(directory, -1, groups[0])
    os.chmod(directory, 0o2750)

    def upload(source, target, stdio=None):
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        return subprocess.run([rsync, '-a', '-W', '-L', source, target],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE).returncode == 0

    def upload_dir(source, target, stdio=None):
        Path(target).mkdir(parents=True, exist_ok=True)
        return upload(source + '/', target + '/', stdio)

    case.client.put_file = upload
    case.client.put_dir = upload_dir
    assert install_case(tmp_path, case)['checked'] is True
    target = case.remote_repository / payload
    assert target.stat().st_gid == groups[0]
    assert stat.S_IMODE(target.stat().st_mode) == 0o750
    assert target.read_bytes() == b'controller package'


def test_dereferenced_directory_payload_preserves_shared_group(tmp_path):
    groups = [group for group in os.getgroups() if group != os.getgid()]
    if not groups:
        pytest.skip('requires a supplementary group')
    case = make_stateful_install_case(tmp_path, include_directory=True)
    external = tmp_path / 'external'
    (external / 'nested').mkdir(parents=True)
    payload = external / 'nested' / 'child.conf'
    payload.write_bytes(b'controller config')
    os.chmod(payload, 0o750)
    (Path(case.repository.repository_dir) / 'etc' / 'linked').symlink_to(external)
    directory = case.remote_repository / 'etc' / 'linked' / 'nested'
    directory.mkdir(parents=True)
    os.chown(directory, -1, groups[0])
    os.chmod(directory, 0o2750)

    assert install_case(tmp_path, case)['checked'] is True
    result = directory / 'child.conf'
    assert result.stat().st_gid == groups[0]
    assert stat.S_IMODE(result.stat().st_mode) == 0o750
    assert result.read_bytes() == b'controller config'


@pytest.mark.parametrize('existing_override', [False, True])
def test_new_subdirectories_inherit_nearest_setgid_policy(tmp_path, existing_override):
    groups = [group for group in os.getgroups() if group != os.getgid()]
    if not groups:
        pytest.skip('requires a supplementary group')
    case = make_stateful_install_case(tmp_path, include_directory=True)
    source = Path(case.repository.repository_dir) / 'etc' / 'new' / 'deep' / '.child.conf'
    source.parent.mkdir(parents=True)
    source.write_bytes(b'new controller config')
    os.chmod(source, 0o750)
    remote_etc = case.remote_repository / 'etc'
    remote_etc.mkdir()
    os.chown(remote_etc, -1, groups[0])
    os.chmod(remote_etc, 0o2750)
    if existing_override:
        (remote_etc / 'new').mkdir()
        os.chown(remote_etc / 'new', -1, os.getgid())
        os.chmod(remote_etc / 'new', 0o2750)
    expected_group = os.getgid() if existing_override else groups[0]

    assert install_case(tmp_path, case)['checked'] is True
    for relative in ('new', 'new/deep', 'new/deep/.child.conf'):
        assert (remote_etc / relative).stat().st_gid == expected_group
    for relative in ('new', 'new/deep'):
        assert stat.S_IMODE((remote_etc / relative).stat().st_mode) & 0o2000
    assert stat.S_IMODE((remote_etc / 'new/deep/.child.conf').stat().st_mode) == 0o750
    assert (remote_etc / 'new/deep/.child.conf').read_bytes() == b'new controller config'
