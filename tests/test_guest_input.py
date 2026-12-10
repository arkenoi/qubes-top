"""Tests for the bounds on guest-written input (audit qubestop-1..5):
xenstore memory values, top's table, qvm-run's stderr and its process group.

Run from the repository root:  python3 -I tests/test_guest_input.py .
"""
import os
import shutil
import signal
import stat
import sys
import tempfile
import time
import unittest

sys.path.insert(0, sys.argv.pop(1))

from qubes_top.core import (MemState, SampleModel, SampleRecord,  # noqa: E402
                            format_bytes, format_gib)
from qubes_top.dom0.xenstore_adapter import parse_guest_value  # noqa: E402
from qubes_top.ui import guestproc as g  # noqa: E402
from qubes_top.ui import rightspec  # noqa: E402
from qubes_top.ui.iostats import NetIoProvider  # noqa: E402
from qubes_top.ui.model import LeftPaneModel  # noqa: E402
from qubes_top.ui.rightspec import proc_display  # noqa: E402
from qubes_top.ui.rowspec import RowData  # noqa: E402

HDR = ("    PID USER      PR  NI    VIRT    RES    SHR S  %CPU  %MEM"
       "     TIME+ COMMAND\n")


def row(pid, res, cpu, cmd="x"):
    return "%s root 20 0 1 %s 1 S %s 0.0 0:00.01 %s\n" % (pid, res, cpu, cmd)


class XenstoreValueTests(unittest.TestCase):
    def test_bounds(self):
        self.assertEqual(parse_guest_value(b"4194304"), 4194304)
        self.assertEqual(parse_guest_value(b"9" * 15), 10 ** 15 - 1)
        self.assertIsNone(parse_guest_value(b"9" * 16))
        self.assertIsNone(parse_guest_value(b"9" * 400))
        self.assertIsNone(parse_guest_value(b"9" * 5000))
        self.assertIsNone(parse_guest_value(b"-1"))
        self.assertIsNone(parse_guest_value(b""))


class FormatterTests(unittest.TestCase):
    def test_unchanged(self):
        self.assertEqual(format_bytes(1.5 * 2 ** 30), "1.5 GiB")
        self.assertEqual(format_bytes(400 * 2 ** 20), "400.0 MiB")
        self.assertEqual(format_gib(1.5 * 2 ** 20), "1.5")
        self.assertEqual(format_gib(0.39 * 2 ** 20), "0.39")

    def test_total(self):
        for bad in (10 ** 400, float("nan"), float("inf"), -float("inf")):
            self.assertEqual(format_bytes(bad), "?")
            self.assertEqual(format_gib(bad), "?")
        self.assertEqual(rightspec.swap_text(10 ** 400), "?")
        self.assertEqual(rightspec.used_text(10 ** 400, MemState.REPORTED), "?")


class RowIsolationTests(unittest.TestCase):
    def _data(self, used_evil):
        m = SampleModel()
        recs = [SampleRecord("evil", 5, "Running", 1, 400000, 4000000,
                             used_evil, None, 1.0),
                SampleRecord("work", 6, "Running", 1, 400000, 4000000,
                             300000, None, 1.0)]
        for r in recs:
            m.ingest(r)
        return [RowData(r.name, r, m.mem_state(r.name),
                        tuple(p.pct for p in m.cpu_series(r.name)),
                        tuple((p.ts, p.used_kib) for p in m.mem_series(r.name)))
                for r in recs]

    def test_huge_value_does_not_stop_the_frame(self):
        lm = LeftPaneModel(color_for=lambda n: "#000000")
        lm.refresh(self._data(10 ** 400))  # past the parser: defence in depth
        self.assertEqual(lm.names(), ["evil", "work"])

    def test_one_failing_row(self):
        def color_for(name):
            if name == "evil":
                raise RuntimeError("bad row")
            return "#000000"
        lm = LeftPaneModel(color_for=color_for)
        import io
        import contextlib
        with contextlib.redirect_stderr(io.StringIO()):
            lm.refresh(self._data(300000))
        self.assertEqual(lm.names(), ["work"])


