"""Exercise real RPM header decoding without creating multi-gigabyte payloads."""
import pickle
import os
from pathlib import Path
import struct
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import rpmfile

from _mirror import LocalMirrorRepository
from _rpm import Package, Version, _extract_uint64


def rpm_header(entries):
    indexes, store = [], b''
    for tag, kind, count, value in entries:
        alignment = {4: 4, 5: 8}.get(kind, 1)
        store += b'\0' * (-len(store) % alignment)
        indexes.append(struct.pack('!IIII', tag, kind, len(store), count))
        store += value
    return (b'\x8e\xad\xe8\x01' + b'\0' * 4 +
            struct.pack('!II', len(indexes), len(store)) + b''.join(indexes) + store)


def write_rpm(path, size=2810230010, longsize=None):
    entries = [(1000, 6, 1, b'oceanbase\0'), (1001, 6, 1, b'4.4.2.2\0'),
               (1002, 6, 1, b'102060012026101915.al8\0'),
               (1022, 6, 1, b'x86_64\0')]
    if size is not None:
        entries.append((1009, 4, 1, struct.pack('!I', size)))
    if longsize is not None:
        entries.append((5009, 5, 1, struct.pack('!Q', longsize)))
    lead = struct.pack('!4sBBhh66shh16s', b'\xed\xab\xee\xdb', 3, 0, 0, 1,
                       b'size-regression', 1, 5, b'')
    signature = rpm_header([(269, 7, 16, b'0123456789abcdef')])
    signature += b'\0' * (-len(signature) % 8)
    path.write_bytes(lead + signature + rpm_header(entries))
    return path


@pytest.mark.parametrize('size', [0, 1024, 2 ** 31 - 1, 2 ** 31,
                                 2810230010, 2 ** 32 - 1])
def test_size_is_unsigned_uint32(tmp_path, size):
    path = write_rpm(tmp_path / 'size.rpm', size=size)
    package = Package(str(path))
    assert package.size == size
    assert 'size: %s' % size in str(package)
    assert package.name == 'oceanbase'
    assert package.md5 == '0123456789abcdef'


@pytest.mark.parametrize('longsize', [0, 2810230010, 2 ** 32, 2 ** 32 + 1024,
                                     2 ** 63 + 1])
def test_longsize_takes_precedence_without_truncation(tmp_path, longsize):
    path = write_rpm(tmp_path / 'longsize.rpm', size=123, longsize=longsize)
    assert Package(str(path)).size == longsize


def test_longsize_without_legacy_size(tmp_path):
    path = write_rpm(tmp_path / 'longsize-only.rpm', size=None, longsize=2 ** 32 + 1)
    assert Package(str(path)).size == 2 ** 32 + 1


def test_missing_size_remains_unknown(tmp_path):
    assert Package(str(write_rpm(tmp_path / 'unknown.rpm', size=None))).size is None


def test_int64_decoder_preserves_arrays_and_offset():
    assert _extract_uint64(8, 2, struct.pack('!QQQ', 1, 2 ** 63, 3)) == (2 ** 63, 3)
    with pytest.raises(struct.error):
        _extract_uint64(0, 1, b'\0' * 7)
    # Do not globally change existing signed decoders for unrelated RPM tags.
    assert rpmfile.headers.extract_data(4, 0, 1, struct.pack('!I', 2 ** 32 - 1)) == -1


def legacy_cache(mirror_path, package, cached_size):
    package.size = cached_size
    data = {package.md5: package, '__version__': Version('1.0')}
    with (mirror_path / '.db').open('wb') as stream:
        pickle.dump(data, stream)


