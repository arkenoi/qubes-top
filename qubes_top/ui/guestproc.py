"""The guest process table: ``qvm-run -p <vm> … top -b`` and its parser.

The right pane's process panel was dom0-only in v1 (the panel's own seam,
``ProcessProvider``, was built for a later agent). This module is the guest
source: it runs the guest's **own** ``top`` in batch mode through
``qvm-run`` and parses the output.

**This is the one place the monitor starts a process inside a guest** (D-15).
The design's original non-goal was "no command execution"; the owner asked
for the guest process list on 2026-10-18 and ``qvm-run`` is the only way to
see it. The departure is bounded on purpose:

* read-only — ``top`` writes nothing, and the command is a fixed argv, not a
  string built from data;
* no shell — ``--no-shell`` execs ``top`` directly in the guest, so neither
  the qube name nor anything else can be parsed by ``sh``;
* one process per poll, only for the **selected** qube, only while it is
  selected (a background poller, ``GuestProcPoller``, never a per-tick loop
  over the fleet);
* the qube name is validated against the Qubes name alphabet before it
  reaches the argv.

``top -b -n 2 -d 1`` prints two frames and we parse the second: the first
frame's ``%CPU`` is an average since boot, the second's is a delta over the
one-second interval — the same "recent activity" meaning the dom0 table's
per-tick delta has. The cost is that a fetch takes ~1 s, which is why it runs
on its own thread and never in the GLib loop.

Everything here is pure: no ``gi``, no ``qubesadmin``, and the runner is
injectable, so the parser and the polling logic are unit-tested off-box.
"""
import base64
import os
import re
import selectors
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Protocol, Tuple

from qubes_top.ui.processes import ProcessInfo

__all__ = [
    "QUBE_NAME_RE", "GuestProcReading", "GuestProcProvider", "GuestProcPoller",
    "parse_top", "qvm_run_argv", "qvm_run_prefix", "run_qvm",
    "WIN_SCRIPT", "encode_for_vmexec", "parse_windows", "qvm_run_win_argv",
]


class Readable(Protocol):
    """What the poller needs from its provider (``GuestProcProvider`` in the
    app, a duck-typed double in tests)."""

    def read(self, name: str) -> "GuestProcReading":
        ...

#: The Qubes name alphabet, anchored. Anything else is refused before it can
#: reach an argv (a name starting with "-" would otherwise be an option).
QUBE_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")

#: A command name is guest-supplied text: cap it (the display layer caps
#: again; this bounds what one reading can hold).
_NAME_CAP = 200

#: The batch interval, in seconds, between top's two frames. 1 s gives a
#: meaningful %CPU delta without making the table feel stale.
TOP_DELAY_S = 1

#: A bound on one reading's rows. Batch mode prints the whole table (~500
#: rows on a busy host, measured), so this is not a UI window — it is the
#: limit that stops a hostile or runaway output from growing a reading
#: without bound. The pane scrolls.
MAX_ROWS = 2048


#: Caps on what one ``qvm-run`` may hand back. The guest (or netvm) writes
#: these bytes, so without a cap a hostile one could stream gigabytes into
#: dom0 within the timeout. Two ``top -w`` frames of ~500 rows at the 512
#: column maximum are ~512 KiB, so 2 MiB leaves room; stderr only feeds a
#: one-line note.
MAX_STDOUT_BYTES = 2 * 1024 * 1024
MAX_STDERR_BYTES = 4096


def qvm_run_prefix(name: str) -> List[str]:
    """The one ``qvm-run`` invocation the monitor makes (D-15, D-27): quiet,
    output piped back, and **no shell** — ``--no-shell`` is load-bearing:
    ``qvm-run`` otherwise hands COMMAND to the guest's shell, and the command
    would then be a string. With it, the guest execs the command directly, so
    there is no shell to inject into. Every caller appends a fixed argv.

    ``--no-autostart``: a monitor never starts a qube. Without it, a qube
    that halts between two polls (or a halted netvm) is started by the next
    poll. ``--no-gui``: nothing here has a window. ``--filter-escape-chars``:
    ``qvm-run`` filters only when its stdout is a terminal, and here it is a
    pipe, so the filter is asked for explicitly."""
    return ["qvm-run", "-q", "-p", "--no-shell", "--no-autostart",
            "--no-gui", "--filter-escape-chars", name]


