"""Tests for qubes-top's Windows process path (guestproc.py, qubemeta.py).

Run from the repository root:  python3 -I tests/test_windows.py .
"""
import base64
import re
import sys
import unittest

sys.path.insert(0, sys.argv.pop(1))

from qubes_top.ui import guestproc as g  # noqa: E402
from qubes_top.ui.qubemeta import QubesAdminMetaProvider  # noqa: E402


def qwt_decode(arg: str) -> str:
    """QWT's VMExec.ps1 + VMExec-Decode.ps1, in Python: split on '+', check
    the alphabet, undo '--' and '-HH', join with spaces."""
    out = []
    for part in arg.split("+"):
        assert re.fullmatch(r"[a-zA-Z0-9._-]*", part), part
        out.append(re.sub(r"(--)|-([A-F0-9]{2})",
                          lambda m: "-" if m.group(1) else chr(int(m.group(2), 16)),
                          part))
    return " ".join(out)


def table(*rows, mark=g.WIN_MARK, end=g.WIN_END, nl="\r\n"):
    return nl.join([mark, *rows, end]) + nl


class ArgvTests(unittest.TestCase):
    def test_shape(self):
        argv = g.qvm_run_win_argv("win10")
        self.assertEqual(argv[:6], ["qvm-run", "-q", "-p", "--no-autostart",
                                    "--no-gui", "--filter-escape-chars"])
        i = argv.index("--service")
        self.assertEqual(argv[i + 1], "win10")
        self.assertEqual(len(argv), i + 3)
        self.assertTrue(argv[-1].startswith("qubes.VMExec+"))

    def test_round_trip_through_qwt_decode(self):
        arg = g.qvm_run_win_argv("w")[-1][len("qubes.VMExec+"):]
        cmd = qwt_decode(arg)
        self.assertEqual(cmd, " ".join(g.win_argv()))
        b64 = cmd.split()[-1]
        self.assertEqual(base64.b64decode(b64).decode("utf-16-le"), g.WIN_SCRIPT)

    def test_cmd_line_limits(self):
        arg = g.qvm_run_win_argv("w")[-1][len("qubes.VMExec+"):]
        # QWT's service line: cmd /c powershell ... -file "...\VMExec.ps1" "%1"
        service_line = ('c:\\windows\\system32\\cmd.exe /c powershell.exe '
                        '-executionpolicy bypass -noninteractive -file '
                        '"C:\\Program Files\\Invisible Things Lab\\Qubes Tools'
                        '\\qubes-rpc-services\\VMExec.ps1" "%s"' % arg)
        self.assertLess(len(service_line), g.WIN_CMDLINE_LIMIT)
        self.assertLess(len("cmd.exe /c " + qwt_decode(arg)), g.WIN_CMDLINE_LIMIT)

    def test_encoding_matches_qubesadmin(self):
        try:
            import qubesadmin.utils as u
        except ImportError:
            self.skipTest("qubesadmin not installed")
        for args in (g.win_argv(), ["a-b", "c d", "é+/="]):
            self.assertEqual(u.encode_for_vmexec(args), g.encode_for_vmexec(args))

    def test_script_is_ascii_and_balanced(self):
        g.WIN_SCRIPT.encode("ascii")
        for o, c in ("{}", "()", "[]"):
            self.assertEqual(g.WIN_SCRIPT.count(o), g.WIN_SCRIPT.count(c), o + c)
        self.assertIn("'%s'" % g.WIN_MARK, g.WIN_SCRIPT)
        self.assertIn("'%s'" % g.WIN_END, g.WIN_SCRIPT)


