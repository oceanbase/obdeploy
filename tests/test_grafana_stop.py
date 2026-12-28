import importlib.util
import os
import select
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not Path('/proc/self/stat').is_file(), reason='requires Linux procfs')


def load_plugin(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GRAFANA_STOP = load_plugin('grafana_stop_pre', 'plugins/grafana/7.5.17/stop_pre.py')
GENERAL_STOP = load_plugin('general_stop', 'plugins/general/0.1/stop.py')


class LocalClient:
    def execute_command(self, command, timeout):
        assert timeout >= 15
        result = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=timeout)
        return CommandResult(result)


class CommandResult:
    def __init__(self, result):
        self.code = result.returncode
        self.stderr = result.stderr

    def __bool__(self):
        return self.code == 0


def is_running(pid):
    stat_file = Path('/proc') / str(pid) / 'stat'
    try:
        return stat_file.read_text().rsplit(') ', 1)[1].split()[0] != 'Z'
    except FileNotFoundError:
        return False


@pytest.fixture
def start_grafana():
    processes = []

    def start(path, mode):
        pidfile = path / 'run/grafana.pid'
        pidfile.parent.mkdir(parents=True)
        script = r'''
import os, signal, subprocess, sys
from pathlib import Path

mode = sys.argv[1]
marker = Path(sys.argv[2])
child_code = ''' + repr('''
import os, signal, subprocess
p = subprocess.Popen(['sleep', '60'])
def shutdown(*args):
    p.terminate()
    p.wait()
    raise SystemExit
signal.signal(signal.SIGTERM, shutdown)
print(os.getpid(), p.pid, flush=True)
signal.pause()
''') + r'''

def start_child():
    return subprocess.Popen([sys.executable, '-c', child_code], stdout=subprocess.PIPE, text=True)

def shutdown(*args):
    if mode == 'late':
        late_child = start_child()
        marker.write_text(late_child.stdout.readline())
    elif mode == 'graceful':
        child.terminate()
        child.wait()
        marker.touch()
    raise SystemExit

if mode == 'ignore':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
elif mode in ('graceful', 'late'):
    signal.signal(signal.SIGTERM, shutdown)

if mode not in ('standalone', 'late'):
    child = start_child()
    print(child.stdout.readline().strip(), flush=True)
else:
    print(os.getpid(), flush=True)
signal.pause()
'''
        marker = path / 'shutdown'
        process = subprocess.Popen(
            [sys.executable, '-c', script, mode, str(marker), '--pidfile=%s' % pidfile],
            stdout=subprocess.PIPE, text=True, start_new_session=mode == 'late',
        )
        pids = [process.pid]
        processes.append((process, pids, marker, mode))
        assert select.select([process.stdout], [], [], 5)[0], 'test process did not become ready'
        child_pids = [int(pid) for pid in process.stdout.readline().split()]
        assert child_pids
        if mode not in ('standalone', 'late'):
            pids.extend(child_pids)
        pidfile.write_text(str(process.pid))
        return pidfile, pids

    yield start

    for process, pids, marker, mode in reversed(processes):
        if mode == 'late' and marker.exists():
            pids.extend(map(int, marker.read_text().split()))
        for pid in reversed(pids):
            if is_running(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        process.wait(timeout=5)
        process.stdout.close()


@pytest.mark.parametrize('mode', ['orphan', 'ignore', 'graceful', 'standalone', 'late'])
def test_stop_cleans_up_only_the_selected_grafana_instance(tmp_path, start_grafana, mode):
    home = tmp_path / 'selected grafana'
    pidfile, pids = start_grafana(home, mode)
    other_pidfile, other_pids = start_grafana(tmp_path / 'other-grafana', 'orphan')

    assert GRAFANA_STOP.stop_grafana(LocalClient(), str(home))
    if mode == 'graceful':
        assert (home / 'shutdown').exists()
    if mode == 'late':
        pids = pids + [int(pid) for pid in (home / 'shutdown').read_text().split()]
    assert not any(is_running(pid) for pid in pids)
    assert not pidfile.exists()
    assert all(is_running(pid) for pid in other_pids)
    assert other_pidfile.exists()
    assert GRAFANA_STOP.stop_grafana(LocalClient(), str(home))


def test_stale_pid_file_does_not_stop_another_instance(tmp_path, start_grafana):
    home = tmp_path / 'selected'
    stale_pidfile = home / 'run/grafana.pid'
    stale_pidfile.parent.mkdir(parents=True)
    _, pids = start_grafana(tmp_path / 'other', 'standalone')
    stale_pidfile.write_text(str(pids[0]))

    assert GRAFANA_STOP.stop_grafana(LocalClient(), str(home))
    assert is_running(pids[0])
    assert not stale_pidfile.exists()


def test_grafana_stop_failure_reaches_the_general_workflow(tmp_path):
    pidfile = tmp_path / 'run/grafana.pid'
    pidfile.parent.mkdir()
    pidfile.write_text('invalid PID')
    variables = {}
    cluster_config = SimpleNamespace(name='grafana', servers=['node'])
    cluster_config.get_server_conf = lambda server: {'home_path': str(tmp_path)}
    context = SimpleNamespace(
        clients={'node': LocalClient()}, cluster_config=cluster_config, stdio=Mock(),
        get_variable=lambda name, default=None: variables.get(name, default),
        set_variable=variables.__setitem__,
        return_true=Mock(return_value=True), return_false=Mock(return_value=False),
    )

    assert GRAFANA_STOP.stop_pre(context)
    assert GENERAL_STOP.stop(context) is False
    assert 'Invalid Grafana PID' in context.stdio.error.call_args.args[0]
    assert pidfile.exists()
