#!/usr/bin/env python3

# Electronic Cats
# conftest.py — shared fixtures for the pytest unit suite (tools/tests/test_*.py).
#
# The unit tests never touch hardware: every test drives the CLI through Click's
# CliRunner with the serial layer replaced by the fakes below, so the whole
# command surface (docs/NFCGATE_PLAN.md Fase 6/8) can be exercised on a host
# with no BomberCat attached. The end-to-end *_hosttest.py scripts still cover
# the protocol against a real pty.
#
# Run:  pytest tools/tests

import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

import pytest
from click.testing import CliRunner

# tools/tests/conftest.py -> tools/ on sys.path, so `modules.*` imports resolve
# the same way they do for bombercat.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import modules.utils.detection_cli as detection_cli  # noqa: E402
from modules.core.bombercat import DeviceError, Response  # noqa: E402
from modules.core.ensure_firmware import EnsureOutcome  # noqa: E402
from modules.core.usb_connection import BomberCatDevice, PortInfo  # noqa: E402

# ── Fakes ────────────────────────────────────────────────────────────────────


class FakeSerial:
    """A `serial.Serial` stand-in scripted with the lines a device would reply.

    ``script`` maps a command line (or its first word) to the raw lines the
    firmware answers with; anything unscripted gets ``-ERR unknown command``,
    as SerialControl does. ``readline`` returns b"" once a reply is exhausted,
    which is exactly what a real port does when its read timeout ticks.
    """

    def __init__(
        self,
        script: Optional[Dict[str, Iterable[str]]] = None,
        write_error: Optional[Exception] = None,
        read_error: Optional[Exception] = None,
    ):
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.write_error = write_error
        self.read_error = read_error
        self.written: List[str] = []
        self.pending: List[bytes] = []
        self.closed = False
        self.resets = 0
        self.readline_sizes: List[int] = []

    # -- serial.Serial API used by DeviceLink --------------------------------
    def reset_input_buffer(self) -> None:
        self.resets += 1
        self.pending.clear()

    def write(self, data: bytes) -> int:
        if self.write_error is not None:
            raise self.write_error
        line = data.decode("ascii", "replace").strip()
        self.written.append(line)
        self.pending.extend(
            (reply + "\r\n").encode() for reply in self._reply_for(line)
        )
        return len(data)

    def flush(self) -> None:
        pass

    def readline(self, size: int = -1) -> bytes:
        self.readline_sizes.append(size)
        if self.read_error is not None:
            raise self.read_error
        return self.pending.pop(0) if self.pending else b""

    def close(self) -> None:
        self.closed = True

    # -- helpers -------------------------------------------------------------
    def _reply_for(self, line: str) -> List[str]:
        for key in (line, line.split(" ")[0]):
            if key in self.script:
                return self.script[key]
        return ["-ERR unknown command"]

    def feed(self, *lines: str) -> None:
        """Queue unsolicited lines (device logs, `:apdu` events) for `stream`."""
        self.pending.extend((line + "\r\n").encode() for line in lines)


class FakeLink:
    """A `DeviceLink` stand-in for the command-level tests.

    ``responses`` maps a command line (or its first word) to what `command`
    should return: a ``Response``, an ``Exception`` to raise, or a list used as
    a queue (the last entry repeats, so a `status` poll can report progress and
    then settle). Unscripted commands succeed, which keeps a test's script to
    just the commands it actually cares about.
    """

    def __init__(
        self,
        responses: Optional[Dict[str, object]] = None,
        ping_ok: bool = True,
        stream_lines: Iterable[str] = (),
        port: str = "/dev/fake0",
        trace=None,
    ):
        self.port = port
        self.responses = dict(responses or {})
        self.ping_ok = ping_ok
        # Kept as given (not listified): a generator lets a test raise from
        # inside the stream, e.g. the Ctrl-C a `monitor` run must survive.
        self.stream_lines = stream_lines
        self.sent: List[str] = []
        self.opened = False
        self.closed = False
        self.reopened = 0
        # Mirrors DeviceLink's tx/rx hook so tests can drive a real
        # `make_tracer` through the fake, the way `tags read/watch` do.
        self._trace = trace

    # -- lifecycle -----------------------------------------------------------
    def open(self) -> "FakeLink":
        self.opened = True
        return self

    def close(self) -> None:
        self.closed = True

    def reopen(self, ready_timeout: float = 15.0) -> bool:
        """Stand-in for DeviceLink.reopen(): the fake never really loses the
        board, so it just reports it back (and counts the attempt)."""
        self.reopened += 1
        return self.ping_ok

    def __enter__(self) -> "FakeLink":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    # -- protocol ------------------------------------------------------------
    def command(self, line: str, read_timeout: Optional[float] = None) -> Response:
        line = line.strip()
        self.sent.append(line)
        if self._trace is not None:
            self._trace("tx", line)
        for key in (line, line.split(" ")[0]):
            if key in self.responses:
                return self._resolve(self.responses[key])
        return Response(ok=True)

    def command_stream(
        self, line: str, payload, read_timeout: Optional[float] = None
    ) -> Response:
        """Mirror DeviceLink.command_stream: record the command and each
        streamed payload line in `self.sent`, then answer like `command`."""
        line = line.strip()
        self.sent.append(line)
        for p in payload:
            self.sent.append(p.strip())
        if self._trace is not None:
            self._trace("tx", line)
        for key in (line, line.split(" ")[0]):
            if key in self.responses:
                return self._resolve(self.responses[key])
        return Response(ok=True)

    def _resolve(self, value) -> Response:
        if isinstance(value, list):
            value = value.pop(0) if len(value) > 1 else value[0]
        if isinstance(value, Exception):
            raise value
        return value

    def ping(self) -> bool:
        return self.ping_ok

    def info(self) -> Response:
        return self.command("info")

    def status(self) -> Response:
        return self.command("status")

    def set(self, key: str, value: str) -> Response:
        return self.command(f"set {key} {value}")

    def save(self) -> Response:
        return self.command("save")

    def run(self) -> Response:
        return self.command("run")

    def stop(self) -> Response:
        return self.command("stop")

    def identify(self) -> Response:
        return self.command("identify")

    def read_lines(self, duration: float = 1.5) -> List[str]:
        """Passive banner sniff stand-in: hand back the scripted stream lines."""
        return list(self.stream_lines)

    def stream(self, yield_empty: bool = False) -> Iterator[str]:
        for line in self.stream_lines:
            if line and self._trace is not None:
                self._trace("rx", line)
            yield line


# ── Fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def link() -> FakeLink:
    """A device that answers the handshake and accepts every command."""
    return FakeLink()


@pytest.fixture
def use_link(monkeypatch):
    """Point a CLI module's device access at a FakeLink.

    Patches the module's ``resolve_port``/``DeviceLink`` (the two names every
    command reaches the hardware through), so the command under test runs its
    real logic against the fake.

    A `requires=<capability>` session (docs/AUTOFLASH_PLAN.md F4b) never goes
    through `resolve_port`/`DeviceLink` for its detection step — `device_session`
    calls `resolve_status_port`/`ensure_firmware` first, which would otherwise
    open a real serial port. `use_link` stands up a board that already has
    the right firmware, so that step is stubbed here too: `resolve_status_port`
    lands straight on `target`, and `ensure_firmware` reports it as already
    satisfied (`flashed=False`) without probing or flashing anything. This is
    unconditional (not gated on which module is being patched) because
    `resolve_status_port`/`ensure_firmware` are looked up on
    `modules.utils.detection_cli` itself, the single chokepoint every
    detection command shares (docs/AUTOFLASH_PLAN.md D-3.2/§5.1).
    """

    def _use(module, fake: FakeLink, target: str = "/dev/fake0"):
        def _device_link_factory(*a, trace=None, **k):
            if trace is not None:
                fake._trace = trace
            return fake

        monkeypatch.setattr(
            module, "resolve_port", lambda *a, **k: target, raising=False
        )
        monkeypatch.setattr(module, "DeviceLink", _device_link_factory, raising=False)
        monkeypatch.setattr(
            detection_cli, "resolve_status_port", lambda *a, **k: (target, True)
        )
        monkeypatch.setattr(
            detection_cli,
            "ensure_firmware",
            lambda *a, **k: EnsureOutcome(port=target, detection=None, flashed=False),
        )
        return fake

    return _use


@pytest.fixture
def fake_session(monkeypatch):
    """Replace ``_device_session`` in a module with one yielding a FakeLink.

    ``modules.capture.cli`` imports the context manager from nfcgate, so its
    tests patch it here instead of the port/link pair underneath.
    """

    def _use(module, fake: FakeLink, target: str = "/dev/fake0"):
        @contextmanager
        def _session(port, device_id=None):
            fake.open()
            try:
                yield target, fake
            finally:
                fake.close()

        monkeypatch.setattr(module, "_device_session", _session, raising=False)
        return fake

    return _use


# ── Builders for the USB layer ───────────────────────────────────────────────


def make_port(
    device: str = "/dev/ttyACM0",
    vid: Optional[int] = 0x1209,
    pid: Optional[int] = 0x005E,
    serial_number: Optional[str] = None,
    description: str = "BomberCat",
    location: Optional[str] = None,
) -> PortInfo:
    """A PortInfo shaped like what pyserial reports for a BomberCat CDC."""
    hwid = f"USB VID:PID={vid:04X}:{pid:04X}" if vid is not None else "n/a"
    return PortInfo(
        device=device,
        description=description,
        hwid=hwid,
        vid=vid,
        pid=pid,
        serial_number=serial_number,
        location=location,
    )


def make_device(device_id: int = 1, port: str = "/dev/ttyACM0", **kw):
    return BomberCatDevice(device_id=device_id, port=port, **kw)


def flat(text: str) -> str:
    """Collapse Rich's line wrapping so assertions can match plain sentences."""
    return " ".join(text.split())


def ok(message: str = "", **data) -> Response:
    return Response(ok=True, message=message, data=dict(data))


def err(message: str, **data) -> Response:
    return Response(ok=False, message=message, data=dict(data))


__all__ = [
    "DeviceError",
    "FakeLink",
    "FakeSerial",
    "Response",
    "err",
    "flat",
    "make_device",
    "make_port",
    "ok",
]