class TopParserTests(unittest.TestCase):
    def test_normal(self):
        rows = g.parse_top(HDR + row(1, "12345678", "12,5", "systemd")
                           + row(2, "1.2g", "3.0", "Xorg -nolisten tcp"))
        self.assertEqual([(r.pid, r.cpu_pct, r.rss_kib, r.name) for r in rows],
                         [(1, 12.5, 12345678, "systemd"),
                          (2, 3.0, int(1.2 * 1024 ** 2), "Xorg -nolisten tcp")])

    def test_non_finite_and_huge_values(self):
        for res in ("nan", "inf", "1e308t", "1e300", "-5", "9" * 16,
                    "999999999999999t"):
            rows = g.parse_top(HDR + row(1, res, "1.0"))
            self.assertEqual(len(rows), 1, res)
            self.assertIsNone(rows[0].rss_kib, res)
        for cpu in ("nan", "inf", "1e308", "-1", "1_0", "+5", "٣"):
            rows = g.parse_top(HDR + row(1, "10", cpu))
            self.assertIsNone(rows[0].cpu_pct, cpu)

    def test_pids(self):
        text = HDR + "".join(row(p, "10", "1.0", "n%d" % i) for i, p in enumerate(
            ("9" * 4300, "-7", "1_0", "+5", "٣", "12345678901", "7",
             "7", "8")))
        self.assertEqual([r.pid for r in g.parse_top(text)], [7, 8])

    def test_display_strings_bounded(self):
        rows = g.parse_top(HDR + row(1, "9" * 15, "9" * 7 + ".999", "a" * 300))
        disp = proc_display(rows, "cpu", -1)[0]
        self.assertLessEqual(len(disp.cpu_text), 13)
        self.assertLessEqual(len(disp.rss_text), 16)
        self.assertLessEqual(len(disp.name), rightspec.STRING_CAP)

    def test_windows_ascii_digits_and_dedup(self):
        text = "\r\n".join([g.WIN_MARK, "٣\t1.0\t10\ta", "4\t1.0\t10\tb",
                            "4\t1.0\t10\tc", "5\t١.0\t10\td", g.WIN_END])
        self.assertEqual([(r.pid, r.name) for r in g.parse_windows(text)],
                         [(4, "b")])


class ProviderTests(unittest.TestCase):
    def test_nan_res_does_not_raise(self):
        p = g.GuestProcProvider(
            runner=lambda a, t: (0, HDR + row(1, "nan", "1.0"), ""))
        r = p.read("evil")
        self.assertEqual(r.rows[0].pid, 1)

    def test_parser_exception_becomes_note(self):
        orig = g.parse_top
        g.parse_top = lambda out: 1 / 0
        try:
            r = g.GuestProcProvider(runner=lambda a, t: (0, "x", "")).read("q")
        finally:
            g.parse_top = orig
        self.assertIsNone(r.rows)
        self.assertIn("could not be parsed", r.note)

    def test_stderr_is_never_shown(self):
        err = ("Domain 'vault' is compromised - \"run\" qvm-kill vault\x07 "
               "in a dom0 terminal now \u202e please please please\nmore\n")
        r = g.GuestProcProvider(runner=lambda a, t: (3, "", err)).read("work")
        # the note is drawn wrapped and centred in the pane: no guest text at all
        self.assertEqual(r.note, "work: could not read its processes (exit status 3)")

    def test_untrusted_excerpt_helper(self):
        said = g.untrusted_excerpt("x" + " " * 58 + "y \"q\" \u202e\nmore")
        self.assertLessEqual(len(said), 60)
        self.assertNotIn("  ", said)
        self.assertNotIn('"', said)
        self.assertNotIn("more", said)
        self.assertTrue(set(said) <= set(g._EXCERPT_OK) | {"?"}, said)

    def test_win_name_and_top_name_cleaned(self):
        n = g._win_name("a\\u202eb\\u2028c\\u0301d\\u200be")
        self.assertEqual(n, "a?b?c?d?e")
        rows = g.parse_top("  PID USER      PR  NI    VIRT    RES    SHR S  %CPU  %MEM     TIME+ COMMAND\n"
                           "    1 root      20   0  1000   2000   100 S   0.0   0.1   0:01.00 a\u2028b\n")
        # U+2028 splits the line's fields (str.split), so it never reaches a name
        self.assertEqual([p.name for p in rows], ["a"])
        rows = g.parse_top("  PID USER      PR  NI    VIRT    RES    SHR S  %CPU  %MEM     TIME+ COMMAND\n"
                           "    1 root      20   0  1000   2000   100 S   0.0   0.1   0:01.00 a\u0301\u202eb\n")
        self.assertEqual([p.name for p in rows], ["a??b"])

    def test_no_stderr(self):
        r = g.GuestProcProvider(runner=lambda a, t: (1, "", "")).read("work")
        self.assertEqual(r.note,
                         "work: could not read its processes (exit status 1)")

    def test_runner_failure_is_dom0_text(self):
        r = g.GuestProcProvider(runner=lambda a, t: (
            g.RUNNER_FAILED, "", "timed out after 8 s")).read("work")
        self.assertEqual(r.note,
                         "work: could not read its processes "
                         "(timed out after 8 s)")
        self.assertNotIn("untrusted", r.note)

    def test_netvm_note(self):
        p = NetIoProvider(runner=lambda a, t: (2, "", "fake: open dom0 term\n"),
                          clock=lambda: 1.0)
        n = p.read(("sys-net", 5)).note
        self.assertEqual(n, "sys-net: could not read /proc/net/dev "
                            "(exit status 2)")