@pytest.mark.parametrize('size,longsize,cached_size,expected', [
    (2810230010, None, -1484737286, 2810230010),
    (123, 2 ** 32 + 123, 123, 2 ** 32 + 123),
    (1024, None, 1024, 1024),
])
def test_existing_mirror_cache_is_repaired_and_persisted(tmp_path, size, longsize,
                                                       cached_size, expected):
    path = write_rpm(tmp_path / 'cached.rpm', size=size, longsize=longsize)
    package = Package(str(path))
    legacy_cache(tmp_path, package, cached_size)
    mirror = LocalMirrorRepository(str(tmp_path))
    assert mirror.get_all_pkg_info()[0].size == expected
    with (tmp_path / '.db').open('rb') as stream:
        upgraded = pickle.load(stream)
    assert upgraded['__version__'] == LocalMirrorRepository.__VERSION__
    assert upgraded[package.md5].size == expected
    # A second load reads the repaired cache without needing to open the RPM.
    path.write_bytes(b'not re-read at the current cache version')
    assert LocalMirrorRepository(str(tmp_path)).get_all_pkg_info()[0].size == expected


def test_cache_upgrade_skips_bad_and_missing_rpms_but_keeps_valid_entries(tmp_path):
    path = write_rpm(tmp_path / 'valid.rpm')
    package = Package(str(path))
    bad = Package.__new__(Package)
    bad.path = str(tmp_path / 'bad.rpm')
    (tmp_path / 'bad.rpm').write_bytes(b'corrupt')
    missing = Package.__new__(Package)
    missing.path = str(tmp_path / 'missing.rpm')
    with (tmp_path / '.db').open('wb') as stream:
        pickle.dump({'bad': bad, 'missing': missing, package.md5: package,
                     '__version__': Version('1.0')}, stream)
    stdio = MagicMock()
    mirror = LocalMirrorRepository(str(tmp_path), stdio=stdio)
    assert list(mirror.db) == [package.md5]
    assert mirror.db[package.md5].size == 2810230010
    stdio.exception.assert_called_once()


@pytest.mark.parametrize('handler_name', ['component_handler', 'component_change_handler'])
@pytest.mark.parametrize('longsize', [None, 2 ** 32 + 123])
def test_web_component_sizes_use_repaired_mirror_cache(tmp_path, handler_name, longsize):
    from service.handler.component_handler import ComponentHandler
    from service.handler.component_change_handler import ComponentChangeHandler

    path = write_rpm(tmp_path / 'web.rpm', longsize=longsize)
    package = Package(str(path))
    legacy_cache(tmp_path, package, -1484737286)
    mirror = LocalMirrorRepository(str(tmp_path))
    cls = (ComponentHandler if handler_name == 'component_handler'
           else ComponentChangeHandler).__wrapped__
    handler = object.__new__(cls)
    handler._obd = SimpleNamespace(mirror_manager=SimpleNamespace(
        local_mirror=mirror, get_remote_mirrors=lambda: []))
    method = (handler._ComponentHandler__get_all_components
              if handler_name == 'component_handler' else handler.get_components)
    info = method(component_filter={})['oceanbase'][0]
    assert info.estimated_size == (longsize if longsize is not None else 2810230010)
    assert info.estimated_size / 1024 ** 2 > 0


@pytest.mark.parametrize('size,longsize,expected', [
    (1024, None, 1024), (2810230010, None, 2810230010),
    (123, 2 ** 32 + 123, 2 ** 32 + 123),
])
def test_cli_clone_reports_and_caches_installed_size(tmp_path, size, longsize, expected):
    path = write_rpm(tmp_path / 'incoming.rpm', size=size, longsize=longsize)
    controller = tmp_path / 'isolated-controller'
    controller.mkdir()
    env = dict(os.environ, OBD_HOME=str(controller), TELEMETRY_MODE='0')
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run([sys.executable, str(root / '_cmd.py'), 'mirror', 'clone', str(path)],
                            cwd=str(root), env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            universal_newlines=True, timeout=45)
    assert result.returncode == 0, result.stdout
    assert 'size: %s' % expected in result.stdout
    mirror = LocalMirrorRepository(str(controller / '.obd' / 'mirror' / 'local'))
    assert mirror.get_all_pkg_info()[0].size == expected
    assert Path(mirror.get_all_pkg_info()[0].path).read_bytes() == path.read_bytes()
