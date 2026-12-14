#!/usr/bin/env python3

# Electronic Cats
# bombercat.py — DeviceLink: the line-based control protocol client the CLI uses
# to talk to a BomberCat over USB-serial. Mirrors firmware/core/src/SerialControl
# (see docs/NFCGATE_PLAN.md Fase 6). No APDUs travel here — this is the control plane.
# Distributed as-is; no warranty is given.

import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, Iterator, List, Optional

import serial

from .usb_connection import (
    DEFAULT_BAUDRATE,
    DEFAULT_TIMEOUT,
    BomberCatDevice,
    _resolve_device_by_id,
    bombercat_ports,
    describe_devices,
    find_devices,
    open_serial,
)

# Cap on one readline() call so a wedged/noisy firmware emitting continuous
# non-newline bytes can't grow memory without bound; the line protocol never
# legitimately needs anywhere near this much (see M14 in the error-handling
# audit). A read that hits the cap without finding "\n" returns a partial,
# unterminated chunk — the loop keeps going with the next readline() call.
_MAX_LINE_BYTES = 4096

# The readiness line every BomberCat firmware prints once at boot
# (BomberCatControl::begin() / SerialControl::begin()). It LOOKS like a
# command reply ("+OK ..."), and it can land in the middle of a command's
# answer — e.g. right after a reboot, when the board re-announces itself
# while the host is already waiting for the reply to its command. It is never
# the answer to a command, so it is skipped like log noise.
_READY_BANNER = "+OK bombercat ready"


