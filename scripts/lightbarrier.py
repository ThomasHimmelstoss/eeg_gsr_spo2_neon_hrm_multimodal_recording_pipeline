"""Receive and timestamp events from the Arduino/Ethernet light barrier.

Protocol of the unit on hand (192.168.1.204 -> PC 192.168.1.102, UDP 1204; observed
2026-12-01): a continuous stream of 1-byte UDP packets, one every ~5.9 ms:

* ``b"a"`` (0x61) while the beam is broken,
* ``b"n"`` (0x6e) while the beam is intact (doubles as a heartbeat).

The supplied .ino (firmware/) sends only the ``a`` packets and stays silent while the
beam is intact; that variant is handled too.

This module

* timestamps every packet on the PC immediately after receipt,
* turns the stream into edges:
  ``break`` = first ``a`` after the beam was intact;
  ``clear`` = first ``n`` of an ``n`` run lasting at least ``gap_s``. Shorter reopenings
  (sensor chatter at the edges, light through car windows) are merged into the pass.
  Without ``n`` packets (old firmware), ``clear`` = last ``a`` before ``gap_s`` of
  silence. Either way the clear event is emitted ``gap_s`` late but carries the time of
  the actual edge,
* watches the heartbeat: ``alive`` becomes False (and a warning is logged) when the board
  falls silent for ``silence_warn_s`` (unplugged, power, link dropout),
* hands events to callbacks (run on the receiver thread, lowest latency), a queue
  (for polling from your experiment loop), an optional CSV log and an optional LSL
  marker stream (``pip install pylsl``).

Typical use::

    from lightbarrier import LightBarrier

    with LightBarrier(lsl=True, csv_path="session01_barrier.csv") as lb:
        if not lb.wait_alive(timeout=2):
            raise RuntimeError("light barrier not sending")
        ev = lb.wait_for_break(timeout=60)      # blocks until the car breaks the beam
        if ev:
            print("car at barrier", ev.t, ev.t_lsl)

or with a callback (e.g. to start a tone with minimal delay)::

    lb = LightBarrier(on_event=lambda ev: ev.kind == "break" and play_s1())
    lb.start(); ...; lb.stop()

Run ``python lightbarrier.py`` to monitor the barrier from the command line: it prints
``barrier break`` once per second while the beam is broken and nothing otherwise
(``--events`` prints every edge with its timing instead).

For recordings: ``python lightbarrier.py --lsl --csv logs/lightbarrier.csv`` (or
``start_lightbarrier.bat``) publishes the LSL marker stream ``LightBarrier`` with the
markers ``break``, ``clear``, ``signal_lost`` and ``signal_ok`` (see MARKER_MEANINGS); the
LabRecorder saves them into the XDF. Markers are the edges, not the once-per-second lines.
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import logging
import multiprocessing as mp
import os
import queue
import socket
import threading
import time
from dataclasses import asdict, dataclass, fields
from typing import Callable, Optional

__all__ = ["BarrierEvent", "LightBarrier", "DEFAULT_PORT", "DEFAULT_ARDUINO_IP",
           "DEFAULT_PC_IP", "BROKEN", "INTACT", "MARKER_MEANINGS"]

log = logging.getLogger("lightbarrier")

# Values of the unit actually on hand, observed with Wireshark on 2026-12-01. They differ
# from the supplied .ino (ip .205, port 1205, target .223); the sticker (192.168.50.151)
# is outdated.
DEFAULT_PORT = 1204                   # UDP destination port the board sends to
DEFAULT_ARDUINO_IP = "192.168.1.204"  # the board  (the PC must be 192.168.1.102)
DEFAULT_PC_IP = "192.168.1.102"       # target IP built into the board's firmware
BROKEN = b"a"                         # 0x61: beam broken
INTACT = b"n"                         # 0x6e: beam intact (not sent by the supplied .ino)

# Strings in the LSL marker stream (also stored in the stream's XDF header)
MARKER_MEANINGS = {
    "break": "beam interrupted (object enters); time of the first 'a' packet",
    "clear": "beam intact again for >= gap_s (object gone); time of the first 'n' "
             "packet of that intact run (old firmware: last 'a' packet)",
    "signal_lost": "no packets for silence_warn_s (cable, power, link); time of the "
                   "last packet received",
    "signal_ok": "barrier sends (heartbeat seen at start or again after signal_lost); "
                 "time of that packet",
}

try:  # optional: LSL clock + marker outlet
    import pylsl as _pylsl
except ImportError:  # pragma: no cover - depends on the machine
    _pylsl = None


@dataclass(frozen=True)
class BarrierEvent:
    """One edge of the beam state, timestamped on the PC at packet receipt.

    ``t`` is ``time.perf_counter()`` (monotonic, system-wide; use it for intervals),
    ``t_wall`` is ``time.time()`` (Unix epoch, for logs), ``t_lsl`` is
    ``pylsl.local_clock()`` (None if pylsl is not installed; use it to align with other
    LSL streams). ``break`` carries the receipt time of the first ``a`` packet; ``clear``
    that of the first ``n`` packet of the final intact run (or, without ``n`` packets,
    of the last ``a`` packet). The true edge lies within one packet period (~6 ms) before.
    """

    kind: str                  # "break" or "clear"
    t: float
    t_wall: float
    t_lsl: Optional[float]
    pass_index: int            # 1, 2, 3 ... counts breaks since start()
    n_packets: int             # "a" packets in this pass so far (1 for "break")
    duration: Optional[float]  # "clear" only: clear minus break time, seconds
    sender: str                # IP the packets came from


Listener = Callable[[BarrierEvent], None]


class LightBarrier:
    """Background UDP receiver that turns light-barrier packets into events.

    Parameters
    ----------
    port : UDP port to listen on (default 1204, this unit). ``0`` picks a free port (tests).
    bind : local address to bind; ``"0.0.0.0"`` = all network adapters.
    sender : if given, ignore packets from any other IP (e.g. ``DEFAULT_ARDUINO_IP``).
    gap_s : the beam must stay intact this long to end a pass. Must exceed the longest
        reopening *within* one object (sensor chatter: <= 18 ms measured with a hand;
        car windows: to be measured in the pilot) and stay below the shortest pause
        *between* two objects. 0.25 s is a starting value.
    silence_warn_s : no packet for this long -> ``alive`` = False and a warning (only
        once ``n`` heartbeat packets have been seen; the old firmware is silent when
        the beam is intact, so silence means nothing there).
    stuck_warn_s : log a warning if the beam stays broken this long (misalignment).
    on_event : optional callback, same as ``add_listener``.
    lsl : publish a string marker stream (needs ``pylsl``).
    lsl_name : name of that LSL stream.
    csv_path : append every event to this CSV file.
    raw_csv_path : append every single packet (t, t_wall, t_lsl, sender, payload) to this CSV.
    use_process : receive and timestamp in a separate process. In the default thread
        mode, a host script that busy-waits (e.g. PsychoPy ``core.wait``) can delay
        timestamps by ~5 ms (Python's GIL switch interval); a process is immune. The
        CSV/LSL outputs are written by that process; listeners and the queue work as
        usual in yours. On Windows your main script then needs the usual
        ``if __name__ == "__main__":`` guard.
    broken_payload, intact_payload : the two packet contents (defaults ``b"a"``, ``b"n"``).
        Packets with other contents are counted in ``packets_unknown`` and ignored.
    """

    def __init__(
        self,
        port: int = DEFAULT_PORT,
        bind: str = "0.0.0.0",
        sender: Optional[str] = None,
        gap_s: float = 0.25,
        silence_warn_s: float = 0.5,
        stuck_warn_s: float = 5.0,
        on_event: Optional[Listener] = None,
        lsl: bool = False,
        lsl_name: str = "LightBarrier",
        csv_path: Optional[str] = None,
        raw_csv_path: Optional[str] = None,
        use_process: bool = False,
        broken_payload: bytes = BROKEN,
        intact_payload: bytes = INTACT,
    ) -> None:
        if gap_s <= 0:
            raise ValueError("gap_s must be > 0")
        if lsl and _pylsl is None:
            raise RuntimeError("lsl=True needs pylsl: pip install pylsl")
        self._req_port = port
        self._bind = bind
        self.sender = sender
        self.gap_s = gap_s
        self.silence_warn_s = silence_warn_s
        self.stuck_warn_s = stuck_warn_s
        self.broken_payload = broken_payload
        self.intact_payload = intact_payload
        self._listeners: list[Listener] = [on_event] if on_event else []
        self._use_lsl = lsl
        self._lsl_name = lsl_name
        self._csv_path = csv_path
        self._raw_csv_path = raw_csv_path
        self._use_process = use_process
        self._child_kwargs = dict(
            port=port, bind=bind, sender=sender, gap_s=gap_s,
            silence_warn_s=silence_warn_s, stuck_warn_s=stuck_warn_s, lsl=lsl,
            lsl_name=lsl_name, csv_path=csv_path, raw_csv_path=raw_csv_path,
            broken_payload=broken_payload, intact_payload=intact_payload)
        self._proc = None
        self._proc_q = None
        self._proc_stop = None
        self._bound_port: Optional[int] = None

        self.events: "queue.Queue[BarrierEvent]" = queue.Queue()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._alive_changed = threading.Condition()

        # state (written by the receiver thread only)
        self._blocked = False
        self._first: Optional[tuple[float, float, Optional[float]]] = None  # break stamp
        self._last: Optional[tuple[float, float, Optional[float]]] = None   # last "a"
        self._pending: Optional[tuple[float, float, Optional[float]]] = None  # 1st "n" of run
        self._last_any: Optional[float] = None
        self._last_stamp: Optional[tuple[float, float, Optional[float]]] = None
        self._last_sender = ""
        self._n_in_pass = 0
        self._stuck_warned = False
        self._heartbeat = False
        self._alive: Optional[bool] = None
        self._on_status: Optional[Callable[[bool], None]] = None  # process-mode hook
        self.passes = 0
        self.packets_received = 0
        self.packets_ignored = 0
        self.packets_unknown = 0
        self.payload_counts: dict[str, int] = {}

        self._outlet = None
        self._csv_file = self._csv = None
        self._raw_file = self._raw = None

    # ------------------------------------------------------------------ public API
    @property
    def port(self) -> int:
        """The UDP port actually bound (useful with ``port=0``)."""
        if self._sock is not None:
            return self._sock.getsockname()[1]
        return self._bound_port if self._bound_port is not None else self._req_port

    @property
    def blocked(self) -> bool:
        """True while a pass is in progress (from ``break`` until ``clear`` is emitted)."""
        return self._blocked

    @property
    def alive(self) -> Optional[bool]:
        """True while heartbeat packets arrive, False after ``silence_warn_s`` without any,
        None before the first ``n`` packet (or forever with the old firmware)."""
        return self._alive

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def add_listener(self, fn: Listener) -> None:
        """Call ``fn(event)`` on the receiver thread for every event. Keep it fast."""
        with self._lock:
            self._listeners.append(fn)

    def remove_listener(self, fn: Listener) -> None:
        with self._lock:
            self._listeners.remove(fn)

    def start(self) -> "LightBarrier":
        if self.running:
            return self
        if self._use_process:
            return self._start_process()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        try:
            sock.bind((self._bind, self._req_port))
        except OSError as e:
            sock.close()
            raise OSError(
                f"cannot bind UDP {self._bind}:{self._req_port} ({e}). Is another "
                "program (or a second LightBarrier) already listening on this port?"
            ) from e
        sock.settimeout(0.005)  # poll interval for pass ends and silence
        self._sock = sock
        self._open_outputs()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="LightBarrier", daemon=True)
        self._thread.start()
        log.info("listening on UDP %s:%d", self._bind, self.port)
        return self

    def stop(self) -> None:
        if self._proc is not None:
            self._proc_stop.set()
            if self._thread is not None:
                self._thread.join(timeout=3.0)  # forwarder ends on the child's sentinel
                self._thread = None
            self._proc.join(timeout=3.0)
            if self._proc.is_alive():
                self._proc.terminate()
            self._proc = None
            return
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._sock is not None:
            self._sock.close()
            self._sock = None
        for f in (self._csv_file, self._raw_file):
            if f is not None:
                f.close()
        self._csv_file = self._csv = self._raw_file = self._raw = None
        self._outlet = None

    def __enter__(self) -> "LightBarrier":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    def get_event(self, timeout: Optional[float] = None) -> Optional[BarrierEvent]:
        """Next queued event (break or clear), or None after ``timeout`` seconds."""
        try:
            return self.events.get(timeout=timeout)
        except queue.Empty:
            return None

    def wait_for_break(self, timeout: Optional[float] = None) -> Optional[BarrierEvent]:
        """Block until the next ``break`` event (queued clears are discarded)."""
        deadline = None if timeout is None else time.perf_counter() + timeout
        while True:
            remaining = None if deadline is None else max(0.0, deadline - time.perf_counter())
            ev = self.get_event(remaining)
            if ev is None or ev.kind == "break":
                return ev

    def wait_alive(self, timeout: float = 2.0) -> bool:
        """Block until heartbeat packets arrive (``alive`` is True); False on timeout.
        Use it as a pre-session/pre-trial check. Always False with the old firmware."""
        deadline = time.perf_counter() + timeout
        with self._alive_changed:
            while self._alive is not True:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    return False
                self._alive_changed.wait(remaining)
        return True

    def flush(self) -> int:
        """Drop queued events (e.g. before a trial starts). Returns how many."""
        n = 0
        while True:
            try:
                self.events.get_nowait()
                n += 1
            except queue.Empty:
                return n

    # ------------------------------------------------------------------ internals
    @staticmethod
    def _now() -> tuple[float, float, Optional[float]]:
        t = time.perf_counter()
        tw = time.time()
        tl = _pylsl.local_clock() if _pylsl is not None else None
        return t, tw, tl

    def _open_outputs(self) -> None:
        if self._use_lsl:
            info = _pylsl.StreamInfo(
                self._lsl_name, "Markers", 1, _pylsl.IRREGULAR_RATE,
                _pylsl.cf_string, f"lightbarrier-{self.port}",
            )
            # documentation that travels with the XDF
            desc = info.desc()
            desc.append_child_value("device", "Arduino/Ethernet light barrier (UDP)")
            desc.append_child_value("udp_port", str(self.port))
            desc.append_child_value("gap_s", str(self.gap_s))
            desc.append_child_value("silence_warn_s", str(self.silence_warn_s))
            desc.append_child_value("timestamps", "PC receipt time of the packet; the "
                                    "true edge lies within one packet period (~6 ms) before")
            ch = desc.append_child("channels").append_child("channel")
            ch.append_child_value("label", "event")
            ch.append_child_value("type", "Marker")
            mk = desc.append_child("markers")
            for name, meaning in MARKER_MEANINGS.items():
                m = mk.append_child("marker")
                m.append_child_value("value", name)
                m.append_child_value("meaning", meaning)
            self._outlet = _pylsl.StreamOutlet(info)
        for path in (self._csv_path, self._raw_csv_path):
            if path and os.path.dirname(path):
                os.makedirs(os.path.dirname(path), exist_ok=True)
        if self._csv_path:
            self._csv_file = open(self._csv_path, "a", newline="", encoding="utf-8")
            self._csv = csv.DictWriter(
                self._csv_file, fieldnames=[f.name for f in fields(BarrierEvent)])
            if self._csv_file.tell() == 0:
                self._csv.writeheader()
        if self._raw_csv_path:
            self._raw_file = open(self._raw_csv_path, "a", newline="", encoding="utf-8")
            self._raw = csv.writer(self._raw_file)
            if self._raw_file.tell() == 0:
                self._raw.writerow(["t", "t_wall", "t_lsl", "sender", "payload"])

    def _run(self) -> None:
        sock = self._sock
        last_flush = time.perf_counter()
        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(256)
                stamp = self._now()  # first thing after receipt
            except socket.timeout:
                self._tick(time.perf_counter())
                continue
            except ConnectionResetError:  # Windows ICMP quirk; harmless for a receiver
                continue
            except OSError:
                if self._stop.is_set():
                    break
                log.exception("socket error")
                continue
            if self.sender is not None and addr[0] != self.sender:
                self.packets_ignored += 1
                self._tick(stamp[0])
                continue
            self._on_packet(stamp, addr[0], data)
            if self._raw_file is not None and stamp[0] - last_flush > 1.0:
                self._raw_file.flush()  # the "n" stream never pauses: flush once a second
                last_flush = stamp[0]

    def _tick(self, now: float) -> None:
        self._check_end(now)
        if self._alive and now - self._last_any > self.silence_warn_s:
            self._set_alive(False, self._last_stamp)

    def _on_packet(self, stamp, sender: str, data: bytes) -> None:
        self.packets_received += 1
        key = data.hex()
        self.payload_counts[key] = self.payload_counts.get(key, 0) + 1
        if self._raw is not None:
            self._raw.writerow([f"{stamp[0]:.6f}", f"{stamp[1]:.6f}",
                                "" if stamp[2] is None else f"{stamp[2]:.6f}",
                                sender, key])
        self._last_any = stamp[0]
        self._last_stamp = stamp
        self._last_sender = sender
        # a silence that the poll loop has not yet noticed still ends the previous pass
        self._check_end(stamp[0])

        if data == self.broken_payload:
            broken = True
        elif data == self.intact_payload:
            broken = False
            self._heartbeat = True
        else:
            self.packets_unknown += 1
            return
        if self._heartbeat and self._alive is not True:
            self._set_alive(True, stamp)

        if broken:
            self._pending = None  # a short reopening is over: same pass continues
            if not self._blocked:
                self._blocked = True
                self.passes += 1
                self._first = self._last = stamp
                self._n_in_pass = 1
                self._last_sender = sender
                self._stuck_warned = False
                self._emit(BarrierEvent("break", stamp[0], stamp[1], stamp[2],
                                        self.passes, 1, None, sender))
            else:
                self._last = stamp
                self._n_in_pass += 1
                if (not self._stuck_warned and self.stuck_warn_s
                        and stamp[0] - self._first[0] > self.stuck_warn_s):
                    self._stuck_warned = True
                    log.warning("beam broken for > %.1f s: object in the beam or "
                                "barrier misaligned?", self.stuck_warn_s)
        elif self._blocked:
            if self._pending is None:
                self._pending = stamp  # candidate clear edge
            self._check_end(stamp[0])

    def _check_end(self, now: float) -> None:
        if not self._blocked:
            return
        if self._pending is not None:
            if now - self._pending[0] >= self.gap_s:
                self._end_pass(self._pending)
        elif not self._heartbeat and now - self._last[0] > self.gap_s:
            # old firmware: silence means intact. With the heartbeat firmware silence
            # means "state unknown" (dropout): keep the pass open, `alive` reports it.
            self._end_pass(self._last)

    def _end_pass(self, stamp) -> None:
        self._blocked = False
        self._pending = None
        t, tw, tl = stamp
        self._emit(BarrierEvent("clear", t, tw, tl, self.passes, self._n_in_pass,
                                t - self._first[0], self._last_sender))

    def _set_alive(self, value: bool, stamp) -> None:
        prev = self._alive
        with self._alive_changed:
            self._alive = value
            self._alive_changed.notify_all()
        # status into the recording too, so dropouts are visible in the XDF / CSV
        kind = "signal_ok" if value else "signal_lost"
        if self._outlet is not None:
            self._outlet.push_sample([kind], stamp[2])
        if self._csv is not None:
            self._csv.writerow({"kind": kind, "t": stamp[0], "t_wall": stamp[1],
                                "t_lsl": stamp[2], "pass_index": self.passes,
                                "sender": self._last_sender})
            self._csv_file.flush()
        if value is False:
            log.warning("no packets from the light barrier for > %.1f s: unplugged, "
                        "no power or link dropout?", self.silence_warn_s)
        elif prev is False:
            log.warning("light barrier sends again")
        else:
            log.info("heartbeat detected: light barrier is sending")
        if self._on_status is not None:
            self._on_status(value)

    def _emit(self, ev: BarrierEvent) -> None:
        if self._outlet is not None:
            self._outlet.push_sample([ev.kind], ev.t_lsl)
        if self._csv is not None:
            self._csv.writerow(asdict(ev))
            self._csv_file.flush()
        if self._raw_file is not None:
            self._raw_file.flush()
        self._dispatch(ev)

    def _dispatch(self, ev: BarrierEvent) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(ev)
            except Exception:  # a broken callback must not kill the receiver
                log.exception("listener %r failed", fn)
        self.events.put(ev)

    # -------------------------------------------------------------- process mode
    def _start_process(self) -> "LightBarrier":
        ctx = mp.get_context("spawn")  # same behaviour on Windows and Linux
        self._proc_q = ctx.Queue()
        self._proc_stop = ctx.Event()
        self._proc = ctx.Process(target=_child_main, name="LightBarrier",
                                 args=(self._child_kwargs, self._proc_q, self._proc_stop),
                                 daemon=True)
        self._proc.start()
        try:
            msg = self._proc_q.get(timeout=15)
        except queue.Empty:
            self._proc.terminate()
            self._proc = None
            raise RuntimeError("light-barrier process did not start")
        if isinstance(msg, BaseException):
            self._proc.join()
            self._proc = None
            raise msg
        self._bound_port = msg[1]
        self._thread = threading.Thread(target=self._forward, name="LightBarrierFwd",
                                        daemon=True)
        self._thread.start()
        log.info("listening on UDP %s:%d (separate process)", self._bind, self.port)
        return self

    def _forward(self) -> None:
        while True:
            msg = self._proc_q.get()
            if msg is None:
                return
            if isinstance(msg, tuple):
                if msg[0] == "stats":
                    (self.passes, self.packets_received, self.packets_ignored,
                     self.packets_unknown, self.payload_counts) = msg[1:]
                elif msg[0] == "alive":
                    with self._alive_changed:
                        self._alive = msg[1]
                        self._alive_changed.notify_all()
                continue
            self._blocked = msg.kind == "break"
            self.passes = max(self.passes, msg.pass_index)
            self._dispatch(msg)


def _child_main(kwargs, q, stop) -> None:
    """Entry point of the receiver process (process mode)."""
    lb = LightBarrier(on_event=q.put, **kwargs)
    lb._on_status = lambda v: q.put(("alive", v))
    try:
        lb.start()
    except BaseException as e:  # report bind/LSL errors to the parent
        q.put(e)
        return
    q.put(("ready", lb.port))
    stop.wait()
    lb.stop()
    q.put(("stats", lb.passes, lb.packets_received, lb.packets_ignored,
           lb.packets_unknown, dict(lb.payload_counts)))
    q.put(None)


# ---------------------------------------------------------------------- CLI monitor
def _clock(t_wall: float) -> str:
    return _dt.datetime.fromtimestamp(t_wall).strftime("%H:%M:%S.%f")[:-3]


def _main(argv=None) -> None:
    p = argparse.ArgumentParser(
        description="Monitor the UDP light barrier. Default output: 'barrier break' once "
                    "per second while the beam is broken, nothing otherwise.")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--bind", default="0.0.0.0")
    p.add_argument("--sender", default=None,
                   help=f"accept packets only from this IP (e.g. {DEFAULT_ARDUINO_IP})")
    p.add_argument("--gap", type=float, default=0.25,
                   help="intact time that ends a pass [s]")
    p.add_argument("--events", action="store_true",
                   help="print every break/clear with timing instead")
    p.add_argument("--lsl", action="store_true", help="publish an LSL marker stream")
    p.add_argument("--lsl-name", default="LightBarrier", help="name of that LSL stream")
    p.add_argument("--csv", default=None, help="append events to this CSV")
    p.add_argument("--raw", default=None, help="append every packet to this CSV")
    p.add_argument("--process", action="store_true",
                   help="receive in a separate process (as use_process=True)")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO if a.events else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(message)s")

    lb = LightBarrier(port=a.port, bind=a.bind, sender=a.sender, gap_s=a.gap,
                      lsl=a.lsl, lsl_name=a.lsl_name, csv_path=a.csv, raw_csv_path=a.raw,
                      use_process=a.process)
    t_start = time.perf_counter()
    with lb:
        print(f"Listening on UDP {a.bind}:{lb.port}. Ctrl+C to quit.")
        if a.lsl:
            print(f"LSL marker stream '{a.lsl_name}' (type Markers) is open: "
                  f"{', '.join(MARKER_MEANINGS)}. LabRecorder: Update, tick it, Record.")
        if a.csv:
            print(f"Backup CSV: {os.path.abspath(a.csv)}")
        t0 = None
        next_print = None  # perf_counter time of the next "barrier break" line
        seen_alive = False  # first heartbeat reported?
        hint_at = time.perf_counter() + 3.0  # when to complain about missing packets
        try:
            while True:
                ev = lb.get_event(timeout=0.02)
                # status lines, so you can see that the barrier is actually sending
                if not seen_alive and lb.alive:
                    seen_alive = True
                    print(f"{_clock(time.time())}  light barrier is sending "
                          "(heartbeat OK). Waiting for breaks ...", flush=True)
                elif (not seen_alive and hint_at is not None
                      and time.perf_counter() > hint_at):
                    hint_at = None
                    print("No heartbeat yet: barrier powered? Cable in the adapter with "
                          f"{DEFAULT_PC_IP}? (Old firmware without heartbeat: ignore.)",
                          flush=True)
                if a.events:
                    if ev is None:
                        continue
                    t0 = ev.t if t0 is None else t0
                    extra = (f"  duration {ev.duration * 1000:7.1f} ms, {ev.n_packets} packets"
                             if ev.kind == "clear" else "")
                    print(f"[{ev.t - t0:10.4f} s] pass {ev.pass_index:4d} {ev.kind:5s} "
                          f"from {ev.sender}{extra}")
                    continue
                if ev is not None and ev.kind == "break":
                    print(f"{_clock(ev.t_wall)}  barrier break", flush=True)
                    next_print = ev.t + 1.0
                elif ev is not None and ev.kind == "clear":
                    next_print = None
                elif next_print is not None and time.perf_counter() >= next_print:
                    print(f"{_clock(time.time())}  barrier break", flush=True)
                    next_print += 1.0
        except KeyboardInterrupt:
            pass
    elapsed = max(time.perf_counter() - t_start, 1e-9)
    counts = ", ".join(f"{k}: {v} ({v / elapsed:.0f}/s)"
                       for k, v in sorted(lb.payload_counts.items())) or "none"
    print(f"{lb.passes} passes, {lb.packets_received} packets [{counts}], "
          f"{lb.packets_ignored} from other senders.")


if __name__ == "__main__":
    _main()
