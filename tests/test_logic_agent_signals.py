"""Regression tests: the `claude` child must not outlive scripts/logic_agent.py or the report daemon's kill.

Pinned behaviour: SIGTERM to the wrapper kills the child's process group before the wrapper exits |
a child that ignores SIGTERM is SIGKILLed after the grace period | timeout kills the child (rc 124) |
the normal path returns the same tuple and restores the signal handlers | the daemon sends SIGTERM to the
wrapper first and SIGKILL only after its grace period.

Run: python3 -m pytest tests/test_logic_agent_signals.py -q
Uses a fake `claude` (a script that records its pid and sleeps) in a temp directory; the real CLI is never invoked.
Every process a test starts is cleaned up by pid in tearDown.
"""
from __future__ import annotations

import os
import fcntl
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import logic_agent as la  # noqa: E402
import report_daemon as rd  # noqa: E402
from test_logic_agent import _registry  # noqa: E402

# Fake claude: records its pid, optionally ignores SIGTERM, then sleeps (exec keeps the pid).
SLEEPER = r"""#!/bin/bash
cat >/dev/null &
echo $$ > "$FAKE_PIDFILE"
if [[ -n "$FAKE_IGNORE_TERM" ]]; then trap '' TERM; while true; do sleep 1; done; fi
exec sleep 300
"""
SLOW_TERM = r"""#!/bin/bash
cat >/dev/null &
echo $$ > "$FAKE_PIDFILE"
trap 'touch "$FAKE_PIDFILE.term"; sleep 1; exit 0' TERM
while true; do sleep 0.2; done
"""
QUICK = '#!/bin/bash\ncat >/dev/null\nprintf \'{"result":"ok","session_id":"s1","total_cost_usd":0,"duration_ms":1}\'\n'


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_for(fn, limit: float) -> bool:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.05)
    return fn()


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.pidfile = self.tmp / "child.pid"
        self.started = []   # pids to clean up by pid
        os.environ["FAKE_PIDFILE"] = str(self.pidfile)
        os.environ.pop("FAKE_IGNORE_TERM", None)

    def tearDown(self):
        pids = [w.pid for w in self.started if w.poll() is None] + [self._child_pid()]   # reaped wrapper pids are skipped
        for pid in pids:
            if pid:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        os.environ.pop("FAKE_PIDFILE", None)
        os.environ.pop("FAKE_IGNORE_TERM", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _script(self, name: str, body: str) -> Path:
        p = self.tmp / name
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
        return p

    def _child_pid(self):
        try:
            return int(self.pidfile.read_text().strip())
        except (OSError, ValueError):
            return None

    def _wait_child(self) -> int:
        self.assertTrue(_wait_for(lambda: self._child_pid() is not None, 10), "fake child never started")
        return self._child_pid()


class WrapperProcess(_Base):
    def _start_wrapper(self, env_extra=None, body=SLEEPER):
        reg = _registry(self.tmp)
        stub = self._script("claude_sleeper.sh", body)
        env = {**os.environ, "LOGIC_AGENTS_REGISTRY": str(reg), "LOGIC_AGENTS_STATE_DIR": str(self.tmp / "state"),
               "CLAUDE_CMD": str(stub), **(env_extra or {})}
        w = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "logic_agent.py"), "strategy_a",
                              "-p", "hello", "-t", "60"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             start_new_session=True)
        self.started.append(w)
        return w

    def test_sigterm_to_wrapper_kills_child_before_wrapper_exits(self):
        w = self._start_wrapper()
        pid = self._wait_child()
        self.assertNotEqual(os.getpgid(pid), os.getpgid(w.pid))   # the defect's precondition
        t0 = time.monotonic()
        w.send_signal(signal.SIGTERM)
        w.wait(timeout=20)
        self.assertFalse(_alive(pid), "child outlived the wrapper")
        self.assertLess(time.monotonic() - t0, la.KILL_GRACE_SEC + 5)
        self.assertEqual(w.returncode, 128 + signal.SIGTERM)

    def test_lock_is_held_until_the_child_is_gone(self):
        w = self._start_wrapper(body=SLOW_TERM)   # the fake child needs 1s to exit after SIGTERM
        pid = self._wait_child()
        w.send_signal(signal.SIGTERM)
        self.assertTrue(_wait_for(lambda: Path(str(self.pidfile) + ".term").exists(), 10))
        self.assertTrue(_alive(pid))
        lock = self.tmp / "state" / "logic_agent_strategy_a.lock"
        with open(lock, "a+") as fh:   # while the child lives, another process cannot take the lock
            with self.assertRaises(OSError):
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        w.wait(timeout=20)
        self.assertFalse(_alive(pid))
        with open(lock, "a+") as fh:   # once the child is gone it can
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_sigterm_ignoring_child_is_sigkilled_after_grace(self):
        w = self._start_wrapper({"FAKE_IGNORE_TERM": "1"})
        pid = self._wait_child()
        time.sleep(0.3)   # let the fake install its trap
        w.send_signal(signal.SIGTERM)
        w.wait(timeout=la.KILL_GRACE_SEC + 15)
        self.assertFalse(_alive(pid), "SIGTERM-ignoring child survived")

    def test_group_kill_by_daemon_style_signal_also_cleans_up(self):
        w = self._start_wrapper()
        pid = self._wait_child()
        os.killpg(w.pid, signal.SIGTERM)   # what report_daemon sends: the wrapper's group only
        w.wait(timeout=20)
        self.assertFalse(_alive(pid))


