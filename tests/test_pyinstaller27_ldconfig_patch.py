import inspect
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


BUILD = (Path(__file__).resolve().parents[1] / 'rpm/build.sh').read_text()
PATCH = BUILD.split('"$python_bin" - <<\'PY\' || exit 1\n', 1)[1].split('\nPY\n', 1)[0]
ORIGINAL = '        m = pattern.match(line)\n        path = m.groups()[-1]\n'
FIXED = '        m = pattern.match(line)\n        if m is None:\n            continue\n        path = m.groups()[-1]\n'


def prepare(monkeypatch, tmp_path, source, version='3.6'):
    path = tmp_path / 'utils.py'
    path.write_text(source)
    monkeypatch.setitem(sys.modules, 'PyInstaller', SimpleNamespace(__version__=version))
    monkeypatch.setitem(sys.modules, 'PyInstaller.depend', SimpleNamespace(utils=object()))
    monkeypatch.setattr(inspect, 'getsourcefile', lambda module: str(path))
    return path


def test_backport_is_exact_and_repeatable(monkeypatch, tmp_path):
    original = '# before\n' + ORIGINAL + '# after\n'
    path = prepare(monkeypatch, tmp_path, original)
    for suffix in ('c', 'o'):
        Path(str(path) + suffix).write_text('stale Python 2 bytecode')
    exec(PATCH, {})
    assert path.read_text() == original.replace(ORIGINAL, FIXED)
    assert not Path(str(path) + 'c').exists()
    assert not Path(str(path) + 'o').exists()
    exec(PATCH, {})
    assert path.read_text() == original.replace(ORIGINAL, FIXED)


@pytest.mark.parametrize('source', ['unrecognized source', ORIGINAL * 2])
def test_unknown_source_stops_without_writing(monkeypatch, tmp_path, source):
    path = prepare(monkeypatch, tmp_path, source)
    with pytest.raises(SystemExit, match='Unsupported PyInstaller'):
        exec(PATCH, {})
    assert path.read_text() == source


@pytest.mark.parametrize('version', ['3.5', '4.3', '6.0'])
def test_other_versions_are_untouched(monkeypatch, tmp_path, version):
    path = prepare(monkeypatch, tmp_path, ORIGINAL, version)
    exec(PATCH, {})
    assert path.read_text() == ORIGINAL