def qvm_run_argv(name: str, delay: int = TOP_DELAY_S) -> List[str]:
    """The argv that reads one guest's process table.

    ``-w`` (bare) asks for wide output so COMMAND is not truncated; procps-ng
    treats a bare ``-w`` as 512 columns in batch mode.
    """
    return qvm_run_prefix(name) + [
        "top", "-b", "-n", "2", "-d", str(delay), "-w", "-o", "%CPU",
    ]


# -- Windows qubes ---------------------------------------------------------
#
# A Windows qube (Qubes Windows Tools, feature ``os`` = ``Windows``) has no
# ``top``. Its equivalent is a fixed PowerShell script (Windows PowerShell
# 5.1, in every Windows 10/11): every process's CPU time, one second apart,
# so %CPU is the same recent delta as top's second frame (% of one CPU), and
# the working set as RSS.
#
# How it reaches the qube: QWT advertises no ``vmexec`` feature, so a plain
# ``qvm-run --no-shell`` would fall back to ``qubes.VMShell`` (an interactive
# cmd fed through stdin). The script therefore goes to QWT's own
# ``qubes.VMExec`` service by name (``--service``), with the argv encoded the
# way ``qubesadmin.utils.encode_for_vmexec`` does and QWT's VMExec-Decode.ps1
# reverses. QWT joins the decoded argv and runs it through ``cmd.exe /c``, so
# the script travels base64-encoded (``-EncodedCommand``): nothing cmd could
# interpret, and still a fixed argv with no data from the qube or the user.
# The output is plain ASCII (process names escape everything else as \uXXXX)
# because it passes through two hosts whose console code page is unknown.

#: The first and last line of the script's output: a table without its end
#: line was cut off and is not used.
WIN_MARK = "QUBES-TOP-WIN 1"
WIN_END = "QUBES-TOP-WIN END"

WIN_SCRIPT = r"""$ErrorActionPreference='SilentlyContinue'
$ic=[Globalization.CultureInfo]::InvariantCulture
$a=@{}
$w=[Diagnostics.Stopwatch]::StartNew()
foreach($p in [Diagnostics.Process]::GetProcesses()){try{$t=$p.TotalProcessorTime.Ticks;if($null -ne $t){$a[$p.Id]=@($t,$w.Elapsed.Ticks)}}catch{}}
Start-Sleep -Milliseconds 1000
$o=New-Object Text.StringBuilder
[void]$o.Append('QUBES-TOP-WIN 1').Append("`n")
foreach($p in [Diagnostics.Process]::GetProcesses()){try{
if($p.Id -eq 0){continue}
$c='-'
$t=$null
try{$t=$p.TotalProcessorTime.Ticks;$s=$w.Elapsed.Ticks}catch{}
if($null -ne $t -and $a.ContainsKey($p.Id)){$f=$a[$p.Id];$e=$s-$f[1];$d=$t-$f[0];if($e -gt 0 -and $d -ge 0){$c=(100.0*$d/$e).ToString('0.0',$ic)}}
$m='-'
try{$m=([int64]($p.WorkingSet64/1024)).ToString($ic)}catch{}
$n=New-Object Text.StringBuilder
foreach($ch in $p.ProcessName.ToCharArray()){$k=[int]$ch;if($k -ge 32 -and $k -lt 127 -and $k -ne 92){[void]$n.Append($ch)}else{[void]$n.Append('\u').Append($k.ToString('x4'))}}
if($n.Length -gt 0){[void]$o.Append($p.Id.ToString($ic)).Append("`t").Append($c).Append("`t").Append($m).Append("`t").Append($n.ToString()).Append("`n")}
}catch{}}
[void]$o.Append('QUBES-TOP-WIN END').Append("`n")
[Console]::Out.Write($o.ToString())
"""

#: Windows' cmd.exe takes command lines of at most 8191 characters, and QWT
#: runs both its VMExec service line and the decoded argv through cmd.
WIN_CMDLINE_LIMIT = 8191

