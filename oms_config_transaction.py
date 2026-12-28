"""Crash-consistent publication of an OMS topology and its operation receipt."""
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import tempfile


JOURNAL = '.oms-topology-commit'
FILES = ('inner_config.yaml', 'config.yaml', 'oms_scale_out.yaml')


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_bytes(path):
    try:
        with open(path, 'rb') as source:
            return source.read()
    except FileNotFoundError:
        return None


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def atomic_write(path, data):
    fd, temp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.oms-tmp-')
    try:
        with os.fdopen(fd, 'wb') as dest:
            dest.write(data)
            dest.flush()
            os.fsync(dest.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _apply(directory, manifest):
    if set(manifest) != set(FILES):
        raise ValueError('Incomplete OMS topology journal')
    pending = []
    for name in FILES:
        entry = manifest[name]
        path = os.path.join(directory, name)
        current = digest(read_bytes(path))
        data = base64.b64decode(entry['data'], validate=True)
        if digest(data) != entry['after'] or current not in (entry['before'], entry['after']):
            raise ValueError('OMS topology journal disagrees with %s. Keep the deployment for reconciliation.' % name)
        if current != entry['after']:
            pending.append((path, data))
    for path, data in pending:
        atomic_write(path, data)
    sync_directory(directory)
    os.unlink(os.path.join(directory, JOURNAL))
    sync_directory(directory)


@contextmanager
def consistent_snapshot(directory, write=False):
    """Hold a lock across both config reads. The first reader after a crash finishes the decision."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        path = os.path.join(directory, JOURNAL)
        if os.path.exists(path):
            if not write:
                fcntl.flock(fd, fcntl.LOCK_EX)
            raw = read_bytes(path)
            if raw is not None:
                _apply(directory, json.loads(raw))
        yield
    finally:
        os.close(fd)


def publish(directory, files, expected):
    with consistent_snapshot(directory, write=True):
        manifest = {}
        for name in FILES:
            before = digest(read_bytes(os.path.join(directory, name)))
            if before != expected[name]:
                raise ValueError('Deployment changed while preparing OMS commit: %s' % name)
            data = files[name]
            manifest[name] = dict(before=before, after=digest(data), data=base64.b64encode(data).decode('ascii'))
        atomic_write(os.path.join(directory, JOURNAL), json.dumps(manifest).encode('utf-8'))
        sync_directory(directory)
        _apply(directory, manifest)
