"""Exercise the real option parsing and service/startup steps with no board or sudo."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1] / 'tools'

# Only the two approved executables are on PATH. Everything else must be a stub.
STUBS = r'''
app_root="$PWD"
apt_env=(DEBIAN_FRONTEND=noninteractive)
id() { if [ "$#" = 1 ]; then echo 0; else echo 1000; fi; }
runuser() { echo "runuser $*"; }
sudo() {
    if [ "$1" = -v ]; then return 0; fi
    [ "$1" = -n ] || exit 55
    shift
    "$@"
}
step() {
    echo "$*"
    if [ "$*" = "$FAIL" ]; then
        echo "mock failure: $*" >&2
        return 17
    fi
}
systemctl() { step "$@"; }
ssh-keygen() { step "ssh-keygen $@"; }
arduino-app-cli() { step "$@"; }
'''


class InstallSSHTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for binary in ('bash', 'env'):
            (self.root / binary).symlink_to(shutil.which(binary))
        tools = self.root / 'tools'
        tools.mkdir()
        (self.root / 'ssh').mkdir()
        support = (TOOLS / 'install-ai-support.sh').read_text().replace('/etc/ssh', './ssh')
        bundle = (TOOLS / 'full-bundle-install.sh').read_text()
        # Skip board-specific preparation. Run the actual support script as a
        # separate bash process so errexit and DUCK_SSH_MODE propagation are real.
        (tools / 'install-ai-support.sh').write_text(
            STUBS + support[:support.index('app_root=')] +
            support[support.index('systemctl enable xgoduck-ai-usb-startup.service'):])
        for name, step in [('install-mobile-web', 'mobile'), ('router-2m', 'router')]:
            (tools / f'{name}.sh').write_text(STUBS + '\nstep ' + step + '\n')
        (self.root / 'install.sh').write_text(
            STUBS + bundle[:bundle.index('bundle=')] + bundle[bundle.rindex('\nsudo -v\n'):])
        self.start = f'app start --no-prepare {self.root}'

    def install(self, *options, fail='', mode='', direct=False, expected=0):
        result = subprocess.run(['bash', 'tools/install-ai-support.sh' if direct else 'install.sh', *options],
                                cwd=self.root, env=dict(PATH=str(self.root), FAIL=fail, DUCK_SSH_MODE=mode),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def test_enable_failure_does_not_block_mobile_router_or_start(self):
        for unit, option in [('ssh.service', ()), ('avahi-daemon.service', ('--enable-ssh',))]:
            with self.subTest(unit=unit):
                command = 'enable --now ' + unit
                result = self.install(*option, fail=command)
                self.assertIn('mock failure: ' + command, result.stderr)
                self.assertIn('Warning: Could not enable ' + unit, result.stderr)
                self.assertNotIn('Enabled ' + unit, result.stdout)
                self.assertNotIn('Network Mode: enabled', result.stdout)
                steps = [line for line in result.stdout.splitlines()
                         if line.startswith(('enable --now ', 'mobile', 'router', 'app start '))]
                self.assertEqual(steps, ['enable --now ssh.service', 'enable --now avahi-daemon.service',
                                         'mobile', 'router', self.start])

    def test_missing_service_warns_in_standalone_support(self):
        result = self.install('--enable-ssh', fail='cat ssh.service', direct=True)
        self.assertIn('Warning: Could not enable ssh.service', result.stderr)
        self.assertNotIn('ssh-keygen', result.stdout)
        self.assertIn('Enabled avahi-daemon.service', result.stdout)
        self.assertIn('mobile', result.stdout)

    def test_only_generate_host_keys_if_none_exist(self):
        result = self.install()
        self.assertEqual(result.stdout.count('ssh-keygen -A'), 1)
        self.assertLess(result.stdout.index('ssh-keygen -A'), result.stdout.index('enable --now ssh.service'))
        (self.root / 'ssh/ssh_host_ed25519_key').write_text('existing')
        self.assertNotIn('ssh-keygen', self.install().stdout)
        self.assertNotIn('ssh-keygen', self.install(direct=True).stdout)

    def test_key_generation_failure_still_starts_duck(self):
        result = self.install(fail='ssh-keygen -A')
        self.assertIn('Warning: Could not enable ssh.service', result.stderr)
        self.assertNotIn('Enabled ssh.service', result.stdout)
        self.assertIn('Enabled avahi-daemon.service', result.stdout)
        self.assertIn(self.start, result.stdout)

    def test_success_keep_disable_and_invalid_option(self):
        result = self.install()
        self.assertNotIn('Warning:', result.stderr)
        self.assertEqual(result.stdout.count('enable --now ssh.service'), 1)
        self.assertIn('Enabled ssh.service', result.stdout)
        for result in (self.install('--keep-ssh'), self.install(mode='keep')):
            self.assertNotIn('--now ', result.stdout)
            self.assertNotIn('ssh-keygen', result.stdout)
            self.assertIn(self.start, result.stdout)
        result = self.install('--disable-ssh', mode='keep')
        self.assertNotIn('ssh-keygen', result.stdout)
        self.assertEqual(result.stdout.count('disable --now ssh.service'), 1)
        self.assertIn('disable --now avahi-daemon.service', result.stdout)
        self.assertIn(self.start, result.stdout)
        self.assertNotIn(self.start, self.install('--invalid', expected=2).stdout)

    def test_disable_and_mandatory_steps_still_fail(self):
        for failure in ('disable --now ssh.service', 'restart xgoduck-ai-hardware.service',
                        'mobile', 'router', self.start):
            with self.subTest(failure=failure):
                options = ['--disable-ssh'] if failure.startswith('disable') else []
                result = self.install(*options, fail=failure, expected=17)
                self.assertNotIn('is set as the default Arduino App', result.stdout)
                if failure != self.start:
                    self.assertNotIn(self.start, result.stdout)
