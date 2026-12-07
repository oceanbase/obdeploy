# coding: utf-8
# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

from __future__ import absolute_import, division, print_function

import hashlib
import json
import os
import shutil
import subprocess
import tempfile

from _plugin import PluginType
from _rpm import Package, Release, Version
from const import COMP_OCEANBASE_DEPLOY_SKILL, TOOL_SKILL


SKILL_NAME = 'oceanbase-deploy'
SKILL_SOURCE = 'oceanbase/oceanbase-skills'
SKILLS_CLI_VERSION = '1.7.0'
CLI_PATH_ENV_KEYS = ('HOME', 'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'XDG_STATE_HOME')
REQUIRED_PATHS = (
    'SKILL.md',
    'references',
    'cluster-management',
    'obd-administration',
    'tenant-management',
    'testing-and-benchmark',
    'obdiag-diagnostics',
)


class SkillBundleError(ValueError):
    pass


class SkillInstaller(object):

    AGENT_PATHS = {
        'codex': ('.agents/skills', '.agents/skills'),
        'claude-code': ('.claude/skills', '.claude/skills'),
        'cursor': ('.agents/skills', '.agents/skills'),
        'gemini-cli': ('.agents/skills', '.agents/skills'),
        'windsurf': ('.windsurf/skills', '.codeium/windsurf/skills'),
    }
    LEGACY_GLOBAL_AGENT_PATHS = {
        'codex': '.codex/skills',
        'claude-code': '.claude/skills',
        'cursor': '.cursor/skills',
        'gemini-cli': '.gemini/skills',
        'windsurf': '.codeium/windsurf/skills',
    }

    def __init__(self, obd):
        self.obd = obd
        self.stdio = obd.stdio
        self.options = obd.options

    def _message(self, level, message):
        self.obd._call_stdio(level, message)

    def _agents(self):
        values = getattr(self.options, 'agents', None) or []
        agents = []
        for value in values:
            for agent in value.split(','):
                agent = agent.strip()
                if agent and agent not in agents:
                    agents.append(agent)
        if not agents:
            home = os.path.expanduser('~')
            detected = {
                'codex': os.path.expanduser(os.getenv('CODEX_HOME') or os.path.join(home, '.codex')),
                'claude-code': os.path.expanduser(os.getenv('CLAUDE_CONFIG_DIR') or os.path.join(home, '.claude')),
                'cursor': os.path.join(home, '.cursor'),
                'gemini-cli': os.path.join(home, '.gemini'),
                'windsurf': os.path.join(home, '.codeium', 'windsurf'),
            }
            agents = [name for name, path in detected.items() if os.path.isdir(path)]
        return agents or ['codex']

    def _context(self, config=None):
        data = config.data if config else {}
        global_scope = bool(data.get('scope') == 'global') if data else bool(getattr(self.options, 'global_scope', False))
        project_root = data.get('project_root') if data else getattr(self.options, 'project_dir', None)
        project_root = os.path.abspath(os.path.expanduser(project_root or os.getcwd()))
        agents = data.get('agents') if data else self._agents()
        context = {
            'scope': 'global' if global_scope else 'project',
            'global': global_scope,
            'project_root': project_root,
            'agents': agents,
            'cli_path_env': data.get('cli_path_env') if data else {
                key: os.environ.get(key) for key in CLI_PATH_ENV_KEYS
            },
        }
        if data.get('lock_path'):
            context['lock_path'] = data['lock_path']
        return context

    def _target_paths(self, context):
        path_env = context.get('cli_path_env') or {}
        home_value = path_env['HOME'] if 'HOME' in path_env else os.getenv('HOME')
        home = os.path.abspath(os.path.expanduser(home_value or '~'))
        paths = []
        for agent in context['agents']:
            if agent not in self.AGENT_PATHS:
                raise ValueError("Unsupported agent '%s'. Supported agents: %s" % (agent, ', '.join(sorted(self.AGENT_PATHS))))
            relative = self.AGENT_PATHS[agent][1 if context['global'] else 0]
            if context['global'] and agent == 'claude-code':
                claude_home = path_env['CLAUDE_CONFIG_DIR'] if 'CLAUDE_CONFIG_DIR' in path_env else os.getenv('CLAUDE_CONFIG_DIR')
                base = os.path.join(os.path.abspath(os.path.expanduser(claude_home or os.path.join(home, '.claude'))), 'skills')
            else:
                base = os.path.join(home, relative) if context['global'] else os.path.join(context['project_root'], relative)
            path = os.path.join(base, SKILL_NAME)
            if path not in paths:
                paths.append(path)
        return paths

    def _legacy_target_paths(self, context):
        if not context['global']:
            return self._target_paths(context)
        path_env = context.get('cli_path_env') or {}
        home_value = path_env['HOME'] if 'HOME' in path_env else os.getenv('HOME')
        home = os.path.abspath(os.path.expanduser(home_value or '~'))
        paths = []
        for agent in context['agents']:
            if agent not in self.LEGACY_GLOBAL_AGENT_PATHS:
                raise ValueError("Unsupported agent '%s'. Supported agents: %s" % (
                    agent, ', '.join(sorted(self.AGENT_PATHS))))
            relative = self.LEGACY_GLOBAL_AGENT_PATHS[agent]
            if agent == 'codex':
                codex_home = path_env['CODEX_HOME'] if 'CODEX_HOME' in path_env else os.getenv('CODEX_HOME')
                base = os.path.abspath(os.path.expanduser(codex_home or os.path.join(home, '.codex')))
            elif agent == 'claude-code':
                claude_home = path_env['CLAUDE_CONFIG_DIR'] if 'CLAUDE_CONFIG_DIR' in path_env else os.getenv('CLAUDE_CONFIG_DIR')
                base = os.path.abspath(os.path.expanduser(claude_home or os.path.join(home, '.claude')))
            else:
                base = os.path.join(home, os.path.dirname(relative))
            path = os.path.join(base, 'skills', SKILL_NAME)
            if path not in paths:
                paths.append(path)
        return paths

    def _cli_cwd(self, context):
        if not context['global']:
            return context['project_root']
        path_env = context.get('cli_path_env') or {}
        home_value = path_env['HOME'] if 'HOME' in path_env else os.getenv('HOME')
        candidates = [os.path.abspath(os.path.expanduser(home_value or '~'))]
        try:
            candidates.append(os.getcwd())
        except OSError:
            pass
        candidates.append(self.obd.home_path)
        return next((path for path in candidates if os.path.isdir(path)), self.obd.home_path)

    @staticmethod
    def _safe_skill_path(path):
        path = os.path.abspath(path)
        return os.path.basename(path) == SKILL_NAME and path not in ('/', os.path.expanduser('~'))

    @staticmethod
    def _path_key(path):
        path = os.path.abspath(os.path.expanduser(path))
        return os.path.normcase(os.path.realpath(path))

    @classmethod
    def _path_in(cls, path, paths):
        key = cls._path_key(path)
        return any(cls._path_key(candidate) == key for candidate in paths)

    @staticmethod
    def _snapshot_path_key(path):
        """Identify a directory entry without following a leaf symlink."""
        path = os.path.abspath(os.path.expanduser(path))
        parent = os.path.normcase(os.path.realpath(os.path.dirname(path)))
        return parent, os.path.normcase(os.path.basename(path))

    @classmethod
    def _unique_snapshot_paths(cls, paths):
        unique = []
        keys = set()
        for path in paths:
            key = cls._snapshot_path_key(path)
            if key not in keys:
                keys.add(key)
                unique.append(path)
        return unique

    @staticmethod
    def _tree_hash(path):
        digest = hashlib.sha256()
        for root, dirs, files in os.walk(path):
            dirs.sort()
            files.sort()
            for name in files:
                file_path = os.path.join(root, name)
                relative = os.path.relpath(file_path, path).replace(os.sep, '/')
                digest.update(relative.encode('utf-8'))
                digest.update(b'\0')
                if os.path.islink(file_path):
                    digest.update(os.readlink(file_path).encode('utf-8'))
                else:
                    with open(file_path, 'rb') as stream:
                        while True:
                            chunk = stream.read(1024 * 1024)
                            if not chunk:
                                break
                            digest.update(chunk)
                digest.update(b'\0')
        return digest.hexdigest()

    @staticmethod
    def _tree_size(path):
        size = 0
        for root, _, files in os.walk(path):
            for name in files:
                file_path = os.path.join(root, name)
                if not os.path.islink(file_path):
                    size += os.path.getsize(file_path)
        return size

    @staticmethod
    def _file_sha256(path):
        digest = hashlib.sha256()
        with open(path, 'rb') as stream:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _bundle_version(path):
        package_json = os.path.join(path, 'package.json')
        if not os.path.isfile(package_json):
            return None
        try:
            with open(package_json, 'r') as stream:
                return str(json.load(stream).get('version') or '') or None
        except Exception:
            return None

    def _validate_bundle(self, path):
        missing = [name for name in REQUIRED_PATHS if not os.path.exists(os.path.join(path, name))]
        if missing:
            raise SkillBundleError('Skill bundle is incomplete; missing: %s' % ', '.join(missing))
        version = self._bundle_version(path)
        if not version:
            raise SkillBundleError('Skill bundle has no version in package.json')
        return version

    @staticmethod
    def _writable_targets(paths):
        for path in paths:
            parent = os.path.dirname(os.path.abspath(path))
            while not os.path.exists(parent):
                parent = os.path.dirname(parent)
            if not os.path.isdir(parent) or not os.access(parent, os.W_OK | os.X_OK):
                raise PermissionError('Skill target is not writable: %s' % path)

    def _snapshot(self, paths):
        root = tempfile.mkdtemp(prefix='skill-backup-', dir=self.obd.home_path)
        copies = {}
        for index, path in enumerate(paths):
            if os.path.lexists(path):
                destination = os.path.join(root, str(index))
                if os.path.islink(path):
                    os.symlink(os.readlink(path), destination)
                elif os.path.isdir(path):
                    shutil.copytree(path, destination, symlinks=True)
                else:
                    shutil.copy2(path, destination)
                copies[path] = destination
            else:
                copies[path] = None
        return root, copies

    def _restore_snapshot(self, snapshot):
        root, copies = snapshot
        try:
            for path, backup in copies.items():
                if os.path.lexists(path):
                    if os.path.islink(path) or os.path.isfile(path):
                        os.unlink(path)
                    else:
                        shutil.rmtree(path)
                if backup:
                    parent = os.path.dirname(path)
                    if not os.path.isdir(parent):
                        os.makedirs(parent)
                    if os.path.islink(backup):
                        os.symlink(os.readlink(backup), path)
                    elif os.path.isdir(backup):
                        shutil.copytree(backup, path, symlinks=True)
                    else:
                        shutil.copy2(backup, path)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    @staticmethod
    def _discard_snapshot(snapshot):
        shutil.rmtree(snapshot[0], ignore_errors=True)

    def _install_bundle(self, source, paths):
        self._validate_bundle(source)
        prepared = []
        committed = []
        try:
            for path in paths:
                if not self._safe_skill_path(path):
                    raise ValueError('Unsafe Skill target path: %s' % path)
                parent = os.path.dirname(path)
                if not os.path.isdir(parent):
                    os.makedirs(parent)
                transaction = tempfile.mkdtemp(prefix='.obd-skill-', dir=parent)
                staged = os.path.join(transaction, 'new')
                backup = os.path.join(transaction, 'old')
                shutil.copytree(source, staged, symlinks=True)
                self._validate_bundle(staged)
                prepared.append((path, transaction, staged, backup, os.path.lexists(path)))
            for path, transaction, staged, backup, existed in prepared:
                if existed:
                    os.rename(path, backup)
                try:
                    os.rename(staged, path)
                except Exception:
                    if existed and os.path.lexists(backup):
                        os.rename(backup, path)
                    raise
                committed.append((path, transaction, backup, existed))
            for _, transaction, _, _ in committed:
                shutil.rmtree(transaction, ignore_errors=True)
            return True
        except Exception:
            for path, transaction, backup, existed in reversed(committed):
                if os.path.lexists(path):
                    if os.path.islink(path):
                        os.unlink(path)
                    else:
                        shutil.rmtree(path)
                if existed and os.path.lexists(backup):
                    os.rename(backup, path)
                shutil.rmtree(transaction, ignore_errors=True)
            for _, transaction, _, _, _ in prepared[len(committed):]:
                shutil.rmtree(transaction, ignore_errors=True)
            raise

    def _paths_are_unmodified(self, config):
        expected = config.data.get('path_hashes') or {}
        for path in config.paths:
            if not os.path.isdir(path):
                self._message('error', 'Managed Skill path is missing: %s' % path)
                return False
            if not expected.get(path):
                self._message('error', 'Managed Skill checksum metadata is missing for %s. Use --force to replace it.' % path)
                return False
            if self._tree_hash(path) != expected[path]:
                self._message('error', 'Managed Skill files were modified: %s. Use --force to replace them.' % path)
                return False
        return True

    def _validated_managed_paths(self, config, context):
        recorded = [os.path.abspath(os.path.expanduser(path)) for path in config.paths]
        resolved = config.data.get('resolved_paths') or []
        persisted = [os.path.abspath(os.path.expanduser(path)) for path in resolved]
        expected = self._target_paths(context)
        allowed = [set(expected)]
        if context['global']:
            allowed.append(set(self._legacy_target_paths(context)))
        if (not recorded or not persisted or
                set(recorded) != set(persisted) or set(recorded) not in allowed):
            raise ValueError('Managed Skill paths do not match the recorded scope and agents')
        if any(not self._safe_skill_path(path) for path in recorded):
            raise ValueError('Managed Skill metadata contains an unsafe target path')
        return recorded

    def _remove_managed_paths(self, paths):
        for path in paths:
            if not self._safe_skill_path(path):
                raise ValueError('Unsafe Skill target path: %s' % path)
            if os.path.islink(path):
                os.unlink(path)
            elif os.path.exists(path):
                shutil.rmtree(path)

    @classmethod
    def _obsolete_paths(cls, previous_paths, current_paths):
        current_entries = {
            os.path.normcase(os.path.abspath(os.path.expanduser(path)))
            for path in current_paths
        }
        obsolete = []
        for path in previous_paths:
            entry = os.path.normcase(os.path.abspath(os.path.expanduser(path)))
            if entry in current_entries:
                continue
            # Remove a legacy leaf symlink even when it resolves to a current
            # target. A parent-directory alias is not a leaf symlink and is
            # retained because both paths name the same directory entry.
            if os.path.islink(path) or not cls._path_in(path, current_paths):
                obsolete.append(path)
        return obsolete

    def _run_cli(self, command, cwd, context=None):
        npx = shutil.which('npx')
        git = shutil.which('git')
        if not npx or not git:
            missing = [name for name, value in (('npx', npx), ('git', git)) if not value]
            return False, '', 'missing required command(s): %s' % ', '.join(missing)
        full_command = [npx, '--yes', 'skills@%s' % SKILLS_CLI_VERSION] + command
        env = os.environ.copy()
        for key, value in (context or {}).get('cli_path_env', {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        try:
            process = subprocess.Popen(
                full_command,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
            )
            stdout, stderr = process.communicate(timeout=180)
            return process.returncode == 0, stdout, stderr
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
            return False, stdout, 'skills CLI timed out after 180 seconds%s' % (': %s' % stderr if stderr else '')
        except Exception as error:
            return False, '', str(error)

    def _add_command(self, context):
        command = [
            'add', SKILL_SOURCE,
            '--skill', SKILL_NAME,
            '--copy', '--json', '-y',
        ]
        for agent in context['agents']:
            command.extend(['--agent', agent])
        if context['global']:
            command.append('--global')
        return command

    @staticmethod
    def _lock_path(context):
        if context.get('lock_path'):
            return context['lock_path']
        if not context['global']:
            return os.path.join(context['project_root'], 'skills-lock.json')
        path_env = context.get('cli_path_env') or {}
        xdg_state_home = path_env['XDG_STATE_HOME'] if 'XDG_STATE_HOME' in path_env else os.getenv('XDG_STATE_HOME')
        if xdg_state_home:
            return os.path.join(os.path.expanduser(xdg_state_home), 'skills', '.skill-lock.json')
        home_value = path_env['HOME'] if 'HOME' in path_env else os.getenv('HOME')
        return os.path.join(os.path.expanduser(home_value or '~'), '.agents', '.skill-lock.json')

    def _official_result(self, stdout, paths, context):
        records = []
        try:
            records = json.loads(stdout.strip())
        except Exception:
            pass
        actual_paths = [path for path in paths if os.path.isdir(path)]
        if len(actual_paths) != len(paths):
            missing = sorted(set(paths) - set(actual_paths))
            raise SkillBundleError('skills CLI did not install every requested target: %s' % ', '.join(missing))
        for path in actual_paths:
            self._validate_bundle(path)
        first = actual_paths[0]
        record = next((item for item in records if item.get('name') == SKILL_NAME), {}) if isinstance(records, list) else {}
        source_ref = record.get('ref') or record.get('hash')
        lock_path = self._lock_path(context)
        if not source_ref and os.path.isfile(lock_path):
            try:
                with open(lock_path, 'r') as stream:
                    lock_data = json.load(stream)
                lock_record = (lock_data.get('skills') or {}).get(SKILL_NAME) or {}
                for key in ('commit', 'commitSha', 'hash', 'computedHash', 'skillFolderHash', 'ref'):
                    if lock_record.get(key):
                        source_ref = lock_record[key]
                        break
            except Exception:
                pass
        return self._result(
            first,
            actual_paths,
            context,
            'skills-cli',
            version=self._bundle_version(first),
            release='0',
            source_ref=source_ref,
        )

    def _result(self, source_path, paths, context, source, version, release='0', source_ref=None, package_hash=None):
        path_hashes = {path: self._tree_hash(path) for path in paths}
        return {
            'version': str(version),
            'release': str(release or '0'),
            'hash': path_hashes[paths[0]],
            'package_hash': package_hash or '',
            'path': paths[0],
            'paths': paths,
            'resolved_paths': paths,
            'path_hashes': path_hashes,
            'arch': 'noarch',
            'size': sum(self._tree_size(path) for path in paths),
            'source': source,
            'source_ref': source_ref or '',
            'agents': context['agents'],
            'scope': context['scope'],
            'project_root': context['project_root'],
            'lock_path': self._lock_path(context),
            'cli_path_env': context.get('cli_path_env', {}),
            'skills_cli_version': SKILLS_CLI_VERSION if source == 'skills-cli' else '',
        }

    def _save(self, result):
        tool = self.obd.tool_manager.create_tool_config(TOOL_SKILL)
        return tool.config.save_details(result)

    def _commit_result(self, result, snapshot, new_install=False):
        if self._save(result):
            self._discard_snapshot(snapshot)
            return True
        self._restore_snapshot(snapshot)
        if new_install:
            self.obd.tool_manager.remove_tool_config(TOOL_SKILL)
        self._message('error', 'Failed to save Skill installation metadata; the previous state was restored.')
        return False

    def _install_official(self, context, paths):
        snapshot = self._snapshot(paths + [self._lock_path(context)])
        success, stdout, stderr = self._run_cli(self._add_command(context), self._cli_cwd(context), context)
        if not success:
            self._restore_snapshot(snapshot)
            return None, stderr.strip() or 'skills CLI failed'
        try:
            result = self._official_result(stdout, paths, context)
            return (result, snapshot), None
        except SkillBundleError as error:
            self._restore_snapshot(snapshot)
            return None, str(error)
        except Exception as error:
            self._restore_snapshot(snapshot)
            return None, str(error)

    def _prepare_mirror(self, version=None):
        info = self.obd.mirror_manager.get_best_pkg(
            name=COMP_OCEANBASE_DEPLOY_SKILL, version=version, arch='noarch', only_info=True,
            require_checked=True)
        if not info:
            return None
        plugin = self.obd.plugin_manager.get_best_plugin(PluginType.INSTALL, COMP_OCEANBASE_DEPLOY_SKILL, info.version)
        if not plugin:
            raise RuntimeError('no install plugin supports %s %s' % (COMP_OCEANBASE_DEPLOY_SKILL, info.version))
        package = self.obd.mirror_manager.get_best_pkg(
            name=COMP_OCEANBASE_DEPLOY_SKILL, version=version, arch='noarch')
        if not package:
            raise RuntimeError('failed to download mirror package %s %s' % (COMP_OCEANBASE_DEPLOY_SKILL, info.version))
        if package.arch != 'noarch':
            raise SkillBundleError('Skill mirror RPM must use noarch, got %s' % package.arch)
        repository = self.obd.repository_manager.create_instance_repository(package.name, package.version, package.md5)
        if not repository.load_pkg(package, plugin):
            raise RuntimeError('failed to extract mirror package %s %s' % (package.name, package.version))
        bundle_version = self._validate_bundle(repository.repository_dir)
        if Version(bundle_version) != Version(str(package.version)):
            raise SkillBundleError('Skill RPM version %s does not match bundle version %s' % (package.version, bundle_version))
        return repository.repository_dir, package, self._bundle_source_ref(repository.repository_dir)

    def _bundle_source_ref(self, bundle):
        manifest_path = os.path.join(bundle, 'release-manifest.json')
        if not os.path.isfile(manifest_path):
            raise SkillBundleError('Skill RPM has no release-manifest.json with its source commit')
        with open(manifest_path, 'r') as stream:
            manifest = json.load(stream)
        source_ref = manifest.get('source_commit')
        if not source_ref:
            raise SkillBundleError('Skill RPM release manifest has no source_commit')
        if str(manifest.get('version')) != self._bundle_version(bundle):
            raise SkillBundleError('Skill RPM release manifest version does not match package.json')
        return source_ref

    def _prepare_local_rpm(self, path, version=None):
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isfile(path):
            raise ValueError('Local Skill RPM does not exist: %s' % path)
        package = Package(path)
        if package.name != COMP_OCEANBASE_DEPLOY_SKILL:
            raise ValueError('Expected package %s, got %s' % (COMP_OCEANBASE_DEPLOY_SKILL, package.name))
        if package.arch != 'noarch':
            raise ValueError('Local Skill RPM must use noarch, got %s' % package.arch)
        if version and Version(str(package.version)) != Version(str(version)):
            raise ValueError('Local Skill RPM version %s does not match requested version %s' % (package.version, version))
        plugin = self.obd.plugin_manager.get_best_plugin(PluginType.INSTALL, package.name, package.version)
        if not plugin:
            raise ValueError('No install plugin supports %s %s' % (package.name, package.version))
        repository = self.obd.repository_manager.create_instance_repository(package.name, package.version, package.md5)
        if not repository.load_pkg(package, plugin):
            raise ValueError('Failed to extract local Skill RPM')
        bundle_version = self._validate_bundle(repository.repository_dir)
        if Version(bundle_version) != Version(str(package.version)):
            raise SkillBundleError('Skill RPM version %s does not match bundle version %s' % (package.version, bundle_version))
        source_ref = self._bundle_source_ref(repository.repository_dir)
        return repository.repository_dir, package, source_ref, self._file_sha256(path)

    def _install_prepared(self, bundle, paths, context, source, version, release='0', source_ref=None, package_hash=None):
        snapshot = self._snapshot(paths)
        try:
            self._install_bundle(bundle, paths)
            result = self._result(bundle, paths, context, source, version, release, source_ref, package_hash)
            return result, snapshot
        except Exception:
            self._restore_snapshot(snapshot)
            raise

    def install(self, version=None):
        context = self._context()
        try:
            paths = self._target_paths(context)
        except ValueError as error:
            self._message('error', str(error))
            return False
        force = bool(getattr(self.options, 'force', False))
        conflicts = [path for path in paths if os.path.lexists(path)]
        if conflicts and not force:
            self._message('error', 'Skill target already exists outside OBD management: %s. Use --force to replace it.' % ', '.join(conflicts))
            return False
        try:
            if not context['global'] and not os.path.isdir(context['project_root']):
                os.makedirs(context['project_root'])
            self._writable_targets(paths + [self._lock_path(context)])
        except OSError as error:
            self._message('error', str(error))
            return False

        reasons = []
        local_rpm = getattr(self.options, 'skill_rpm', None)
        if local_rpm:
            try:
                bundle, package, source_ref, package_hash = self._prepare_local_rpm(local_rpm, version)
                result, snapshot = self._install_prepared(
                    bundle, paths, context, 'local-rpm', package.version, package.release,
                    source_ref=source_ref, package_hash=package_hash,
                )
            except Exception as error:
                self._message('error', 'Failed to install the explicitly selected local Skill RPM: %s' % error)
                return False
            if self._commit_result(result, snapshot, new_install=True):
                self._message('print', 'Installed Skill %s-%s from local RPM.' % (package.version, package.release))
                return True
            return False
        if not version:
            installed, reason = self._install_official(context, paths)
            if installed:
                result, snapshot = installed
                if self._commit_result(result, snapshot, new_install=True):
                    self._message('print', 'Installed Skill %s from skills.sh official CLI.' % result['version'])
                    return True
                return False
            reasons.append('skills CLI: %s' % reason)
            self._message('warn', 'Official Skill installation was unavailable: %s' % reason)

        try:
            prepared = self._prepare_mirror(version)
        except SkillBundleError as error:
            self._message('error', 'Mirror Skill content failed validation: %s' % error)
            return False
        except Exception as error:
            prepared = None
            reasons.append('mirror RPM: %s' % error)
            self._message('warn', 'Mirror Skill installation was unavailable: %s' % error)
        if prepared:
            bundle, package, source_ref = prepared
            try:
                result, snapshot = self._install_prepared(
                    bundle, paths, context, 'mirror-rpm', package.version, package.release,
                    source_ref=source_ref, package_hash=package.md5,
                )
            except Exception as error:
                self._message('error', 'Failed to install the verified mirror Skill: %s' % error)
                return False
            if self._commit_result(result, snapshot, new_install=True):
                self._message('print', 'Installed Skill %s-%s from OceanBase mirror RPM.' % (package.version, package.release))
                return True
            return False
        if not any(reason.startswith('mirror RPM:') for reason in reasons):
            reasons.append('mirror RPM: no compatible package')

        self._message(
            'error',
            'Unable to install Skill: no usable OceanBase mirror RPM. %s' % '; '.join(reasons),
        )
        return False

    @staticmethod
    def _is_newer(candidate_version, candidate_release, current):
        candidate_version = Version(str(candidate_version))
        current_version = Version(str(current.version))
        if candidate_version != current_version:
            return candidate_version > current_version
        if current.source != 'skills-cli':
            return Release(str(candidate_release or '0')) > Release(str(current.release or '0'))
        return False

    @staticmethod
    def _official_is_newer(result, current):
        candidate_version = Version(str(result['version']))
        current_version = Version(str(current.version))
        if candidate_version != current_version:
            return candidate_version > current_version
        if current.source != 'skills-cli':
            return False
        current_ref = getattr(current, 'source_ref', '')
        if result.get('source_ref') and result['source_ref'] != current_ref:
            return True
        return bool(result.get('hash') and result['hash'] != getattr(current, 'hash', None))

    def update(self, version=None):
        tool = self.obd.tool_manager.get_tool_config_by_name(TOOL_SKILL)
        if not tool:
            self._message('error', 'The tool skill is not installed')
            return False
        force = bool(getattr(self.options, 'force', False))
        if not force and not self._paths_are_unmodified(tool.config):
            return False
        context = self._context(tool.config)
        try:
            paths = self._validated_managed_paths(tool.config, context)
        except ValueError as error:
            self._message('error', '%s. Refusing to update.' % error)
            return False
        current_paths = self._target_paths(context)
        managed_paths = paths
        if not version:
            migration_conflicts = [
                path for path in current_paths
                if not self._path_in(path, paths) and os.path.lexists(path)]
            if migration_conflicts and not force:
                self._message(
                    'error',
                    'Current Skill target already exists outside OBD management: %s. Use --force to replace it.' %
                    ', '.join(migration_conflicts),
                )
                return False
            # Preserve distinct directory entries in the transaction snapshot.
            # A current target may itself be a symlink to a legacy target, and
            # skills --copy replaces that leaf symlink with a real directory.
            managed_paths = self._unique_snapshot_paths(paths + current_paths)
        try:
            self._writable_targets(managed_paths + [self._lock_path(context)])
        except PermissionError as error:
            self._message('error', str(error))
            return False
        checked = False
        reasons = []

        if not version:
            snapshot = self._snapshot(managed_paths + [self._lock_path(context)])
            command = self._add_command(context)
            success, stdout, stderr = self._run_cli(command, self._cli_cwd(context), context)
            if success:
                try:
                    result = self._official_result(stdout, current_paths, context)
                    checked = True
                    if self._official_is_newer(result, tool.config):
                        previous_version = tool.config.version
                        self._remove_managed_paths(self._obsolete_paths(paths, current_paths))
                        if self._commit_result(result, snapshot):
                            self._message('print', 'Updated Skill from %s to %s through skills.sh official CLI.' % (previous_version, result['version']))
                            return True
                        return False
                    self._restore_snapshot(snapshot)
                except SkillBundleError as error:
                    self._restore_snapshot(snapshot)
                    reasons.append('skills CLI: %s' % error)
                except Exception as error:
                    self._restore_snapshot(snapshot)
                    reasons.append('skills CLI: %s' % error)
            else:
                self._restore_snapshot(snapshot)
                reasons.append('skills CLI: %s' % (stderr.strip() or 'update check failed'))

        try:
            prepared = self._prepare_mirror(version)
            if not version:
                checked = True
        except SkillBundleError as error:
            self._message('error', 'Mirror Skill content failed validation: %s' % error)
            return False
        except Exception as error:
            prepared = None
            reasons.append('mirror RPM: %s' % error)
        if prepared:
            checked = True
            bundle, package, source_ref = prepared
            if self._is_newer(package.version, package.release, tool.config):
                previous_version = tool.config.version
                previous_release = tool.config.release
                try:
                    result, snapshot = self._install_prepared(
                        bundle, paths, context, 'mirror-rpm', package.version, package.release,
                        source_ref=source_ref, package_hash=package.md5,
                    )
                except Exception as error:
                    self._message('error', 'Failed to install the verified mirror Skill update: %s' % error)
                    return False
                if self._commit_result(result, snapshot):
                    self._message('print', 'Updated Skill from %s-%s to %s-%s through OceanBase mirror RPM.' % (
                        previous_version, previous_release, package.version, package.release))
                    return True
                return False
        if checked:
            if reasons:
                self._message('warn', 'Some update channels were unavailable: %s' % '; '.join(reasons))
            self._message('print', 'No Skill update is available. Current version: %s-%s.' % (tool.config.version, tool.config.release))
            return True
        self._message('error', 'Failed to check Skill updates; current version %s was preserved. %s' % (
            tool.config.version, '; '.join(reasons)))
        return False

    def _remove_lock_entry(self, config):
        context = self._context(config)
        lock_path = self._lock_path(context)
        if not os.path.isfile(lock_path):
            return True
        with open(lock_path, 'r') as stream:
            data = json.load(stream)
        skills = data.get('skills')
        if not isinstance(skills, dict) or SKILL_NAME not in skills:
            return True
        del skills[SKILL_NAME]
        temporary = '%s.obd.tmp' % lock_path
        with open(temporary, 'w') as stream:
            json.dump(data, stream, indent=2, sort_keys=True)
            stream.write('\n')
        os.replace(temporary, lock_path)
        return True

    def uninstall(self):
        tool = self.obd.tool_manager.get_tool_config_by_name(TOOL_SKILL)
        if not tool:
            self._message('error', 'The tool skill is not installed')
            return False
        force = bool(getattr(self.options, 'force', False))
        if not force and not self._paths_are_unmodified(tool.config):
            return False
        context = self._context(tool.config)
        try:
            paths = self._validated_managed_paths(tool.config, context)
        except ValueError as error:
            self._message('error', '%s. Refusing to uninstall.' % error)
            return False
        metadata_path = getattr(tool.config, 'config_path', None)
        snapshot_paths = paths + [self._lock_path(context)]
        if metadata_path:
            snapshot_paths.append(metadata_path)
        snapshot = self._snapshot(snapshot_paths)
        try:
            self._remove_managed_paths(paths)
            self._remove_lock_entry(tool.config)
            if not self.obd.tool_manager.remove_tool_config(TOOL_SKILL):
                raise OSError('failed to remove Skill installation metadata')
            self._discard_snapshot(snapshot)
            return True
        except Exception as error:
            self._restore_snapshot(snapshot)
            self._message('error', 'Failed to uninstall Skill: %s' % error)
            return False
