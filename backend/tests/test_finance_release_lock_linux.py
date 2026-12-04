"""Real flock/process lifetime checks; run in a disposable Linux container."""
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(sys.platform == 'linux', 'Requires Linux flock')
class FinanceReleaseLocks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.helper = Path(__file__).parents[2] / 'scripts/lib/finance_release_lock.py'
        self.files = [self.root / name for name in ('bootstrap.lock', 'pipeline.lock')]
        for path in self.files:
            path.write_bytes(b'original-lock-data')
        self.identities = [(p.stat().st_ino, p.read_bytes()) for p in self.files]

    def probe(self):
        return subprocess.run([sys.executable, str(self.helper), '--root', str(self.root), '--probe'],
                              capture_output=True, text=True, timeout=5)

    def holder(self):
        proc = subprocess.Popen([sys.executable, '-u', str(self.helper), '--root', str(self.root)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            proc.stdin.close()
            proc.stdout.close()
        self.addCleanup(cleanup)
        self.assertTrue(select.select([proc.stdout], [], [], 5)[0], 'holder did not answer')
        self.assertEqual(proc.stdout.readline().strip(), 'PANSE_FINANCE_LOCK_HELD')
        return proc

    def assert_lockable(self, path):
        import fcntl
        with path.open('a+b') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_existing_writer_blocks_release_and_partial_locks_are_released(self):
        import fcntl
        for busy in self.files:
            with self.subTest(busy=busy.name), busy.open('a+b') as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = self.probe()
                self.assertEqual(result.returncode, 23)
                self.assertIn('PANSE_FINANCE_BUSY:' + busy.name, result.stdout)
                for other in self.files:
                    if other != busy:
                        self.assert_lockable(other)
        self.assertEqual(self.probe().returncode, 0)

    def test_release_holds_both_locks_and_eof_releases_without_changing_files(self):
        import fcntl
        proc = self.holder()
        for path in self.files:
            with path.open('a+b') as handle:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc.stdin.write('PING\n'); proc.stdin.flush()
        self.assertTrue(select.select([proc.stdout], [], [], 5)[0])
        self.assertEqual(proc.stdout.readline().strip(), 'PANSE_FINANCE_LOCK_HELD')
        proc.stdin.close()
        self.assertEqual(proc.wait(timeout=5), 0)
        for path in self.files:
            self.assert_lockable(path)
        self.assertEqual(self.identities, [(p.stat().st_ino, p.read_bytes()) for p in self.files])

    def test_terminated_ssh_holder_releases_kernel_locks(self):
        proc = self.holder()
        proc.terminate(); proc.wait(timeout=5)
        self.assertEqual(self.probe().returncode, 0)

    def test_missing_state_fails_closed_without_creating_lock(self):
        self.files[1].unlink()
        result = self.probe()
        self.assertEqual(result.returncode, 24)
        self.assertFalse(self.files[1].exists())
        self.assert_lockable(self.files[0])


if __name__ == '__main__':
    unittest.main(verbosity=2)
