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

"""Rolling updates for an OBD-managed OCP Server runtime."""
import hashlib
import os
import re
import tarfile
import tempfile
import time
import uuid
from contextlib import contextmanager
from shlex import quote

import const
from _deploy import DeployConfigStatus, DeployStatus
from _plugin import PluginType
from _repository import Repository
from _rpm import Version
from tool import YamlLoader


class JreError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise JreError(message)


def compatible(version, requirement):
    # requirement_map omits the bounds when the plugin has a preferred version.
    if not re.fullmatch(r'\d+(?:\.\d+)+(?:_\d+)?', version):
        return False
    preferred = str(requirement.version or requirement.min_version)
    if preferred.startswith('1.8.'):
        return version.startswith('1.8.0_') and Version(version) >= Version('1.8.0_161')
    return preferred.split('.')[0] == '17' and version.startswith('17.')


def version_key(version):
    # A fourth Java 17 version component precedes the build number.
    base, _, build = version.partition('_')
    parts = [int(part) for part in base.split('.')]
    return tuple(parts + [0] * (4 - len(parts)) + [int(build or 0)])


def java_version(output):
    # RPM versions encode the Java 17 build suffix (+8) as _8. On Java 8
    # the underscore is already part of the version and denotes the update.
    match = re.search(r'version "(\d+(?:\.\d+)+(?:_\d+)?)"', output)
    require(match, 'Cannot determine the installed Java version.')
    version = match.group(1)
    if not version.startswith('1.8.'):
        build = re.search(r'\bbuild ' + re.escape(version) + r'\+(\d+)', output)
        require(build, 'Cannot determine the Java build.')
        version += '_' + build.group(1)
    return version


def digest(stream):
    checksum = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b''):
        checksum.update(block)
    return checksum.hexdigest()


def pin_path(deploy, component):
    return os.path.join(deploy.config_dir, '.%s-jre.yaml' % component)


def read_pin(deploy, component):
    path = pin_path(deploy, component)
    if not os.path.isfile(path):
        return {}
    with open(path, 'rb') as stream:
        return YamlLoader().load(stream) or {}


