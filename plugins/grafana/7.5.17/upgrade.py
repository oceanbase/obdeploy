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

import os
from shlex import quote
from uuid import uuid4

from grafana_legacy_alerts import load_migration, validate_migration
from grafana_upgrade_api import admin_api
from grafana_upgrade_config import owns_http_port


def backup_database(client, database, backup):
    command = '''
mkdir -m 700 -- "$2" &&
cp -p -- "$1" "$2/grafana.db" &&
for suffix in -journal -wal; do
    if [ -f "$1$suffix" ]; then cp -p -- "$1$suffix" "$2/grafana.db$suffix" || exit 1; fi
done &&
touch -- "$2/complete"
'''
    return client.execute_command('bash -ec {} -- {} {}'.format(quote(command), quote(database), quote(backup)))


def restore_database(client, database, backup):
    command = '''
test -f "$2/complete" &&
cp -p -- "$2/grafana.db" "$1.obd-restore" &&
mv -f -- "$1.obd-restore" "$1" &&
rm -f -- "$1-journal" "$1-wal" "$1-shm" &&
for suffix in -journal -wal; do
    if [ -f "$2/grafana.db$suffix" ]; then cp -p -- "$2/grafana.db$suffix" "$1$suffix" || exit 1; fi
done
'''
    return client.execute_command('bash -ec {} -- {} {}'.format(quote(command), quote(database), quote(backup)))


def stage_assets(client, home, backup):
    # Repository installation overlays files. Version-specific templates and
    # bundled plugins must come from one Grafana version.
    command = """
mkdir -- "$2/assets"
for name in bin conf public plugins-bundled scripts; do
    if [ -e "$1/$name" ] || [ -L "$1/$name" ]; then
        mv -- "$1/$name" "$2/assets/$name"
    fi
done
touch -- "$2/assets/complete"
"""
    return client.execute_command('bash -ec {} -- {} {}'.format(quote(command), quote(home), quote(backup)))


def restore_instance_config(client, home, backup):
    command = """
mv -- "$1/conf/defaults.ini" "$2/defaults.ini"
if [ -e "$1/conf/provisioning" ]; then
    mv -- "$1/conf/provisioning" "$2/packaged-provisioning"
fi
cp -a -- "$2/assets/conf/." "$1/conf/"
cp -p -- "$2/defaults.ini" "$1/conf/defaults.ini"
"""
    return client.execute_command('bash -ec {} -- {} {}'.format(quote(command), quote(home), quote(backup)))


def restore_assets(client, home, backup):
    command = """
if [ ! -d "$2/assets" ]; then exit 0; fi
mkdir -- "$2/failed-assets"
for name in bin conf public plugins-bundled scripts; do
    if [ -f "$2/assets/complete" ] && { [ -e "$1/$name" ] || [ -L "$1/$name" ]; }; then
        mv -- "$1/$name" "$2/failed-assets/$name"
    fi
    if [ -e "$2/assets/$name" ] || [ -L "$2/assets/$name" ]; then
        mv -- "$2/assets/$name" "$1/$name"
    fi
done
"""
    return client.execute_command('bash -ec {} -- {} {}'.format(quote(command), quote(home), quote(backup)))


def is_stopped(client, home):
    pid_arg = '--pidfile=' + os.path.join(home, 'run/grafana.pid')
    command = """
for file in /proc/[0-9]*/cmdline; do
    if [ "$file" = "/proc/$$/cmdline" ]; then continue; fi
    if grep -Fzxq -- "$1" "$file" 2>/dev/null; then exit 1; fi
done
"""
    return client.execute_command('bash -c {} -- {}'.format(quote(command), quote(pid_arg)))