class ParseTests(unittest.TestCase):
    def test_normal(self):
        rows = g.parse_windows(table("4\t0.0\t140\tSystem",
                                     "1234\t12.5\t204800\tfirefox",
                                     "88\t-\t-\tsvchost"))
        self.assertEqual([(r.pid, r.name, r.cpu_pct, r.rss_kib) for r in rows],
                         [(4, "System", 0.0, 140), (1234, "firefox", 12.5, 204800),
                          (88, "svchost", None, None)])

    def test_noise_and_last_mark_wins(self):
        text = ("Microsoft Windows [Version 10.0]\r\nC:\\>\r\n"
                + table("1\t1.0\t1\told") + "junk\r\n" + table("2\t2.0\t2\tnew"))
        self.assertEqual([r.name for r in g.parse_windows(text)], ["new"])

    def test_cut_off_table_is_not_used(self):
        self.assertEqual(g.parse_windows(g.WIN_MARK + "\n1\t1.0\t1\tx\n"), [])
        self.assertEqual(g.parse_windows(""), [])
        self.assertEqual(g.parse_windows(None), [])

    def test_garbled_rows_skipped(self):
        rows = g.parse_windows(table(
            "x\t1.0\t1\tbad-pid", "-5\t1.0\t1\tneg", "5\t1,5\t1\tcomma",
            "6\t1e3\t1\texp", "7\t1.0\t1.5\tfloat-ws", "8\t1.0\t1",
            "9\t1.0\t1\ta\tb", "10\t1.0\t1\t", "11\t1.0\t1\tok"))
        self.assertEqual([r.pid for r in rows], [11])

    def test_zero_ws_is_unknown(self):
        self.assertIsNone(g.parse_windows(table("3\t0.0\t0\tidle-ish"))[0].rss_kib)

    def test_escapes(self):
        rows = g.parse_windows(table("1\t0.0\t1\tf\\u00fcr",
                                     "2\t0.0\t1\ta\\u005cb",
                                     "3\t0.0\t1\tbell\\u0007",
                                     "4\t0.0\t1\t\\u0434\\u043e\\u043a"))
        self.assertEqual([r.name for r in rows], ["für", "a\\b", "bell?", "док"])

    def test_caps(self):
        rows = g.parse_windows(table("1\t0.0\t1\t" + "n" * 500), max_rows=5)
        self.assertEqual(len(rows[0].name), 200)
        many = table(*["%d\t0.0\t1\tp" % i for i in range(1, 20)])
        self.assertEqual(len(g.parse_windows(many, max_rows=5)), 5)


class ReviewFixTests(unittest.TestCase):
    def test_colour_wrapped_output(self):
        body = table("4\t-\t140\tSystem", "9\t1.0\t10\tx")
        for text in ("\x1b[0;31m" + body + "\x1b[0m",
                     "\x1b[0;31m" + body.replace("\r\n", "\n") + "\x1b[0m"):
            self.assertEqual([r.pid for r in g.parse_windows(text)], [4, 9])

    def test_no_colour_flags(self):
        argv = g.qvm_run_win_argv("w")
        self.assertIn("--no-colour-output", argv)
        self.assertIn("--no-colour-stderr", argv)
        self.assertLess(argv.index("--no-colour-output"), argv.index("--service"))

    def test_surrogates(self):
        rows = g.parse_windows(table("1\t0.0\t1\tA\\ud83d\\ude00",
                                     "2\t0.0\t1\tB\\ud800",
                                     "3\t0.0\t1\t\\udc00C"))
        names = [r.name for r in rows]
        self.assertEqual(names, ["A\U0001F600", "B\ufffd", "\ufffdC"])
        for n in names:
            n.encode("utf-8")          # what GTK needs: no lone surrogates

    def test_huge_pid_skipped(self):
        rows = g.parse_windows(table("9" * 5000 + "\t1.0\t1\tbig",
                                     "12345678901\t1.0\t1\televen", "7\t1.0\t1\tok"))
        self.assertEqual([r.pid for r in rows], [7])

    def test_script_times_each_process(self):
        self.assertNotIn("$e=$w.Elapsed.Ticks", g.WIN_SCRIPT)
        self.assertIn("$a[$p.Id]=@($t,$w.Elapsed.Ticks)", g.WIN_SCRIPT)
        self.assertIn("$e=$s-$f[1]", g.WIN_SCRIPT)

    def test_poller_rests_after_windows_fetch(self):
        clock = [100.0]
        p = g.GuestProcProvider(runner=lambda a, t: (clock.__setitem__(0, clock[0] + 3.0)
                                                      or (0, table("1\t0.0\t1\tx"), "")))
        p.set_os("win", "Windows")
        posted = []
        poller = g.GuestProcPoller(p, emit=None, post=lambda *a: posted.append(a),
                                   interval=1.5, clock=lambda: clock[0])
        poller.set_target("win")
        self.assertTrue(poller.poll_once(100.0))          # fetch ends at 103
        self.assertFalse(poller.poll_once(103.2))
        self.assertFalse(poller.poll_once(106.9))         # rest: 103 + 4
        self.assertTrue(poller.poll_once(107.0))

    def test_poller_linux_cadence_unchanged(self):
        p = g.GuestProcProvider(runner=lambda a, t: (0, "", ""))
        poller = g.GuestProcPoller(p, emit=None, post=lambda *a: None, interval=1.5,
                                   clock=lambda: 999.0)
        poller.set_target("lin")
        self.assertTrue(poller.poll_once(100.0))
        self.assertFalse(poller.poll_once(101.4))
        self.assertTrue(poller.poll_once(101.5))