class RunFunction(_Base):
    def test_timeout_kills_child_and_returns_124(self):
        stub = self._script("sleeper.sh", SLEEPER)
        rc, _out, err, _ms = la._run([str(stub)], "x", str(self.tmp), 1)
        pid = self._child_pid()
        self.assertEqual(rc, 124)
        self.assertIn("timeout 1s", err)
        self.assertFalse(_alive(pid))

    def test_exception_path_kills_child(self):
        stub = self._script("sleeper.sh", SLEEPER)
        real = subprocess.Popen.communicate
        calls = {"n": 0}

        def boom(self_, *a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                _wait_for(lambda: Path(os.environ["FAKE_PIDFILE"]).exists(), 10)
                raise RuntimeError("boom")
            return real(self_, *a, **kw)

        with mock.patch.object(subprocess.Popen, "communicate", boom):
            with self.assertRaises(RuntimeError):
                la._run([str(stub)], "x", str(self.tmp), 60)
        self.assertFalse(_alive(self._child_pid()))

    def test_worker_thread_does_not_touch_signal_handlers(self):
        seen = {}
        before = signal.getsignal(signal.SIGTERM)
        t = threading.Thread(target=lambda: seen.update(old=la._install_stop_handlers()))
        t.start()
        t.join()
        self.assertEqual(seen["old"], {})
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_normal_path_unchanged_and_handlers_restored(self):
        stub = self._script("quick.sh", QUICK)
        before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        rc, out, err, ms = la._run([str(stub)], "x", str(self.tmp), 30)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(la._parse(out)["result"], "ok")
        self.assertGreaterEqual(ms, 0)
        self.assertEqual(before, {s: signal.getsignal(s) for s in before})
        self.assertEqual(la._LIVE_GROUPS, set())


class DaemonKill(_Base):
    def test_timeout_sends_sigterm_first_so_the_wrapper_can_clean_up(self):
        # stand-in wrapper: on SIGTERM it writes a marker and exits; a bare SIGKILL would leave no marker
        marker = self.tmp / "got_term"
        wrapper = self._script("wrapper.sh", f"#!/bin/bash\ntrap 'touch {marker}; exit 143' TERM\n"
                                              "echo $$ > \"$FAKE_PIDFILE\"\nwhile true; do sleep 0.1; done\n")
        rc, _out, err, _ms = rd.run_cmd([str(wrapper)], "", str(self.tmp), 1)
        self.assertEqual(rc, 124)
        self.assertIn("timeout 1s", err)
        self.assertTrue(marker.exists(), "wrapper never saw SIGTERM")
        self.assertFalse(_alive(self._child_pid()))

    def test_sigterm_ignoring_wrapper_is_sigkilled_after_grace(self):
        wrapper = self._script("stubborn.sh", "#!/bin/bash\ntrap '' TERM\necho $$ > \"$FAKE_PIDFILE\"\n"
                                              "while true; do sleep 0.1; done\n")
        t0 = time.monotonic()
        with mock.patch.object(rd, "WRAPPER_KILL_GRACE_SEC", 1.0):
            rc, *_ = rd.run_cmd([str(wrapper)], "", str(self.tmp), 1)
        self.assertEqual(rc, 124)
        self.assertFalse(_alive(self._child_pid()))
        self.assertLess(time.monotonic() - t0, 15)

    def test_grace_exceeds_wrapper_teardown_time(self):
        self.assertGreater(rd.WRAPPER_KILL_GRACE_SEC, la.KILL_GRACE_SEC)


if __name__ == "__main__":
    unittest.main()