class Node:
    """Remote operations scoped to one home, never the system Java."""

    def __init__(self, server, client, config):
        self.server = server
        self.client = client
        self.home = os.path.normpath(config['home_path'])
        require(re.fullmatch(r'/[\w./-]+', self.home) and self.home != '/',
                'Unsupported OCP home: %s' % self.home)
        self.live = self.home + '/jre'
        self.root = self.home + '/.jre_versions'
        self.pidfile = self.home + '/run/ocp-server.pid'
        self.jar = self.home + '/lib/ocp-server.jar'
        self.user = config.get('launch_user')
        self.port = int(config['port'])
        self.key = server.name
        self.java = config.get('java_bin', 'java')
        self.sudo = 'sudo -n -u %s -- ' % quote(self.user) if self.user and self.user != client.config.username else ''

    def run(self, command, as_user=False, error=None):
        if as_user and self.sudo:
            command = self.sudo + 'bash -c ' + quote(command)
        result = self.client.execute_command(command)
        if not result:
            raise JreError('%s: %s' % (self.key, error or '%s failed: %s' % (command, result.stderr.strip())))
        return result.stdout.strip()

    def version(self, path):
        return java_version(self.run(quote(path + '/bin/java') + ' -version 2>&1', as_user=True))

    def process(self):
        # Never send a signal based on the PID file alone. Also handle a
        # controller crash after launch but before start.py wrote the PID.
        result = self.run(
            "ps -C java -o pid=,args= | awk -v jar=%s "
            "'{for(i=2;i<=NF;i++) if($i==jar) print $1}'" % quote(self.jar), True)
        if not result:
            return None
        require(result.isdigit(), '%s: ambiguous OCP process' % self.key)
        self.run('test /proc/%s/exe -ef %s/bin/java && '
                 "tr '\\0' '\\n' </proc/%s/cmdline | grep -Fxq -- %s" %
                 (result, self.live, result, self.jar), True,
                 'Running JVM does not match the managed JRE or OCP JAR. Check /proc/%s/exe.' % result)
        return result

    def healthy(self, pid=None):
        pid = pid or self.process()
        if not pid:
            return False
        # A load balancer or another process on this host must not satisfy
        # readiness for the JVM being rolled out.
        sockets = self.run("ss -Hltpn 'sport = :%d'" % self.port, True)
        if 'pid=%s,' % pid not in sockets:
            return False
        url = 'http://%s:%d/api/v2/time' % (self.server.ip, self.port)
        result = self.client.execute_command(
            'curl --noproxy "*" -fsS --max-time 5 -o /dev/null -w "%%{http_code}" %s' % quote(url))
        return bool(result and result.stdout.strip() == '200')

    def verify(self, expected, wait=False):
        deadline = time.monotonic() + (300 if wait else 0)
        while True:
            pid = self.process()
            require(pid, '%s: OCP is not running' % self.key)
            if self.healthy(pid):
                break
            require(time.monotonic() < deadline, '%s: OCP API is unavailable' % self.key)
            time.sleep(3)
        require(self.version(self.live) == expected, '%s: unexpected active JRE' % self.key)
        self.run('test "$(cat {file} 2>/dev/null)" = {pid} || '
                 'printf "{pid}\\n" > {file}'.format(file=self.pidfile, pid=pid))

    def stop(self):
        pid = self.process()
        if pid:
            self.run('test /proc/%s/exe -ef %s/bin/java && kill -TERM %s' % (pid, self.live, pid), True)
            deadline = time.monotonic() + 90
            while self.process():
                require(time.monotonic() < deadline, '%s: OCP did not stop' % self.key)
                time.sleep(2)
        require(not self.run("ss -Hltn 'sport = :%d'" % self.port), '%s: OCP port still in use' % self.key)
        self.run('rm -f -- %s' % self.pidfile)

    def check(self):
        require(self.java in ('java', self.live + '/bin/java'),
                '%s: external java_bin is not managed by OBD' % self.key)
        self.run('command -v ss >/dev/null && test -f %s/.bootstrapped && test -w %s && test ! -L %s && '
                 'test -x %s/bin/java && command -v curl >/dev/null' %
                 (self.home, self.home, self.root, self.live))
        active = self.run('readlink -f %s' % self.live)
        require(active == self.live or os.path.dirname(active) == self.root,
                '%s: unmanaged JRE link' % self.key)
        current = self.version(self.live)
        require(self.healthy(), '%s: OCP is not healthy' % self.key)
        return current

    def stage(self, target, archive, checksum, size, version, arch):
        require(self.run('uname -m') == arch, '%s: incompatible JRE architecture' % self.key)
        available = int(self.run("df -Pk %s | awk 'END {print $4}'" % self.home))
        require(available * 1024 > size, '%s: insufficient staging space' % self.key)
        self.run('test ! -L %s && mkdir -p -m 755 %s && mkdir -m 755 %s' % (self.root, self.root, target))
        try:
            require(self.client.put_file(archive, target + '/jre.tar'), '%s: JRE upload failed' % self.key)
            self.run("cd %s && echo '%s  jre.tar' | sha256sum -c - && "
                     "umask 022 && tar xf jre.tar && rm jre.tar" % (target, checksum))
            require(self.version(target) == version, '%s: wrong staged Java version' % self.key)
        except BaseException:
            self.discard(target)
            raise

    def discard(self, path):
        require(os.path.dirname(path) == self.root and re.fullmatch(r'[0-9a-f]{32}', os.path.basename(path)),
                'Invalid JRE staging path')
        self.run('test ! -L %s && test ! %s -ef %s && rm -rf -- %s' % (self.root, self.live, path, path))

    def switch(self, path, backup):
        # Only the first migration moves a real directory. A restart between
        # that rename and the link swap can safely re-enter this method.
        require(os.path.dirname(path) == self.root and os.path.dirname(backup) == self.root,
                'Invalid JRE checkpoint')
        self.run('set -e; test ! -L {root}; if [ -d {live} ] && [ ! -L {live} ]; then '
                 'test ! -e {backup}; mv -T {live} {backup}; fi; '
                 'test -x {path}/bin/java; ln -sfnT {path} {root}/next; '
                 'mv -Tf {root}/next {live}'.format(live=self.live, backup=quote(backup),
                                                    path=quote(path), root=self.root))


