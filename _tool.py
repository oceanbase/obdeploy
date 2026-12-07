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

from __future__ import absolute_import, division, print_function

import os
import tempfile
import re
import stat
import shutil
import subprocess
import uuid
try:
    from shlex import quote as shell_quote
except ImportError:
    from pipes import quote as shell_quote

from _manager import Manager
from _rpm import PackageInfo, Release
from _stdio import SafeStdio, FormatText
from tool import YamlLoader, DirectoryUtil
from const import (COMP_OBCLIENT, COMP_OCEANBASE_DIAGNOSTIC_TOOL, COMP_OBDIAG,
                   TOOL_TPCH, TOOL_TPCC, TOOL_SYSBENCH, COMP_JRE, TOOL_OMA,
                   TOOL_OB_LOADER_DUMPER, TOOL_SKILL)


yaml = YamlLoader()

TOOLS = [COMP_OBCLIENT, COMP_OCEANBASE_DIAGNOSTIC_TOOL, TOOL_TPCH, TOOL_TPCC,
         TOOL_SYSBENCH, COMP_JRE, TOOL_OMA, TOOL_OB_LOADER_DUMPER, TOOL_SKILL]
TOOL_ALIAS = {
    COMP_OBDIAG: COMP_OCEANBASE_DIAGNOSTIC_TOOL,
    'obloader': TOOL_OB_LOADER_DUMPER,
    'obdumper': TOOL_OB_LOADER_DUMPER,
}

VERSIONED_TOOLS = {
    TOOL_OMA: {
        'commands': {'oma': 'bin/start.sh'},
        'state_dirs': ['conf', 'config', 'db', 'report', 'reportTool', 'log', 'logs', 'dump', 'convert', 'upload', 'pdf/jpg', 'work'],
    },
    TOOL_OB_LOADER_DUMPER: {
        'commands': {
            'obloader': 'bin/obloader',
            'obdumper': 'bin/obdumper',
        },
        'state_dirs': ['conf', 'log', 'logs', 'tmp', 'output'],
    },
}


def find_java8_home():
    """Select the same supported Java for dependency checks and execution."""
    candidates = []
    if os.environ.get('JAVA_HOME'):
        candidates.append(os.path.join(os.environ['JAVA_HOME'], 'bin', 'java'))
    path_java = shutil.which('java')
    if path_java:
        candidates.append(path_java)
    for java in candidates:
        try:
            output = subprocess.check_output(
                [java, '-version'], stderr=subprocess.STDOUT, timeout=10
            ).decode('utf-8', 'replace')
            match = re.search(r'version\s+"1\.8(?:\.\d+)?(?:_\d+)?(?:-[^"\s]+)?"', output)
            if match:
                return os.path.dirname(os.path.dirname(os.path.realpath(java)))
        except Exception:
            pass
    return None


