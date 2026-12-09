import importlib.util
import os
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).parent
_tmp = tempfile.mkdtemp()
PROG_LOG = _tmp + '/prog.log'
TTY_LOG = _tmp + '/tty.log'
os.environ['Q55_DIR'] = _tmp                      # never the real manager's /tmp/q55
os.environ['Q55_STATE'] = _tmp + '/state.json'
os.environ['Q55_LOG'] = _tmp + '/q55.log'
os.environ['Q55_PROG_CMD'] = 'sh -c \'echo "$*" >> %s\' prog' % PROG_LOG          # records its arguments
os.environ['Q55_TTY_WRITE_CMD'] = 'sh -c \'cat >> %s ; echo "TTY $1" >> %s\' w' % (TTY_LOG, TTY_LOG)
os.makedirs(_tmp + '/spool', exist_ok=True)

spec = importlib.util.spec_from_file_location('q55', HERE / 'q55.py')
q55 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(q55)


def read(p):
    try:
        with open(p) as f:
            return f.read()
    except OSError:
        return ''


def wait_for(cond, sec=5):
    t0 = time.monotonic()
    while time.monotonic() - t0 < sec:
        if cond():
            return True
        time.sleep(0.05)
    return False


class Base(unittest.TestCase):
    def setUp(self):
        for p in (PROG_LOG, TTY_LOG):
            if os.path.exists(p):
                os.remove(p)
        self.mgr = q55.Mgr()
        self.mgr.active = dict(path='/x/a.bit', ver=(1, 1), snap=None, user='udi', t=10, pcie=True,
                               loaded_at=time.monotonic() - 3600)          # allocation window over

    def hold(self, user, **kw):
        now = time.monotonic()
        self.mgr.holder = dict(user=user, path='/x/a.bit', t=10, pcie=True, req_at=now, granted_at=now,
                               warned_at=None, **kw)

    def sync(self):
        with self.mgr.cv:
            self.mgr.sync_devices()
        self.assertTrue(wait_for(lambda: not self.mgr.dev_busy))


class DeviceTests(Base):
    """2: the PCIe devices follow the holder , and go back to root only when nobody holds the card."""

    def test_unknown_owner_and_nobody_holds_revokes(self):
        self.sync()
        self.assertIn('--pcie-revoke', read(PROG_LOG))
        self.assertIsNone(self.mgr.dev_owner)
        self.assertIn('root only', self.mgr.status_text())

    def test_holder_gets_them_and_release_takes_them_back(self):
        self.hold('amit')
        self.sync()
        self.assertEqual(read(PROG_LOG).split(), ['--pcie-grant', 'amit'])
        self.assertEqual(self.mgr.dev_owner, 'amit')
        with self.mgr.cv:
            self.mgr.release('amit', False)
        self.sync()
        self.assertIn('--pcie-revoke', read(PROG_LOG))
        self.assertIsNone(self.mgr.dev_owner)

    def test_no_change_no_call(self):
        self.hold('amit')
        self.mgr.dev_owner = 'amit'
        self.sync()
        self.assertEqual(read(PROG_LOG), '')

    def test_loader_keeps_them_during_the_window(self):
        self.mgr.active['loaded_at'] = time.monotonic()                  # window runs
        self.mgr.dev_owner = 'udi'
        self.sync()
        self.assertEqual(read(PROG_LOG), '')

    def test_link_down_bitstream_is_left_alone(self):
        self.mgr.active['pcie'] = False
        self.sync()
        self.assertEqual(read(PROG_LOG), '')

    def test_nothing_while_loading(self):
        self.mgr.loading = dict(path='/x/b.bit', user='amit', pcie=True, started_at=time.monotonic())
        self.sync()
        self.assertEqual(read(PROG_LOG), '')


class WatchTests(Base):
    """3: card users without access are logged and told , once per process."""

    def setUp(self):
        super().setUp()
        self.mgr.ttys = lambda pid, user: ['/dev/pts/99']

    def check(self, *lines):
        with self.mgr.cv:
            return self.mgr.check_card_users(list(lines))

    def test_holder_is_fine(self):
        self.hold('amit')
        self.assertEqual(self.check('1234 amit python3'), [])

    def test_violator_is_told_once(self):
        self.hold('amit')
        self.assertEqual(self.check('1234 nosuchuser_q55 vivado'), [('1234', 'nosuchuser_q55', 'vivado')])
        self.assertTrue(wait_for(lambda: 'TTY /dev/pts/99' in read(TTY_LOG)))
        msg = read(TTY_LOG)
        self.assertIn('Access the card only using the q55 utility', msg)
        self.assertIn('held by amit', msg)
        self.assertIn('without q55 access (pid 1234 vivado)', self.mgr.status_text())
        self.assertEqual(self.check('1234 nosuchuser_q55 vivado'), [])          # not again
        self.assertEqual(self.check(), [])                                     # closed
        self.assertEqual(len(self.check('1234 nosuchuser_q55 vivado')), 1)     # opened again: told again

    def test_nobody_holds_means_everyone_is_told(self):
        self.assertEqual(len(self.check('77 nosuchuser_q55 picocom')), 1)
        self.assertTrue(wait_for(lambda: 'held by nobody' in read(TTY_LOG)))

    def test_loader_in_window_is_fine(self):
        self.mgr.active['loaded_at'] = time.monotonic()
        self.assertEqual(self.check('5 udi python3'), [])

    def test_system_accounts_are_ignored(self):
        self.assertEqual(self.check('1 root systemd-udevd'), [])

    def test_real_card_dirs_are_found(self):
        # on the lab machine: the U55C PCIe functions and its FT4232H ; elsewhere: nothing , no error
        dirs = self.mgr.card_dirs()
        if os.path.isdir('/sys/bus/usb/devices/1-1') or dirs:
            print('\ncard dirs:', dirs)


class ProcTtyTests(unittest.TestCase):
    def test_own_terminal_or_who(self):
        m = q55.Mgr()
        t = m.ttys(str(os.getpid()), os.environ.get('USER', ''))
        self.assertIsInstance(t, list)
        for x in t:
            self.assertTrue(x.startswith('/dev/'))


if __name__ == '__main__':
    unittest.main()