@contextmanager
def runtime_archive(obd, version, package=None):
    pkg = obd.mirror_manager.get_best_pkg(name=const.COMP_JRE, version=version, md5=package)
    require(pkg and pkg.name == const.COMP_JRE and str(pkg.version) == version and
            (not package or pkg.md5 == package), 'No exact openjdk-jre package for ' + version)
    plugin = obd.search_plugin(pkg, PluginType.INSTALL)
    # Never refresh a repository that a live file-level link may still use.
    with tempfile.TemporaryDirectory() as temp:
        repo = Repository(const.COMP_JRE, os.path.join(temp, 'jre'), obd.stdio)
        require(repo.load_pkg(pkg, plugin), 'Cannot extract the JRE package.')
        archive = os.path.join(temp, 'jre.tar')
        with tarfile.open(archive, 'w') as tar:
            tar.add(repo.repository_dir, arcname='.')
        with open(archive, 'rb') as stream:
            checksum = digest(stream)
        yield pkg, (archive, checksum, os.path.getsize(archive) * 2, version, pkg.arch)


def inherit_runtime(obd, repository, requirements):
    component = repository.name
    if component not in const.COMPS_OCP or not obd.deploy:
        return True
    pin = read_pin(obd.deploy, component)
    requirement = requirements.get(const.COMP_JRE)
    if not pin or not requirement or not compatible(pin['version'], requirement):
        # The destination OCP may require a different Java major.
        return True
    config = obd.deploy.deploy_config
    cluster = config.components[component]
    clients = obd.get_clients(config, [repository])
    try:
        missing = []
        for server in cluster.added_servers or cluster.servers:
            node = Node(server, clients[server], cluster.get_server_conf_with_default(server))
            require(node.java in ('java', node.live + '/bin/java'), 'Pinned JRE conflicts with external java_bin')
            exists = node.run('if [ -e {0} ] || [ -L {0} ]; then echo yes; fi'.format(node.live))
            if exists:
                require(node.version(node.live) == pin['version'], '%s: unexpected managed JRE version' % node.key)
            else:
                missing.append(node)
        if missing:
            with runtime_archive(obd, pin['version'], pin['package']) as (_, bundle):
                for node in missing:
                    target = node.root + '/' + uuid.uuid4().hex
                    node.run('mkdir -p %s' % node.home)
                    node.stage(target, *bundle)
                    node.run('ln -sT %s %s' % (target, node.live))
        return True
    except JreError as error:
        obd.stdio.error(str(error))
        return False


