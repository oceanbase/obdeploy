# coding: utf-8
# Copyright (c) 2026 OceanBase.
# Licensed under the Apache License, Version 2.0.
"""Bounded, read-only completion checks for selected lifecycle targets.

Process health is not service readiness. This does not authenticate arbitrary
business tenants: OBD does not own their credentials.
"""
from __future__ import absolute_import, division, print_function

import time

import const
from _deploy import ObserverIdentity, ObserverIdentityError
from _rpm import Version
from tool import Cursor


SERVER_SQL = (
    'SELECT SVR_IP, SVR_PORT, SQL_PORT, STATUS, START_SERVICE_TIME, STOP_TIME '
    'FROM oceanbase.DBA_OB_SERVERS WHERE SVR_IP=%s AND SVR_PORT=%s')
DEFAULT_READINESS_TIMEOUT = 300


def _selected_servers(config, selectors):
    return [server for server in config.original_servers
            if not selectors or server.ip in selectors or server.name in selectors]


def _proxy_credentials(config, server_config, components):
    password = server_config.get('observer_root_password')
    cluster = server_config.get('cluster_name')
    for name in const.COMPS_OB:
        if name in config.depends and name in components:
            observer = components[name]
            settings = observer.get_server_conf(observer.original_servers[0])
            if password is None:
                password = settings.get('root_password', '')
            if not cluster:
                cluster = settings.get('appname')
            break
    # External proxies may have only management credentials. Do not guess a
    # database password, reset it, or silently try an empty password.
    if password is None or not cluster:
        return None
    return 'root@sys#%s' % cluster, password


def _targets(deploy_config, repositories, options, stdio):
    selected = set(filter(None, (getattr(options, 'components', '') or '').split(',')))
    selectors = set(filter(None, (getattr(options, 'servers', '') or '').split(',')))
    targets = []
    eligible = False
    for repository in repositories:
        name = repository.name
        if selected and name not in selected:
            continue
        observer = name in const.COMPS_OB and repository.version >= Version('4.0.0.0')
        if not observer and name not in const.COMPS_ODP:
            continue
        config = deploy_config.components[name]
        if config.docker_install or config.docker_compose_install:
            continue  # Container endpoints have a separate published-port contract.
        eligible = True
        for server in _selected_servers(config, selectors):
            settings = config.get_server_conf(server)
            if observer:
                targets.append(dict(
                    component=name, ip=server.ip, port=int(settings['mysql_port']),
                    user='root@sys', password=settings.get('root_password') or '',
                    identity=(ObserverIdentity.identity_ip(config, server), int(settings['rpc_port'])),
                ))
            else:
                credentials = _proxy_credentials(config, settings, deploy_config.components)
                if credentials is None:
                    stdio.warn('%s %s: database credentials unavailable; only the existing '
                               'proxy management check applies, SQL forwarding is unverified.' % (name, server))
                    continue
                targets.append(dict(component=name, ip=server.ip, port=int(settings['listen_port']),
                                    user=credentials[0], password=credentials[1], identity=None))
    if eligible and selectors and not any(_selected_servers(deploy_config.components[r.name], selectors)
                                        for r in repositories if not selected or r.name in selected):
        raise ValueError('No selected component server matches --servers')
    return targets


def observer_service_ready(cursor, identity, sql_port):
    result = cursor.fetchone(SERVER_SQL, identity, exc_level='verbose')
    if not isinstance(result, dict):
        return False
    row = {key.lower(): value for key, value in result.items()}
    return (
        row.get('svr_ip') == identity[0]
        and row.get('svr_port') == identity[1]
        and row.get('sql_port') == sql_port
        and str(row.get('status', '')).upper() == 'ACTIVE'
        and row.get('start_service_time') not in (None, '', 0, '0')
        and 'stop_time' in row and row['stop_time'] in (None, 0, '0')
    )


def _probe(target, stdio, remaining):
    cursor = None
    try:
        # Bound each network operation as well as the retry loop. Never inherit
        # the lifecycle cursor's potentially unbounded read timeout.
        limit = max(0.1, min(3, remaining / 3.0))
        cursor = Cursor(ip=target['ip'], port=target['port'], user=target['user'], tenant='',
                        password=target['password'], stdio=stdio,
                        connect_timeout=limit, read_timeout=limit, write_timeout=limit)
        result = cursor.fetchone('SELECT 1 AS ready', exc_level='verbose')
        if not result or result.get('ready') != 1:
            return False
        if target['identity'] is None:
            return True
        return observer_service_ready(cursor, target['identity'], target['port'])
    except Exception:
        # Driver errors can contain authentication material; retain endpoint
        # identity, never the exception payload or the target dictionary.
        return False
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass


def check_cluster_readiness(deploy_config, repositories, options, stdio, timeout=DEFAULT_READINESS_TIMEOUT, interval=1):
    try:
        targets = _targets(deploy_config, repositories, options, stdio)
    except (ValueError, KeyError, TypeError, ObserverIdentityError) as error:
        stdio.error('Invalid lifecycle readiness target configuration (%s).' % type(error).__name__)
        return False
    if not targets:
        return True
    # Keep the last actual result for diagnostics if the deadline cuts a round short.
    last_ready = [False] * len(targets)
    stdio.start_loading('Wait for selected database services')
    deadline = time.monotonic() + timeout
    while True:
        for index, target in enumerate(targets):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            last_ready[index] = _probe(target, stdio, remaining)
        else:
            if all(last_ready):
                stdio.stop_loading('succeed')
                return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
    stdio.stop_loading('fail')
    if all(last_ready):
        stdio.error('Service readiness timed out before all selected endpoints could be verified in the same round.')
    for target, ready in zip(targets, last_ready):
        if not ready:
            stdio.error('%s %s:%s service readiness timed out; command completion is not verified.' %
                        (target['component'], target['ip'], target['port']))
    return False
