"""Out-of-process speech worker: isolation, idle unloading, wake-up, crash recovery and real models."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from showntell import daemon
from showntell.config import Config
from showntell.pronounce import Spoken
from showntell.speech import Narrator, Status, WorkerBackend
from showntell.speech.fake import FakeBackend


def _wait_until(pred, timeout: float = 5.0, interval: float = 0.02) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(interval)
    assert pred()


def _request(narrator: Narrator, key: str, text: str, voice: str = "af_heart", speed: float = 1.0) -> dict:
    done = threading.Event()
    box: dict = {}

    def cb(res: dict) -> None:
        box["res"] = res
        done.set()

    narrator.request(key, Spoken(text), voice, speed, 0, cb)
    assert done.wait(10.0), f"timed out waiting for speech job {key}"
    return box["res"]


# -- fast worker tests --------------------------------------------------------------------------


def test_worker_round_trip_matches_fake_backend_and_avoids_heavy_imports(tmp_path):
    before = set(sys.modules)
    status = Status()
    wb = WorkerBackend("fake", tmp_path, status)
    assert wb.name == "fake" and wb.model_id == FakeBackend.model_id
    # Constructing the proxy in the daemon must not import heavy ML/NLP runtimes.
    newly_loaded = {m.split(".")[0] for m in set(sys.modules) - before}
    assert not (newly_loaded & {"mlx", "mlx_audio", "onnxruntime", "spacy"})

    try:
        wb.load()
        assert wb.pid is not None and daemon._alive(wb.pid)
        audio, tokens = wb.synth("Hello world.", "af_heart", 1.25)
        ref_audio, ref_tokens = FakeBackend().synth("Hello world.", "af_heart", 1.25)
        assert audio.dtype == np.float32 and audio.ndim == 1 and audio.flags.writeable
        assert np.allclose(audio, ref_audio)
        assert [(t.text, pytest.approx(t.start), pytest.approx(t.end)) for t in tokens] == [(t.text, t.start, t.end) for t in ref_tokens]
    finally:
        pid = wb.pid
        wb.close()
        wb.close()  # idempotent
    if pid is not None:
        _wait_until(lambda: not daemon._alive(pid))


def test_worker_isolates_stdout_pollution_and_forwards_progress(tmp_path):
    code = (
        "import os, sys\n"
        "from showntell import speech\n"
        "from showntell.speech.fake import FakeBackend\n"
        "from showntell.speech import worker\n"
        "def noisy_factory(kind, data_dir, status):\n"
        "    class Noisy(FakeBackend):\n"
        "        def load(self):\n"
        "            print('noisy print before load')\n"
        "            os.write(1, b'raw fd1 noise\\n')\n"
        "            status.set('downloading', 'test weights', 0.4)\n"
        "            status.set('loading')\n"
        "        def synth(self, text, voice, speed):\n"
        "            print('noisy synth print')\n"
        "            os.write(1, b'raw fd1 synth noise\\n')\n"
        "            return super().synth(text, voice, speed)\n"
        "    return Noisy()\n"
        "speech.make_backend = noisy_factory\n"
        f"worker.main(['--speech', 'fake', '--data', {str(tmp_path)!r}])\n"
    )
    seen: list[tuple[str, str, float]] = []

    class RecordingStatus(Status):
        def set(self, state: str, detail: str = "", fraction: float = 0.0) -> None:
            super().set(state, detail, fraction)
            seen.append((state, detail, fraction))

    status = RecordingStatus()
    wb = WorkerBackend("fake", tmp_path, status, _cmd=[sys.executable, "-c", code])
    try:
        wb.load()
        assert ("downloading", "test weights", 0.4) in seen
        assert ("loading", "", 0.0) in seen
        audio, tokens = wb.synth("One two.", "af_heart", 1.0)
        assert len(audio) > 0 and [t.text for t in tokens] == ["One", "two."]
    finally:
        wb.close()


def test_narrator_unloads_worker_after_idle_and_respawns_on_demand(tmp_path):
    status = Status()
    wb = WorkerBackend("fake", tmp_path, status)
    n = Narrator(wb, tmp_path / "audio", status, idle_s=0.3)
    n.start()
    try:
        assert n.wait_ready(timeout=5.0)
        assert n.ready and status.state == "ready"
        first_pid = wb.pid
        assert first_pid is not None and daemon._alive(first_pid)

        _wait_until(lambda: status.state == "idle" and wb.pid is None, timeout=3.0)
        assert not daemon._alive(first_pid)
        assert n.ready  # idle is ready to wake on demand, not an error

        res = _request(n, "k1", "Back online after sleeping.")
        assert res["status"] == "ready"
        assert n.audio_path("k1").is_file()
        assert status.state == "ready"
        second_pid = wb.pid
        assert second_pid is not None and second_pid != first_pid and daemon._alive(second_pid)
    finally:
        n.close()


def test_narrator_wake_prewarms_idle_worker_and_resets_idle_timer(tmp_path):
    status = Status()
    wb = WorkerBackend("fake", tmp_path, status)
    n = Narrator(wb, tmp_path / "audio", status, idle_s=0.35)
    n.start()
    try:
        assert n.wait_ready(timeout=5.0)
        first_pid = wb.pid
        assert first_pid is not None

        # Calling wake() while ready resets the idle countdown so the worker stays alive past 0.35s.
        time.sleep(0.2)
        n.wake()
        time.sleep(0.22)
        assert status.state == "ready" and wb.pid == first_pid

        # Once quiet for 0.35s, it goes idle.
        _wait_until(lambda: status.state == "idle" and wb.pid is None, timeout=3.0)

        # Calling wake() while idle respawns and warms the worker before any job arrives.
        n.wake()
        _wait_until(lambda: status.state == "ready" and wb.pid is not None, timeout=3.0)
        assert wb.pid != first_pid
    finally:
        n.close()


def test_worker_recovers_after_external_kill_and_mid_synth_crash(tmp_path):
    wb = WorkerBackend("fake", tmp_path, Status())
    try:
        wb.load()
        pid1 = wb.pid
        assert pid1 is not None
        os.kill(pid1, signal.SIGKILL)
        _wait_until(lambda: wb.pid is None and not daemon._alive(pid1))

        audio, tokens = wb.synth("Recovered cleanly.", "af_heart", 1.0)
        assert len(audio) > 0 and [t.text for t in tokens] == ["Recovered", "cleanly."]
        assert wb.pid is not None and wb.pid != pid1
    finally:
        wb.close()

    # Mid-synth crash raises RuntimeError for that call, reaps the child, and recovers on the next call.
    code = (
        "import os\n"
        "from showntell import speech\n"
        "from showntell.speech.fake import FakeBackend\n"
        "from showntell.speech import worker\n"
        "flag = worker.Path(" + repr(str(tmp_path / "crashed_once")) + ")\n"
        "def flaky_factory(kind, data_dir, status):\n"
        "    class Flaky(FakeBackend):\n"
        "        def synth(self, text, voice, speed):\n"
        "            if not flag.exists():\n"
        "                flag.write_text('1')\n"
        "                os._exit(42)\n"
        "            return super().synth(text, voice, speed)\n"
        "    return Flaky()\n"
        "speech.make_backend = flaky_factory\n"
        f"worker.main(['--speech', 'fake', '--data', {str(tmp_path)!r}])\n"
    )
    wb2 = WorkerBackend("fake", tmp_path, Status(), _cmd=[sys.executable, "-c", code])
    try:
        wb2.load()
        with pytest.raises(RuntimeError, match="exited unexpectedly"):
            wb2.synth("Crash here.", "af_heart", 1.0)
        assert wb2.pid is None
        audio, _ = wb2.synth("Second call works.", "af_heart", 1.0)
        assert len(audio) > 0 and wb2.pid is not None
    finally:
        wb2.close()


def test_narrator_close_terminates_worker_cleanly(tmp_path):
    status = Status()
    wb = WorkerBackend("fake", tmp_path, status)
    n = Narrator(wb, tmp_path / "audio", status, idle_s=10.0)
    n.start()
    assert n.wait_ready(timeout=5.0)
    pid = wb.pid
    assert pid is not None and daemon._alive(pid)

    n.close()
    n.close()  # idempotent
    assert wb.pid is None
    _wait_until(lambda: not daemon._alive(pid))


def test_worker_exits_when_parent_closes_stdin(tmp_path):
    proc = subprocess.Popen(
        [sys.executable, "-m", "showntell.speech.worker", "--speech", "fake", "--data", str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None
    proc.stdin.close()
    rc = proc.wait(timeout=3.0)
    assert rc == 0


def test_worker_keeps_alive_on_value_error_and_leaves_no_process_on_load_error(tmp_path):
    code = (
        "from showntell import speech\n"
        "from showntell.speech.fake import FakeBackend\n"
        "from showntell.speech import worker\n"
        "def factory(kind, data_dir, status):\n"
        "    class BadVoice(FakeBackend):\n"
        "        def synth(self, text, voice, speed):\n"
        "            if voice == 'xx_bad':\n"
        "                raise ValueError(\"unknown voice 'xx_bad'\")\n"
        "            return super().synth(text, voice, speed)\n"
        "    return BadVoice()\n"
        "speech.make_backend = factory\n"
        f"worker.main(['--speech', 'fake', '--data', {str(tmp_path)!r}])\n"
    )
    wb = WorkerBackend("fake", tmp_path, Status(), _cmd=[sys.executable, "-c", code])
    try:
        wb.load()
        pid = wb.pid
        assert pid is not None
        with pytest.raises(ValueError, match="unknown voice"):
            wb.synth("Hello.", "xx_bad", 1.0)
        # ValueError is non-fatal: the same worker process stays alive.
        assert wb.pid == pid
        audio, _ = wb.synth("Hello.", "af_heart", 1.0)
        assert len(audio) > 0
    finally:
        wb.close()

    fail_code = (
        "from showntell import speech\n"
        "from showntell.speech.fake import FakeBackend\n"
        "from showntell.speech import worker\n"
        "def factory(kind, data_dir, status):\n"
        "    class Broken(FakeBackend):\n"
        "        def load(self):\n"
        "            raise RuntimeError('model missing')\n"
        "    return Broken()\n"
        "speech.make_backend = factory\n"
        f"worker.main(['--speech', 'fake', '--data', {str(tmp_path)!r}])\n"
    )
    status = Status()
    wb_fail = WorkerBackend("fake", tmp_path, status, _cmd=[sys.executable, "-c", fail_code])
    n = Narrator(wb_fail, tmp_path / "audio", status, idle_s=5.0)
    n.start()
    try:
        assert n.wait_ready(timeout=5.0)
        assert not n.ready and n.load_error and "model missing" in n.load_error
        assert wb_fail.pid is None
    finally:
        n.close()


def test_config_reads_speech_idle(monkeypatch):
    monkeypatch.delenv("SHOWNTELL_SPEECH_IDLE", raising=False)
    assert Config().speech_idle == 300.0
    monkeypatch.setenv("SHOWNTELL_SPEECH_IDLE", "45")
    assert Config().speech_idle == 45.0
    monkeypatch.setenv("SHOWNTELL_SPEECH_IDLE", "0")
    assert Config().speech_idle == 0.0


# -- real model worker tests --------------------------------------------------------------------


def _run_real_worker_idle_wake(kind: str, tmp_path: Path) -> None:
    from huggingface_hub import constants

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HF_HUB_OFFLINE", "1")
        mp.setattr(constants, "HF_HUB_OFFLINE", True)
        status = Status()
        wb = WorkerBackend(kind, Config().data_dir, status)
        n = Narrator(wb, tmp_path / "audio", status, idle_s=0.4)
        n.start()
        try:
            assert n.wait_ready(timeout=60.0)
            assert n.ready and status.state == "ready", n.load_error
            pid1 = wb.pid
            assert pid1 is not None and daemon._alive(pid1)

            r1 = _request(n, "first", "First sentence before going idle.")
            assert r1["status"] == "ready" and n.audio_path("first").is_file()

            _wait_until(lambda: status.state == "idle" and wb.pid is None, timeout=5.0)
            assert not daemon._alive(pid1)

            r2 = _request(n, "second", "Second sentence after waking up.")
            assert r2["status"] == "ready" and n.audio_path("second").is_file()
            assert status.state == "ready"
            pid2 = wb.pid
            assert pid2 is not None and pid2 != pid1 and daemon._alive(pid2)
        finally:
            n.close()


@pytest.mark.onnx
@pytest.mark.slow
def test_onnx_worker_unloads_when_idle_and_wakes_on_demand(tmp_path):
    from test_onnx_backend import _missing

    why = _missing()
    if why:
        pytest.skip(why)
    _run_real_worker_idle_wake("onnx", tmp_path)


@pytest.mark.mlx
@pytest.mark.slow
def test_mlx_worker_unloads_when_idle_and_wakes_on_demand(tmp_path):
    from test_mlx_adapter import _missing

    why = _missing()
    if why:
        pytest.skip(why)
    _run_real_worker_idle_wake("mlx", tmp_path)