#: A Windows fetch starts two PowerShells (QWT's VMExec.ps1, then the
#: script) plus the one-second sample: slower than top, so a longer timeout.
WIN_TIMEOUT_S = 25.0

#: ...and costly for the qube being watched (two cold PowerShell starts), so
#: the poller rests this long after a Windows fetch ends before the next one
#: instead of fetching back to back.
WIN_REST_S = 4.0


def encode_for_vmexec(args: List[str]) -> str:
    """``qubesadmin.utils.encode_for_vmexec``, reimplemented so this module
    stays importable off-box: bytes outside ``[A-Za-z0-9_.]`` become
    ``-HH``, a ``-`` becomes ``--``, and arguments are joined with ``+``."""
    def enc(match: "re.Match") -> bytes:
        if match.group(0) == b"-":
            return b"--"
        return ("-%02X" % match.group(0)[0]).encode("ascii")
    return b"+".join(re.sub(rb"[^a-zA-Z0-9_.]", enc, a.encode("utf-8"))
                     for a in args).decode("ascii")


def win_argv() -> List[str]:
    """The fixed argv run in a Windows qube: the script as -EncodedCommand
    (UTF-16LE base64, as PowerShell expects)."""
    b64 = base64.b64encode(WIN_SCRIPT.encode("utf-16-le")).decode("ascii")
    return ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
            "-EncodedCommand", b64]


def qvm_run_win_argv(name: str) -> List[str]:
    """The argv that reads one Windows qube's process table: QWT's
    ``qubes.VMExec`` called by name (see the section comment). Same flags as
    ``qvm_run_prefix`` otherwise: quiet, piped, never starting the qube, no
    GUI, escape sequences filtered — and no colour: with ``-p`` and the filter
    on, ``qvm-run`` itself writes a colour code before the guest's first byte,
    which would sit in front of the start marker."""
    return ["qvm-run", "-q", "-p", "--no-autostart", "--no-gui",
            "--filter-escape-chars", "--no-colour-output", "--no-colour-stderr",
            "--service", name,
            "qubes.VMExec+" + encode_for_vmexec(win_argv())]


_WIN_ESC_RE = re.compile(r"\\u([0-9a-f]{4})")
_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _win_name(text: str) -> str:
    """A process name from the script: \\uXXXX escapes decoded (they are
    UTF-16 code units: a character outside the BMP comes as a surrogate pair,
    recombined here; a lone surrogate, which GTK refuses, becomes U+FFFD),
    control characters (which only an escape can produce) shown as '?'."""
    units = _WIN_ESC_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    name = units.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    name = "".join("?" if (ord(ch) < 32 or 0x7f <= ord(ch) < 0xa0) else ch
                   for ch in name)
    return name[:_NAME_CAP]


def _bare(line: str) -> str:
    """A marker line without CR, spaces and terminal colour codes."""
    return _CSI_RE.sub("", line).strip()


def parse_windows(text: Optional[str],
                  max_rows: int = MAX_ROWS) -> List[ProcessInfo]:
    """Parse the Windows script's output into ``ProcessInfo`` rows, or [].

    Only the lines between the **last** ``WIN_MARK`` and the ``WIN_END``
    after it count (cmd or PowerShell may print around them); without the
    end line the table was cut off and nothing is used. A row must have
    exactly four tab-separated fields with a numeric PID and only
    ``-``/numbers in the value fields — a garbled or hostile line is skipped,
    never turned into a process. ``-`` is an unknown value (a process whose
    CPU time the qube's user may not read, as in Task Manager).
    """
    lines = [ln.rstrip("\r") for ln in (text or "").splitlines()]
    start = -1
    for i, line in enumerate(lines):
        if _bare(line) == WIN_MARK:
            start = i
    if start < 0:
        return []
    end = -1
    for i in range(start + 1, len(lines)):
        if _bare(lines[i]) == WIN_END:
            end = i
            break
    if end < 0:
        return []
    rows: List[ProcessInfo] = []
    for line in lines[start + 1:end]:
        fields = line.split("\t")
        if len(fields) != 4:
            continue
        pid_s, cpu_s, ws_s, name_s = fields
        if not re.fullmatch(r"\d{1,10}", pid_s):
            continue
        cpu: Optional[float] = None
        if cpu_s != "-":
            if not re.fullmatch(r"\d{1,9}(\.\d)?", cpu_s):
                continue
            cpu = float(cpu_s)
        rss: Optional[int] = None
        if ws_s != "-":
            if not re.fullmatch(r"\d{1,15}", ws_s):
                continue
            rss = int(ws_s) or None
        name = _win_name(name_s.strip())
        if not name:
            continue
        rows.append(ProcessInfo(pid=int(pid_s), name=name, cpu_pct=cpu,
                                rss_kib=rss))
        if len(rows) >= max_rows:
            break
    return rows