class JreUpgrade:
    def __init__(self, obd, deploy):
        self.obd = obd
        self.deploy = deploy
        self.io = obd.stdio

    def load(self, component):
        config = self.deploy.deploy_config
        require(component in const.COMPS_OCP and component in config.components,
                'Specify a deployed ocp-server or ocp-server-ce with -c.')
        self.component = component
        cluster = config.components[component]
        require(not cluster.docker_install and not cluster.docker_compose_install,
                'A host-installed OCP Server is required.')
        repositories = self.obd.load_local_repositories(self.deploy.deploy_info)
        self.obd.set_repositories(repositories)
        self.obd.search_param_plugin_and_apply(repositories, config)
        self.repo = next(r for r in repositories if r.name == component)
        plugin = self.obd.search_plugin(self.repo, PluginType.INSTALL)
        self.requirement = plugin.requirement_map(self.repo).get(const.COMP_JRE)
        require(self.requirement, 'This OCP plugin has no managed JRE.')
        clients = self.obd.get_clients(config, [self.repo])
        self.nodes = [Node(s, clients[s], cluster.get_server_conf_with_default(s)) for s in cluster.servers]
        require(self.nodes and len(set(node.key for node in self.nodes)) == len(self.nodes), 'Invalid OCP server list.')
        self.clients = clients
        self.workflows = self.obd.get_workflows('jre_start', [self.repo])
        self.pin = read_pin(self.deploy, component)

    def run(self, options):
        modes = (options.list_versions, options.check, options.resume, options.rollback)
        require(sum(map(bool, modes)) <= 1 and bool(options.version) == (options.check or not any(modes)),
                'Specify -V VERSION [--check], --list, --resume or --rollback.')
        info = self.deploy.deploy_info
        require(info.config_status == DeployConfigStatus.UNCHNAGE, 'Resolve pending configuration changes first.')
        if info.status == DeployStatus.STATUS_UPRADEING:
            ctx = self.deploy.upgrade_ctx or {}
            require(ctx.get('operation') == 'jre' and (options.resume or options.rollback),
                    'An upgrade is in progress. Use the matching resume command.')
            require(not options.component or options.component == self.deploy.upgrading_component,
                    'Component does not match the interrupted operation.')
            self.load(self.deploy.upgrading_component)
            self.ctx = ctx
            self.check_topology()
            if options.rollback and not ctx['rollback']:
                require(self.io.confirm('Roll back the interrupted JRE upgrade?'), 'Rollback cancelled.')
                self.save(rollback=True)
            return self.execute()
        require(info.status == DeployStatus.STATUS_RUNNING and not options.resume,
                'A running deployment or an interrupted JRE operation is required.')
        self.load(options.component)
        current = {}
        for node in self.nodes:
            current[node.key] = node.check()
            self.io.print('%s: %s' % (node.key, current[node.key]))
        if options.list_versions:
            packages = self.obd.mirror_manager.get_pkgs_info(const.COMP_JRE)
            for pkg in sorted(packages, key=lambda p: (p.version, p.release), reverse=True):
                if compatible(pkg.version, self.requirement):
                    self.io.print('%s %s %s' % (pkg.version, pkg.release, pkg.arch))
            return True

        if options.rollback:
            require(self.pin.get('previous'), 'No previous JRE is recorded.')
            self.ctx = self.pin['previous']
            self.check_topology()
            for node in self.nodes:
                item = self.ctx['nodes'][node.key]
                require(current[node.key] == self.ctx['version'] and
                        node.run('readlink -f %s' % node.live) == item['target'] and
                        node.version(item['old']) == item['version'],
                        '%s: the runtime or backup has changed' % node.key)
                self.check_security_files(node, current[node.key])
            self.ctx['rollback'] = True
        else:
            version = options.version
            require(compatible(version, self.requirement), 'Incompatible JRE version: ' + version)
            if all(v == version for v in current.values()):
                self.io.print('All nodes already run JRE ' + version)
                return True
            require(all(compatible(v, self.requirement) and version_key(v) < version_key(version)
                        for v in current.values()), 'Only same-major upgrades are allowed. Use --rollback to restore.')
            self.ctx = self.prepare(version, current)
            if options.check:
                self.cleanup()
                self.io.print('All OCP nodes passed the JRE checks.')
                return True

        if not self.io.confirm('Restart OCP nodes one at a time? A single-node service will be unavailable during restart.'):
            if not options.rollback:
                self.cleanup()
            return False
        if not self.deploy.start_upgrade(self.component, **self.ctx):
            if not options.rollback:
                self.cleanup()
            raise JreError('Cannot save JRE operation.')
        return self.execute()

    def check_topology(self):
        require(self.ctx['ocp'] == str(self.repo.version) and
                [n.key for n in self.nodes] == list(self.ctx['nodes']) and
                all(self.ctx['nodes'][n.key]['home'] == n.home and
                    self.ctx['nodes'][n.key]['ip'] == n.server.ip for n in self.nodes),
                'OCP version or topology has changed since this operation.')

    def prepare(self, version, current):
        ctx = dict(operation='jre', version=version, ocp=str(self.repo.version),
                   nodes={}, rollback=False, previous_pin=self.pin)
        staged = []
        try:
            with runtime_archive(self.obd, version) as (pkg, bundle):
                ctx['package'] = pkg.md5
                for node in self.nodes:
                    self.io.print('%s: staging JRE %s' % (node.key, version))
                    old_version = current[node.key]
                    self.check_security_files(node, old_version)
                    old = node.run('readlink -f %s' % node.live)
                    if old == node.live:
                        old = node.root + '/' + uuid.uuid4().hex
                    require(os.path.dirname(old) == node.root, '%s: unmanaged JRE link' % node.key)
                    target = node.root + '/' + uuid.uuid4().hex
                    node.stage(target, *bundle)
                    staged.append((node, target))
                    ctx['nodes'][node.key] = dict(home=node.home, ip=node.server.ip, old=old, target=target,
                                                  version=old_version, phase='staged')
            return ctx
        except BaseException:
            for node, target in staged:
                node.discard(target)
            raise

    def check_security_files(self, node, version):
        package = self.pin.get('package') if self.pin.get('version') == version else None
        pkg = self.obd.mirror_manager.get_best_pkg(name=const.COMP_JRE, version=version, md5=package)
        require(pkg and str(pkg.version) == version and (not package or pkg.md5 == package),
                'Import the original openjdk-jre %s RPM to verify local certificates.' % version)
        security = 'lib/security' if version.startswith('1.8.') else 'conf/security'
        with pkg.open() as rpm:
            for path in ('lib/security/cacerts', security + '/java.security'):
                original = rpm.extractfile('./jre/' + path)
                require(original, 'Cannot verify ' + path)
                checksum = node.run('sha256sum %s/%s' % (node.live, path)).split()[0]
                require(digest(original) == checksum, '%s: customized %s, refusing to replace' % (node.key, path))

    def cleanup(self):
        for node in self.nodes:
            node.discard(self.ctx['nodes'][node.key]['target'])

    def save(self, **changes):
        self.ctx.update(changes)
        require(self.deploy.update_upgrade_ctx(**self.ctx), 'Cannot persist JRE checkpoint.')

    def start(self, node):
        args = dict(target_servers=[node.server], clients=self.clients)
        require(self.obd.run_workflow(self.workflows, repositories=[self.repo], **{self.component: args}),
                '%s: OCP startup failed' % node.key)

    def change(self, node, item, restoring):
        path = item['old'] if restoring else item['target']
        version = item['version'] if restoring else self.ctx['version']
        self.io.print('%s: %s JRE %s' % (node.key, 'restoring' if restoring else 'activating', version))
        # Reconcile actual links and processes, including a lost SSH response
        # after a successful switch or a crash between start and verification.
        active = node.run('readlink -f %s' % node.live)
        require(active in (node.live, item['old'], item['target']),
                '%s: the JRE link changed during the operation' % node.key)
        if restoring and active == node.live and node.client.execute_command('test -d ' + node.live):
            path = active  # interrupted before the initial directory migration
        if active != path:
            require(node.version(path) == version, '%s: invalid staged version' % node.key)
            if node.process():
                for peer in self.nodes:
                    if peer is not node:
                        require(peer.healthy(), '%s: unhealthy peer, refusing to stop %s' % (peer.key, node.key))
            node.stop()
            node.switch(path, item['old'])
        if not node.process():
            node.run('rm -f -- %s' % node.pidfile)
            self.start(node)
        node.verify(version, wait=True)
        self.io.print('%s: JRE %s healthy' % (node.key, version))

    def execute(self):
        nodes = self.ctx['nodes']
        if not self.ctx['rollback']:
            try:
                for node in self.nodes:
                    item = nodes[node.key]
                    if item['phase'] == 'done':
                        node.verify(self.ctx['version'])
                        continue
                    item['phase'] = 'switching'
                    self.save()
                    self.change(node, item, False)
                    item['phase'] = 'done'
                    self.save()
            except Exception as error:
                self.io.error('JRE upgrade failed: %s. Restoring previous runtimes.' % error)
                self.save(rollback=True, failed=True)

        if self.ctx['rollback']:
            for node in reversed(self.nodes):
                item = nodes[node.key]
                if item['phase'] == 'staged':
                    continue
                if item['phase'] == 'restored':
                    node.verify(item['version'])
                    continue
                self.change(node, item, True)
                item['phase'] = 'restored'
                self.save()
            pin = self.ctx['previous_pin']
        else:
            # Keep one rollback generation. A failed attempt must leave the
            # previously successful operation's rollback record untouched.
            previous = dict(self.ctx)
            previous['previous_pin'] = {k: v for k, v in self.ctx['previous_pin'].items() if k != 'previous'}
            pin = dict(version=self.ctx['version'], package=self.ctx['package'], previous=previous)
        self.deploy.write_metadata(pin_path(self.deploy, self.component), pin)
        require(self.deploy.stop_upgrade(), 'Cannot finalize JRE operation. Use --resume.')
        if self.ctx['rollback']:
            self.cleanup()
            self.io.print('Previous OCP runtimes restored.')
        return not self.ctx.get('failed', False)