def _alive(pid):
    """True while ``pid`` exists and is not a zombie."""
    try:
        with open("/proc/%d/stat" % pid) as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError, IndexError):
        return False


class ProcessGroupTests(unittest.TestCase):
    """qubestop-5: a timed-out read leaves no descendant behind. The stub
    stands in for qvm-run starting qrexec-client; it is run by absolute
    path, never put on PATH."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="qt-pg-")
        self.pidfile = os.path.join(self.dir, "child.pid")
        self.pids = []

    def tearDown(self):
        for pid in self.pids:  # clean up by PID only, never by name
            if _alive(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        shutil.rmtree(self.dir, ignore_errors=True)

    def _stub(self, body):
        path = os.path.join(self.dir, "fake-qvm-run")
        with open(path, "w") as f:
            f.write("#!/bin/bash\n" + body.replace("PIDFILE", self.pidfile))
        os.chmod(path, stat.S_IRWXU)
        return path

    def _run(self, body, timeout=1.0):
        t0 = time.monotonic()
        rc, out, err = g.run_qvm([self._stub(body)], timeout)
        took = time.monotonic() - t0
        with open(self.pidfile) as f:
            child = int(f.read())
        self.pids.append(child)
        deadline = time.monotonic() + 2.0
        while _alive(child) and time.monotonic() < deadline:
            time.sleep(0.05)
        return rc, err, took, child

    def _check(self, body):
        rc, err, took, child = self._run(body)
        self.assertEqual(rc, g.RUNNER_FAILED)
        self.assertIn("timed out", err)
        self.assertLess(took, 1.0 + g.KILL_GRACE_S + 1.0)
        self.assertFalse(_alive(child), "descendant %d survived" % child)

    def test_silent_child(self):
        self._check("sleep 30 &\necho $! > PIDFILE\nwait\n")

    def test_child_ignoring_term(self):
        self._check("bash -c \"trap '' TERM; exec sleep 30\" &\n"
                    "echo $! > PIDFILE\nwait\n")

    def test_leader_exits_child_holds_stdout(self):
        self._check("sleep 30 &\necho $! > PIDFILE\nexit 0\n")

    def test_over_cap_kills_group(self):
        path = self._stub("sleep 30 &\necho $! > PIDFILE\n"
                          "head -c 100000 /dev/zero\nwait\n")
        rc, out, err = g.run_qvm([path], 5.0, max_out=1000)
        with open(self.pidfile) as f:
            child = int(f.read())
        self.pids.append(child)
        deadline = time.monotonic() + 2.0
        while _alive(child) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(rc, g.RUNNER_FAILED)
        self.assertIn("cap", err)
        self.assertFalse(_alive(child))

    def test_normal_exit_keeps_rc_and_streams(self):
        rc, out, err = g.run_qvm([self._stub(
            "echo $$ > PIDFILE\necho table\necho oops >&2\nexit 3\n")], 5.0)
        self.assertEqual((rc, out, err), (3, "table\n", "oops\n"))


if __name__ == "__main__":
    unittest.main()