def run_qvm(argv: List[str], timeout: float,
            max_out: int = MAX_STDOUT_BYTES,
            max_err: int = MAX_STDERR_BYTES) -> Tuple[int, str, str]:
    """The default runner: ``qvm-run`` in dom0, captured, never raising.

    Returns ``(returncode, stdout, stderr)``. The output is guest-written, so
    it is read **bounded**: stdout past ``max_out`` kills the process and is
    a failure (a cut-off table is not a table), stderr past ``max_err`` is
    read and dropped. Escape sequences are filtered by ``qvm-run`` itself
    (``--filter-escape-chars`` in ``qvm_run_prefix``); we still decode
    leniently.
    """
    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)
    try:
        out, err, failure = _read_bounded(proc, timeout, max_out, max_err)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdout.close()
        proc.stderr.close()
    if failure:
        return 1, "", failure
    return (proc.returncode,
            out.decode("utf-8", "replace"),
            err.decode("utf-8", "replace"))


def _read_bounded(proc: "subprocess.Popen", timeout: float, max_out: int,
                  max_err: int) -> Tuple[bytes, bytes, str]:
    """Drain both pipes until EOF and the process exits, within ``timeout``.

    Returns ``(stdout, stderr, failure)``; ``failure`` is "" on success and a
    one-line reason when the deadline passed or stdout outgrew its cap (the
    caller kills the process either way).
    """
    deadline = time.monotonic() + timeout
    out, err = bytearray(), bytearray()
    with selectors.DefaultSelector() as sel:
        sel.register(proc.stdout, selectors.EVENT_READ, out)
        sel.register(proc.stderr, selectors.EVENT_READ, err)
        while sel.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                return b"", b"", "timed out after %g s" % timeout
            for key, _ in sel.select(left):
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                buf = key.data
                if buf is out:
                    buf += chunk
                    if len(buf) > max_out:
                        return b"", b"", \
                            "output over the %d-byte cap" % max_out
                else:
                    buf += chunk[:max(0, max_err - len(buf))]
    try:
        proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return b"", b"", "timed out after %g s" % timeout
    return bytes(out), bytes(err), ""


def _number(text: str) -> Optional[float]:
    """One of top's numbers, with the locale's decimal comma accepted.

    top formats through ``setlocale()``, so a guest with e.g. ``da_DK`` prints
    ``12,5`` rather than ``12.5``. ``float()`` rejects that, every row's
    ``%CPU`` parsed as unknown, and the column read as a wall of dashes (the
    owner's "%CPU does not get shown"). Both separators are accepted; a
    thousands separator cannot appear in these fields (top prints at most one
    decimal), so replacing every comma is safe.
    """
    if text is None:
        return None
    t = text.strip()
    if t.endswith("%"):
        t = t[:-1].strip()
    if not t:
        return None
    for candidate in (t, t.replace(",", ".")):
        try:
            return float(candidate)
        except ValueError:
            continue
    return None


def _res_kib(text: str) -> Optional[int]:
    """top's RES column: KiB by default ("123456"), or scaled with a suffix
    ("1.2g") when top was asked for human units. An unparseable value is
    None — never a silent zero."""
    t = text.strip().lower()
    if not t:
        return None
    mult = 1
    if t[-1] in ("k", "m", "g", "t"):
        mult = {"k": 1, "m": 1024, "g": 1024 ** 2, "t": 1024 ** 3}[t[-1]]
        t = t[:-1]
    value = _number(t)
    if value is None:
        return None
    return int(value * mult)


