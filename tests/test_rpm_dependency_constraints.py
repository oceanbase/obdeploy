"""Run the spec's pip commands with offline wheels reproducing the Crypto mix."""
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
import venv
import zipfile


ROOT = Path(__file__).resolve().parents[1]


def wheel(directory, name, version, requires=()):
    filename = directory / '{}-{}-py3-none-any.whl'.format(name, version)
    info = '{}-{}.dist-info'.format(name, version)
    package = 'Crypto' if name == 'pycryptodome' else name
    with zipfile.ZipFile(str(filename), 'w') as archive:
        archive.writestr(package + '/__init__.py', '__version__ = {!r}\n'.format(version))
        archive.writestr(package + '/native-version.bin', version)
        archive.writestr(info + '/METADATA',
                         'Metadata-Version: 2.1\nName: {}\nVersion: {}\n{}\n'
                         .format(name, version, ''.join('Requires-Dist: {}\n'.format(r)
                                                       for r in requires)))
        archive.writestr(info + '/WHEEL', 'Wheel-Version: 1.0\nGenerator: test\n'
                         'Root-Is-Purelib: true\nTag: py3-none-any\n')
        archive.writestr(info + '/RECORD', '')
    return filename


class RpmDependencyConstraintsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='obd-rpm-constraints-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source'
        for path in ('rpm', 'service', 'obshell-sdk-python/dist', 'rpmbuild/SOURCES/site-packages'):
            (self.source / path).mkdir(parents=True, exist_ok=True)
        (self.source / 'requirements3.txt').write_text('pycryptodome==3.19.1\n')
        (self.source / 'plugins-requirements3.txt').write_text('pycryptodome==3.19.1\nobshell\n')
        (self.source / 'service/service-requirements.txt').write_text('webfixture\n')
        self.wheels = self.root / 'wheels'
        self.wheels.mkdir()
        wheel(self.wheels, 'pycryptodome', '3.19.1')
        wheel(self.wheels, 'pycryptodome', '4.0.1')
        wheel(self.wheels, 'obshell', '1.0', ['pycryptodome'])
        wheel(self.wheels, 'webfixture', '1.0', ['pycryptodome'])
        self.local = wheel(self.source / 'obshell-sdk-python/dist', 'obshell', '2.0', ['pycryptodome'])
        # Only the test runner uses a private environment; production uses the
        # existing Pod environment and the original packaging layout.
        self.env = self.root / 'test-python'
        venv.EnvBuilder(with_pip=True).create(str(self.env))
        self.python = self.env / 'bin/python'
        self.target = self.source / 'rpmbuild/SOURCES/site-packages'
        spec = (ROOT / 'rpm/ob-deploy.spec').read_text().splitlines()
        self.commands = [line.strip() for line in spec
                         if line.strip().startswith('pip install ')]
        self.sdk = next(line for line in self.commands if './dist/*.whl' in line)
        self.plugins = next(line for line in self.commands if '-r plugins-requirements3.txt' in line)
        self.service = next(line for line in self.commands if '-r service/service-requirements.txt' in line)
        build = (ROOT / 'rpm/build.sh').read_text().split('function pacakge_obd()', 1)[1]
        self.main = next(line.strip() for line in build.splitlines()
                         if 'pip install -r ../requirements3.txt' in line)

    def run_commands(self, source_wheel=True, constrained=True):
        steps = ['cd "$SRC_DIR/rpm"', self.main, 'cd "$SRC_DIR"']
        if source_wheel:
            steps += ['cd "$SRC_DIR/obshell-sdk-python"', self.sdk, 'cd "$SRC_DIR"',
                      # This is the existing BUILD_OBSHELL behavior in the spec.
                      'sed -i.bak "/obshell/ s/^/#/" plugins-requirements3.txt']
        steps += [self.plugins, self.service]
        if not constrained:
            steps = [line.replace(' -c "$SRC_DIR/requirements3.txt"', '') for line in steps]
        env = dict(os.environ, PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX='1',
                   PIP_FIND_LINKS=str(self.wheels), PIP_DISABLE_PIP_VERSION_CHECK='1',
                   PYTHONNOUSERSITE='1', SRC_DIR=str(self.source),
                   BUILD_DIR=str(self.source / 'rpmbuild'))
        for key in ('PIP_TARGET', 'PIP_PREFIX', 'PIP_USER', 'PIP_ROOT', 'PIP_PYTHON', 'PYTHONPATH'):
            env.pop(key, None)
        return subprocess.run(['bash', '-c', 'set -e\npip() { ' + shlex.quote(str(self.python)) +
                               ' -m pip "$@"; }\n' + '\n'.join(steps)],
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def assert_consistent(self):
        self.assertEqual([p.name for p in self.target.glob('pycryptodome-*.dist-info')],
                         ['pycryptodome-3.19.1.dist-info'])
        purelib = Path(subprocess.check_output([str(self.python), '-c',
                       'import sysconfig; print(sysconfig.get_path("purelib"))'], text=True).strip())
        for name in ('__init__.py', 'native-version.bin'):
            self.assertEqual((purelib / 'Crypto' / name).read_bytes(),
                             (self.target / 'Crypto' / name).read_bytes())

    def test_original_unconstrained_commands_reproduce_mixed_target(self):
        result = self.run_commands(constrained=False)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual((self.target / 'Crypto/native-version.bin').read_text(), '4.0.1')
        self.assertEqual(len(list(self.target.glob('pycryptodome-*.dist-info'))), 2)
        self.assertIn('already exists', result.stdout)

    def test_source_wheel_and_following_installs_keep_core_crypto_version(self):
        result = self.run_commands()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_consistent()

    def test_released_obshell_install_keeps_core_crypto_version(self):
        result = self.run_commands(source_wheel=False)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_consistent()

    def test_incompatible_obshell_wheel_stops_build(self):
        self.local.unlink()
        wheel(self.local.parent, 'obshell', '2.0', ['pycryptodome>=4'])
        result = self.run_commands()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('ResolutionImpossible', result.stdout)
        self.assertEqual(list(self.target.glob('pycryptodome-*.dist-info')), [])


if __name__ == '__main__':
    unittest.main()
