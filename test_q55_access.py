import importlib.util
import os
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).parent
_tmp = tempfile.mkdtemp()
os.environ['Q55_DIR'] = _tmp                      # never the real manager's /tmp/q55
os.environ['Q55_STATE'] = _tmp + '/state.json'
os.environ['Q55_LOG'] = _tmp + '/q55.log'
os.environ['Q55_PROG_CMD'] = 'sh -c "sleep 2" load'  # a load that takes a moment (ignores its arguments)
os.makedirs(_tmp + '/spool', exist_ok=True)

spec = importlib.util.spec_from_file_location('q55', HERE / 'q55.py')
q55 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(q55)


def bitfile(data):
    f = tempfile.NamedTemporaryFile(suffix='.bit', delete=False, dir=_tmp)
    f.write(data)
    f.close()
    return f.name


class AccessTests(unittest.TestCase):
    """q55 access by a user who still holds the board (a leftover access)."""

    def setUp(self):
        self.mgr = q55.Mgr()
        self.a = bitfile(b'image a')
        self.b = bitfile(b'image b')
        st = os.stat(self.a)
        self.mgr.active = dict(path=self.a, ver=(st.st_size, st.st_mtime_ns), snap=None, user='udi',
                               t=10, pcie=True, loaded_at=time.monotonic() - 3600)

    def access(self, user, path, t=20, pcie=True):
        # what Mgr.handle does for cmd access
        fd = os.open(path, os.O_RDONLY)
        try:
            with self.mgr.cv:
                sw = self.mgr.switch_own(user, path, fd, pcie)
            msg = sw + self.mgr.request_load(user, path, fd, t, pcie)
            with self.mgr.cv:
                return self.mgr.access(user, path, t, pcie, msg)
        finally:
            os.close(fd)

    def hold(self, user, path, **kw):
        now = time.monotonic()
        self.mgr.holder = dict(user=user, path=path, t=10, pcie=True, req_at=now - 600, granted_at=now - 600,
                               warned_at=None, **kw)

    def test_same_image_is_granted_as_it_is(self):
        self.hold('udi', self.a)
        h = self.mgr.holder
        msg = self.access('udi', self.a)
        self.assertIn('GRANTED: you already hold', msg)
        self.assertIs(self.mgr.holder, h)
        self.assertEqual(self.mgr.loads, [])
        self.assertEqual(self.mgr.waiters, [])

    def test_unreserved_use_becomes_an_access(self):
        self.hold('udi', self.a, unreserved=True)
        msg = self.access('udi', self.a, t=30)
        self.assertIn('GRANTED', msg)
        self.assertNotIn('unreserved', self.mgr.holder)
        self.assertEqual(self.mgr.holder['t'], 30)

    def test_other_image_ends_own_access_and_loads_at_once(self):
        self.hold('udi', self.a)
        msg = self.access('udi', self.b)
        self.assertIn('Your board access on %s ended' % self.a, msg)
        self.assertIsNone(self.mgr.holder)
        self.assertIsNotNone(self.mgr.loading)            # own bitstream , nobody else waits: loads now
        self.assertEqual(self.mgr.loading['path'], self.b)
        self.assertIn('WAIT', msg)
        st = self.mgr.status_text()
        self.assertIn('so far', st)
        self.assertIn('ended after', st)
        # the load finishes , then the access is granted
        t0 = time.monotonic()
        while time.monotonic() - t0 < 10:
            with self.mgr.cv:
                self.mgr.tick()
                if self.mgr.holder:
                    break
            time.sleep(0.2)
        self.assertEqual(self.mgr.holder['user'], 'udi')
        self.assertEqual(self.mgr.active['path'], self.b)

    def test_another_users_access_is_not_touched(self):
        self.hold('yarden', self.a)
        msg = self.access('udi', self.b)
        self.assertEqual(self.mgr.holder['user'], 'yarden')
        self.assertNotIn('ended', msg)
        self.assertIn('WAIT', msg)                        # its load is queued behind yarden

    def test_waiter_does_not_end_on_switch(self):
        # only the holder's own turn ends ; a waiting request of the same user stays
        self.hold('yarden', self.a)
        self.access('udi', self.a)
        self.assertEqual(len(self.mgr.waiters), 1)
        self.access('udi', self.b)
        self.assertEqual(self.mgr.holder['user'], 'yarden')
        self.assertEqual(len(self.mgr.waiters), 2)


if __name__ == '__main__':
    unittest.main()
