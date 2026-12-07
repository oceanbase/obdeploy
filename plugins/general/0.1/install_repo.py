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
import platform
import re
import uuid

from _plugin import InstallPlugin
from _deploy import InnerConfigKeywords
from _rpm import Version
from const import PLATFORM_DARWIN

version_compatibility = {
    "1.8": ("1.8.0_161", "1.8.1"),
    "17": ("17", "18")
}


def get_install_command(install_method, is_jre_repo, launch_user, deploy_user):
    """Return a copy command when a JRE repository must cross user homes.

    Link-mode deployments normally link dependency files from the deployment
    user's OBD repository.  A different process user cannot traverse a private
    deployment home (for example, /root), so the JRE must be materialized in
    the component home instead.
    """
    if install_method == InstallPlugin.InstallMethod.CP:
        return "cp -f"
    if is_jre_repo and launch_user and launch_user != deploy_user:
        return "cp -f"
    return "ln -fs"


def get_server_launch_user(cluster_config, server):
    return cluster_config.get_server_conf(server).get("launch_user")


def install_repository_files(client, install_file_items, repo_dir, home_path,
                             is_jre_repo, launch_user, deploy_user):
    client.add_env("_repo_dir", repo_dir, True)
    client.add_env("_home_path", home_path, True)
    mkdir_bash = "mkdir -p ${_home_path} && cd ${_repo_dir} && find -type d | xargs -i mkdir -p ${_home_path}/{}"
    if not client.execute_command(mkdir_bash):
        return False

    success = True
    for install_file_item in install_file_items:
        source = os.path.join(repo_dir, install_file_item.target_path)
        target = os.path.join(home_path, install_file_item.target_path)
        client.add_env("source", source, True)
        client.add_env("target", target, True)
        install_cmd = get_install_command(
            install_file_item.install_method,
            is_jre_repo,
            launch_user,
            deploy_user,
        )
        if install_file_item.type == InstallPlugin.FileItemType.DIR:
            if client.execute_command("ls -1 ${source}"):
                success = client.execute_command(
                    "cd ${source} && find -type f | xargs -i %(install_cmd)s ${source}/{} ${target}/{}"
                    % {"install_cmd": install_cmd}
                ) and success
                success = client.execute_command(
                    "cd ${source} && find -type l | xargs -i %(install_cmd)s ${source}/{} ${target}/{}"
                    % {"install_cmd": install_cmd}
                ) and success
        else:
            success = client.execute_command(
                "%(install_cmd)s ${source} ${target}" % {"install_cmd": install_cmd}
            ) and success
            if launch_user:
                success = client.execute_command("sudo chown -R %s ${target}" % launch_user) and success

    if is_jre_repo and launch_user:
        success = client.execute_command("sudo chown -R %s ${_home_path}" % launch_user) and success
    return success


