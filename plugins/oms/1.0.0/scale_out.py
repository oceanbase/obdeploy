# coding: utf-8

from __future__ import absolute_import, division, print_function

from oms_scale_out import (check_target_influxdb, distribute_region_config, inherit_source_tsdb, region_runtime_configs,
                           start_target_container, verify_region_target)
from tool import docker_run_sudo_prefix
from tool import YamlLoader


def oms_scale_out_generate_region_configs(plugin_context, *args, **kwargs):
    cluster_config = plugin_context.cluster_config
    stdio = plugin_context.stdio
    global_config = cluster_config.get_original_global_conf()
    configs = region_runtime_configs(
        plugin_context.get_variable('target_topology'),
        global_config,
    )
    regions_server_map = {}
    target_locations = plugin_context.get_variable('target_locations')
    for location, config in configs.items():
        if target_locations is not None and location not in target_locations:
            continue
        inherit_source_tsdb(cluster_config, global_config['regions'], config)
        target_ip = config['cm_nodes'][-1]
        server = next((server for server in cluster_config.servers if server.ip == target_ip), None)
        if server is None:
            stdio.error('Scale-out server %s is absent from the merged cluster config.' % target_ip)
            return plugin_context.return_false()
        regions_server_map[location] = [server]
    plugin_context.set_variable('regions_config', configs)
    plugin_context.set_variable('regions_server_map', regions_server_map)
    plugin_context.get_variable('source_identity')
    return plugin_context.return_true(region_configs=configs, regions_server_map=regions_server_map)


def oms_scale_out_distribute_and_start(plugin_context, *args, **kwargs):
    stdio = plugin_context.stdio
    stdio.start_loading('Distribute OMS scale-out configs')
    cluster_config = plugin_context.cluster_config
    clients = plugin_context.clients
    regions_config = plugin_context.get_variable('regions_config')
    regions_server_map = plugin_context.get_variable('regions_server_map')
    container_name = cluster_config.get_global_conf_with_default().get('container_name')
    yaml = YamlLoader(stdio)
    for location, servers in regions_server_map.items():
        server = servers[0]
        client = clients[server]
        prefix = docker_run_sudo_prefix(client)
        result = client.execute_command(
            '%sdocker ps -a --filter "name=%s" --format "{{json .}}"' % (prefix, container_name)).stdout.strip()
        if result:
            stdio.stop_loading('fail')
            stdio.error('%s: container name %s is occupied.' % (server.ip, container_name))
            return plugin_context.return_false()
        config = regions_config[location]
        check = check_target_influxdb(cluster_config, server.ip, location, config)
        if check and check['result'] == 'FAILED':
            stdio.stop_loading('fail')
            stdio.error(check['message'])
            return plugin_context.return_false()
        config_path = distribute_region_config(cluster_config, client, server.ip, config)
        stdio.verbose('%s: wrote OMS config to %s' % (server.ip, config_path))
    stdio.stop_loading('succeed')
    return plugin_context.return_true()


def oms_scale_out_start_target(plugin_context, *args, **kwargs):
    stdio = plugin_context.stdio
    stdio.start_loading('Start and initialize OMS scale-out targets')
    cluster_config = plugin_context.cluster_config
    clients = plugin_context.clients
    regions_server_map = plugin_context.get_variable('regions_server_map')
    old_identity = kwargs.get('source_identity')
    init_execution = None
    for location, servers in regions_server_map.items():
        server = servers[0]
        client = clients[server]
        try:
            init_execution = start_target_container(cluster_config, client, server.ip, old_identity)
        except Exception as error:
            stdio.stop_loading('fail')
            stdio.error(str(error))
            return plugin_context.return_false()
        plugin_context.set_variable('init_execution', init_execution)
    stdio.stop_loading('succeed')
    return plugin_context.return_true(init_execution=init_execution)


def oms_scale_out_verify_and_commit(plugin_context, *args, **kwargs):
    stdio = plugin_context.stdio
    stdio.start_loading('Verify OMS scale-out targets')
    cluster_config = plugin_context.cluster_config
    clients = plugin_context.clients
    regions_server_map = plugin_context.get_variable('regions_server_map')
    metadata = plugin_context.get_variable('metadata')
    init_execution = plugin_context.get_variable('init_execution')
    for location, servers in regions_server_map.items():
        server = servers[0]
        client = clients[server]
        prefix = docker_run_sudo_prefix(client)
        if init_execution and init_execution.get('init_exit_code') != 0:
            stdio.stop_loading('fail')
            stdio.error('%s: docker_init exited %s.' % (server.ip, init_execution.get('init_exit_code')))
            return plugin_context.return_false()
        logs_result = client.execute_command(
            '%sdocker logs %s | tail -1' % (prefix, cluster_config.get_global_conf_with_default().get('container_name')))
        if not logs_result or logs_result.stdout.strip() != 'OMS service start successfully':
            stdio.stop_loading('fail')
            stdio.error('%s: OMS initialization signal is missing.' % server.ip)
            return plugin_context.return_false()
        passed, checks, scheduling = verify_region_target(
            cluster_config, server.ip, metadata, init_execution,
            plugin_context.get_variable('source_identity')
        )
        if not passed:
            stdio.stop_loading('fail')
            stdio.error('%s: OMS scale-out verification failed.' % server.ip)
            return plugin_context.return_false()
        stdio.verbose('%s: scheduling=%s, checks=%s' % (server.ip, scheduling, checks))
    stdio.stop_loading('succeed')
    return plugin_context.return_true()