def upgrade(plugin_context, upgrade_ctx, upgrade_repositories, install_repository_to_servers,
            apply_param_plugin, run_workflow, get_workflows, unuse_lib_repository=False, **kwargs):
    index = upgrade_ctx['index']
    source, target = upgrade_repositories[index - 1:index + 1]
    if (str(source.version), str(target.version)) != ('7.5.17', '13.3.2'):
        plugin_context.stdio.error('Supported Grafana upgrade: 7.5.17 to 13.3.2')
        return plugin_context.return_false()
    cluster_config = plugin_context.cluster_config
    stdio = plugin_context.stdio

    def run(name, repository, **options):
        workflows = get_workflows(name, repositories=[repository])
        return run_workflow(workflows, repositories=[repository], **{repository.name: options})

    def start(repository, isolated=False, unified=False, **options):
        apply_param_plugin(repository)
        return run('upgrade_start', repository, grafana_version=repository.version,
                   grafana_upgrade_isolated=isolated, grafana_enable_unified_alerting=unified, **options)

    hosts = {server: (plugin_context.clients[server], cluster_config.get_server_conf(server)['home_path'])
             for server in cluster_config.servers}
    stage = '.grafana-upgrade-{}-{}'.format(source.version, target.version)
    backups = {}
    markers = {}
    source_configs = {}
    stop_attempted = False
    source_stopped = False
    target_started = False
    completed = False
    publishing = False
    try:
        for server, (client, home) in hosts.items():
            marker = quote(os.path.join(home, stage + '.backup'))
            if not client.execute_command('test ! -e {0} && test ! -L {0}'.format(marker)):
                raise RuntimeError('a previous upgrade on {} needs recovery. See {}'.format(
                    server, os.path.join(home, stage + '.backup')))
            source_configs[server] = validate_migration(client, cluster_config.get_server_conf(server))
        stop_attempted = True
        if not run('stop', source):
            return plugin_context.return_false()
        if not all(is_stopped(client, home) for client, home in hosts.values()):
            raise RuntimeError('the source Grafana process did not stop on every server')
        source_stopped = True

        attempt = uuid4().hex[:12]
        for server, (client, home) in hosts.items():
            db = os.path.join(home, 'data/grafana.db')
            backup = os.path.join(home, stage + '-' + attempt)
            if not backup_database(client, db, backup):
                raise RuntimeError('could not save Grafana database on {} in {}'.format(server, backup))
            backups[server] = (client, home, db, backup)
            stdio.print('Grafana database backup on {}: {}'.format(server, backup))

        plans = {}
        for server, (client, home, db, backup) in backups.items():
            config, key, verified_orgs = source_configs[server]
            plan = load_migration(client, os.path.join(backup, 'grafana.db'), key, config)
            if not set(plan).issubset(verified_orgs):
                raise RuntimeError('Grafana alert organizations changed after preflight on {}; retry the upgrade'.format(server))
            if plan:
                plans[server] = plan
                if any(contact['type'] == 'webhook' for org in plan.values() for contact in org['contacts']):
                    stdio.print('Migrating webhook contacts on {} using Grafana 13 notification payloads'.format(server))

        # Persist the backup location before replacing files. A retry after
        # abrupt termination must not treat a partly upgraded host as a source.
        for server, (client, home, db, backup) in backups.items():
            marker = os.path.join(home, stage + '.backup')
            if not client.execute_command('ln -sT -- {} {}'.format(quote(backup), quote(marker))):
                raise RuntimeError('could not record the Grafana backup on {}'.format(server))
            markers[server] = (client, marker)
        for server, (client, home, db, backup) in backups.items():
            if not stage_assets(client, home, backup):
                raise RuntimeError('could not stage the Grafana installation files on {}'.format(server))
        if not install_repository_to_servers(target, unuse_lib_repository):
            return plugin_context.return_false()
        for server, (client, home, db, backup) in backups.items():
            if not restore_instance_config(client, home, backup):
                raise RuntimeError('could not preserve the Grafana configuration on {}'.format(server))
        target_started = True
        if plans:
            if not start(target, isolated=True, unified=True):
                return plugin_context.return_false()
            for server, plan in plans.items():
                client, _ = hosts[server]
                settings = cluster_config.get_server_conf(server)
                with admin_api(client, settings, source_configs[server][0], isolated=True) as api:
                    api.provision(plan)
            if not run('stop', target) or not all(is_stopped(client, home) for client, home in hosts.values()):
                raise RuntimeError('the isolated Grafana process did not stop on every server')
            if not start(target, isolated=True, unified=True):
                return plugin_context.return_false()
            for server, plan in plans.items():
                client, _ = hosts[server]
                settings = cluster_config.get_server_conf(server)
                with admin_api(client, settings, source_configs[server][0], isolated=True) as api:
                    rules, channels = api.verify(plan)
                stdio.print('Verified Grafana alerts on {}: {} rules, {} contact points'.format(server, rules, channels))
            if not run('stop', target) or not all(is_stopped(client, home) for client, home in hosts.values()):
                raise RuntimeError('the isolated Grafana process did not stop on every server')
        # Once the normal listener may accept writes, never replace its
        # database with an earlier snapshot automatically.
        publishing = True
        if not start(target, unified=True, grafana_restore_alert_config=tuple(plans)):
            return plugin_context.return_false()

        completed = True
        upgrade_ctx['index'] += 1
        return plugin_context.return_true()
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        stdio.error('Grafana upgrade from {} to {}: {}'.format(source.version, target.version, exc))
        return plugin_context.return_false()
    finally:
        if publishing and not completed:
            stdio.error('Grafana target startup did not complete. Retained migrated data and upgrade backups for recovery.')
        elif source_stopped and not completed:
            stopped = (not target_started or run('stop', target)) and all(
                is_stopped(client, home) for client, home in hosts.values())
            recovered = stopped
            if stopped:
                for server, (client, home, db, backup) in backups.items():
                    if server in markers:
                        recovered = bool(restore_assets(client, home, backup)) and recovered
                        recovered = bool(restore_database(client, db, backup)) and recovered
            if recovered:
                recovered = start(source)
            if recovered:
                for client, marker in markers.values():
                    recovered = bool(client.execute_command('rm -- {}'.format(quote(marker)))) and recovered
            if recovered and index == 1:
                upgrade_ctx['source_restored'] = True
            if not recovered:
                stdio.error('Could not restore Grafana {}. Retained database backups for recovery.'.format(source.version))
        elif stop_attempted and not completed:
            stopped_servers = [server for server, (client, home) in hosts.items() if is_stopped(client, home)]
            if stopped_servers and not start(source, target_servers=stopped_servers):
                stdio.error('Could not restart Grafana {} on all stopped servers'.format(source.version))
            elif index == 1 and all(owns_http_port(client, home, int(cluster_config.get_server_conf(server)['port']))
                                    for server, (client, home) in hosts.items()):
                upgrade_ctx['source_restored'] = True