@dataclass
class Response:
    """One command's reply. `data` holds the `:key value` lines by key.

    `data_lines` keeps those same lines (as `"key value"`) in arrival order,
    for replies where one key repeats across records and the dict would
    clobber it — e.g. `mifare results show all`, which concatenates several
    dumps whose `:mifare_dump_sN` keys collide. Most callers only need `data`.
    """

    ok: bool
    message: str = ""
    data: Dict[str, str] = field(default_factory=dict)
    data_lines: List[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.ok


class DeviceError(Exception):
    """A device command failed or the link misbehaved (timeout, closed port)."""


# Substrings the USB/serial layer uses when the PORT went away (the board
# rebooted, was unplugged, or the kernel took the device back) rather than when
# the device refused the command. pyserial's canonical wording is "device
# reports readiness to read but returned no data (device disconnected or
# multiple access on port?)".
_LINK_LOST_MARKERS = (
    "device disconnected",
    "multiple access on port",
    "device reports readiness to read",
    "input/output error",
    "no such file or directory",
    "could not open port",
    "port is closed",
    "that is not open",  # pyserial: "use a port that is not open"
    "unplugged",
    "lost connection",
)


def link_lost(message: str) -> bool:
    """True when an error says the USB link went away, not that the board
    refused the command.

    A BomberCat that reboots (or is unplugged) re-enumerates its CDC, and the
    open file descriptor dies with it: the next read returns EOF and pyserial
    raises "device reports readiness to read but returned no data". That is a
    recoverable situation (re-open the port and retry), so callers need to tell
    it apart from "the command was rejected".
    """
    low = (message or "").lower()
    return any(marker in low for marker in _LINK_LOST_MARKERS)


class DeviceLink:
    """
    Line protocol (see SerialControl.h): send `<cmd> [args]\\n`; read reply lines
    until a `+OK`/`-ERR` terminator, collecting `:key value` data lines. Any line
    without a `:`/`+`/`-` marker is device log noise and is ignored.
    """

    def __init__(
        self,
        port: str,
        baudrate: int = DEFAULT_BAUDRATE,
        timeout: float = DEFAULT_TIMEOUT,
        trace: Optional[Callable[[str, str], None]] = None,
    ):
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self._trace = trace
        self._ser: Optional[serial.Serial] = None

    # -- tracing ---------------------------------------------------------------
    def _tx(self, text: str) -> None:
        if self._trace is not None:
            self._trace("tx", text)

    def _rx(self, text: str) -> None:
        if self._trace is not None:
            self._trace("rx", text)

    # -- lifecycle -----------------------------------------------------------
    def open(self) -> "DeviceLink":
        self._ser = open_serial(self.port, self.baudrate, self.timeout)
        # Let the CDC settle and drop any boot banner / autostart logs so the
        # first command reads its own reply, not stale output.
        time.sleep(0.3)
        self._ser.reset_input_buffer()
        return self

    def close(self) -> None:
        if self._ser is not None:
            self._ser.close()
            self._ser = None

    def reopen(self, ready_timeout: float = 15.0) -> bool:
        """Close and re-open the port, then wait for the board to answer.

        The recovery path for a board that vanished mid-command: a reboot
        re-enumerates the CDC, so the old file descriptor is dead and the link
        has to be built again from scratch. A board that just rebooted needs a
        moment to boot before its REPL answers, so this waits for the
        handshake instead of assuming the port is live.

        Returns True when the board answered `ping` again, False on timeout.
        """
        self.close()
        deadline = time.monotonic() + ready_timeout
        while True:
            try:
                self.open()
            except (serial.SerialException, OSError):
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.5)
                continue
            if self.ping():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.5)

    def __enter__(self) -> "DeviceLink":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    # -- protocol ------------------------------------------------------------
    def command(self, line: str, read_timeout: Optional[float] = None) -> Response:
        """Send one command and parse its reply. Raises DeviceError on timeout."""
        if self._ser is None:
            raise DeviceError("link not open")
        deadline = time.monotonic() + (read_timeout or self.timeout * 4)

        sent = line.strip()
        try:
            self._ser.reset_input_buffer()  # strict req/response: drop stale noise
            self._ser.write((sent + "\n").encode("ascii", "replace"))
            self._ser.flush()
            self._tx(sent)
        except serial.SerialTimeoutException:
            # write_timeout tripped: the device isn't draining its USB-OUT
            # endpoint (wedged firmware / wrong sketch). See usb_connection.py.
            raise DeviceError(
                f"device did not accept {line!r} (write timed out); it may be "
                "wedged or not running the relay firmware"
            )
        except serial.SerialException as e:
            raise DeviceError(f"serial error sending {line!r}: {e}")

        return self._read_reply(deadline, line)

    def command_stream(
        self,
        line: str,
        payload: Iterable[str],
        read_timeout: Optional[float] = None,
    ) -> Response:
        """Send a command, then stream extra lines before reading its reply.

        For the firmware's line-oriented batch inputs (`mifare keys import`):
        the command line, then one `payload` line per key, then a lone `.`
        terminator, then the single `+OK`/`-ERR`. Any non-marker lines the
        firmware prints meanwhile (e.g. the "paste one key per line" prompt)
        are ignored by the reply reader, exactly as in `command`.

        ponytail: writes the whole payload in one flush before reading. Fine
        for the ≤64-key store (well under the USB-CDC buffer); if a future
        batch command streams thousands of lines, interleave write/read.
        """
        if self._ser is None:
            raise DeviceError("link not open")
        deadline = time.monotonic() + (read_timeout or self.timeout * 4)

        sent = line.strip()
        body = "".join(f"{p.strip()}\n" for p in payload) + ".\n"
        try:
            self._ser.reset_input_buffer()  # strict req/response: drop stale noise
            self._ser.write((sent + "\n" + body).encode("ascii", "replace"))
            self._ser.flush()
            self._tx(sent)
        except serial.SerialTimeoutException:
            raise DeviceError(
                f"device did not accept {line!r} (write timed out); it may be "
                "wedged or not running the relay firmware"
            )
        except serial.SerialException as e:
            raise DeviceError(f"serial error sending {line!r}: {e}")

        return self._read_reply(deadline, line)

    def _read_reply(self, deadline: float, line: str) -> Response:
        """Read serial lines until a `+OK`/`-ERR` marker or the deadline.

        Shared by `command` and `command_stream`: collects `:key value` lines
        into `data`, ignores the boot banner and unmarked log noise.
        """
        data: Dict[str, str] = {}
        data_lines: List[str] = []
        while time.monotonic() < deadline:
            try:
                raw = self._ser.readline(_MAX_LINE_BYTES)
            except serial.SerialException as e:
                raise DeviceError(
                    f"the device disconnected while answering {line!r} ({e}) — "
                    "it rebooted or lost USB; re-plug it and retry"
                )
            if not raw:
                continue  # readline timeout tick; keep waiting until deadline
            text = raw.decode("ascii", "replace").strip("\r\n")
            if not text:
                continue
            self._rx(text)
            marker = text[0]
            if marker == ":":
                key, _, value = text[1:].partition(" ")
                data[key] = value
                data_lines.append(text[1:])
            elif marker == "+":  # +OK [message]
                if text == _READY_BANNER:
                    continue  # the boot banner, not this command's reply
                _, _, msg = text.partition(" ")
                return Response(ok=True, message=msg, data=data, data_lines=data_lines)
            elif marker == "-":  # -ERR message
                _, _, msg = text.partition(" ")
                return Response(ok=False, message=msg, data=data, data_lines=data_lines)
            # else: log noise, ignore
        raise DeviceError(f"timed out waiting for a reply to {line!r}")

    def ping(self) -> bool:
        """True if the device answers the handshake (`+OK bombercat`)."""
        try:
            r = self.command("ping", read_timeout=self.timeout)
        except DeviceError:
            return False
        return r.ok and "bombercat" in r.message

    def info(self) -> Response:
        return self.command("info")

    def status(self) -> Response:
        return self.command("status")

    def set(self, key: str, value: str) -> Response:
        return self.command(f"set {key} {value}")

    def save(self) -> Response:
        return self.command("save")

    def run(self) -> Response:
        # 'run' is now non-blocking on the device: it only KICKS OFF the bring-up
        # and replies `+OK accepted` (or `-ERR <reason>`) right away. Progress is
        # observed by polling `status` (see nfcgate/cli.py:run_cmd), so this no
        # longer needs a long window — a normal command timeout is plenty.
        # Keep in sync with NFCGate.ino's async `run` state machine.
        return self.command("run", read_timeout=self.timeout)

    def stop(self) -> Response:
        return self.command("stop")

    def identify(self) -> Response:
        """Blink the device's LED so the user can tell which board is which."""
        return self.command("identify")

    def read_lines(self, duration: float = 1.5) -> List[str]:
        """Passively collect whatever the device prints for up to ``duration``
        seconds and return the non-empty lines. Sends nothing, so it does not
        disturb a running firmware — used for best-effort boot-banner sniffing
        during firmware detection (see firmwares.detect_firmware)."""
        if self._ser is None:
            raise DeviceError("link not open")
        lines: List[str] = []
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            try:
                raw = self._ser.readline(_MAX_LINE_BYTES)
            except serial.SerialException:
                break  # link lost mid-sniff: return whatever we already have
            if not raw:
                continue
            text = raw.decode("ascii", "replace").rstrip("\r\n")
            if text:
                self._rx(text)
                lines.append(text)
        return lines

    def stream(self, yield_empty: bool = False) -> Iterator[str]:
        """Yield decoded serial lines forever (for `monitor`/`tags watch`).
        Read-only; does not send anything, so it does not disturb a running
        relay. With ``yield_empty=True``, also yields `""` on every readline
        timeout tick instead of silently retrying — callers that need to
        honor their own deadline against a device that may stay silent (e.g.
        `tags read` waiting for a card) can check it between empty yields."""
        if self._ser is None:
            raise DeviceError("link not open")
        while True:
            try:
                raw = self._ser.readline(_MAX_LINE_BYTES)
            except serial.SerialException as e:
                # Device unplugged (or otherwise gone) while monitoring.
                raise DeviceError(f"serial link lost: {e}")
            if not raw:
                if yield_empty:
                    yield ""
                continue
            text = raw.decode("ascii", "replace").rstrip("\r\n")
            self._rx(text)
            yield text