class ToolConfig(SafeStdio, PackageInfo):
  
    def __init__(self, config_path, repo_manager, stdio=None):
        self.config_path = config_path
        self.name = os.path.basename(os.path.split(config_path)[0])
        self._data = None
        self.repo_manager = repo_manager
        self.stdio = stdio
    
    @property  
    def data(self):
        if self._data is None:
            # load .config from tool
            if not os.path.exists(self.config_path):
                self._data = {}
            else:
                with open(self.config_path, 'rb') as f:
                    self._data = yaml.load(f)
            # load .data from repository manager
            if self._data and self.repo_manager and not self._data.get('source'):
                repo = self.repo_manager.get_repository(self.name, self._data.get('version'), package_hash=self._data.get('hash'))
                if repo:
                    self._data['arch'] = repo.arch
                    self._data['size'] = repo.size
        return self._data
    
    @property
    def version(self):
        return self.data.get('version') if self.data else None
    
    @property
    def path(self):
        return self.data.get('path') if self.data else None
    
    @property
    def arch(self):
        return self.data.get('arch') if self.data else None
    
    @property
    def size(self):
        return self.data.get('size') if self.data else None

    @property
    def release(self):
        return self.data.get('release', '') if self.data else ''

    @property
    def source(self):
        return self.data.get('source', 'mirror') if self.data else ''

    @property
    def paths(self):
        if not self.data:
            return []
        return self.data.get('paths') or ([self.path] if self.path else [])

    @property
    def agents(self):
        return self.data.get('agents', []) if self.data else []

    @property
    def scope(self):
        return self.data.get('scope', '') if self.data else ''

    @property
    def source_ref(self):
        return self.data.get('source_ref', '') if self.data else ''
    
    @property
    def hash(self):
        return self.data.get('hash') if self.data else None

    def save(self, version, repo_hash, path, release=None):
        return self.save_details({
            'version': version,
            'release': release,
            'hash': repo_hash,
            'path': path
        })

    def save_details(self, data):
        self.stdio.verbose('dump tool info to %s' % self.config_path)
        temporary = None
        try:
            config_dir = os.path.dirname(self.config_path)
            fd, temporary = tempfile.mkstemp(prefix='.config.', dir=config_dir)
            with os.fdopen(fd, 'w') as f:
                yaml.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, self.config_path)
            self._data = data
            return True
        except:
            self.stdio.exception('dump tool info to %s failed' % self.config_path)
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)
        return False


class Tool(SafeStdio):
    CONFIG_YAML = '.config'
  
    def __init__(self, config_dir, repo_manager, stdio=None):
        self.config_path = os.path.join(config_dir, self.CONFIG_YAML)
        self.name = os.path.split(config_dir)[1]
        self._config = None
        self.stdio = stdio
        self.force = False
        self.repo_manager=repo_manager
        
    def set_force(self, force):
        self.force = force
        
    @property
    def config(self):
        return ToolConfig(self.config_path, self.repo_manager, self.stdio)
    
    def save_config(self, version, repo_hash, path, release=None):
        return self.config.save(version, repo_hash, path, release=release)
      
    def install(self, repository, install_path):
        if self.config.path == "" or self.config.path == "/" or self.config.path == os.getenv('HOME') or self.config.path == "/etc" or self.config.path == "/var":
            self.stdio.error('Refuse a high-risk deletion operation of tool %s' % self.name)
            return False
        elif self.config.path:
            if not self.uninstall():
                self.stdio.error('Failed to unintall the old version of tool %s' % self.name)
                return False
        else:
            pass
        if DirectoryUtil.copy(repository.repository_dir, install_path, self.stdio):
            return True
        else:
            return False
    
    def uninstall(self):
        if not self.config.path:
            self.stdio.error('Tool %s has no install folder' % self.name)
            return False
        if self.config.path == "" or self.config.path == "/" or self.config.path == os.getenv('HOME') or self.config.path == "/etc" or self.config.path == "/var":
            self.stdio.error('Refuse a high-risk deletion operation of tool %s' % self.name)
            return False
        if not DirectoryUtil.rm(self.config.path, self.stdio):
            self.stdio.error('remove tool %s failed' % self.name)
            return False
        return True


