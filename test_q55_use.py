import importlib.util
import mmap
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).parent
_tmp = tempfile.mkdtemp()
os.environ['Q55_STATE'] = _tmp + '/state.json'
os.environ['Q55_LOG'] = _tmp + '/q55.log'
os.environ['Q55_PROG_CMD'] = 'true'


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + '.py'))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


q55 = load('q55')
cu = load('card_users')


class UseTests(unittest.TestCase):
    """q55 use : the board without a reservation , only when it is plainly free , never a load."""

    def setUp(self):
        self.mgr = q55.Mgr()
        self.bit = tempfile.NamedTemporaryFile(suffix='.bit', delete=False)
        self.bit.write(b'shell')
        self.bit.close()
        self.path = self.bit.name
        st = os.stat(self.path)
        self.mgr.active = dict(path=self.path, ver=(st.st_size, st.st_mtime_ns), snap=None, user='yarden',
                               t=10, pcie=True, loaded_at=time.monotonic() - 3600)

    def tearDown(self):
        os.unlink(self.path)

    def use(self, user='yarden', path=None, pcie=True):
        fd = os.open(path or self.path, os.O_RDONLY)
        try:
            with self.mgr.cv:
                return self.mgr.use(user, path or self.path, fd, pcie)
        finally:
            os.close(fd)

    def test_granted_when_free_and_active(self):
        self.assertIn('GRANTED (unreserved)', self.use())
        self.assertTrue(self.mgr.holder['unreserved'])
        self.assertEqual(self.mgr.loads, [])
        self.assertIn('unreserved', self.mgr.status_text())

    def test_another_bitstream_is_refused_and_nothing_is_queued(self):
        other = tempfile.NamedTemporaryFile(suffix='.bit', delete=False)
        other.close()
        try:
            with self.assertRaises(q55.Refused) as e:
                self.use(path=other.name)
            self.assertIn('never loads', str(e.exception))
            self.assertEqual(self.mgr.loads, [])
            self.assertIsNone(self.mgr.holder)
        finally:
            os.unlink(other.name)

    def test_link_down_is_refused_for_pci(self):
        self.mgr.active['pcie'] = False
        with self.assertRaises(q55.Refused):
            self.use(pcie=True)

    def test_a_holder_waiter_or_load_means_refused(self):
        for i, setup in enumerate((lambda m: setattr(m, 'holder', dict(user='udi', path=self.path, t=5, pcie=True,
                                                            granted_at=time.monotonic(), warned_at=None)),
                      lambda m: m.waiters.append(dict(user='udi', path=self.path, t=5, pcie=True,
                                                      req_at=time.monotonic(), granted_at=None, warned_at=None)),
                      lambda m: m.loads.append(dict(path='/x.bit', ver=(1, 1), snap=None, user='udi', t=5,
                                                    pcie=True, req_at=time.monotonic())))):
            if i:
                self.tearDown()
                self.setUp()
            setup(self.mgr)
            with self.assertRaises(q55.Refused):
                self.use()
            self.assertEqual(len(self.mgr.loads), 1 if i == 2 else 0)   # use itself never queues a load

    def test_ends_at_once_when_anyone_queues_an_access(self):
        self.use()
        with self.mgr.cv:
            self.mgr.access('udi', self.path, 5, True, '')
        self.assertEqual(self.mgr.holder['user'], 'udi')      # granted at once , no grace minute
        self.assertFalse(self.mgr.holder.get('unreserved'))

    def test_ends_at_once_when_anyone_queues_a_load(self):
        self.use()
        with self.mgr.cv:
            self.mgr.loads.append(dict(path='/x.bit', ver=(1, 1), snap=None, user='udi', t=5, pcie=True,
                                       req_at=time.monotonic()))
            self.mgr.tick()
        self.assertTrue(self.mgr.holder is None)

    def test_unreserved_use_does_not_keep_the_bitstream(self):
        self.mgr.active['loaded_at'] = time.monotonic()           # window still open
        self.mgr.active['user'] = 'udi'
        self.use(user='yarden')
        self.mgr.loads.append(dict(path='/x.bit', ver=(1, 1), snap=None, user='udi', t=5, pcie=True,
                                   req_at=time.monotonic()))
        self.assertTrue(self.mgr.load_due())

    def test_release_ends_the_use(self):
        self.use()
        with self.mgr.cv:
            msg = self.mgr.release('yarden', False)
        self.assertIn('released', msg)
        self.assertIsNone(self.mgr.holder)


class CardUsersTests(unittest.TestCase):
    """card_users.py finds open files and memory maps of the card's device nodes and BAR files."""

    def fake_card(self, tmp, rdev):
        dev = Path(tmp) / 'card'
        node = dev / 'drm' / 'renderD128'
        node.mkdir(parents=True)
        (node / 'dev').write_text('%d:%d\n' % (os.major(rdev), os.minor(rdev)))
        (dev / 'resource0').write_bytes(b'\0' * mmap.PAGESIZE)
        return dev

    def test_open_device_node_is_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            dev = self.fake_card(tmp, os.stat('/dev/null').st_rdev)
            child = subprocess.Popen(['sleep', '30'], stdin=open('/dev/null'))
            try:
                found = cu.users([str(dev)])
                self.assertIn(str(child.pid), [l.split()[0] for l in found])
            finally:
                child.kill()
                child.wait()

    def test_memory_map_of_a_bar_file_is_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            dev = self.fake_card(tmp, os.makedev(4095, 4095))   # a device number nobody has open
            code = ('import mmap,sys,time; f=open(sys.argv[1],"r+b"); m=mmap.mmap(f.fileno(),0); '
                    'f.close(); print("ok",flush=True); time.sleep(30)')
            child = subprocess.Popen(['python3', '-c', code, str(dev / 'resource0')], stdout=subprocess.PIPE, text=True)
            try:
                child.stdout.readline()
                found = cu.users([str(dev)])
                self.assertIn(str(child.pid), [l.split()[0] for l in found])
            finally:
                child.kill()
                child.wait()

    def test_nobody_prints_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            dev = self.fake_card(tmp, os.makedev(4095, 4095))
            self.assertEqual(cu.users([str(dev)]), [])


class ProgramShTests(unittest.TestCase):
    """program.sh refuses to remove the card while it is open , and stops on a half-removed function."""

    def run_wait(self, users_output, wait_sec=1):
        script = (HERE / 'program.sh').read_text()
        fn = script[script.index('CLOSE_WAIT_SEC='):script.index('\nwait_card_closed\n')]
        code = ('set -euo pipefail\nhere=/unused\ncard_devs() { echo /fake/card; }\n'
                'fake() { shift 2; printf "%s" "' + users_output + '"; }\nSUDO=fake\n'
                'Q55_CLOSE_WAIT_SEC=' + str(wait_sec) + '\n' + fn +
                '\nwait_card_closed && echo CLOSED\n')
        return subprocess.run(['bash', '-c', code], text=True, capture_output=True)

    def test_closed_card_goes_on(self):
        r = self.run_wait('')
        self.assertEqual(r.returncode, 0)
        self.assertIn('CLOSED', r.stdout)

    def test_open_card_refuses_the_load(self):
        r = self.run_wait('1234 yardencarmi python3')
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn('CLOSED', r.stdout)
        self.assertIn('1234 yardencarmi python3', r.stderr)

    def test_the_wait_runs_before_any_remove(self):
        script = (HERE / 'program.sh').read_text()
        self.assertLess(script.index('\nwait_card_closed\n'), script.index('"$dev/remove"'))


if __name__ == '__main__':
    unittest.main()
