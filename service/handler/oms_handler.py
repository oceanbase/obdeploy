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

import copy
import fcntl
import ipaddress
import re
import os
import shutil
import time
import tempfile
import yaml
import json
from optparse import Values
from singleton_decorator import singleton
from collections import defaultdict
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from threading import Event, Lock, Thread

from _rpm import Version
from service.handler.base_handler import BaseHandler
from service.handler.rsa_handler import RSAHandler
from service.common import log, task, util, const
from service.common.task import Serial as serial
from service.common.task import AutoRegister as auto_register
from service.model.deployments import OMSDeploymentStatus, DeploymentStatus, Deployment
from service.model.task import TaskStatus, TaskResult, TaskInfo, PreCheckResult, PrecheckTaskInfo, PrecheckEventResult, TaskStepInfo
from _deploy import Deploy, DeployManager, DeployStatus, DeployConfigStatus
from _errno import CheckStatus
from oms_scale_out import OmsScaleOutCoordinator, OmsScaleOutError, ScaleOutStore, WorkerBusy, operation_targets, topology_digest
from tool import YamlLoader


@singleton
class OmsHandler(BaseHandler):

    def _scale_out_coordinator(self, name, runtime=False):
        # Status reads use the atomically replaced operation record even while an execution holds the deployment lock.
        manager = DeployManager(self.obd.home_path, stdio=self.obd.stdio)
        deploy = manager.get_deploy_config(name)
        if not deploy:
            raise OmsScaleOutError('No such deploy: %s' % name)
        obd = self.obd.fork(deploy=deploy)
        component_name = obd.find_managed_oms_component(deploy)
        if runtime:
            repositories = obd.load_local_repositories(deploy.deploy_info)
            obd.set_repositories(repositories)
            obd.search_param_plugin_and_apply(repositories, deploy.deploy_config)
        return OmsScaleOutCoordinator(obd, deploy, component_name)

    def get_scale_out_context(self, name):
        coordinator = self._scale_out_coordinator(name)
        deploy = coordinator.deploy
        cluster_config = deploy.deploy_config.components[coordinator.component_name]
        pending = coordinator.find_pending()
        topology = cluster_config.get_global_conf().get('regions', [])
        reason_code, reason = self._scale_out_unavailable(deploy)
        if pending:
            reason_code = 'OPERATION_PENDING'
            reason = '扩容任务 %s 正在处理。' % pending['operation_id']
        return {
            'can_start': not reason,
            'reason': reason,
            'reason_code': reason_code,
            'component': coordinator.component_name,
            'topology_version': topology_digest(topology),
            'regions': topology,
            'operation_id': pending['operation_id'] if pending else None,
        }

    @staticmethod
    def _scale_out_unavailable(deploy):
        if deploy.deploy_info.status != DeployStatus.STATUS_RUNNING:
            return 'DEPLOYMENT_NOT_RUNNING', '仅运行中的 OMS 部署支持扩容。'
        if deploy.deploy_info.config_status != DeployConfigStatus.UNCHNAGE:
            return 'DEPLOYMENT_CONFIG_PENDING', '请先使待生效的部署配置生效。'
        return None, None

    def precheck_scale_out(self, name, spec):
        coordinator = self._scale_out_coordinator(name, runtime=True)
        _, reason = self._scale_out_unavailable(coordinator.deploy)
        if reason:
            raise OmsScaleOutError(reason)
        _, normalized, topology, _, _, _ = coordinator.inspect_request(spec, precheck_only=True)
        return coordinator.precheck(topology, normalized)

    def start_scale_out(self, name, spec, check_id=None, topology_version=None, background_tasks=None):
        coordinator = self._scale_out_coordinator(name)
        with coordinator.deploy_lock():
            coordinator = self._scale_out_coordinator(name, runtime=True)
            # Replays are matched before precheck, since their nodes may already belong to the deployment.
            operation, normalized, old_topology, topology, digest, _ = coordinator.inspect_request(spec)
            if operation:
                return coordinator.get_status(operation['operation_id'])
            _, reason = self._scale_out_unavailable(coordinator.deploy)
            if reason:
                raise OmsScaleOutError(reason)
            if str(check_id or '').strip() != normalized['operation']['request_id']:
                raise OmsScaleOutError('The precheck ID does not match the execution request.')
            precheck = coordinator.precheck(topology, normalized)
            if precheck['result'] != 'SUCCESS':
                raise OmsScaleOutError('Scale-out precheck failed.')
            if topology_version != precheck['topology_digest']:
                raise OmsScaleOutError('Scale-out topology changed after precheck.')
            operation_data = normalized['operation']
            operation = coordinator.start(
                old_topology, topology, operation_data, digest, 3600, web=True,
                runtime_kwargs={
                    'target_topology': topology,
                    'target_locations': [item['cm_location'] for item in operation_targets(topology, operation_data)],
                    'node_configs': normalized['node_configs'],
                }
            )
        operation_id = operation['operation_id']
        if background_tasks is None:
            return self._execute_scale_out(name, operation_id)
        background_tasks.add_task(self._dispatch_scale_out, name, operation_id)
        return coordinator.get_status(operation_id)

    def _dispatch_scale_out(self, name, operation_id):
        try:
            self._execute_scale_out(name, operation_id)
        except WorkerBusy:
            # The durable queue is also drained by the Web recovery loop.
            return

    def _execute_scale_out(self, name, operation_id):
        coordinator = self._scale_out_coordinator(name)
        with coordinator.deploy_lock():
            operation = coordinator.load_operation(operation_id)
            legacy = not operation.get('execution_protocol') and not operation.get('worker_state')
            if operation['status'] == 'RUNNING' and (legacy or operation.get('worker_state') == 'active'):
                coordinator.recover_worker(operation)
            elif operation['status'] == 'RUNNING':
                try:
                    coordinator = self._scale_out_coordinator(name, runtime=True)
                    coordinator.run_pending(operation_id)
                except Exception as error:
                    coordinator.mark_operation_failed(coordinator.load_operation(operation_id), str(error))
                    raise
            else:
                coordinator = self._scale_out_coordinator(name, runtime=True)
            return coordinator.complete(operation_id)

    def recover_scale_out_tasks(self):
        manager = DeployManager(self.obd.home_path, stdio=self.obd.stdio)
        for deploy in manager.get_deploy_configs():
            try:
                store = ScaleOutStore(deploy, self.obd.stdio)
                for operation in store.load().get(deploy.name, {}).values():
                    legacy_running = operation['status'] == 'RUNNING' and not operation.get('execution_protocol')
                    pending_web = operation.get('web') and operation.get('commit_state') == 'READY_TO_COMMIT'
                    if operation.get('worker_state') in ('queued', 'active') or legacy_running or pending_web:
                        self._execute_scale_out(deploy.name, operation['operation_id'])
            except WorkerBusy:
                continue
            except Exception:
                log.get_logger().exception('Failed to recover OMS scale-out in %s', deploy.name)

    def get_scale_out_operation(self, name, operation_id):
        return self._scale_out_coordinator(name).get_status(operation_id)

    def resume_scale_out(self, name, operation_id, expected_revision, background_tasks=None):
        coordinator = self._scale_out_coordinator(name)
        coordinator.resume(operation_id, expected_revision, defer=True)
        if background_tasks is None:
            return self._execute_scale_out(name, operation_id)
        background_tasks.add_task(self._dispatch_scale_out, name, operation_id)
        return coordinator.get_status(operation_id)

    def close_preview_scale_out(self, name, operation_id, expected_revision, keep_regions):
        coordinator = self._scale_out_coordinator(name)
        return coordinator.close_preview(operation_id, expected_revision, keep_regions)

    def close_scale_out(self, name, operation_id, expected_revision, keep_regions,
                        final_topology_digest, change_ref):
        coordinator = self._scale_out_coordinator(name)
        with coordinator.deploy_lock():
            coordinator = self._scale_out_coordinator(name, runtime=True)
            return coordinator.close(operation_id, expected_revision, keep_regions, final_topology_digest, change_ref)

    PRECHECK_RESULT_CACHE_SIZE = 32
    PRECHECK_TIMEOUT_SECONDS = 900
    PRECHECK_ORPHAN_LIMIT = 4
    PRECHECK_CLEANUP_RETRY_LIMIT = 3
    PRECHECK_CLEANUP_RETRY_INTERVAL = 1
    PRECHECK_CONFIG_LOCK = Lock()
    PRECHECK_DEPLOYMENT_LOCKS = {}

    def _get_precheck_deployment_lock(self, deployment_name):
        with self.PRECHECK_CONFIG_LOCK:
            return self.PRECHECK_DEPLOYMENT_LOCKS.setdefault(deployment_name, Lock())

    def _new_precheck_obd(self, deploy=None):
        task_obd = self.obd.__class__(
            self.obd.home_path,
            dev_mode=self.obd.dev_mode,
            lock_mode=self.obd.lock_manager.mode,
            stdio=self.obd.stdio,
        )
        if deploy:
            task_obd.set_deploy(deploy)
        task_obd.set_cmds(list(self.obd.cmds))
        task_obd.set_options(copy.deepcopy(self.obd.options))
        return task_obd

    @staticmethod
    def _commit_precheck_config(source_path, target_path):
        target_dir = os.path.dirname(target_path)
        source_mode = os.stat(source_path).st_mode & 0o777
        fd, temp_path = tempfile.mkstemp(prefix='.oms-precheck-', dir=target_dir)
        try:
            with open(source_path, 'rb') as source, os.fdopen(fd, 'wb') as target:
                fd = None
                shutil.copyfileobj(source, target)
                target.flush()
                os.fsync(target.fileno())
                os.fchmod(target.fileno(), source_mode)
            os.replace(temp_path, target_path)
            dir_fd = os.open(target_dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            return True
        except Exception:
            if fd is not None:
                os.close(fd)
            if os.path.exists(temp_path):
                os.unlink(temp_path)
            return False

    def _publish_precheck_result(self, result_key, deployment_name, precheck_result):
        with self.PRECHECK_CONFIG_LOCK:
            return self._publish_precheck_result_locked(result_key, deployment_name, precheck_result)

    def _publish_precheck_result_locked(self, result_key, deployment_name, precheck_result):
        published = self.context['oms_precheck_active'].get(deployment_name) == result_key and \
            not self.context['oms_precheck_terminal'].get(result_key)
        if published:
            self.context['oms_precheck_result'][result_key] = precheck_result
            self.context['oms_precheck_terminal'][result_key] = True
            self._trim_precheck_results_locked()
        return published

    def _trim_precheck_results_locked(self):
        cached_results = self.context['oms_precheck_result']
        active_results = set(self.context['oms_precheck_active'].values())
        while len(cached_results) > self.PRECHECK_RESULT_CACHE_SIZE:
            removable = next((key for key in cached_results if key not in active_results), None)
            if removable is None:
                break
            cached_results.pop(removable, None)

    def _cleanup_precheck_context(self, result_key, deployment_name):
        with self.PRECHECK_CONFIG_LOCK:
            if self.context['oms_precheck_active'].get(deployment_name) == result_key:
                self.context['oms_precheck_active'].pop(deployment_name, None)
            self.context['oms_precheck_status'].pop(result_key, None)
            self.context['oms_precheck_task_info'].pop(result_key, None)
            self.context['oms_precheck_running_result'].pop(result_key, None)
            self.context['oms_precheck_terminal'].pop(result_key, None)
            self._trim_precheck_results_locked()

    def _close_precheck_clients(self, runtime):
        clients_lock = runtime.setdefault('clients_lock', Lock())
        with clients_lock:
            task_obd = runtime.get('task_obd')
            failed_clients = runtime.setdefault('failed_clients', [])
            clients_to_close = list(failed_clients)
            failed_clients[:] = []
            closed_clients = runtime.setdefault('closed_clients', [])
            closed_client_ids = {id(client) for client in closed_clients}
            precheck_future = runtime.get('precheck_future')
            final_clients_cleaned = runtime.setdefault('final_clients_cleaned', Event())
            final_sweep = precheck_future is not None and precheck_future.done() and \
                not final_clients_cleaned.is_set()
            snapshot_failed = False
            top_client_registries = runtime.setdefault('top_client_registries', [])
            client_registries = runtime.setdefault('client_registries', [])
            top_registry_ids = {id(registry) for registry in top_client_registries}
            client_registry_ids = {id(registry) for registry in client_registries}

            def snapshot(registry):
                nonlocal snapshot_failed
                try:
                    return list(registry.values())
                except Exception as ex:
                    snapshot_failed = True
                    log.get_logger().warn(
                        'Failed to snapshot OMS precheck SSH clients for cleanup: %s', ex)
                    return None

            registries_to_scan = []
            if task_obd is not None:
                current_registry = task_obd.ssh_clients
                if isinstance(current_registry, dict):
                    if id(current_registry) not in top_registry_ids:
                        top_client_registries.append(current_registry)
                        top_registry_ids.add(id(current_registry))
                    registries_to_scan.append(current_registry)
                else:
                    snapshot_failed = True
                if final_sweep:
                    registries_to_scan.extend(top_client_registries)

            scanned_top_registry_ids = set()
            for registry in registries_to_scan:
                if id(registry) in scanned_top_registry_ids:
                    continue
                scanned_top_registry_ids.add(id(registry))
                registered_clients = snapshot(registry)
                if registered_clients is None:
                    continue
                for clients in registered_clients:
                    if isinstance(clients, dict):
                        if id(clients) not in client_registry_ids:
                            client_registries.append(clients)
                            client_registry_ids.add(id(clients))
                        nested_clients = snapshot(clients)
                        if nested_clients is None:
                            continue
                        clients = nested_clients
                    else:
                        clients = [clients]
                    clients_to_close.extend(list(clients))

            if task_obd is not None and not snapshot_failed:
                task_obd.ssh_clients = {}

            if final_sweep:
                clients_to_close.extend(closed_clients)
                for registry in list(client_registries):
                    registered_clients = snapshot(registry)
                    if registered_clients is not None:
                        clients_to_close.extend(registered_clients)
            unique_clients = []
            pending_client_ids = set()
            for client in clients_to_close:
                if id(client) not in pending_client_ids:
                    unique_clients.append(client)
                    pending_client_ids.add(id(client))
            for client in unique_clients:
                try:
                    client.close()
                except Exception:
                    failed_clients.append(client)
                else:
                    if id(client) not in closed_client_ids:
                        closed_clients.append(client)
                        closed_client_ids.add(id(client))
            clients_cleaned = not failed_clients and not snapshot_failed
            if final_sweep and clients_cleaned:
                final_clients_cleaned.set()
            return clients_cleaned

    def _cleanup_precheck_resources(self, runtime):
        clients_cleaned = self._close_precheck_clients(runtime)
        temp_lock = runtime.setdefault('temp_lock', Lock())
        with temp_lock:
            deploy_tmp = runtime.get('deploy_tmp')
            temp_cleaned = runtime.setdefault('temp_cleaned', Event())
            if not deploy_tmp:
                return clients_cleaned
            temp_path = getattr(deploy_tmp, 'name', None)
            if temp_cleaned.is_set() and (not temp_path or not os.path.exists(temp_path)):
                return clients_cleaned
            cleanup_failed = False
            try:
                deploy_tmp.cleanup()
            except Exception as ex:
                cleanup_failed = True
                log.get_logger().warn('Failed to clean OMS precheck temporary directory: %s', ex)
            if temp_path and os.path.exists(temp_path):
                try:
                    shutil.rmtree(temp_path)
                except Exception as ex:
                    log.get_logger().warn('Failed to sweep OMS precheck temporary directory: %s', ex)
                    return False
            if (temp_path and not os.path.exists(temp_path)) or (not temp_path and not cleanup_failed):
                temp_cleaned.set()
            return clients_cleaned and temp_cleaned.is_set()

    def _schedule_precheck_resource_cleanup(self, result_key, runtime):
        schedule_lock = runtime.setdefault('cleanup_schedule_lock', Lock())
        with schedule_lock:
            if runtime.get('cleanup_running'):
                runtime['cleanup_reschedule'] = True
                return
            runtime['cleanup_running'] = True
            cleanup_worker_token = object()
            runtime['cleanup_worker_token'] = cleanup_worker_token

        def cleanup():
            try:
                while True:
                    cleanup_complete = False
                    for attempt in range(self.PRECHECK_CLEANUP_RETRY_LIMIT):
                        try:
                            cleanup_complete = self._cleanup_precheck_resources(runtime)
                        except BaseException as ex:
                            cleanup_complete = False
                            log.get_logger().exception(
                                'Failed to clean OMS precheck resources: %s', ex)
                        if cleanup_complete:
                            break
                        if attempt + 1 < self.PRECHECK_CLEANUP_RETRY_LIMIT:
                            time.sleep(self.PRECHECK_CLEANUP_RETRY_INTERVAL)

                    precheck_future = runtime.get('precheck_future')
                    final_clients_cleaned = runtime.get('final_clients_cleaned')
                    final_sweep_complete = precheck_future is None or \
                        (precheck_future.done() and final_clients_cleaned and
                         final_clients_cleaned.is_set())
                    if cleanup_complete and final_sweep_complete:
                        with self.PRECHECK_CONFIG_LOCK:
                            self.context['oms_precheck_orphans'].pop(result_key, None)
                            self._trim_precheck_results_locked()

                    with schedule_lock:
                        if runtime.pop('cleanup_reschedule', False):
                            continue
                        runtime['cleanup_running'] = False
                        return
            finally:
                restart_cleanup = False
                with schedule_lock:
                    if runtime.get('cleanup_worker_token') is cleanup_worker_token:
                        runtime['cleanup_running'] = False
                        restart_cleanup = runtime.pop('cleanup_reschedule', False)
                if restart_cleanup:
                    self._schedule_precheck_resource_cleanup(result_key, runtime)

        Thread(target=cleanup, name='oms-precheck-cleanup', daemon=True).start()

    def _finish_precheck_context(self, result_key, deployment_name, precheck_result):
        published = self._publish_precheck_result(result_key, deployment_name, precheck_result)
        self._cleanup_precheck_context(result_key, deployment_name)
        return published

    def _finish_precheck_orphan(self, result_key, runtime):
        self._schedule_precheck_resource_cleanup(result_key, runtime)

    def _track_precheck_orphan(self, result_key, runtime):
        precheck_future = runtime.get('precheck_future')
        if precheck_future is None:
            return
        callback_lock = runtime.setdefault('orphan_callback_lock', Lock())
        with callback_lock:
            if runtime.get('orphan_callback_registered'):
                return
            runtime['orphan_callback_registered'] = True
            with self.PRECHECK_CONFIG_LOCK:
                self.context['oms_precheck_orphans'][result_key] = precheck_future
            precheck_future.add_done_callback(
                lambda _: self._finish_precheck_orphan(result_key, runtime))

    def _is_precheck_active(self, deployment_name, result_key):
        with self.PRECHECK_CONFIG_LOCK:
            return self.context['oms_precheck_active'].get(deployment_name) == result_key

    def _timeout_precheck(self, deployment_name, result_key, runtime):
        published = False
        with self.PRECHECK_CONFIG_LOCK:
            if self.context['oms_precheck_active'].get(deployment_name) == result_key and \
                    not self.context['oms_precheck_terminal'].get(result_key):
                runtime['cancelled'].set()
                running_result = self.context['oms_precheck_running_result'].get(result_key)
                task_info = running_result.task_info.copy(deep=True) if running_result else \
                    self.context['oms_precheck_task_info'].get(result_key)
                task_info = task_info.copy(deep=True) if task_info else TaskInfo(
                    id=result_key[1], status=TaskStatus.RUNNING, result=TaskResult.RUNNING)
                precheck_events = copy.deepcopy(running_result.precheck_result) if running_result else []
                task_info.status = TaskStatus.FINISHED
                task_info.result = TaskResult.FAILED
                task_info.message = 'OMS precheck execution timeout after {0} seconds'.format(
                    self.PRECHECK_TIMEOUT_SECONDS)
                precheck_result = PrecheckTaskInfo(task_info=task_info, precheck_result=precheck_events)
                published = self._publish_precheck_result_locked(
                    result_key, deployment_name, precheck_result)
                if published:
                    precheck_future = runtime.get('precheck_future')
                    if precheck_future is not None:
                        self.context['oms_precheck_orphans'][result_key] = precheck_future
                    self.context['oms_precheck_active'].pop(deployment_name, None)
                    self._trim_precheck_results_locked()
        if published:
            log.get_logger().error(task_info.message)
            self._cleanup_precheck_context(result_key, deployment_name)
            self._track_precheck_orphan(result_key, runtime)
            self._schedule_precheck_resource_cleanup(result_key, runtime)
        return published

    def get_oms_images(self, servers, username, password, port, pwd_decrypt=True):
        password = RSAHandler().decrypt_private_key(password) if password is not None and pwd_decrypt else password
        ssh_info = {"servers": servers, "username": username, "password": password, "port": port}
        image_name = 'oceanbase/' + const.OMS_CE
        repository = self.obd.repository_manager.get_repository_allow_shadow(const.OMS_CE, '1.0.0')
        self.obd.set_repositories([repository])

        data = {
            "oms_images": [],
            "connect_error": "",
            "get_images_error": ""
        }
        workflows = self.obd.get_workflows('get_docker_images')
        if not self.obd.run_workflow(workflows, **{repository.name: {"ssh_info": ssh_info, "image_name": image_name}}):
            connect_error = self.obd.get_namespace(const.OMS_CE).get_return('get_docker_images').get_return('connect_error') or ''
            if connect_error:
                data['connect_error'] = connect_error
                return data
        oms_images = self.obd.get_namespace(const.OMS_CE).get_return('get_docker_images').get_return('images')
        search_images_error = self.obd.get_namespace(const.OMS_CE).get_return('get_docker_images').get_return('search_images_error')
        if search_images_error:
            data['get_images_error'] = search_images_error
        data['oms_images'] = oms_images
        return data

    def create_oms_config_path(self, config):
        cluster_config = {}
        if config.auth is not None:
            self.generate_auth_config(cluster_config, config.auth)
        self.generate_oms_config(cluster_config, config)

        cluster_config_yaml_path = ''
        log.get_logger().info('dump oms config from path: %s' % cluster_config_yaml_path)
        with tempfile.NamedTemporaryFile(delete=False, prefix="oms", suffix="yaml", mode="w", encoding="utf-8") as f:
            f.write(yaml.dump(cluster_config, sort_keys=False))
            cluster_config_yaml_path = f.name
        self.context['id'] = self.context['id'] + 1 if self.context['id'] else 1
        log.get_logger().info('oms deployment id: %s' % self.context['id'])
        status = self.context['oms_deployment_info'][self.context['id']]['status'] if self.context['oms_deployment_info'][self.context['id']] and self.context['oms_deployment_info'][self.context['id']]['status'] else OMSDeploymentStatus.INIT

        self.context['oms_path'] = cluster_config_yaml_path
        self.context['oms_deployment_info'][self.context['id']] = {'status': status, 'config': config, 'oms_start_success_time': time.time()}
        return cluster_config_yaml_path

    def create_deployment(self, name: str, config_path: str):
        deployment_lock = self._get_precheck_deployment_lock(name)
        if not deployment_lock.acquire(blocking=False):
            raise Exception(
                "OMS configuration for deployment {0} is busy. Please retry later.".format(name))
        try:
            with self.PRECHECK_CONFIG_LOCK:
                if self.context['oms_precheck_active'].get(name):
                    raise Exception("OMS precheck for deployment {0} is still running".format(name))
            return self._create_deployment(name, config_path)
        finally:
            deployment_lock.release()

    def _create_deployment(self, name: str, config_path: str):
        log.get_logger().debug('deploy cluster')
        deploy = self.obd.deploy_manager.get_deploy_config(name)
        if deploy:
            deploy_info = deploy.deploy_info
            if deploy_info.status not in [DeployStatus.STATUS_CONFIGURED, DeployStatus.STATUS_DESTROYED]:
                log.get_logger().error('Deploy "%s" is %s. You could not deploy an %s cluster.' % (
                    name, deploy_info.status.value, deploy_info.status.value))
                raise Exception('Deploy "%s" is %s. You could not deploy an %s cluster.' % (
                    name, deploy_info.status.value, deploy_info.status.value))
            if deploy_info.config_status != DeployConfigStatus.UNCHNAGE:
                log.get_logger().debug('Apply temp deploy configuration')
                if not deploy.apply_temp_deploy_config():
                    log.get_logger().error('Failed to apply new deploy configuration')
                    raise Exception('Failed to apply new deploy configuration')

        deploy = self.obd.deploy_manager.create_deploy_config(name, config_path)
        if not deploy:
            log.get_logger().error('Failed to create deploy: %s. please check you configuration file' % name)
            raise Exception('Failed to create deploy: %s. please check you configuration file' % name)
        self.obd.set_deploy(deploy)
        log.get_logger().info('oms server cluster config path: %s ' % config_path)
        self.context['oms_deployment_id'][self.context['id']] = name
        return self.context['id']

    def generate_auth_config(self, cluster_config, auth):
        if 'user' not in cluster_config.keys():
            cluster_config['user'] = {}
        cluster_config['user']['username'] = auth.user
        passwd = RSAHandler().decrypt_private_key(auth.password) if auth.password is not None else auth.password
        cluster_config['user']['password'] = passwd
        cluster_config['user']['port'] = auth.port

    def generate_oms_config(self, cluster_config, config):
        global_config = {}
        cluster_config[const.OMS_CE] = {}
        oms_config = cluster_config[const.OMS_CE]
        regions = []
        oms_config["type"] = "docker"
        oms_config["tag"] = config.image.split(':')[1]
        oms_config["image_name"] = config.image.split(':')[0]
        oms_config["servers"] = config.servers.split(',')

        for key, value in vars(config).items():
            if value is None:
                continue
            if value and key not in ('auth', 'regions'):
                if key in ["image", "servers"]:
                    continue
                global_config[key] = value
            if key == "regions":
                regions = value
            if key in ["oms_meta_password", "tsdb_password"]:
                global_config[key] = RSAHandler().decrypt_private_key(value) if value else value

        global_config['regions'] = regions
        oms_config['global'] = global_config

    @serial("oms_precheck")
    def oms_precheck(self, id, background_tasks):
        app_name = self.context['oms_deployment_id'].get(id)
        log.get_logger().info('precheck start: %s' % app_name)
        if not app_name:
            raise Exception(f"no such deploy for id: {id}")
        initializing = ('initializing', id)
        deployment_lock = self._get_precheck_deployment_lock(app_name)
        if not deployment_lock.acquire(blocking=False):
            raise Exception(
                "OMS configuration for deployment {0} is busy. Please retry later.".format(app_name))
        try:
            with self.PRECHECK_CONFIG_LOCK:
                if self.context['oms_precheck_active'].get(app_name):
                    raise Exception(f"task {app_name} exists and not finished")
                worker_keys = set(self.context['oms_precheck_active'].values())
                worker_keys.update(self.context['oms_precheck_orphans'])
                worker_count = len(worker_keys)
                if worker_count >= self.PRECHECK_ORPHAN_LIMIT:
                    raise Exception(
                        'Too many OMS precheck workers are running or waiting for cleanup ({0}). '
                        'Please wait for an existing task to finish or restart the OBD Web service.'.format(
                            worker_count))
                self.context['oms_precheck_active'][app_name] = initializing
        finally:
            deployment_lock.release()
        try:
            self.context['oms_deployment']['task_id'] = self.context['oms_deployment']['task_id'] + 1 if \
                self.context['oms_deployment']['task_id'] else 1
            task_id = self.context['oms_deployment']['task_id']
            ret = TaskInfo(id=task_id, status=TaskStatus.RUNNING, result=TaskResult.RUNNING,
                           message='oms_precheck', total='port, connect_db')
            result_key = (id, task_id)
            with self.PRECHECK_CONFIG_LOCK:
                self.context['oms_precheck_task_info'][result_key] = ret
                self.context['oms_precheck_active'][app_name] = result_key
            background_tasks.add_task(self._precheck, app_name, result_key)
            return ret
        except BaseException:
            with self.PRECHECK_CONFIG_LOCK:
                if self.context['oms_precheck_active'].get(app_name) in (initializing, locals().get('result_key')):
                    self.context['oms_precheck_active'].pop(app_name, None)
                if 'result_key' in locals():
                    self.context['oms_precheck_task_info'].pop(result_key, None)
            raise

    def _prepare_oms_precheck(self, app_name, runtime):
        task_obd = self._new_precheck_obd()
        runtime['task_obd'] = task_obd
        source_deploy = task_obd.deploy_manager.get_deploy_config(app_name)
        if not source_deploy:
            raise Exception("no such deploy for name:{0}".format(app_name))
        deploy_tmp = tempfile.TemporaryDirectory(prefix='oms-precheck-')
        runtime['deploy_tmp'] = deploy_tmp
        cloned_config_dir = os.path.join(deploy_tmp.name, app_name)
        shutil.copytree(source_deploy.config_dir, cloned_config_dir)
        deploy = Deploy(cloned_config_dir,
                        config_parser_manager=task_obd.deploy_manager.config_parser_manager,
                        stdio=task_obd.stdio)
        runtime['target_config_path'] = source_deploy.deploy_config.yaml_path
        task_obd.set_deploy(deploy)
        deploy_config = deploy.deploy_config
        pkgs, repositories, errors = task_obd.search_components_from_mirrors(deploy_config, only_info=True)
        if errors:
            raise Exception("{}".format('\n'.join(errors)))
        repositories.extend(pkgs)
        repositories = task_obd.sort_repository_by_depend(repositories, deploy_config)
        for repository in repositories:
            real_servers = set()
            cluster_config = deploy_config.components[repository.name]
            for server in cluster_config.servers:
                if server.ip in real_servers:
                    raise Exception(
                        "Deploying multiple {} instances on the same server is not supported.'".format(
                            repository.name))
                real_servers.add(server.ip)
        task_obd.search_param_plugin_and_apply(repositories, deploy_config)
        task_obd.set_repositories(repositories)
        return task_obd, repositories

    def _init_check_status(self, check_key, servers, check_result={}):
        check_status = defaultdict(lambda: defaultdict(lambda: None))
        for server in servers:
            if server in check_result:
                status = check_result[server]
            else:
                status = CheckStatus()
            check_status[server] = {check_key: status}
        return check_status

    def _precheck(self, name, result_key):
        log.get_logger().info('OMS precheck background task started: %s', name)
        runtime = {
            'task_obd': None,
            'cancelled': Event(),
            'clients_lock': Lock(),
            'temp_lock': Lock(),
            'closed_clients': [],
            'failed_clients': [],
            'temp_cleaned': Event(),
        }
        precheck_future = self._run_precheck_async(name, result_key, runtime)
        runtime['precheck_future'] = precheck_future
        try:
            precheck_future.result(timeout=self.PRECHECK_TIMEOUT_SECONDS)
        except FutureTimeoutError:
            if precheck_future.done():
                precheck_future.result()
            else:
                self._timeout_precheck(name, result_key, runtime)
        log.get_logger().info('OMS precheck background task finished: %s', name)

    def _execute_precheck(self, name, result_key, runtime):
        success = False
        message = ''
        try:
            task_obd, repositories = self._prepare_oms_precheck(name, runtime)
            if self._precheck_cancelled(name, result_key, runtime):
                return
            if not self._init_precheck(name, result_key, task_obd, repositories, runtime):
                return
            self._publish_precheck_progress(name, result_key, task_obd)
            success, message = self._do_precheck(name, result_key, task_obd, repositories, runtime)
        except BaseException as ex:
            message = str(ex)
            log.get_logger().exception('OMS precheck failed: %s', message)
        finally:
            task_obd = runtime.get('task_obd')
            try:
                if task_obd is None:
                    raise Exception(message or 'Failed to initialize OMS precheck')
                precheck_result = self._build_precheck_result(result_key, task_obd, success, message)
            except BaseException as ex:
                log.get_logger().exception('Failed to build OMS precheck result: %s', ex)
                task_info = self.context['oms_precheck_task_info'].get(result_key)
                if not task_info:
                    task_info = TaskInfo(id=result_key[1], status=TaskStatus.FINISHED,
                                         result=TaskResult.FAILED)
                task_info.status = TaskStatus.FINISHED
                task_info.result = TaskResult.FAILED
                task_info.message = str(ex)
                precheck_result = PrecheckTaskInfo(task_info=task_info, precheck_result=[])
            try:
                cleanup_complete = self._cleanup_precheck_resources(runtime)
            except BaseException as ex:
                cleanup_complete = False
                log.get_logger().exception('Failed to clean OMS precheck resources: %s', ex)
            if not cleanup_complete:
                self._track_precheck_orphan(result_key, runtime)
            self._finish_precheck_context(result_key, name, precheck_result)

    def _precheck_cancelled(self, deployment_name, result_key, runtime):
        return runtime['cancelled'].is_set() or not self._is_precheck_active(deployment_name, result_key)

    def _run_precheck_async(self, name, result_key, runtime):
        precheck_future = Future()
        runtime['precheck_future'] = precheck_future

        def run():
            if not precheck_future.set_running_or_notify_cancel():
                return
            try:
                precheck_future.set_result(self._execute_precheck(name, result_key, runtime))
            except BaseException as ex:
                precheck_future.set_exception(ex)

        precheck_thread = Thread(target=run, name='oms-precheck', daemon=True)
        precheck_thread.start()
        return precheck_future

    def _init_precheck(self, deployment_name, result_key, task_obd, repositories, runtime):
        log.get_logger().info('init precheck')
        param_check_status = {}
        servers_set = set()
        self.context['oms_precheck_status'][result_key] = {}

        task_obd.ssh_clients = {}
        kwargs = {repository.name: {'clients': {}} for repository in repositories}
        init_check_status_workflows = task_obd.get_workflows('init_check_status', no_found_act='ignore',
                                                            repositories=repositories)
        workflows_ret = task_obd.run_workflow(init_check_status_workflows, no_found_act='ignore',
                                              repositories=repositories, **kwargs)
        if self._precheck_cancelled(deployment_name, result_key, runtime):
            return False

        for repository in repositories:
            if not task_obd.namespaces.get(repository.name):
                continue
            if not workflows_ret and task_obd.namespaces.get(repository.name).get_return('exception'):
                raise task_obd.namespaces.get(repository.name).get_return('exception')
            repository_status = {}
            servers = task_obd.deploy.deploy_config.components.get(repository.name).servers
            for server in servers:
                repository_status[server] = {'param': CheckStatus()}
                servers_set.add(server)
            param_check_status[repository.name] = repository_status

        self.context['oms_precheck_status'][result_key]['param_check_status'] = param_check_status
        server_connect_status = {}
        for server in servers_set:
            server_connect_status[server] = {'ssh': CheckStatus()}
        self.context['oms_precheck_status'][result_key]['connect_check_status'] = {'ssh': server_connect_status}
        self.context['oms_precheck_status'][result_key]['servers_set'] = servers_set
        return True

    def _do_precheck(self, deployment_name, result_key, task_obd, repositories, runtime):
        log.get_logger().info('start precheck')
        log.get_logger().info('ssh check')
        ssh_clients, connect_status = task_obd.get_clients_with_connect_status(task_obd.deploy.deploy_config,
                                                                               repositories, fail_exit=False)
        log.get_logger().info('connect_status: ', connect_status)
        if self._precheck_cancelled(deployment_name, result_key, runtime):
            return False, 'OMS precheck execution timeout'
        servers_set = self.context['oms_precheck_status'][result_key]['servers_set']
        check_status = self._init_check_status('ssh', servers_set, connect_status)
        self.context['oms_precheck_status'][result_key]['connect_check_status'] = {'ssh': check_status}
        for k, v in connect_status.items():
            if v.status == v.FAIL:
                log.get_logger().info('ssh check failed')
                self._publish_precheck_progress(deployment_name, result_key, task_obd)
                return False, 'SSH check failed'
        self._publish_precheck_progress(deployment_name, result_key, task_obd)
        log.get_logger().info('ssh check succeed')

        param_check_status, check_pass = task_obd.deploy_param_check_return_check_status(
            repositories, task_obd.deploy.deploy_config)
        if self._precheck_cancelled(deployment_name, result_key, runtime):
            return False, 'OMS precheck execution timeout'
        param_check_status_result = {}
        for comp_name in param_check_status:
            status_res = param_check_status[comp_name]
            param_check_status_result[comp_name] = self._init_check_status('param', status_res.keys(), status_res)
        self.context['oms_precheck_status'][result_key]['param_check_status'] = param_check_status_result
        self._publish_precheck_progress(deployment_name, result_key, task_obd)

        log.get_logger().debug('precheck param check status: %s' % param_check_status)
        log.get_logger().debug('precheck param check status res: %s' % check_pass)
        if not check_pass:
            return False, 'Parameter check failed'

        components = [comp_name for comp_name in task_obd.deploy.deploy_config.components.keys()]
        workflows = task_obd.get_workflows('generate_config', repositories=repositories)
        component_kwargs = {
            repository.name: {"generate_check": False, "generate_consistent_config": True, "auto_depend": True,
                              "components": components} for repository in repositories}
        workflow_ret = task_obd.run_workflow(workflows, repositories=repositories, error_exit=False, **component_kwargs)
        if self._precheck_cancelled(deployment_name, result_key, runtime):
            return False, 'OMS precheck execution timeout'
        if not workflow_ret:
            for repository in repositories:
                for plugin_ret in task_obd.get_namespace(repository.name).all_plugin_ret.values():
                    if plugin_ret.get_return("exception"):
                        raise plugin_ret.get_return("exception")
            raise Exception('generate config error!')
        with self._get_precheck_deployment_lock(deployment_name):
            with self.PRECHECK_CONFIG_LOCK:
                if runtime['cancelled'].is_set() or \
                        self.context['oms_precheck_active'].get(deployment_name) != result_key:
                    return False, 'OMS precheck execution timeout'
            if not task_obd.deploy.deploy_config.dump():
                raise Exception('generate config dump error,place check disk space!')
            if not self._commit_precheck_config(
                    task_obd.deploy.deploy_config.yaml_path, runtime['target_config_path']):
                raise Exception('failed to commit generated OMS precheck config')
            with self.PRECHECK_CONFIG_LOCK:
                if runtime['cancelled'].is_set() or \
                        self.context['oms_precheck_active'].get(deployment_name) != result_key:
                    return False, 'OMS precheck execution timeout'

        log.get_logger().info('generate config succeed')
        if self._precheck_cancelled(deployment_name, result_key, runtime):
            return False, 'OMS precheck execution timeout'
        ssh_clients = task_obd.get_clients(task_obd.deploy.deploy_config, repositories)
        if self._precheck_cancelled(deployment_name, result_key, runtime):
            return False, 'OMS precheck execution timeout'

        component_kwargs = {}
        log.get_logger().info('start start_check')
        for repository in repositories:
            component_kwargs[repository.name] = {"work_dir_check": True, "precheck": True, "clients": ssh_clients,}
        workflows = task_obd.get_workflows('start_check', no_found_act='ignore', repositories=repositories)
        workflow_ret = task_obd.run_workflow(
            workflows, repositories=repositories, no_found_act='ignore',
            error_exit=False, **component_kwargs)
        if self._precheck_cancelled(deployment_name, result_key, runtime):
            return False, 'OMS precheck execution timeout'
        self._publish_precheck_progress(deployment_name, result_key, task_obd)
        if not workflow_ret:
            for repository in repositories:
                for plugin_ret in task_obd.get_namespace(repository.name).all_plugin_ret.values():
                    if plugin_ret.get_return("exception"):
                        raise plugin_ret.get_return("exception")
            return False, 'Start check failed'
        log.get_logger().info('end start_check')
        return True, ''

    def _publish_precheck_progress(self, deployment_name, result_key, task_obd):
        if not self._is_precheck_active(deployment_name, result_key):
            return
        task_info = self.context['oms_precheck_task_info'].get(result_key)
        if not task_info:
            return
        task_info = task_info.copy(deep=True)
        task_info.info = []
        check_result = []
        for component in task_obd.deploy.deploy_config.components:
            namespace = task_obd.get_namespace(component)
            namespace_union = {}
            if namespace and 'start_check_status' in namespace.variables:
                namespace_union = util.recursive_update_dict(
                    namespace_union, namespace.variables.get('start_check_status'))
            for server, result in namespace_union.items():
                if result is not None:
                    self.parse_precheck_result(component, check_result, task_info, server, result)
        check_result.sort(key=lambda item: item.result)
        snapshot = PrecheckTaskInfo(task_info=task_info, precheck_result=check_result)
        with self.PRECHECK_CONFIG_LOCK:
            if self.context['oms_precheck_active'].get(deployment_name) == result_key:
                self.context['oms_precheck_running_result'][result_key] = snapshot

    def _build_precheck_result(self, result_key, task_obd, success, message):
        precheck_result = PrecheckTaskInfo()
        task_info = self.context['oms_precheck_task_info'].get(result_key)
        if not task_info:
            raise Exception("no precheck task for key:{0}".format(result_key))
        task_info = task_info.copy(deep=True)
        check_result = []
        all_passed = []
        task_info.info = []
        for component in task_obd.deploy.deploy_config.components:
            namespace_union = {}
            namespace = task_obd.get_namespace(component)
            if namespace and 'start_check_status' in namespace.variables:
                namespace_union = util.recursive_update_dict(
                    namespace_union, namespace.variables.get('start_check_status'))
            log.get_logger().debug('namespace_union: %s' % namespace_union)
            for server, result in namespace_union.items():
                if result is None:
                    log.get_logger().warn("precheck for server: {} is None".format(server.ip))
                    continue
                all_passed.append(self.parse_precheck_result(component, check_result, task_info, server, result))
        check_result.sort(key=lambda p: p.result)
        task_info.status = TaskStatus.FINISHED
        task_info.result = TaskResult.SUCCESSFUL if success and all(all_passed) else TaskResult.FAILED
        if message:
            task_info.message = message
        precheck_result.task_info = task_info
        precheck_result.precheck_result = check_result
        return precheck_result

    def get_precheck_result(self, id, task_id):
        log.get_logger().info('get oms precheck result')
        result_key = (id, task_id)
        with self.PRECHECK_CONFIG_LOCK:
            cached_result = self.context['oms_precheck_result'].get(result_key)
            if cached_result:
                return cached_result.copy(deep=True)
            name = self.context['oms_deployment_id'].get(id)
            if not name:
                raise Exception(f"no such deploy for id: {id}")
            task_info = self.context['oms_precheck_task_info'].get(result_key)
            if not task_info:
                raise Exception("no precheck task for deployment:{0}, task:{1}".format(name, task_id))
            running_result = self.context['oms_precheck_running_result'].get(result_key)
            if running_result:
                return running_result.copy(deep=True)
            task_info = task_info.copy(deep=True)
        precheck_result = PrecheckTaskInfo()
        precheck_result.task_info = task_info
        precheck_result.precheck_result = []
        return precheck_result

    def parse_precheck_result(self, component, check_result, task_info, server, result):
        all_passed = True
        task_info.finished = ''
        for k, v in result.items():
            check_info = PreCheckResult(name='{}:{}'.format(component, k), server=server.ip)
            task_info.current = '{}:{}'.format(component, k)
            log.get_logger().debug('precheck result current: %s' % task_info.current)
            info = TaskStepInfo(name='{}:{}'.format(component, k))
            if v.status == v.PASS:
                check_info.result = PrecheckEventResult.PASSED
                info.status = TaskStatus.FINISHED
                info.result = TaskResult.SUCCESSFUL
                task_info.finished += k + ' '
            elif v.status == v.FAIL:
                check_info.result = PrecheckEventResult.FAILED
                check_info.code = v.error.code
                check_info.description = v.error.msg
                check_info.recoverable = len(v.suggests) > 0 and v.suggests[0].auto_fix
                check_info.advisement = v.suggests[0].msg if len(v.suggests) > 0 and v.suggests[
                    0].msg is not None else ''
                all_passed = False
                info.status = TaskStatus.FINISHED
                info.result = TaskResult.FAILED
                task_info.finished += k + ' '
            elif v.status == v.WAIT:
                check_info.result = PrecheckEventResult.RUNNING
                task_info.status = TaskStatus.RUNNING
                task_info.result = TaskResult.RUNNING
                info.status = TaskStatus.RUNNING
                info.result = TaskResult.RUNNING
            task_info.info.append(info)
            check_result.append(check_info)
        return all_passed

    @serial("install")
    def install(self, id, background_tasks):
        task_manager = task.get_task_manager()
        task_info = task_manager.get_task_info(id, task_type="install")
        if task_info is not None and task_info.status != TaskStatus.FINISHED:
            raise Exception("task {0} exists and not finished".format(id))
        task_manager.del_task_info(id, task_type="install")
        self.context['oms_deployment']['task_id'] = self.context['oms_deployment']['task_id'] + 1 if self.context['oms_deployment']['task_id'] else 1
        background_tasks.add_task(self._do_install, id, self.context['oms_deployment']['task_id'])
        task_status = TaskStatus.RUNNING.value
        task_res = TaskResult.RUNNING.value
        task_message = 'install'
        ret = TaskInfo(id=self.context['oms_deployment']['task_id'], status=task_status, result=task_res, total='init start_check, start, connect, bootstrap, display', message=task_message)
        self.context['task_info'][self.context['oms_deployment'][ret.id]] = ret
        return ret

    @auto_register("install")
    def _do_install(self, id, task_id):
        self.context['deploy_status'][task_id] = self.context['process_installed'][task_id] = ''
        log.get_logger().info("clean io buffer before start install")
        self.buffer.clear()
        log.get_logger().info("clean namespace for init")
        for c in self.obd.deploy.deploy_config.components:
            for plugin in const.INIT_PLUGINS:
                if c in self.obd.namespaces:
                    self.obd.namespaces[c].set_return(plugin, None)
        log.get_logger().info("clean namespace for start")
        for component in self.obd.deploy.deploy_config.components:
            for plugin in const.START_PLUGINS:
                if component in self.obd.namespaces:
                    self.obd.namespaces[component]._variables = {'run_result': self.obd.namespaces[component].variables['run_result']}
                    self.obd.namespaces[component].set_return(plugin, None)

        name = self.context['oms_deployment_id'][id]
        deploy = self.obd.deploy
        log.get_logger().info("start deploy %s", name)
        opt = Values()
        setattr(opt, "clean", True)
        setattr(opt, "force", True)
        self.obd.set_options(opt)

        try:
            deploy_success = self.obd.deploy_cluster(name)
            if not deploy_success:
                log.get_logger().warn("deploy %s failed", name)
                raise Exception('deploy failed')
        except:
            self.obd._call_stdio('exception', '')
            self.context['deploy_status'][task_id] = 'failed'
            raise Exception('deploy failed')
        log.get_logger().info("deploy %s succeed", name)

        repositories = self.obd.load_local_repositories(self.obd.deploy.deploy_info, False)
        repositories = self.obd.sort_repository_by_depend(repositories, self.obd.deploy.deploy_config)
        start_success = True
        for repository in repositories:
            log.get_logger().info("begin start %s", repository.name)
            opt = Values()
            setattr(opt, "components", repository.name)
            setattr(opt, "strict_check", False)
            self.obd.set_options(opt)
            self.obd.set_repositories(repositories)
            ret = self.obd._start_cluster(self.obd.deploy, [repository], components_kwargs={repository.name: {"web_start": True}})
            if not ret:
                log.get_logger().warn("failed to start component: %s", repository.name)
                self.context['deploy_status'][task_id] = 'failed'
                start_success = False
            log.get_logger().info("end start %s", repository.name)
        self.obd.set_repositories(repositories)
        if not start_success:
            raise Exception("task {0} start failed".format(name))
        self.obd.deploy.update_deploy_status(DeployStatus.STATUS_RUNNING)
        log.get_logger().info("finish do start %s", name)
        deploy = self.obd.deploy_manager.get_deploy_config(name)
        self.obd.set_deploy(deploy)
        self.context['process_installed'][task_id] = 'done'


    def get_install_task_info(self, id, task_id):
        log.get_logger().info('get oms install task info')
        name = self.context['oms_deployment_id'][id]
        task_info = self.context['task_info'][self.context['oms_deployment'][task_id]]
        if task_info is None:
            raise Exception("task {0} not found".format(task_id))
        task_info.status = TaskStatus.RUNNING
        task_info.result = TaskResult.RUNNING
        task_info.info = []
        task_info.finished = ''
        failed = 0
        if not self.obd.deploy:
            return task_info
        for component in self.obd.deploy.deploy_config.components:
            if component in self.obd.namespaces:
                for plugin in const.INIT_PLUGINS:
                    task_info.current = f'{component}-{plugin}'
                    step_info = TaskStepInfo(name=f'{component}-{plugin}', status=TaskStatus.RUNNING, result=TaskResult.RUNNING)
                    if self.obd.namespaces[component].get_return(plugin).value is not None:
                        if not self.obd.namespaces[component].get_return(plugin):
                            failed += 1
                            step_info.result = TaskResult.FAILED
                        else:
                            step_info.result = TaskResult.SUCCESSFUL
                    step_info.status = TaskStatus.FINISHED
                    task_info.info.append(step_info)
                    task_info.finished += f'{component}-{plugin} '

        for component in self.obd.deploy.deploy_config.components:
            for plugin in const.START_PLUGINS:
                step_info = TaskStepInfo(name=f'{component}-{plugin}', status=TaskStatus.RUNNING, result=TaskResult.RUNNING)
                task_info.current = f'{component}-{plugin}'
                if component not in self.obd.namespaces:
                    break
                if self.obd.namespaces[component].get_return(plugin).value is not None:
                    if not self.obd.namespaces[component].get_return(plugin):
                        step_info.result = TaskResult.FAILED
                        failed += 1
                    else:
                        step_info.result = TaskResult.SUCCESSFUL
                step_info.status = TaskStatus.FINISHED
                task_info.info.append(step_info)
                task_info.finished += f'{component}-{plugin} '

        if self.obd.deploy.deploy_info.status == DeployStatus.STATUS_RUNNING and self.context['process_installed'][task_id] == 'done':
            self.context['oms_deployment_info'][id]['oms_start_success_time'] = time.time()
            task_info.result = TaskResult.SUCCESSFUL
            task_info.status = TaskStatus.FINISHED

        if failed or self.context['deploy_status'][task_id] == 'failed':
            task_info.result = TaskResult.FAILED
            task_info.status = TaskStatus.FINISHED
        return task_info

    @serial("reinstall")
    def reinstall(self, id, background_tasks):
        log.get_logger().info('start reinstall')
        task_manager = task.get_task_manager()
        task_info = task_manager.get_task_info(id, task_type="reinstall")
        if task_info is not None and task_info.status != TaskStatus.FINISHED:
            raise Exception("task {0} exists and not finished".format(id))
        task_manager.del_task_info(id, task_type="reinstall")
        self.context['oms_deployment']['task_id'] = self.context['oms_deployment']['task_id'] + 1 if self.context['oms_deployment'][
            'task_id'] else 1
        background_tasks.add_task(self._do_reinstall, id, self.context['oms_deployment']['task_id'])
        task_status = TaskStatus.RUNNING.value
        task_res = TaskResult.RUNNING.value
        task_message = 'reinstall'
        ret = TaskInfo(id=self.context['oms_deployment']['task_id'], status=task_status, result=task_res,
                       total='destroy init start_check, start, connect, bootstrap, display', message=task_message)
        self.context['task_info'][self.context['oms_deployment'][ret.id]] = ret
        return ret

    @auto_register("reinstall")
    def _do_reinstall(self, id, task_id):
        log.get_logger().info("clean io buffer before start reinstall")
        self.buffer.clear()
        log.get_logger().info("clean namespace for init")
        for c in self.obd.deploy.deploy_config.components:
            for plugin in const.INIT_PLUGINS:
                if c in self.obd.namespaces:
                    self.obd.namespaces[c].set_return(plugin, None)
        log.get_logger().info("clean namespace for start")
        for component in self.obd.deploy.deploy_config.components:
            for plugin in const.START_PLUGINS:
                if component in self.obd.namespaces:
                    self.obd.namespaces[component]._variables = {'run_result': self.obd.namespaces[component].variables['run_result']}
                    self.obd.namespaces[component].set_return(plugin, None)

        name = self.context['oms_deployment_id'][id]
        repositories = self.obd.repositories
        log.get_logger().info('start destroy %s' % name)
        opt = Values()
        setattr(opt, "force_kill", True)
        self.obd.set_options(opt)
        if not self.obd._destroy_cluster(self.obd.deploy, repositories):
            raise Exception('destroy failed')

        self.obd.set_repositories([])
        deploy = self.obd.deploy_manager.create_deploy_config(name, self.context['oms_path'])
        if not deploy:
            raise Exception("no such deploy for name:{0}".format(name))
        deploy_config = deploy.deploy_config
        pkgs, repositories, errors = self.obd.search_components_from_mirrors(deploy_config, only_info=True)
        if errors:
            raise Exception("{}".format('\n'.join(errors)))
        repositories.extend(pkgs)
        repositories = self.obd.sort_repository_by_depend(repositories, deploy_config)
        for repository in repositories:
            real_servers = set()
            cluster_config = deploy_config.components[repository.name]
            for server in cluster_config.servers:
                if server.ip in real_servers:
                    raise Exception(
                        "Deploying multiple {} instances on the same server is not supported.'".format(
                            repository.name))
                real_servers.add(server.ip)
        self.obd.search_param_plugin_and_apply(repositories, deploy_config)
        self.obd.set_repositories(repositories)

        kwargs = {}
        components = [comp_name for comp_name in self.obd.deploy.deploy_config.components.keys()]
        for repository in repositories:
            kwargs[repository.name] = {"generate_consistent_config": True, "generate_check": False, "auto_depend": True, "components": components}
        workflows = self.obd.get_workflows("generate_config")
        if not self.obd.run_workflow(workflows, **kwargs):
            for repository in repositories:
                if self.obd.get_namespace(repository.name).get_return('exception'):
                    raise self.obd.get_namespace(repository.name).get_return('exception')
            raise Exception("generate config error")
        if not self.obd.deploy.deploy_config.dump():
            raise Exception('generate config dump error,place check disk space!')

        log.get_logger().info("start deploy %s", name)
        opt = Values()
        setattr(opt, "clean", True)
        setattr(opt, "force", True)
        self.obd.set_options(opt)
        deploy_success = self.obd.deploy_cluster(name)
        if not deploy_success:
            log.get_logger().warn("deploy %s failed", name)
            raise Exception('deploy failed')
        log.get_logger().info("deploy %s succeed", name)

        repositories = self.obd.load_local_repositories(self.obd.deploy.deploy_info, False)
        repositories = self.obd.sort_repository_by_depend(repositories, self.obd.deploy.deploy_config)
        start_success = True
        for repository in repositories:
            opt = Values()
            setattr(opt, "components", repository.name)
            setattr(opt, "strict_check", False)
            self.obd.set_options(opt)
            self.obd.set_repositories([repository])
            ret = self.obd._start_cluster(self.obd.deploy, [repository], components_kwargs={repository.name: {"web_start": True}})
            if not ret:
                log.get_logger().warn("failed to start component: %s", repository.name)
                start_success = False
        if not start_success:
            raise Exception("task {0} start failed".format(name))

        self.obd.deploy.update_deploy_status(DeployStatus.STATUS_RUNNING)
        self.context['process_installed'][task_id] = 'done'
        log.get_logger().info("finish do start %s", name)
        deploy = self.obd.deploy_manager.get_deploy_config(name)
        self.obd.set_deploy(deploy)
        self.context['process_installed'][task_id] = 'done'

    def get_reinstall_task_info(self, id, task_id):
        name = self.context['oms_deployment_id'][id]
        task_info = self.context['task_info'][self.context['oms_deployment'][task_id]]
        if task_info is None:
            raise Exception("task {0} not found".format(task_id))
        task_info.status = TaskStatus.RUNNING
        task_info.result = TaskResult.RUNNING
        task_info.info = []
        task_info.finished = ''
        failed = 0

        for c in self.obd.deploy.deploy_config.components:
            step_info = TaskStepInfo(name=f'{c}-{const.DESTROY_PLUGIN}', status=TaskStatus.RUNNING,
                                     result=TaskResult.RUNNING)
            if c in self.obd.namespaces:
                if self.obd.namespaces[c].get_return(const.DESTROY_PLUGIN).value is not None:
                    task_info.status = TaskStatus.RUNNING
                    task_info.current = f'{c}-{const.DESTROY_PLUGIN}'
                    step_info.status = TaskStatus.FINISHED
                    if not self.obd.namespaces[c].get_return(const.DESTROY_PLUGIN):
                        step_info.result = TaskResult.FAILED
                        failed += 1
                    else:
                        step_info.result = TaskResult.SUCCESSFUL
                    task_info.info.append(step_info)
                    task_info.finished += f'{c}-{const.DESTROY_PLUGIN} '

        for component in self.obd.deploy.deploy_config.components:
            if component in self.obd.namespaces:
                for plugin in const.INIT_PLUGINS:
                    task_info.current = f'{component}-{plugin}'
                    step_info = TaskStepInfo(name=f'{component}-{plugin}', status=TaskStatus.RUNNING, result=TaskResult.RUNNING)
                    if self.obd.namespaces[component].get_return(plugin).value is not None:
                        if not self.obd.namespaces[component].get_return(plugin):
                            failed += 1
                            step_info.result = TaskResult.FAILED
                        else:
                            step_info.result = TaskResult.SUCCESSFUL
                    step_info.status = TaskStatus.FINISHED
                    task_info.info.append(step_info)
                    task_info.finished += f'{component}-{plugin} '

        for component in self.obd.deploy.deploy_config.components:
            for plugin in const.START_PLUGINS:
                step_info = TaskStepInfo(name=f'{component}-{plugin}', status=TaskStatus.RUNNING, result=TaskResult.RUNNING)
                task_info.current = f'{component}-{plugin}'
                if component not in self.obd.namespaces:
                    break
                if self.obd.namespaces[component].get_return(plugin).value is not None:
                    if not self.obd.namespaces[component].get_return(plugin):
                        step_info.result = TaskResult.FAILED
                        failed += 1
                    else:
                        step_info.result = TaskResult.SUCCESSFUL
                step_info.status = TaskStatus.FINISHED
                task_info.info.append(step_info)
                task_info.finished += f'{component}-{plugin} '

        if self.obd.deploy.deploy_info.status == DeployStatus.STATUS_RUNNING and self.context['process_installed'][task_id] == 'done':
            self.context['oms_deployment_info'][id]['oms_start_success_time'] = time.time()
            task_info.result = TaskResult.SUCCESSFUL
            task_info.status = TaskStatus.FINISHED

        if failed:
            task_info.result = TaskResult.FAILED
            task_info.status = TaskStatus.FINISHED
        return task_info

    @serial("destroy")
    def destroy(self, id, background_tasks):
        task_manager = task.get_task_manager()
        task_info = task_manager.get_task_info(id, task_type="destroy")
        if task_info is not None and task_info.status != TaskStatus.FINISHED:
            raise Exception("task {0} exists and not finished".format(id))
        task_manager.del_task_info(id, task_type="destroy")
        background_tasks.add_task(self._destroy_cluster, id)
        self.context['oms_deployment']['task_id'] = self.context['oms_deployment']['task_id'] + 1 \
            if self.context['oms_deployment']['task_id'] else 1
        task_status = TaskStatus.RUNNING.value
        task_res = TaskResult.RUNNING.value
        task_message = 'destroy'
        ret = TaskInfo(id=self.context['oms_deployment']['task_id'], status=task_status, result=task_res,
                       total='destroy', message=task_message)
        self.context['task_info'][self.context['oms_deployment'][ret.id]] = ret
        return ret

    @auto_register("destroy")
    def _destroy_cluster(self, id):
        name = self.context['oms_deployment_id'][id]
        if not name:
            raise Exception(f"no such deploy for id: {id}")
        deploy = self.obd.deploy_manager.get_deploy_config(name)
        if not deploy:
            raise Exception("no such deploy for id: {0}".format(id))
        self.obd.set_deploy(deploy)

        repositories = self.obd.load_local_repositories(deploy.deploy_info)
        self.obd.set_repositories(repositories)
        self.obd.set_options(Values({'force_kill': True}))
        self.obd.search_param_plugin_and_apply(repositories, deploy.deploy_config)
        # set namespace return value to none before do destroy
        for component in self.obd.deploy.deploy_config.components:
            if component in self.obd.namespaces:
                self.obd.namespaces[component].set_return(const.DESTROY_PLUGIN, None)

        ret = self.obd._destroy_cluster(deploy, repositories)
        if not ret:
            raise Exception("destroy cluster {0} failed".format(name))
        deploy.update_deploy_status(DeployStatus.STATUS_CONFIGURED)
        self.obd.set_options(Values())

    def get_destroy_task_info(self, id, task_id):
        name = self.context['oms_deployment_id'][id]
        task_info = self.context['task_info'][self.context['oms_deployment'][task_id]]
        if task_info is None:
            raise Exception("task {0} not found".format(task_id))
        task_info.status = TaskStatus.RUNNING
        task_info.result = TaskResult.RUNNING
        task_info.info = []
        task_info.finished = ''

        failed = 0
        for c in self.obd.deploy.deploy_config.components:
            step_info = TaskStepInfo(name=f'{c}-{const.DESTROY_PLUGIN}', status=TaskStatus.RUNNING, result=TaskResult.RUNNING)
            if c in self.obd.namespaces:
                if self.obd.namespaces[c].get_return(const.DESTROY_PLUGIN).value is not None:
                    task_info.status = TaskStatus.RUNNING
                    task_info.current = f'{c}-{const.DESTROY_PLUGIN}'
                    step_info.status = TaskStatus.FINISHED
                    if not self.obd.namespaces[c].get_return(const.DESTROY_PLUGIN):
                        step_info.result = TaskResult.FAILED
                        failed += 1
                    else:
                        step_info.result = TaskResult.SUCCESSFUL
                    task_info.info.append(step_info)
                    task_info.finished += f'{c}-{const.DESTROY_PLUGIN} '
        if self.obd.deploy.deploy_info.status == DeployStatus.STATUS_CONFIGURED:
            task_info.result = TaskResult.SUCCESSFUL
            task_info.status = TaskStatus.FINISHED

        if failed:
            task_info.result = TaskResult.FAILED
            task_info.status = TaskStatus.FINISHED
        return task_info

    def list_oms_deployments(self):
        manager = DeployManager(self.obd.home_path, stdio=self.obd.stdio)
        deploys = []
        obd_deploy_status = ['running', 'stopped', 'upgrading']
        for deploy in manager.get_deploy_configs():
            for oms in [const.OMS, const.OMS_CE]:
                if oms in deploy.deploy_config.components and deploy.deploy_info.status.value in obd_deploy_status:
                    config = deploy.deploy_config.components[oms]
                    global_config = config.get_global_conf()
                    deploys.append(Deployment(
                        name=deploy.name,
                        status=deploy.deploy_info.status.value.upper(),
                        component=oms,
                        version=config.version,
                        image='%s:%s' % (global_config.get('image_name', oms), global_config.get('tag', config.version)),
                    ))
        return deploys

    def get_upgrade_info(self, name):
        deploy = self.obd.deploy_manager.get_deploy_config(name)
        if not deploy:
            raise Exception("no such deploy {0}".format(name))
        self.obd.set_deploy(deploy)
        deploy_info = deploy.deploy_info
        if deploy_info.status not in [DeployStatus.STATUS_RUNNING, DeployStatus.STATUS_STOPPED, DeployStatus.STATUS_UPRADEING]:
            raise Exception("deploy {0} status is {1}, not support upgrade.".format(name, deploy_info.status))
        deploy_config = deploy.deploy_config
        pkgs, repositories, errors = self.obd.search_components_from_mirrors(deploy_config, only_info=True)
        if errors:
            raise Exception("{}".format('\n'.join(errors)))
        self.obd.set_repositories(repositories)
        current_version = None
        usable_images = []
        for component in deploy_config.components.keys():
            for oms in [const.OMS, const.OMS_CE]:
                if oms == component:
                    config = deploy_config.components[component]
                    servers = ','.join([server.ip for server in config.servers])
                    user_config = deploy_config.user
                    current_version = deploy_config.components[component].version
                    usable_images = self.get_oms_images(servers, user_config.username, user_config.password, user_config.port, False)
                    break
        if not usable_images['oms_images']:
            raise Exception("no usable images found.")

        dest_repositories = []
        data = {
            "current_version": current_version,
            "dest_versions":dest_repositories
        }
        for image in usable_images['oms_images']:
            if Version(image['version']) > current_version:
                dest_repositories.append(image)
        return data

    @serial("upgrade_precheck")
    def upgrade_precheck(self, cluster_name, background_tasks, path):
        task_manager = task.get_task_manager()
        if not cluster_name:
            raise Exception(f"no such deploy for cluster_name: {cluster_name}")
        task_info = task_manager.get_task_info(cluster_name, task_type="upgrade_precheck")
        if task_info is not None and task_info.status != TaskStatus.FINISHED:
            raise Exception(f"task {cluster_name} exists and not finished")
        deploy = self.obd.deploy
        if not deploy:
            raise Exception(f"no such deploy: {cluster_name}")
        self.context["oms_upgrade"] = {"upgrade_path": path}
        deploy_config = deploy.deploy_config
        pkgs, repositories, errors = self.obd.search_components_from_mirrors(deploy_config, only_info=True)
        if errors:
            raise Exception("{}".format('\n'.join(errors)))
        repositories.extend(pkgs)
        repositories = self.obd.sort_repository_by_depend(repositories, deploy_config)
        for repository in repositories:
            real_servers = set()
            cluster_config = deploy_config.components[repository.name]
            for server in cluster_config.servers:
                if server.ip in real_servers:
                    raise Exception(
                        "Deploying multiple {} instances on the same server is not supported.'".format(
                            repository.name))
                    return False
                real_servers.add(server.ip)
        self.obd.search_param_plugin_and_apply(repositories, deploy_config)
        repositories = [repository for repository in repositories if repository.name in [const.OMS, const.OMS_CE]]
        self.obd.set_repositories(repositories)

        self._upgrade_precheck(cluster_name, repositories, init_check_status=True)
        info = task_manager.get_task_info(cluster_name, task_type="upgrade_check")
        if info is not None and info.exception is not None:
            raise info.exception
        task_manager.del_task_info(cluster_name, task_type="upgrade_check")
        background_tasks.add_task(self._upgrade_precheck, cluster_name, repositories, init_check_status=False)
        self.context['oms_deployment']['task_id'] = self.context['oms_deployment']['task_id'] + 1 if self.context['oms_deployment'][
            'task_id'] else 1
        task_status = TaskStatus.RUNNING.value
        task_res = TaskResult.RUNNING.value
        task_message = 'upgrade_check'
        ret = TaskInfo(id=self.context['oms_deployment']['task_id'], status=task_status, result=task_res,
                       message=task_message, total='task, machine, ob_version')
        self.context['task_info'][self.context['oms_deployment'][ret.id]] = ret
        return ret

    @auto_register('upgrade_precheck')
    def _upgrade_precheck(self, name, repositories, init_check_status=False):
        if init_check_status:
            self._init_upgrade_precheck(repositories)
        else:
            self._do_upgrade_precheck(repositories)

    def _init_upgrade_precheck(self, repositories):
        repo_kwargs = {repository.name: {"init_check_status": True, 'path': ''} for repository in repositories}
        init_check_status_workflows = self.obd.get_workflows('web_upgrade_check', no_found_act='ignore', repositories=repositories)
        self.obd.run_workflow(init_check_status_workflows, no_found_act='ignore', repositories=repositories, **repo_kwargs)
        for repository in repositories:
            if self.obd.get_namespace(repository.name).get_return('exception'):
                raise self.obd.get_namespace(repository.name).get_return('exception')

    def _do_upgrade_precheck(self, repositories):
        ssh_clients = self.obd.get_clients(self.obd.deploy.deploy_config, repositories)
        log.get_logger().info('start upgrade_check')
        path = self.context['oms_upgrade']['upgrade_path']
        repo_kwargs = {repository.name: {"path": path} for repository in repositories}
        workflows = self.obd.get_workflows('web_upgrade_check', no_found_act='ignore', repositories=repositories)
        if not self.obd.run_workflow(workflows, repositories=repositories, no_found_act='ignore', error_exit=False, **repo_kwargs):
            for repository in repositories:
                if self.obd.get_namespace(repository.name).get_return('exception'):
                    raise self.obd.get_namespace(repository.name).get_return('exception')
        log.get_logger().info('end upgrade_check')

    def get_upgrade_precheck_result(self, cluster_name, task_id):
        precheck_result = PrecheckTaskInfo()
        deploy = self.obd.deploy
        if not deploy:
            deploy = self.obd.deploy_manager.get_deploy_config(cluster_name)
            self.obd.set_deploy(deploy)
        components = deploy.deploy_config.components
        task_info = self.context['task_info'][self.context['oms_deployment'][task_id]]
        check_result = []
        task_info.info = []
        if not task_info:
            raise Exception(f"no such task_info for task_id: {task_id}")

        all_passed = False
        for component in components:
            namespace_union = {}
            namespace = self.obd.get_namespace(component)
            if namespace:
                variables = namespace.variables
                if 'start_check_status' in variables.keys():
                    namespace_union = util.recursive_update_dict(namespace_union, variables.get('start_check_status'))
            if namespace_union:
                for server, result in namespace_union.items():
                    if result is None:
                        log.get_logger().warn("precheck for server: {} is None".format(server.ip))
                        continue
                    all_passed = self.parse_precheck_result(component, check_result, task_info, server, result)
                    precheck_result.precheck_result = check_result
                    precheck_result.task_info = task_info
        status_flag = [i.status for i in task_info.info]
        log.get_logger().info('task status: %s' % status_flag)
        if TaskResult.RUNNING not in status_flag:
            task_info.status = TaskStatus.FINISHED
            task_info.result = TaskResult.SUCCESSFUL if all_passed else TaskResult.FAILED
        return precheck_result


    @serial("upgrade")
    def upgrade_oms(self, cluster_name, version, image_name, upgrade_mode, background_tasks):
        default_oms_files_path = None
        if upgrade_mode == 'online':
            default_oms_files_path = self.context['oms_upgrade']['upgrade_path']
            if not default_oms_files_path:
                raise Exception("upgrade_path is required for online upgrade")
        task_manager = task.get_task_manager()
        task_info = task_manager.get_task_info(cluster_name, task_type="oms_upgrade")
        if task_info is not None and task_info.status != TaskStatus.FINISHED:
            raise Exception(f"task {cluster_name} exists and not finished")
        task_manager.del_task_info(cluster_name, task_type="upgrade")
        if Version('4.2.11') > Version(version):
            raise Exception("version must be greater than 4.2.11")
        if const.OMS_CE not in image_name:
            image_name = image_name.replace(const.OMS, const.OMS_CE)
        background_tasks.add_task(self._upgrade, cluster_name, version, image_name, upgrade_mode, default_oms_files_path)
        self.context['oms_deployment']['task_id'] = self.context['oms_deployment']['task_id'] + 1 if self.context['oms_deployment']['task_id'] else 1
        task_status = TaskStatus.RUNNING.value
        task_res = TaskResult.RUNNING.value
        task_message = 'upgrade'
        ret = TaskInfo(id=self.context['oms_deployment']['task_id'], status=task_status, result=task_res, total='upgrade', message=task_message)
        self.context['task_info'][self.context['oms_deployment'][ret.id]] = ret
        return ret

    @auto_register('upgrade')
    def _upgrade(self, cluster_name, version, image_name, upgrade_mode, default_oms_files_path):
        self.context['upgrade']['succeed'] = None
        log.get_logger().info("clean io buffer before start install")
        self.buffer.clear()
        log.get_logger().info("clean namespace for init")
        for c in self.obd.deploy.deploy_config.components:
            for plugin in const.INIT_PLUGINS:
                if c in self.obd.namespaces:
                    self.obd.namespaces[c].set_return(plugin, None)
        log.get_logger().info("clean namespace for start")
        for component in self.obd.deploy.deploy_config.components:
            for plugin in const.START_PLUGINS:
                if component in self.obd.namespaces:
                    self.obd.namespaces[component].set_return(plugin, None)

        deploy = self.obd.deploy
        if not deploy:
            raise Exception(f"no such deploy: {cluster_name}")

        self.obd.set_options(Values({'component': const.OMS_CE, "image_name": image_name, "tag": version, "version": None, "disable_oms_backup": True}))
        if not self.obd.upgrade_cluster(cluster_name, upgrade_mode, comp_kwargs={"default_oms_files_path": default_oms_files_path}, web=True):
            self.context['upgrade']['succeed'] = False
            return False
        self.context['upgrade']['succeed'] = True
        return True

    def get_oms_upgrade_task(self, task_id):
        task_info = self.context['task_info'][self.context['oms_deployment'][task_id]]
        if task_info is None:
            raise Exception("task {0} not found".format(task_id))
        task_info.status = TaskStatus.RUNNING
        task_info.result = TaskResult.RUNNING
        task_info.info = []
        task_info.finished = ''

        if self.context['upgrade']['succeed'] is False:
            task_info.result = TaskResult.FAILED
            task_info.status = TaskStatus.FINISHED
        if self.context['upgrade']['succeed'] is True:
            task_info.result = TaskResult.SUCCESSFUL
            task_info.status = TaskStatus.FINISHED
        return task_info

    def takeover_for_scale_out(self, name, host, container_name, user, password, port):
        return self._takeover_oms(name, host, container_name, user, password, port, for_scale_out=True)

    def takeover_oms(self, cluster_name, host, container_name, user, password, port):
        return self._takeover_oms(cluster_name, host, container_name, user, password, port, for_scale_out=False)

    def _takeover_oms(self, name, host, container_name, user, password, port, for_scale_out):
        def failure(code):
            if for_scale_out:
                return dict(success=False, error=code)
            messages = {
                'NAME_EXISTS': 'Deployment name already exists. Select the existing OBD deployment or use a new name.',
                'ALREADY_MANAGED': 'This OMS cluster is already managed. Select the existing OBD deployment.',
                'INVALID_INPUT': 'Check the deployment name and connection settings.',
                'DISCOVERY_FAILED': 'Check the OMS container, SSH access and MetaDB configuration.',
            }
            return dict(success=False, nodes='', error=messages.get(code, 'Failed to take over OMS.'))

        # Discover in an isolated context. Only update the upgrade wizard after publication.
        if not (re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,30}[A-Za-z0-9]', name)
                and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', container_name)
                and (not for_scale_out or re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]{0,31}', user))
                and 1 <= port <= 65535):
            return failure('INVALID_INPUT')
        try:
            if for_scale_out:
                host = str(ipaddress.IPv4Address(host))
        except ValueError:
            return failure('INVALID_INPUT')

        obd = self._new_precheck_obd()
        manager = obd.deploy_manager
        destination = os.path.join(manager.path, name)
        if os.path.lexists(destination):
            return failure('NAME_EXISTS')
        try:
            ssh_info = dict(host=host, username=user, port=port,
                            password=RSAHandler().decrypt_private_key(password) if password else None)
            ssh_info['password'] = ssh_info['password'] or None
            repository = obd.repository_manager.get_repository_allow_shadow(const.OMS_CE, '1.0.0')
            obd.set_repositories([repository])
            workflows = obd.get_workflows('get_takeover_config')
            success = obd.run_workflow(workflows, **{repository.name: dict(
                ssh_info=ssh_info, container_name=container_name, for_scale_out=for_scale_out)})
            result = obd.get_namespace(repository.name).get_return('get_takeover_config')
            if not success or (for_scale_out and not result.get_return('scale_out_validated')):
                code = result.get_return('error_code') if for_scale_out else None
                return failure(code or 'DISCOVERY_FAILED')
            config = result.get_return('cluster_config')
            component = config[const.OMS_CE]
            # Serialize the identity check and publication across Web workers, including
            # two requests using different names for the same running containers.
            with open(os.path.join(obd.home_path, '.oms-takeover.lock'), 'a') as guard:
                fcntl.flock(guard, fcntl.LOCK_EX)
                with self._get_precheck_deployment_lock(name):
                    if os.path.lexists(destination):
                        return failure('NAME_EXISTS')
                    if self._oms_already_managed(obd, component):
                        return failure('ALREADY_MANAGED')
                    repositories = self._publish_oms_takeover(obd, name, destination, config)
            if not for_scale_out:
                self.obd.set_deploy(Deploy(destination, config_parser_manager=manager.config_parser_manager,
                                           stdio=self.obd.stdio))
                self.obd.set_repositories(repositories)
                return dict(success=True, nodes=result.get_return('servers'), version=component['tag'], error='')
            return dict(success=True, name=name, version=component['tag'])
        except Exception as exc:
            # Remote command output and configuration can contain SSH or MetaDB secrets.
            log.get_logger().error('OMS takeover failed for %s (%s)', name, type(exc).__name__)
            return failure('TAKEOVER_FAILED')
        finally:
            self._close_precheck_clients({'task_obd': obd})

    @staticmethod
    def _oms_already_managed(obd, component):
        def metadata_identity(conf):
            # Different OceanBase tenants may share both the listener and the RM database name.
            tenant = str(conf.get('oms_meta_user', '')).partition('@')[2].split('#')[0]
            return (str(conf.get('oms_meta_host')).lower(), str(conf.get('oms_meta_port')),
                    conf.get('drc_rm_db'), tenant.lower())

        incoming = component['global']
        hosts = set(component['servers'])
        for existing in DeployManager(obd.home_path, stdio=obd.stdio).get_deploy_configs():
            if existing.deploy_info.status == DeployStatus.STATUS_DESTROYED:
                continue
            for key in (const.OMS, const.OMS_CE):
                cluster = existing.deploy_config.components.get(key)
                if not cluster:
                    continue
                conf = cluster.get_global_conf_with_default()
                if metadata_identity(conf) == metadata_identity(incoming):
                    return True
                for server in cluster.servers:
                    if server.ip in hosts and cluster.get_server_conf_with_default(server).get(
                            'container_name', 'oms') == incoming['container_name']:
                        return True
        return False

    @staticmethod
    def _publish_oms_takeover(obd, name, destination, config):
        manager = obd.deploy_manager
        # Stage outside cluster/ so deployment listing and task recovery cannot see it.
        with tempfile.TemporaryDirectory(dir=obd.home_path, prefix='.oms-takeover-') as stage:
            directory = os.path.join(stage, name)
            os.mkdir(directory, 0o700)
            path = Deploy.get_deploy_yaml_path(directory)
            with open(path, 'x', encoding='utf-8', opener=lambda p, flags: os.open(p, flags, 0o600)) as out:
                out.write(YamlLoader().dumps(config))
            deploy = Deploy(directory, config_parser_manager=manager.config_parser_manager, stdio=obd.stdio)
            obd.set_deploy(deploy)
            repositories, _ = obd.search_components_from_mirrors_and_install(deploy.deploy_config, raise_exception=False)
            if len(repositories) != 1 or repositories[0].name != const.OMS_CE or not repositories[0].hash:
                raise OmsScaleOutError('Cannot resolve the running OMS image.')
            repository = repositories[0]
            deploy.use_model(repository.name, repository, False)
            deploy.deploy_info.components[repository.name]['md5'] = repository.md5
            deploy.deploy_info.status = DeployStatus.STATUS_RUNNING
            deploy.deploy_config.set_dumpable()
            if not deploy.deploy_config.dump() or not deploy.dump_deploy_info():
                raise OmsScaleOutError('Cannot persist OMS deployment.')
            obd.lock_manager.deploy_ex_lock(name)
            if os.path.lexists(destination):
                raise OmsScaleOutError('Deployment already exists.')
            os.rename(directory, destination)
            return repositories

    def display(self):
        workflows = self.obd.get_workflows('display')
        if not self.obd.run_workflow(workflows, repositories=self.obd.repositories):
            raise Exception('display failed')
        else:
            url = self.obd.get_namespace(const.OMS_CE).get_return('display').get_return('url') or ''
            return url

    def meta_info_backup(self, backup_path, pre_check):
        data = {"error": '', 'success': False}
        is_symlink = os.path.islink(backup_path)
        if not is_symlink and os.path.isdir(backup_path):
            try:
                ignored_entries = {'lost+found', '.DS_Store'}
                if any(entry not in ignored_entries for entry in os.listdir(backup_path)):
                    data['error'] = 'backup_path is exist and not empty'
                    return data
            except OSError as e:
                data['error'] = str(e)
                return data

        try:
            os.makedirs(backup_path, exist_ok=True)
        except OSError as e:
            data['error'] = str(e)
            return data
        try:
            free_space = shutil.disk_usage(backup_path).free
        except OSError as e:
            data['error'] = str(e)
            return data
        if free_space < 2 << 30:
            data['error'] = 'backup_path is not enough space. (need: 2G)'
            return data
        else:
            try:
                if is_symlink:
                    os.unlink(backup_path)
                else:
                    shutil.rmtree(backup_path)
            except OSError as e:
                # The former rm -rf probe ignored cleanup failures. Keep that
                # behavior for mount points and protected filesystem entries.
                log.get_logger().warning(
                    'Failed to clean OMS backup path %s after precheck: %s',
                    backup_path, e)

        if pre_check:
            data['success'] = True
            return data
        workflows = self.obd.get_workflows('meta_backup')
        if not self.obd.run_workflow(workflows, **{const.OMS_CE: {"backup_path": backup_path}}):
            data['error'] = 'backup failed. See the obd log for details..'
            return data
        else:
            data['success'] = True
            return data