# ── Discovery helpers ─────────────────────────────────────────────────────────


def discover_devices(
    baudrate: int = DEFAULT_BAUDRATE, timeout: float = 1.0
) -> List[BomberCatDevice]:
    """Return the numbered BomberCats that answer the handshake.

    Candidates and their IDs come from find_devices(): when any port is
    identified by its USB VID/PID (see usb_connection), only those are
    handshaked — we don't open unrelated serial devices, since opening a port can
    reset some MCUs. If nothing is tagged (e.g. a board mis-flashed to a generic
    Arduino VID/PID), every candidate port is probed instead. IDs are those
    assigned by find_devices(), so a device keeps its number whether or not its
    neighbours answer.
    """
    found: List[BomberCatDevice] = []
    for dev in find_devices():
        try:
            with DeviceLink(dev.port, baudrate, timeout) as link:
                if link.ping():
                    found.append(dev)
        except (serial.SerialException, DeviceError, OSError):
            continue
    return found


def resolve_port(
    preferred: Optional[str] = None,
    device_id: Optional[int] = None,
    baudrate: int = DEFAULT_BAUDRATE,
) -> str:
    """
    Pick the port to talk to:

      * `preferred` (--port) wins — used as-is, no enumeration.
      * `device_id` (--device/-d) selects one of the numbered devices reported by
        `bombercat device list`, without handshaking the others.
      * otherwise auto-detect by handshake: exactly one BomberCat -> that port;
        zero or many -> DeviceError telling the user to pass -d/--port.
    """
    if preferred and device_id is not None:
        raise DeviceError(
            "--port and --device are mutually exclusive; " "pass one or the other"
        )
    if preferred:
        return preferred

    if device_id is not None:
        return _resolve_device_by_id(device_id, DeviceError).port

    devices = discover_devices(baudrate)
    if len(devices) == 1:
        return devices[0].port
    if len(devices) > 1:
        raise DeviceError(
            f"multiple BomberCats found ({describe_devices(devices)}); "
            "pass --device/-d <id> (or --port)"
        )

    # None answered. If USB still shows a BomberCat by VID/PID, the board is
    # there but its firmware isn't serving the control REPL — point the user at
    # that instead of a bare "not found".
    tagged = bombercat_ports()
    if len(tagged) == 1:
        p = tagged[0]
        raise DeviceError(
            f"a BomberCat is connected at {p.device} (USB {p.hwid}) but it did "
            "not answer the handshake — check what's flashed with:  "
            "bombercat status"
        )
    if len(tagged) > 1:
        raise DeviceError(
            f"BomberCats detected by USB id ({describe_devices()}) but none "
            "answered the handshake; pass --device/-d <id> and check the "
            "firmware"
        )
    raise DeviceError("no BomberCat found; pass --port (e.g. --port /dev/ttyACM0)")