class ToolManager(Manager):

    RELATIVE_PATH = 'tool/'
    
    def __init__(self, home_path, repo_manager, lock_manager=None, stdio=None):
        super(ToolManager, self).__init__(home_path, stdio)
        self.home_path = home_path
        self.lock_manager = lock_manager
        self.repo_manager = repo_manager

    @staticmethod
    def is_versioned_tool(name):
        return name in VERSIONED_TOOLS

    def get_tool_data_path(self, name):
        return os.path.join(self.home_path, 'tool-data', name)

    def _install_path_overlaps_tool_data(self, install_path):
        program_path = os.path.realpath(install_path)
        data_paths = [os.path.join(self.home_path, 'tool-data')]
        for name, config in VERSIONED_TOOLS.items():
            tool_data = self.get_tool_data_path(name)
            data_paths.append(tool_data)
            data_paths.append(os.path.join(tool_data, 'defaults'))
            data_paths.extend(os.path.join(tool_data, state) for state in config['state_dirs'])
        for path in data_paths:
            data_path = os.path.realpath(path)
            if os.path.commonpath((program_path, data_path)) in (program_path, data_path):
                return True
        return False

    @staticmethod
    def get_tool_version_path(install_path, version, release=None):
        version_dir = str(version)
        if release is not None:
            release_value = release.simple() if hasattr(release, 'simple') else str(release)
            if release_value:
                version_dir = '%s-%s' % (version_dir, release_value)
        return os.path.join(install_path, 'versions', version_dir)

    def _copy_tree(self, src, dst):
        try:
            shutil.copytree(src, dst, symlinks=True)
            return True
        except Exception as e:
            self.stdio and self.stdio.exception('copy %s to %s failed: %s' % (src, dst, e))
            return False

    def _initialize_tool_state(self, src, dst):
        temporary_path = '%s.tmp-%s' % (dst, uuid.uuid4().hex)
        try:
            if not DirectoryUtil.mkdir(os.path.dirname(dst), stdio=self.stdio):
                return False
            if os.path.isdir(src) and not os.path.islink(src):
                shutil.copytree(src, temporary_path, symlinks=True)
            else:
                shutil.copy2(src, temporary_path)
            os.rename(temporary_path, dst)
            return True
        except Exception as e:
            self.stdio and self.stdio.exception('initialize tool data %s failed: %s' % (dst, e))
            DirectoryUtil.rm(temporary_path, self.stdio)
            return False

    def _prepare_state_dirs(self, tool_name, version_path, version_id=None):
        data_path = self.get_tool_data_path(tool_name)
        if not DirectoryUtil.mkdir(data_path, stdio=self.stdio):
            return False
        defaults_path = os.path.join(
            data_path, 'defaults', version_id or os.path.basename(version_path))
        for name in VERSIONED_TOOLS[tool_name]['state_dirs']:
            packaged_path = os.path.join(version_path, name)
            state_path = os.path.join(data_path, name)
            if os.path.lexists(packaged_path):
                if not os.path.exists(state_path):
                    if not self._initialize_tool_state(packaged_path, state_path):
                        return False
                try:
                    DirectoryUtil.mkdir(defaults_path, stdio=self.stdio)
                    default_item = os.path.join(defaults_path, name)
                    DirectoryUtil.mkdir(os.path.dirname(default_item), stdio=self.stdio)
                    if not os.path.lexists(default_item):
                        if not self._initialize_tool_state(packaged_path, default_item):
                            return False
                    DirectoryUtil.rm(packaged_path, self.stdio)
                except Exception as e:
                    self.stdio and self.stdio.exception('preserve default tool data %s failed: %s' % (name, e))
                    return False
            elif not os.path.exists(state_path):
                if not DirectoryUtil.mkdir(state_path, stdio=self.stdio):
                    return False
            try:
                DirectoryUtil.mkdir(os.path.dirname(packaged_path), stdio=self.stdio)
                os.symlink(state_path, packaged_path)
            except Exception as e:
                self.stdio and self.stdio.exception('link tool data %s failed: %s' % (name, e))
                return False
        return True

    def stage_versioned_tool(self, tool, repository, install_path):
        if not self.check_versioned_tool_paths(tool.name, install_path):
            return None
        version_path = self.get_tool_version_path(install_path, repository.version, repository.release)
        if os.path.isdir(version_path):
            self.stdio and self.stdio.error(
                'Tool version %s-%s already exists. Publish changed content with a new RPM release.' %
                (repository.version, repository.release))
            return None
        versions_path = os.path.dirname(version_path)
        if not DirectoryUtil.mkdir(versions_path, stdio=self.stdio):
            return None
        staging_path = '%s.tmp-%s' % (version_path, uuid.uuid4().hex)
        if not self._copy_tree(repository.repository_dir, staging_path):
            DirectoryUtil.rm(staging_path, self.stdio)
            return None
        if not self._prepare_state_dirs(tool.name, staging_path, os.path.basename(version_path)):
            DirectoryUtil.rm(staging_path, self.stdio)
            return None
        try:
            os.rename(staging_path, version_path)
        except Exception as e:
            self.stdio and self.stdio.exception('stage tool version %s failed: %s' % (repository.version, e))
            DirectoryUtil.rm(staging_path, self.stdio)
            return None
        return version_path

    def check_versioned_tool_paths(self, tool_name, install_path):
        if tool_name not in VERSIONED_TOOLS:
            return True
        if self._install_path_overlaps_tool_data(install_path):
            self.stdio and self.stdio.error(
                'Tool program directory %s overlaps persistent tool data. '
                'Use a separate installation prefix.' % install_path)
            return False
        # Official startup scripts expand paths without shell quoting and use eval.
        # Check both spellings because their `pwd` resolves directory symlinks.
        paths = [('install path', install_path), ('resolved install path', os.path.realpath(install_path))]
        java_home = find_java8_home()
        if java_home:
            paths.extend([('Java home', java_home), ('resolved Java home', os.path.realpath(java_home))])
        for label, path in paths:
            if not re.fullmatch(r'[A-Za-z0-9/_.+\-]+', path):
                self.stdio and self.stdio.error(
                    'Official %s startup scripts do not support %s %r. '
                    'Use a path containing only ASCII letters, digits, /, _, ., + and -.' %
                    (tool_name, label, path))
                return False
        return True

    def check_versioned_tool_host(self, tool_name, install_path, force=False):
        if not self.check_versioned_tool_paths(tool_name, install_path):
            return False
        if tool_name != TOOL_OMA:
            return True
        cpu_count = os.cpu_count() or 0
        try:
            memory_bytes = os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES')
        except (AttributeError, ValueError, OSError):
            memory_bytes = 0
        disk_parent = install_path
        while not os.path.exists(disk_parent):
            parent = os.path.dirname(disk_parent)
            if parent == disk_parent:
                break
            disk_parent = parent
        disk_bytes = shutil.disk_usage(disk_parent).free
        failures = []
        if cpu_count < 8:
            failures.append('CPU cores %s < 8' % cpu_count)
        if memory_bytes and memory_bytes < 16 * 1024 ** 3:
            failures.append('memory %.1f GiB < 16 GiB' % (memory_bytes / float(1024 ** 3)))
        if disk_bytes < 2 * 1024 ** 3:
            failures.append('free disk %.1f GiB < 2 GiB' % (disk_bytes / float(1024 ** 3)))
        if not failures:
            return True
        message = 'OMA host requirement check failed: %s' % ', '.join(failures)
        if force:
            self.stdio and self.stdio.warn('%s; continue because --force is set' % message)
            return True
        self.stdio and self.stdio.error('%s. Use --force to continue for a non-production validation.' % message)
        return False

    def _launcher_content(self, tool_name, relative_command):
        data_path = self.get_tool_data_path(tool_name)
        system_java_home = shell_quote(find_java8_home() or '')
        return '''#!/bin/sh
set -eu
SCRIPT_PATH=$0
while [ -L "$SCRIPT_PATH" ]; do
    LINK_TARGET=$(readlink "$SCRIPT_PATH")
    case "$LINK_TARGET" in
        /*) SCRIPT_PATH=$LINK_TARGET ;;
        *) SCRIPT_PATH=$(dirname -- "$SCRIPT_PATH")/$LINK_TARGET ;;
    esac
done
TOOL_ROOT=$(CDPATH= cd -- "$(dirname -- "$SCRIPT_PATH")/.." && pwd)
APP_ROOT="$TOOL_ROOT/current"
PRIVATE_JAVA_HOME="$APP_ROOT/lib/jre"
if [ -x "$PRIVATE_JAVA_HOME/bin/java" ]; then
    export JAVA_HOME="$PRIVATE_JAVA_HOME"
    export PATH="$JAVA_HOME/bin:$PATH"
elif [ -n %s ]; then
    export JAVA_HOME=%s
    export PATH="$JAVA_HOME/bin:$PATH"
fi
DEFAULT_DATA_DIR=%s
export OBD_TOOL_DATA_DIR="${OBD_TOOL_DATA_DIR:-$DEFAULT_DATA_DIR}"
exec "$APP_ROOT/%s" "$@"
''' % (system_java_home, system_java_home,
       shell_quote(data_path), relative_command)

    @staticmethod
    def _snapshot_node(path):
        if os.path.islink(path):
            return ('link', os.readlink(path), None)
        if os.path.isfile(path):
            with open(path, 'rb') as stream:
                return ('file', stream.read(), stat.S_IMODE(os.stat(path).st_mode))
        if os.path.lexists(path):
            raise ValueError('Refuse to replace non-file activation path %s' % path)
        return None

    @staticmethod
    def _publish_node(path, value):
        if value is None:
            if os.path.lexists(path):
                os.remove(path)
            return
        tmp_path = '%s.tmp-%s' % (path, uuid.uuid4().hex)
        try:
            kind, content, mode = value
            if kind == 'link':
                os.symlink(content, tmp_path)
            else:
                with open(tmp_path, 'wb') as stream:
                    stream.write(content)
                os.chmod(tmp_path, mode)
            os.replace(tmp_path, path)
        finally:
            if os.path.lexists(tmp_path):
                os.remove(tmp_path)

    def _write_launchers(self, tool_name, install_path):
        bin_path = os.path.join(install_path, 'bin')
        user_bin_path = os.path.join(self.home_path, 'bin')
        for path in (bin_path, user_bin_path):
            if not DirectoryUtil.mkdir(path, stdio=self.stdio):
                return False
        for command, relative_command in VERSIONED_TOOLS[tool_name]['commands'].items():
            launcher_path = os.path.join(bin_path, command)
            self._publish_node(launcher_path, (
                'file', self._launcher_content(tool_name, relative_command).encode('utf-8'), 0o755))
            self._publish_node(os.path.join(user_bin_path, command), ('link', launcher_path, None))
        self.add_path_to_bash_profile(user_bin_path, self.stdio)
        return True

    def activate_versioned_tool(self, tool, install_path, version_path, save_config=None):
        """Publish current, all launchers and config as one recoverable operation."""
        if not os.path.isdir(version_path):
            self.stdio and self.stdio.error('Tool version path %s does not exist' % version_path)
            return False
        current_path = os.path.join(install_path, 'current')
        activation_paths = [current_path]
        for command in VERSIONED_TOOLS[tool.name]['commands']:
            activation_paths.extend((os.path.join(install_path, 'bin', command),
                                     os.path.join(self.home_path, 'bin', command)))
        snapshots = {}
        try:
            snapshots = {path: self._snapshot_node(path) for path in activation_paths}
            self._publish_node(current_path, (
                'link', os.path.relpath(version_path, install_path), None))
            if not self._write_launchers(tool.name, install_path):
                raise RuntimeError('Unable to publish tool launchers')
            if save_config is not None and not save_config():
                raise RuntimeError('Unable to save tool configuration')
            return True
        except Exception as e:
            self.stdio and self.stdio.exception('activate tool version failed: %s' % e)
            for path, snapshot in snapshots.items():
                try:
                    self._publish_node(path, snapshot)
                except Exception as restore_error:
                    self.stdio and self.stdio.exception('restore %s failed: %s' % (path, restore_error))
            return False

    @staticmethod
    def get_active_version_path(install_path):
        current_path = os.path.join(install_path, 'current')
        if not os.path.islink(current_path):
            return None
        version_path = os.path.realpath(current_path)
        return version_path if os.path.isdir(version_path) else None

    def restore_versioned_tool(self, tool, install_path, version_path):
        if version_path:
            return self.activate_versioned_tool(tool, install_path, version_path)
        current_path = os.path.join(install_path, 'current')
        if os.path.lexists(current_path):
            os.remove(current_path)
        for command in VERSIONED_TOOLS[tool.name]['commands']:
            for launcher in (
                    os.path.join(install_path, 'bin', command),
                    os.path.join(self.home_path, 'bin', command)):
                if os.path.lexists(launcher):
                    os.remove(launcher)
        return True

    def validate_versioned_tool(self, tool_name, version_path):
        env = os.environ.copy()
        private_java_home = os.path.join(version_path, 'lib', 'jre')
        if os.path.isfile(os.path.join(private_java_home, 'bin', 'java')):
            env['JAVA_HOME'] = private_java_home
            env['PATH'] = os.path.join(private_java_home, 'bin') + os.pathsep + env.get('PATH', '')
        else:
            system_java_home = find_java8_home()
            if system_java_home:
                env['JAVA_HOME'] = system_java_home
                env['PATH'] = os.path.join(system_java_home, 'bin') + os.pathsep + env.get('PATH', '')
        for command in VERSIONED_TOOLS[tool_name]['commands'].values():
            command_path = os.path.join(version_path, command)
            if not os.path.isfile(command_path):
                self.stdio and self.stdio.error('Tool command %s does not exist' % command_path)
                return False
            try:
                ret = subprocess.run(
                    [command_path, '--help'], env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            except Exception as e:
                self.stdio and self.stdio.exception('Validate tool command %s failed: %s' % (command_path, e))
                return False
            if ret.returncode != 0:
                self.stdio and self.stdio.error('Tool command %s --help returned %s' % (command_path, ret.returncode))
                return False
        return True

    def discard_versioned_tool(self, version_path):
        install_path = os.path.dirname(os.path.dirname(version_path))
        if self.get_active_version_path(install_path) == os.path.realpath(version_path):
            self.stdio and self.stdio.error('Refuse to discard active tool version %s' % version_path)
            return False
        return DirectoryUtil.rm(version_path, self.stdio)
        
    def _lock(self, read_only=False):
        if self.lock_manager:
            if read_only:
                return self.lock_manager.mirror_and_repo_sh_lock()
            else:
                return self.lock_manager.mirror_and_repo_ex_lock()
        return True
        
    def get_tool_list(self):
        tools = []
        for name in os.listdir(self.path):
            path = os.path.join(self.path, name)
            if os.path.isdir(path):
                tools.append(Tool(path, self.repo_manager, stdio=self.stdio))
        return tools
      
    def is_belong_tool(self, name):
        name = TOOL_ALIAS.get(name, name)
        if name in TOOLS:
            return True
        return False
    
    def get_tool_offical_name(self, name):
        offical_name = None
        if not self.is_belong_tool(name):
            return offical_name
        name = TOOL_ALIAS.get(name, name)
        return name
    
    def get_support_tool_list(self):
        return TOOLS
    
    def get_tool_config_by_name(self, name):
        self._lock(True)
        path = os.path.join(self.path, name)
        if os.path.isdir(path):
            return Tool(path, self.repo_manager, stdio=self.stdio)
        return None
    
    def create_tool_config(self, name):
        self._lock()
        config_dir = os.path.join(self.path, name)
        self._mkdir(config_dir)
        return Tool(config_dir, self.repo_manager, stdio=self.stdio)
    
    def remove_tool_config(self, name):
        self._lock()
        config_dir = os.path.join(self.path, name)
        return self._rm(config_dir)
        
    def install_tool(self, tool, repository, install_path):
        return tool.install(repository, install_path)
    
    def install_requirement(self, repository, install_path, copy_tree=False):
        if copy_tree:
            if not DirectoryUtil.mkdir(os.path.dirname(install_path), stdio=self.stdio):
                return False
            return self._copy_tree(repository.repository_dir, install_path)
        if DirectoryUtil.copy(repository.repository_dir, install_path, self.stdio):
            return True
        else:
            return False
    
    def uninstall_tool(self, tool, purge_data=False):
        install_path = tool.config.path
        if (self.is_versioned_tool(tool.name) and not purge_data and install_path
                and self._install_path_overlaps_tool_data(install_path)):
            self.stdio and self.stdio.error(
                'Refuse to uninstall %s: program directory overlaps persistent tool data. '
                'Preserve your data before using --purge-data.' % tool.name)
            return False
        ret = tool.uninstall()
        if not ret:
            return False
        if self.is_versioned_tool(tool.name):
            self.restore_versioned_tool(tool, install_path, None)
            if purge_data:
                ret = DirectoryUtil.rm(self.get_tool_data_path(tool.name), self.stdio) and ret
        return ret
    
    def update_tool(self, tool, repository, install_path):
        if self.is_versioned_tool(tool.name):
            version_path = self.stage_versioned_tool(tool, repository, install_path)
            return bool(version_path and self.activate_versioned_tool(tool, install_path, version_path))
        if not self.uninstall_tool(tool):
            return False
        if not self.install_tool(tool, repository, install_path):
            return False
        return True
    
    def is_tool_install(self, name):
        config_dir = os.path.join(self.path, name)
        if os.path.isdir(config_dir):
            return True
        return False
    
    def check_if_avaliable_update(self, tool, package):
        if package.version > tool.config.version:
            return True
        if not package.version == tool.config.version:
            return False
        installed_release = tool.config.release
        if installed_release is None and self.is_versioned_tool(tool.name):
            repository = self.repo_manager.get_repository(
                tool.name, tool.config.version, package_hash=tool.config.hash)
            installed_release = getattr(repository, 'release', None)
        if installed_release is not None:
            return package.release > Release(str(installed_release))
        # Preserve the historical version-only behavior for existing tools.
        return False
    
    def ln_to_global(self, client, tool_path, tool_name, stdio):
        link_name = f'/usr/local/bin/{tool_name}'
        if client.config.username == 'root':
            cmd = f'ln -s {tool_path} {link_name}'
        else:
            cmd = f'sudo ln -s {tool_path} {link_name}'
        ret = client.execute_command(cmd, stdio=stdio)
        return ret
    
    def unln_to_global(self, client, tool_name, stdio):
        link_name = f'/usr/local/bin/{tool_name}'
        if client.config.username == 'root':
            cmd = f'unlink {link_name}'
        else:
            cmd = f'sudo -s unlink {link_name}'
        return client.execute_command(cmd, stdio=stdio)

    
    def add_path_to_bash_profile(self, path, stdio):
        home_dir = os.getenv('HOME')
        bash_profile_path = os.path.join(home_dir, '.bash_profile')
        content = []
        if os.path.exists(bash_profile_path):
            with open(bash_profile_path, 'r') as file:
                content = file.readlines()
        managed_line = 'export PATH="$PATH":%s' % shell_quote(path)
        path_exists = any(line.strip() == managed_line or
                          (path in line and 'PATH=' in line) for line in content)
        if not path_exists:
            with open(bash_profile_path, 'a') as file:
                file.write('\n%s\n' % managed_line)
            stdio.print(FormatText.info("Please source ~/.bash_profile to enable it"))

    def remove_path_from_bash_profile(self, path):
        home_dir = os.getenv('HOME')
        bash_profile_path = os.path.join(home_dir, '.bash_profile')
        with open(bash_profile_path, 'r') as file:
            content = file.readlines()

        new_content = []
        path_found = False
        managed_line = 'export PATH="$PATH":%s' % shell_quote(path)
        for line in content:
            if line.strip() == managed_line:
                path_found = True
                continue
            if line.startswith("export PATH="):
                line_content = line.strip().split('=', 1)[1].strip('"')
                paths = line_content.split(':')
                if path in paths:
                    paths.remove(path)
                    path_found = True
                    new_content.append('export PATH="%s"\n' % ':'.join(paths))
                else:
                    new_content.append(line)
            else:
                new_content.append(line)
        if path_found:
            with open(bash_profile_path, 'w') as file:
                file.writelines(new_content)
