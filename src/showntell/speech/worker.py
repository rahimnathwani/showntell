"""Speech worker subprocess: runs the voice model out of process so idle RAM returns to the OS."""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import BinaryIO

import numpy as np

from .assets import Status
from .base import Token

log = logging.getLogger("showntell.speech.worker")

_STOP_TIMEOUT_S = 2.0


def _read_exact(stream: BinaryIO, n: int) -> bytes:
    """Read exactly `n` bytes from `stream`, raising EOFError if the stream ends early."""
    if n == 0:
        return b""
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    while got < n:
        chunk = stream.read(n - got)
        if not chunk:
            raise EOFError(f"unexpected EOF after {got} of {n} bytes")
        view[got : got + len(chunk)] = chunk
        got += len(chunk)
    return bytes(buf)


def _stop_process(proc: subprocess.Popen | None) -> int | None:
    """Ask a worker process to quit, escalating to terminate and kill, and close its pipes."""
    if proc is None:
        return None
    try:
        if proc.stdin is not None:
            try:
                proc.stdin.write(b'{"cmd":"quit"}\n')
                proc.stdin.flush()
            except OSError:
                pass
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=_STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=_STOP_TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=_STOP_TIMEOUT_S)
        return proc.returncode
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass


def _error_from(msg: dict) -> Exception:
    text = str(msg.get("error") or "speech worker failed")
    if msg.get("error_type") == "ValueError":
        return ValueError(text)
    return RuntimeError(text)


class WorkerBackend:
    """A Backend proxy that runs the real speech backend in a child process.

    `unload()` stops the child process so all model and runtime memory (ONNX arenas, MLX weights,
    spaCy) is returned to the OS; the next `load()` or `synth()` spawns a fresh child.
    """

    def __init__(
        self,
        kind: str,
        data_dir: Path,
        status: Status | None = None,
        _cmd: list[str] | None = None,
    ) -> None:
        from . import make_backend

        self.kind = kind
        self.data_dir = data_dir
        self.status = status or Status()
        self._cmd = _cmd
        template = make_backend(kind, data_dir, self.status)
        self.name = template.name
        self.model_id = template.model_id
        self.fell_back = ""
        self._resolved_kind: str | None = None
        self._proc: subprocess.Popen | None = None
        self._closed = False
        self._proc_lock = threading.Lock()

    @property
    def pid(self) -> int | None:
        with self._proc_lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc.pid
            return None

    def _spawn(self) -> subprocess.Popen:
        with self._proc_lock:
            if self._closed:
                raise RuntimeError("speech worker is closed")
            old, self._proc = self._proc, None
        if old is not None:
            _stop_process(old)
        kind = self._resolved_kind or self.kind
        cmd = self._cmd or [
            sys.executable,
            "-m",
            "showntell.speech.worker",
            "--speech",
            kind,
            "--data",
            str(self.data_dir),
        ]
        kw: dict = {}
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
            **kw,
        )
        with self._proc_lock:
            if self._closed:
                # close() ran concurrently while we were spawning: tear down the new child at once.
                pass
            else:
                self._proc = proc
                return proc
        _stop_process(proc)
        raise RuntimeError("speech worker is closed")

    def _clear_proc(self, proc: subprocess.Popen) -> int | None:
        with self._proc_lock:
            if self._proc is proc:
                self._proc = None
        return _stop_process(proc)

    def _read_reply(self, proc: subprocess.Popen) -> dict:
        assert proc.stdout is not None
        while True:
            raw = proc.stdout.readline()
            if not raw:
                rc = self._clear_proc(proc)
                raise RuntimeError(f"speech worker exited unexpectedly (code {rc})")
            msg = json.loads(raw.decode("utf-8"))
            if msg.get("event") == "status":
                self.status.set(
                    str(msg.get("state", "")),
                    str(msg.get("detail", "")),
                    float(msg.get("fraction", 0.0)),
                )
                continue
            return msg

    def _send(self, proc: subprocess.Popen, payload: dict) -> None:
        assert proc.stdin is not None
        line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        proc.stdin.write(line)
        proc.stdin.flush()

    def load(self) -> None:
        proc = self._spawn()
        try:
            self._send(proc, {"cmd": "load"})
            msg = self._read_reply(proc)
            if not msg.get("ok"):
                raise _error_from(msg)
        except Exception:
            self._clear_proc(proc)
            raise
        self.name = str(msg["name"])
        self.model_id = str(msg["model_id"])
        if msg.get("fell_back"):
            self.fell_back = str(msg["fell_back"])
        self._resolved_kind = self.name

    def synth(self, text: str, voice: str, speed: float) -> tuple[np.ndarray, list[Token]]:
        for attempt in range(2):
            with self._proc_lock:
                if self._closed:
                    raise RuntimeError("speech worker is closed")
                proc = self._proc
            if proc is None or proc.poll() is not None:
                self.load()
                with self._proc_lock:
                    proc = self._proc
                if proc is None:
                    raise RuntimeError("speech worker is closed")
            try:
                self._send(proc, {"cmd": "synth", "text": text, "voice": voice, "speed": float(speed)})
            except BrokenPipeError:
                self._clear_proc(proc)
                if attempt == 0:
                    continue
                raise RuntimeError("speech worker pipe closed") from None
            msg = self._read_reply(proc)
            if not msg.get("ok"):
                raise _error_from(msg)
            nbytes = int(msg["audio_bytes"])
            assert proc.stdout is not None
            try:
                pcm = _read_exact(proc.stdout, nbytes)
            except EOFError:
                rc = self._clear_proc(proc)
                raise RuntimeError(f"speech worker exited unexpectedly (code {rc})") from None
            audio = np.frombuffer(pcm, dtype="<f4").copy()
            tokens = [Token(str(t[0]), float(t[1]), float(t[2])) for t in msg["tokens"]]
            return audio, tokens
        raise RuntimeError("speech worker failed after retry")

    def unload(self) -> None:
        with self._proc_lock:
            proc, self._proc = self._proc, None
        _stop_process(proc)

    def close(self) -> None:
        with self._proc_lock:
            self._closed = True
            proc, self._proc = self._proc, None
        _stop_process(proc)