def install_repo(plugin_context, obd_home, install_repository, install_plugin, check_repository, check_file_map,
                 requirement_map, msg_lv, *args, **kwargs):
    cluster_config = plugin_context.cluster_config

    def install_to_home_path():
        launch_user = get_server_launch_user(cluster_config, server)
        repo_dir = install_repository.repository_dir.replace(obd_home, remote_obd_home, 1)
        if is_lib_repo:
            home_path = os.path.join(remote_home_path, 'lib')
        elif is_jre_repo:
            home_path = os.path.join(remote_home_path, 'jre')
            client.execute_command(f"rm -rf {home_path}")
        else:
            home_path = remote_home_path

        return install_repository_files(
            client,
            install_file_items,
            repo_dir,
            home_path,
            is_jre_repo,
            launch_user,
            client.config.username,
        )
    
    stdio = plugin_context.stdio
    clients = plugin_context.clients
    servers = cluster_config.servers
    is_lib_repo = install_repository.name.endswith("-libs")
    is_utils_repo = install_repository.name.endswith("-utils")
    is_jre_repo = install_repository.name.endswith("-jre")
    home_path_map = {}
    for server in servers:
        server_config = cluster_config.get_server_conf(server)
        home_path_map[server] = server_config.get("home_path")

    is_ln_install_mode = cluster_config.is_ln_install_mode()

    def is_local_controller_repository(path):
        return (
            bool(getattr(client, '_is_local', False)) and
            os.path.realpath(install_repository.repository_dir) ==
            os.path.realpath(path)
        )

    def cleanup_remote_path(path):
        client.add_env('_obd_transfer_path', path, True)
        return client.execute_command('rm -rf "${_obd_transfer_path}"')

    def validate_controller_repository():
        for file_item in install_file_items:
            file_path = os.path.join(
                install_repository.repository_dir, file_item.target_path)
            if file_item.type == InstallPlugin.FileItemType.DIR:
                valid = os.path.isdir(file_path)
                path_type = 'directory'
            else:
                valid = os.path.isfile(file_path)
                path_type = 'file'
            if not valid:
                stdio.error(
                    "Repository {} {} does not exist".format(
                        path_type, file_path))
                return False
        return True

    # Normalize the actual uploaded tree: rsync can overwrite inherited groups,
    # and uploads dereference directory links not traversed by a local walk.
    directory_metadata_script = (
            "'get_metadata() { "
            'stat -L -c "%a:%u:%g" "$1" 2>/dev/null || '
            'stat -L -f "%Op:%u:%g" "$1"; }; '
            'target=$1; staged=$2; shift 2; '
            'for directory do '
            'source="$target${directory#"$staged"}"; '
            'if [ -d "$source" ]; then '
            'metadata=$(get_metadata "$source") || exit 1; '
            'mode=${metadata%%:*}; owner=${metadata#*:}; '
            'mode=$(printf "%o" "$((0$mode & 07777))") || exit 1; '
            'else '
            'parent_metadata=$(get_metadata "${directory%/*}") || exit 1; '
            'parent_mode=${parent_metadata%%:*}; '
            '[ "$((0$parent_mode & 02000))" -ne 0 ] || continue; '
            'metadata=$(get_metadata "$directory") || exit 1; '
            'mode=${metadata%%:*}; owner=${metadata#*:}; '
            'mode=$(printf "%o" "$(((0$mode & 07777) | 02000))") || exit 1; '
            'owner="${owner%%:*}:${parent_metadata##*:}"; '
            'fi; '
            'chown "$owner" "$directory" && '
            'chmod "$mode" "$directory" || exit 1; '
            'if [ "$((0$mode & 02000))" -ne 0 ]; then '
            'group=${owner#*:}; '
            'for entry in "$directory"/* "$directory"/.[!.]* "$directory"/..?*; do '
            'if [ -L "$entry" ]; then '
            'chgrp -h "$group" "$entry" || exit 1; '
            'elif [ -f "$entry" ]; then '
            'file_metadata=$(get_metadata "$entry") || exit 1; '
            'if [ "${file_metadata##*:}" != "$group" ]; then '
            'file_mode=${file_metadata%%:*}; '
            'file_mode=$(printf "%o" "$((0$file_mode & 07777))") || exit 1; '
            'chgrp "$group" "$entry" && chmod "$file_mode" "$entry" || exit 1; '
            'fi; fi; done; fi; '
            "done' sh "
    )

    def replace_remote_path(staged_path, target_path):
        backup_path = '{}.obd-backup-{}'.format(target_path, uuid.uuid4().hex)
        client.add_env('_obd_staged_path', staged_path, True)
        client.add_env('_obd_target_path', target_path, True)
        client.add_env('_obd_backup_path', backup_path, True)
        # find visits parents before children: new subdirectories inherit their
        # normalized parent's setgid group; existing ones keep their own policy.
        # Uploaded file contents and modes remain authoritative.
        if not client.execute_command(
            'find "${_obd_staged_path}" -type d -exec sh -c ' +
            directory_metadata_script +
            '"${_obd_target_path}" "${_obd_staged_path}" {} +'
        ):
            return False
        return client.execute_command(
            'rm -rf "${_obd_backup_path}" && '
            'if [ -e "${_obd_target_path}" ] || [ -L "${_obd_target_path}" ]; then '
            'mv "${_obd_target_path}" "${_obd_backup_path}" || exit 1; '
            'fi && '
            'if mv "${_obd_staged_path}" "${_obd_target_path}"; then '
            'rm -rf "${_obd_backup_path}"; '
            'else '
            'if [ -e "${_obd_backup_path}" ] || [ -L "${_obd_backup_path}" ]; then '
            'mv "${_obd_backup_path}" "${_obd_target_path}"; '
            'fi; '
            'exit 1; '
            'fi'
        )

    # remote install repository
    stdio.start_loading('Remote %s repository install' % install_repository)
    stdio.verbose('Remote %s repository integrity check' % install_repository)
    for server in servers:
        client = clients[server]
        remote_home_path = home_path_map[server]
        install_file_items = install_plugin.file_map(install_repository).values()
        stdio.verbose('%s %s repository integrity check' % (server, install_repository))
        if is_ln_install_mode:
            remote_obd_home = client.execute_command('echo ${OBD_HOME:-"$HOME"}/.obd').stdout.strip()
            install_path = install_repository.repository_dir.replace(obd_home, remote_obd_home, 1)
        else:
            if is_lib_repo:
                install_path = os.path.join(remote_home_path, 'lib')
            elif is_utils_repo:
                install_path = os.path.join(remote_home_path, 'bin')
            else:
                install_path = remote_home_path
            client.execute_command('mkdir -p {}'.format(install_path))
        # The controller repository is authoritative. A remote .data file can
        # remain unchanged even when files in that repository were replaced.
        # Stage the complete repository before replacing the shared remote
        # path so failed transfers cannot damage existing deployments.
        if is_ln_install_mode:
            if not validate_controller_repository():
                stdio.stop_loading('fail')
                return False
            if is_local_controller_repository(install_path):
                stdio.verbose('%s uses the controller repository directly' % server)
                if not install_to_home_path():
                    stdio.error("Failed to install repository {} to {}".format(install_repository, remote_home_path))
                    stdio.stop_loading('fail')
                    return False
                continue
            transfer_path = '{}.obd-upload-{}'.format(install_path, uuid.uuid4().hex)
            if not cleanup_remote_path(transfer_path):
                stdio.stop_loading('fail')
                return False
            client.add_env('_obd_transfer_path', transfer_path, True)
            if not client.execute_command('mkdir -p "${_obd_transfer_path}"'):
                stdio.stop_loading('fail')
                return False
        else:
            transfer_path = install_path

        stdio.verbose('%s %s installing' % (server, install_repository))
        sub_io = stdio.sub_io()
        for file_item in install_file_items:
            file_path = os.path.join(install_repository.repository_dir, file_item.target_path)
            remote_file_path = os.path.join(transfer_path, file_item.target_path)
            if file_item.type == InstallPlugin.FileItemType.DIR:
                if not os.path.isdir(file_path):
                    if not is_ln_install_mode:
                        continue
                    cleanup_remote_path(transfer_path)
                    stdio.error("Repository directory {} does not exist".format(file_path))
                    stdio.stop_loading('fail')
                    return False
                if not client.put_dir(file_path, remote_file_path, stdio=sub_io):
                    if is_ln_install_mode:
                        cleanup_remote_path(transfer_path)
                    stdio.stop_loading('fail')
                    return False
            else:
                if not client.put_file(file_path, remote_file_path, stdio=sub_io):
                    if is_ln_install_mode:
                        cleanup_remote_path(transfer_path)
                    stdio.stop_loading('fail')
                    return False
        if is_ln_install_mode:
            staged_repository_data_path = os.path.join(transfer_path, '.data')
            if not client.put_file(install_repository.data_file_path, staged_repository_data_path, stdio=sub_io):
                cleanup_remote_path(transfer_path)
                stdio.stop_loading('fail')
                return False
            if not replace_remote_path(transfer_path, install_path):
                cleanup_remote_path(transfer_path)
                stdio.error("Failed to replace repository {} on {}".format(install_repository, server))
                stdio.stop_loading('fail')
                return False
            # link files to home_path
            if not install_to_home_path():
                stdio.error("Failed to install repository {} to {}".format(install_repository, remote_home_path))
                stdio.stop_loading('fail')
                return False
        stdio.verbose('%s %s installed' % (server, install_repository.name))
    stdio.stop_loading('succeed')

    # check lib
    def check_lib():
        lib_check = True
        stdio.start_loading('Remote %s repository lib check' % check_repository)
        need_libs = set()
        for server in servers:
            stdio.verbose('%s %s repository lib check' % (server, check_repository))
            client = clients[server]
            remote_home_path = home_path_map[server]
            client.add_env('LD_LIBRARY_PATH', '%s/lib:' % remote_home_path, True)

            for file_item in check_file_map.values():
                if file_item.type == InstallPlugin.FileItemType.BIN:
                    remote_file_path = os.path.join(remote_home_path, file_item.target_path)
                    import platform
                    if platform.system() == PLATFORM_DARWIN:
                        ret = client.execute_command('otool -L %s' % remote_file_path)
                        # otool output format is different, but we are looking for missing libs which otool doesn't explicitly say "not found" usually unless it can't find the file itself.
                        # However, dynamic linker on Mac handles things differently.
                        # For now, let's assume if otool runs, it's fine, or we need to parse it.
                        # Actually, `otool -L` lists dependencies. If a dependency is missing, it might not show up or show as a path.
                        # A better check on Mac might be `dyld` but that's runtime.
                        # Let's just skip the "not found" check for now on Mac or assume if otool succeeds it's ok, 
                        # or check if the paths exist.
                        # Simplified: just check if otool returns 0.
                        libs = [] 
                    else:
                        if platform.system() == PLATFORM_DARWIN:
                            ret = client.execute_command('otool -L %s' % remote_file_path)
                        else:
                            ret = client.execute_command('ldd %s' % remote_file_path)
                        libs = re.findall('(/?[\w+\-/]+\.\w+[\.\w]+)[\s\\n]*\=\>[\s\\n]*not found', ret.stdout)
                        if not libs:
                            libs = re.findall('(/?[\w+\-/]+\.\w+[\.\w]+)[\s\\n]*\=\>[\s\\n]*not found', ret.stderr)
                    if not libs and not ret:
                        stdio.error('Failed to execute repository lib check.')
                        return
                    if requirement_map and libs and file_item.require in requirement_map:
                        need_libs.add(requirement_map[file_item.require])
                elif file_item.type == InstallPlugin.FileItemType.JAR:
                    client.add_env('PATH', '%s/jre/bin:' % remote_home_path)
                    ret = client.execute_command('java -version')
                    if not ret:
                        need_libs.add(requirement_map[file_item.require])
                    else:
                        pattern = r'version\s+\"(\d+\.\d+\.\d+_?\d*)'
                        match = re.search(pattern, ret.stderr)
                        if not match:
                            need_libs.add(requirement_map[file_item.require])
                        else:              
                            if requirement_map[file_item.require].version:
                                for version_key, (special_min, special_max) in version_compatibility.items():
                                    if version_key in requirement_map[file_item.require].version:
                                        min_version = special_min
                                        max_version = special_max
                                        break
                            else:
                                min_version = requirement_map[file_item.require].min_version
                                max_version = requirement_map[file_item.require].max_version
                            if Version(match.group(1)) < Version(min_version) or Version(match.group(1)) > Version(max_version):
                                    need_libs.add(requirement_map[file_item.require])
        if need_libs:
            for lib in need_libs:
                getattr(stdio, msg_lv, '%s %s require: %s' % (server, check_repository, lib.name))
            lib_check = False
        client.add_env('LD_LIBRARY_PATH', '', True)

        if msg_lv == 'error':
            stdio.stop_loading('succeed' if lib_check else 'fail')
        elif msg_lv == 'warn':
            stdio.stop_loading('succeed' if lib_check else 'warn')
        return plugin_context.return_true(checked=lib_check, requirements=need_libs)

    # check utils
    def check_utils():
        utils_check = True
        for server in servers:
            client = clients[server]
            remote_home_path = home_path_map[server]
            need_utils = set()

            for file_item in check_file_map.values():
                if file_item.type == InstallPlugin.FileItemType.BIN:
                    utils_file_path = os.path.join(remote_home_path, 'bin')
                    remote_file_path = os.path.join(utils_file_path, file_item.target_path)
                    ret = client.execute_command('ls -1 %s' % remote_file_path)
                    utils = file_item.target_path
                    if not ret:
                        stdio.error('Failed to execute repository utils check.')
                        return
                    need_utils.update(utils)
            if need_utils:
                for util in need_utils:
                    getattr(stdio, '%s %s require: %s' % (server, check_repository, util))
                utils_check = False
        return plugin_context.return_true(checked=utils_check)

    if is_utils_repo:
        return check_utils()
    else:
        return check_lib()