def _float_or_none(text: str) -> Optional[float]:
    return _number(text)


def parse_top(text: Optional[str], max_rows: int = MAX_ROWS) -> List[ProcessInfo]:
    """Parse ``top -b`` output into ``ProcessInfo`` rows, or ``[]``.

    The **last** ``PID … COMMAND`` header wins: ``-n 2`` prints two frames
    and only the second one's ``%CPU`` is a real recent delta. Columns are
    located by their header names, so a locale-stable field order or an
    extra column does not shift the values; a row whose width does not match
    the header is skipped (a garbled or hostile line must not become a
    process), and the COMMAND column keeps everything after it, spaces
    included.
    """
    lines = [ln.rstrip("\r") for ln in (text or "").splitlines()]
    header_index = -1
    header: List[str] = []
    for i, line in enumerate(lines):
        fields = line.split()
        if fields and fields[0] == "PID" and "COMMAND" in fields:
            header_index = i
            header = fields
    if header_index < 0:
        return []
    try:
        i_pid = header.index("PID")
        i_cpu = header.index("%CPU")
        i_res = header.index("RES")
        i_cmd = header.index("COMMAND")
    except ValueError:
        return []
    rows: List[ProcessInfo] = []
    for line in lines[header_index + 1:]:
        fields = line.split(None, len(header) - 1)
        if len(fields) != len(header):
            continue
        try:
            pid = int(fields[i_pid])
        except ValueError:
            continue
        name = fields[i_cmd].strip()
        if not name:
            continue
        rss = _res_kib(fields[i_res])
        rows.append(ProcessInfo(
            pid=pid,
            name=name[:_NAME_CAP],
            cpu_pct=_float_or_none(fields[i_cpu]),
            rss_kib=rss if rss is not None and rss > 0 else None))
        if len(rows) >= max_rows:
            break
    return rows


@dataclass(frozen=True)
class GuestProcReading:
    """One guest process reading: the rows (None = none could be read) and a
    one-line note explaining an absence — the pane shows the note, so
    "empty" and "could not read" never look the same."""

    rows: Optional[List[ProcessInfo]]
    note: str = ""


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line[:160]
    return ""


class GuestProcProvider:
    """``ProcessProvider`` for a guest: ``qvm-run`` + the guest's top.

    ``runner`` is injectable (a test passes a fake with the same
    ``(argv, timeout) -> (rc, stdout, stderr)`` shape). The provider never
    raises: every failure becomes a ``GuestProcReading`` with a note.
    """

    def __init__(self, runner: Optional[Callable[..., Tuple[int, str, str]]] = None,
                 timeout: float = 8.0,
                 win_timeout: float = WIN_TIMEOUT_S) -> None:
        self._runner = runner if runner is not None else run_qvm
        self._timeout = timeout
        self._win_timeout = win_timeout
        # qube name -> its ``os`` feature, set from the main thread (the
        # metadata lives there); read here on the poller thread
        self._os: Dict[str, Optional[str]] = {}
        self._os_lock = threading.Lock()

    def set_os(self, name: str, guest_os: Optional[str]) -> None:
        """Tell the provider a qube's ``os`` feature ("Windows" for Qubes
        Windows Tools); called on selection, before the poller targets it."""
        with self._os_lock:
            self._os[name] = guest_os

    def _is_windows(self, name: str) -> bool:
        with self._os_lock:
            return self._os.get(name) == "Windows"

    def rest_after(self, name: str) -> float:
        """Seconds the poller waits after a fetch of ``name`` *ends* (on top
        of its start-to-start interval): 0 for top, ``WIN_REST_S`` for a
        Windows qube."""
        return WIN_REST_S if self._is_windows(name) else 0.0

    def read(self, name: str) -> GuestProcReading:
        if not QUBE_NAME_RE.match(name or ""):
            return GuestProcReading(None, "not a valid qube name")
        windows = self._is_windows(name)
        if windows:
            argv, timeout = qvm_run_win_argv(name), self._win_timeout
        else:
            argv, timeout = qvm_run_argv(name), self._timeout
        try:
            rc, out, err = self._runner(argv, timeout)
        except Exception as exc:  # a runner bug must not kill the poller
            return GuestProcReading(None, "qvm-run failed: %s" % (exc,))
        if rc != 0:
            detail = _first_line(err) or ("exit status %s" % (rc,))
            return GuestProcReading(None, "qvm-run: %s" % detail)
        if windows:
            rows = parse_windows(out)
            if not rows:
                return GuestProcReading(
                    None, "the Windows qube printed no process table "
                          "(PowerShell via Qubes Windows Tools' qubes.VMExec)")
            return GuestProcReading(rows)
        rows = parse_top(out)
        if not rows:
            return GuestProcReading(
                None, "the guest printed no process table (is `top` installed?)")
        return GuestProcReading(rows)

    # -- the pane's seam ------------------------------------------------
    def list(self, name: str) -> Optional[List[ProcessInfo]]:
        return self.read(name).rows