class _ReportingStatus(Status):
    """Forwards model download/load progress over the worker's protocol stream."""

    def __init__(self, emit) -> None:
        super().__init__()
        self._emit = emit
        self._emit_lock = threading.Lock()
        self._last_key: tuple[str, str] | None = None
        self._last_at = 0.0

    def set(self, state: str, detail: str = "", fraction: float = 0.0) -> None:
        super().set(state, detail, fraction)
        now = time.monotonic()
        key = (state, detail)
        with self._emit_lock:
            if state == "downloading" and key == self._last_key and fraction < 1.0 and now - self._last_at < 0.1:
                return
            self._last_key = key
            self._last_at = now
        try:
            self._emit({"event": "status", "state": state, "detail": detail, "fraction": fraction})
        except OSError:
            pass


def main(argv: list[str] | None = None) -> None:
    # Reserve fd 1 for the IPC stream and point stdout at stderr before any backend imports,
    # so stray prints from MLX, ONNX Runtime, spaCy or huggingface_hub never corrupt the pipe.
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    proto_out = os.fdopen(proto_fd, "wb", buffering=0)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )
    for noisy in ("httpx", "httpx2", "huggingface_hub"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    p = argparse.ArgumentParser(prog="showntell.speech.worker")
    p.add_argument("--speech", default="auto")
    p.add_argument("--data", required=True)
    args = p.parse_args(argv)

    proto_lock = threading.Lock()

    def send(obj: dict, payload: bytes = b"") -> None:
        header = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        with proto_lock:
            proto_out.write(header)
            if payload:
                proto_out.write(payload)
            proto_out.flush()

    from . import make_backend

    status = _ReportingStatus(send)
    backend = make_backend(args.speech, Path(args.data), status)

    try:
        while True:
            raw = sys.stdin.buffer.readline()
            if not raw:
                break
            req = json.loads(raw.decode("utf-8"))
            cmd = req.get("cmd")
            if cmd == "quit":
                break
            if cmd == "load":
                try:
                    backend.load()
                    send(
                        {
                            "ok": True,
                            "name": backend.name,
                            "model_id": backend.model_id,
                            "fell_back": getattr(backend, "fell_back", ""),
                        }
                    )
                except Exception as e:
                    send({"ok": False, "error": str(e), "error_type": type(e).__name__})
            elif cmd == "synth":
                try:
                    audio, tokens = backend.synth(req["text"], req["voice"], float(req["speed"]))
                    pcm = np.asarray(audio, dtype="<f4").reshape(-1).tobytes()
                    toks = [[t.text, float(t.start), float(t.end)] for t in tokens]
                    send({"ok": True, "tokens": toks, "audio_bytes": len(pcm)}, pcm)
                except Exception as e:
                    send({"ok": False, "error": str(e), "error_type": type(e).__name__})
            else:
                send({"ok": False, "error": f"unknown command {cmd!r}", "error_type": "ValueError"})
    finally:
        try:
            proto_out.close()
        except OSError:
            pass


if __name__ == "__main__":
    main()