class ProviderTests(unittest.TestCase):
    def run_with(self, os_value, out, rc=0, err=""):
        calls = []

        def runner(argv, timeout):
            calls.append((argv, timeout))
            return rc, out, err
        p = g.GuestProcProvider(runner=runner, timeout=8.0, win_timeout=25.0)
        if os_value is not ...:
            p.set_os("q1", os_value)
        return p.read("q1"), calls

    def test_linux_default(self):
        reading, calls = self.run_with(..., "")
        self.assertIn("top", calls[0][0])
        self.assertEqual(calls[0][1], 8.0)
        self.assertIn("is `top` installed", reading.note)

    def test_linux_feature(self):
        _, calls = self.run_with("Linux", "")
        self.assertIn("top", calls[0][0])

    def test_windows(self):
        reading, calls = self.run_with("Windows", table("9\t3.0\t10\tnotepad"))
        argv = calls[0][0]
        self.assertEqual(argv[argv.index("--service") + 1], "q1")
        self.assertEqual(calls[0][1], 25.0)
        self.assertEqual(reading.rows[0].name, "notepad")

    def test_windows_failures(self):
        reading, _ = self.run_with("Windows", "", rc=1, err="Request refused\n")
        # guest stderr is never shown: the note states dom0's facts only
        self.assertEqual(reading.note,
                         'q1: could not read its processes (exit status 1)')
        reading, _ = self.run_with("Windows", "no table here")
        self.assertIsNone(reading.rows)
        self.assertIn("Windows qube printed no process table", reading.note)

    def test_poller_stop_waits_for_windows_timeout(self):
        p = g.GuestProcProvider(runner=lambda a, t: (0, "", ""), win_timeout=25.0)
        poller = g.GuestProcPoller(p, emit=None, post=None)
        self.assertEqual(poller._provider_timeout(), 25.0)


class _Features:
    def __init__(self, own, template=None, fail=False):
        self.own, self.template, self.fail = own, template, fail

    def check_with_template(self, key, default):
        if self.fail:
            raise RuntimeError("admin api down")
        if key in self.own:
            return self.own[key]
        if self.template is not None and key in self.template:
            return self.template[key]
        return default


class _VM:
    def __init__(self, name, features):
        self.name, self.features = name, features


class _Adapter:
    def __init__(self, vms):
        self.app = type("App", (), {"domains": vms})()


class GuestOsTests(unittest.TestCase):
    def test_lookup_and_cache(self):
        feats = _Features({"os": "Windows"})
        meta = QubesAdminMetaProvider(qubes=_Adapter(
            [_VM("work", _Features({})), _VM("win", feats),
             _VM("winapp", _Features({}, template={"os": "Windows"}))]))
        self.assertEqual(meta.guest_os("win"), "Windows")
        self.assertEqual(meta.guest_os("winapp"), "Windows")
        self.assertIsNone(meta.guest_os("work"))
        self.assertIsNone(meta.guest_os("absent"))
        feats.own = {}                       # cached: not read again
        self.assertEqual(meta.guest_os("win"), "Windows")

    def test_no_os_not_cached(self):
        feats = _Features({})
        meta = QubesAdminMetaProvider(qubes=_Adapter([_VM("win", feats)]))
        self.assertIsNone(meta.guest_os("win"))
        feats.own = {"os": "Windows"}        # QWT reported in meanwhile
        self.assertEqual(meta.guest_os("win"), "Windows")

    def test_failure_not_cached(self):
        feats = _Features({"os": "Windows"}, fail=True)
        meta = QubesAdminMetaProvider(qubes=_Adapter([_VM("win", feats)]))
        self.assertIsNone(meta.guest_os("win"))
        feats.fail = False
        self.assertEqual(meta.guest_os("win"), "Windows")


if __name__ == "__main__":
    unittest.main(verbosity=1)