class GuestProcPoller:
    """Poll the **selected** guest's process table on a background thread.

    ``qvm-run`` + ``top -n 2 -d 1`` costs about a second; run on the GUI
    thread it would freeze the window on every tick, and run in the sampling
    loop it would delay every qube's row. So: one fetch at a time, for the
    selected qube only, posted back to the main loop through ``post``
    (``GLib.idle_add`` in the app — injected here so this module stays
    ``gi``-free and ``poll_once`` is unit-testable).

    A target change is fetched immediately; a repeat fetch waits
    ``interval`` seconds from the previous *start* so a slow guest cannot
    queue fetches. ``emit(target, reading)`` runs on the main loop.
    """

    def __init__(self, provider: Readable,
                 emit: Callable[[str, GuestProcReading], object],
                 post: Callable[..., object],
                 interval: float = 1.5,
                 idle_tick: float = 0.2,
                 host_name: str = "dom0",
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._provider = provider
        self._emit = emit
        self._post = post
        self._interval = interval
        self._idle_tick = idle_tick
        self._host = host_name
        self._clock = clock
        self._target: Optional[str] = None
        self._last: Dict[str, float] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- target (called from the main thread on selection) ---------------
    def set_target(self, name: Optional[str]) -> None:
        with self._lock:
            self._target = name
            # one target at a time: forget the other qubes' cadence
            self._last = {k: v for k, v in self._last.items() if k == name}

    def target(self) -> Optional[str]:
        with self._lock:
            return self._target

    # -- lifecycle ------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="qubes-top-guestproc", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=max(2.0, self._provider_timeout() + 1.0))
            self._thread = None

    def _provider_timeout(self) -> float:
        return max(float(getattr(self._provider, "_timeout", 8.0)),
                   float(getattr(self._provider, "_win_timeout", 0.0)))

    # -- the loop -------------------------------------------------------
    def _run(self) -> None:  # pragma: no cover - exercised via poll_once
        while not self._stop.is_set():
            try:
                self.poll_once(time.monotonic())
            except Exception:
                # A poller that dies silently would look like "no data"; the
                # next tick retries instead.
                pass
            self._stop.wait(self._idle_tick)

    def poll_once(self, now: float) -> bool:
        """Fetch once when the target is due. Returns True when a fetch ran.

        Pure decision + one provider call + one ``post``; no thread state is
        touched except the per-target cadence map.
        """
        target = self.target()
        if not target or target == self._host:
            return False
        with self._lock:
            last = self._last.get(target)
            if last is not None and now - last < self._interval:
                return False
            self._last[target] = now
        reading = self._provider.read(target)
        rest_after = getattr(self._provider, "rest_after", None)
        if rest_after is not None:
            rest = float(rest_after(target))
            if rest > 0:
                # due again ``rest`` seconds after this fetch *ended*
                with self._lock:
                    if target in self._last:
                        self._last[target] = max(
                            self._last[target],
                            self._clock() + rest - self._interval)
        self._post(self._emit, target, reading)
        return True
