"""The speech worker: one thread, a priority queue, and a content-addressed audio cache.

Jobs are ordered by their position inside their walkthrough, so the opening narration of a
new walkthrough jumps ahead of a backlog from another one. On a hosted server each user has
their own such queue and the worker takes from them in turn, so one user's long walkthrough
never holds up another's. Audio files are named by a hash of model, voice, speed and spoken
text; a repeat request is answered from disk.
"""

from __future__ import annotations

import collections
import hashlib
import heapq
import itertools
import json
import logging
import queue
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf

from ..pronounce import Spoken, speakable
from .assets import Status
from .base import SAMPLE_RATE, Backend, Token

log = logging.getLogger("showntell.speech")

Done = Callable[[dict], None]
RELOAD_AFTER_S = 30.0  # after a failed load, the next narration tries again once this long has passed


@dataclass
class _Job:
    key: str
    spoken: Spoken
    voice: str
    speed: float


class FairQueue:
    """A priority queue per user, served round-robin: `get` takes the most urgent job of the user
    whose turn it is, then moves that user to the back. With one user (local mode) it is a plain
    priority queue."""

    def __init__(self) -> None:
        self._heaps: dict[str, list] = {}
        self._turns: collections.deque[str] = collections.deque()
        self._cv = threading.Condition()
        self._n = 0

    def put(self, user: str, item: tuple) -> None:
        with self._cv:
            if user not in self._heaps:
                self._heaps[user] = []
                self._turns.append(user)
            heapq.heappush(self._heaps[user], item)
            self._n += 1
            self._cv.notify()

    def notify(self) -> None:
        with self._cv:
            self._cv.notify_all()

    def get(
        self,
        block: bool = True,
        timeout: float | None = None,
        interrupt: Callable[[], bool] | None = None,
    ) -> tuple:
        with self._cv:
            deadline = None if timeout is None else time.monotonic() + timeout
            while not self._n:
                if not block:
                    raise queue.Empty
                if interrupt and interrupt():
                    raise queue.Empty
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise queue.Empty
                    self._cv.wait(remaining)
                else:
                    self._cv.wait()
            user = self._turns.popleft()
            heap = self._heaps[user]
            item = heapq.heappop(heap)
            self._n -= 1
            if heap:
                self._turns.append(user)
            else:
                del self._heaps[user]
            return item

    def get_nowait(self) -> tuple:
        return self.get(block=False)

    def qsize(self) -> int:
        return self._n


class Narrator:
    def __init__(self, backend: Backend, cache_dir: Path, status: Status | None = None, idle_s: float = 0.0) -> None:
        self.backend = backend
        self.cache_dir = cache_dir
        self.status = status or Status()
        self._q = FairQueue()
        self._seq = itertools.count()
        self._waiting: dict[str, list[Done]] = {}
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self.load_error: str | None = None
        self._load_at = 0.0  # when loading was last tried
        self._idle_s = max(0.0, float(idle_s))
        self._unloaded = False
        self._wake_requested = False
        self._closed = False
        self.stats = {"jobs": 0, "audio_s": 0.0, "compute_s": 0.0, "cache_hits": 0}
        self.lexicon: dict[str, str] = {}
        self._thread = threading.Thread(target=self._run, name="speech", daemon=True)

    # -- public -------------------------------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def wake(self) -> None:
        """Ensure an idle speech worker reloads and reset the idle countdown."""
        if not self._closed:
            self._wake_requested = True
            self._q.notify()

    def close(self) -> None:
        """Stop the worker thread and any child process it owns (idempotent)."""
        self._closed = True
        self._q.notify()
        close_fn = getattr(self.backend, "close", None)
        if close_fn is not None:
            close_fn()

    @property
    def ready(self) -> bool:
        return self._ready.is_set() and self.load_error is None

    def wait_ready(self, timeout: float | None = None) -> bool:
        return self._ready.wait(timeout)

    def backlog(self) -> int:
        return self._q.qsize()

    def speed_factor(self) -> float | None:
        """Seconds of audio produced per second of compute."""
        if not self.stats["compute_s"]:
            return None
        return self.stats["audio_s"] / self.stats["compute_s"]

    def prepare(self, display: str, code=(), say=(), voice: str = "af_heart", speed: float = 1.0) -> tuple[str, Spoken]:
        spoken = speakable(display, code, say, self.lexicon, british=voice.startswith("b"))
        key = hashlib.sha256(f"{self.backend.model_id}|{voice}|{speed:.2f}|{spoken.text}".encode()).hexdigest()[:24]
        return key, spoken

    def cached(self, key: str) -> dict | None:
        meta = self.cache_dir / f"{key}.json"
        if meta.is_file() and (self.cache_dir / f"{key}.wav").is_file():
            try:
                return json.loads(meta.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return None
        return None

    def request(self, key: str, spoken: Spoken, voice: str, speed: float, priority: int, done: Done, user: str = "") -> None:
        """Voice `spoken` unless cached; `done(result)` runs on the speech thread or immediately.
        `user` picks the queue it waits in (hosted mode); local mode has one."""
        hit = self.cached(key)
        if hit is not None:
            self.stats["cache_hits"] += 1
            done(hit)
            return
        with self._lock:
            if key in self._waiting:
                self._waiting[key].append(done)
                return
            self._waiting[key] = [done]
        self._q.put(user, (priority, next(self._seq), _Job(key, spoken, voice, speed)))

    def audio_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.wav"

    # -- worker -------------------------------------------------------------------------

    def _load(self) -> None:
        t0 = time.time()
        self._load_at = t0
        try:
            from .. import pronounce

            pronounce.warm()  # misaki's dictionary, so the first narration does not pay for it
            self.status.set("loading")
            self.backend.load()
            self.backend.synth("Ready.", "af_heart", 1.0)  # warms phonemes, spaCy and a voice
            self.load_error = None
            self.status.set("ready")
            log.info("speech ready (%s) in %.1fs", self.backend.name, time.time() - t0)
        except Exception as e:  # surfaced to the agent, /health and doctor
            log.exception("speech backend failed to load")
            self.load_error = f"{type(e).__name__}: {e}"
            self.status.set("error", self.load_error)

    def _reload(self) -> None:
        t0 = time.time()
        self._load_at = t0
        try:
            self.status.set("loading")
            self.backend.load()
            if self._q.qsize() == 0:
                self.backend.synth("Ready.", "af_heart", 1.0)
            self._unloaded = False
            self.load_error = None
            self.status.set("ready")
            log.info("speech ready (%s) in %.1fs", self.backend.name, time.time() - t0)
        except Exception as e:
            log.exception("speech backend failed to load")
            self._unloaded = False
            self.load_error = f"{type(e).__name__}: {e}"
            self.status.set("error", self.load_error)

    def _run(self) -> None:
        try:
            if not self._closed:
                self._load()
        finally:
            self._ready.set()
        unload_fn = getattr(self.backend, "unload", None)
        while not self._closed:
            can_idle = unload_fn is not None and self._idle_s > 0 and not self._unloaded and not self.load_error
            try:
                _, _, job = self._q.get(
                    timeout=self._idle_s if can_idle else None,
                    interrupt=lambda: self._closed or self._wake_requested,
                )
            except queue.Empty:
                if self._closed:
                    break
                if self._wake_requested:
                    self._wake_requested = False
                    if self._unloaded:
                        self._reload()
                    continue
                if can_idle:
                    try:
                        unload_fn()
                    except Exception:
                        log.exception("speech worker unload failed")
                    self._unloaded = True
                    self.status.set("idle")
                    log.info("speech worker stopped after %.0fs idle", self._idle_s)
                continue
            self._wake_requested = False
            if self._closed:
                break
            if self._unloaded:
                self._reload()
            elif self.load_error and time.time() - self._load_at >= RELOAD_AFTER_S:
                self._load()  # a failed download or a race with another process may since have cleared
            if self.load_error:
                result = {"status": "error", "error": self.load_error}
            else:
                try:
                    result = self._voice(job)
                except Exception as e:
                    log.exception("speech failed for %s", job.key)
                    result = {"status": "error", "error": f"{type(e).__name__}: {e}"}
            with self._lock:
                callbacks = self._waiting.pop(job.key, [])
            for cb in callbacks:
                try:
                    cb(result)
                except Exception:
                    log.exception("speech callback failed")

    def _voice(self, job: _Job) -> dict:
        t0 = time.time()
        audio, tokens = self.backend.synth(job.spoken.text, job.voice, job.speed)
        compute = time.time() - t0
        if self.backend.name != "fake":
            audio, tokens = polish_audio(audio, tokens, SAMPLE_RATE)
        duration = len(audio) / SAMPLE_RATE
        words = timed_words(job.spoken, tokens)
        result = {
            "status": "ready",
            "key": job.key,
            "duration": round(duration, 3),
            "words": words,
        }
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_dir / f"{job.key}.part.wav"
        sf.write(tmp, np.clip(audio, -1, 1), SAMPLE_RATE, subtype="PCM_16", format="WAV")
        tmp.replace(self.audio_path(job.key))
        (self.cache_dir / f"{job.key}.json").write_text(json.dumps(result), encoding="utf-8")
        self.stats["jobs"] += 1
        self.stats["audio_s"] += duration
        self.stats["compute_s"] += compute
        log.info("voiced %s: %.2fs audio in %.2fs", job.key[:8], duration, compute)
        return {**result, "compute": round(compute, 3)}


def polish_audio(audio: np.ndarray, tokens: list[Token], sample_rate: int = SAMPLE_RATE) -> tuple[np.ndarray, list[Token]]:
    """Trim dead leading/trailing silence, level speech RMS toward -18 dBFS under a soft-knee
    ceiling (-1.5 dBFS), apply short edge fades, and shift token timestamps to match the trim."""
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if arr.size == 0 or float(np.max(np.abs(arr))) < 1e-5:
        return arr, tokens

    win = max(1, int(0.010 * sample_rate))
    n_frames = len(arr) // win
    if n_frames > 0:
        frames = arr[: n_frames * win].reshape(n_frames, win)
        rms = np.sqrt(np.mean(frames * frames, axis=1))
        active = np.flatnonzero(rms > 0.0056)  # ~ -45 dBFS
        if active.size > 0:
            lead = int(0.040 * sample_rate)
            tail = int(0.060 * sample_rate)
            start = max(0, int(active[0]) * win - lead)
            end = min(len(arr), (int(active[-1]) + 1) * win + tail)
            if end > start:
                arr = arr[start:end]
                if start > 0 or end < len(audio):
                    shift = start / sample_rate
                    new_dur = len(arr) / sample_rate
                    tokens = [
                        Token(
                            tk.text,
                            max(0.0, min(new_dur, tk.start - shift)),
                            max(0.0, min(new_dur, tk.end - shift)),
                        )
                        for tk in tokens
                    ]

    # Measure active speech RMS (above -40 dBFS) so pauses don't skew loudness gain.
    n_frames2 = len(arr) // win
    if n_frames2 > 0:
        rms2 = np.sqrt(np.mean(arr[: n_frames2 * win].reshape(n_frames2, win) ** 2, axis=1))
        speech_frames = rms2[rms2 > 0.01]
        level = float(np.mean(speech_frames)) if speech_frames.size > 0 else float(np.sqrt(np.mean(arr * arr)))
    else:
        level = float(np.sqrt(np.mean(arr * arr)))
    target_rms = 0.1259  # ~ -18 dBFS (~ -16 LUFS for spoken word)
    gain = float(np.clip(target_rms / max(level, 1e-6), 0.5, 5.0))
    arr = arr * gain

    # Soft-knee limiter above 0.65 approaching ceiling 0.84 (~ -1.5 dBFS).
    knee, ceil = 0.65, 0.84
    mag = np.abs(arr)
    over = mag > knee
    if np.any(over):
        head = ceil - knee
        arr = arr.copy()
        arr[over] = np.sign(arr[over]) * (knee + head * np.tanh((mag[over] - knee) / head))
    else:
        arr = arr.copy()

    # Short half-cosine edge fades to avoid clicks at clip boundaries.
    fin = min(int(0.005 * sample_rate), len(arr) // 4)
    fout = min(int(0.010 * sample_rate), len(arr) // 4)
    if fin > 0:
        arr[:fin] *= 0.5 * (1.0 - np.cos(np.pi * np.arange(fin, dtype=np.float32) / fin))
    if fout > 0:
        arr[-fout:] *= 0.5 * (1.0 + np.cos(np.pi * np.arange(1, fout + 1, dtype=np.float32) / fout))
    return arr, tokens


def timed_words(spoken: Spoken, tokens: list[Token]) -> list[dict]:
    """Locate each spoken token in the spoken text, map it to display offsets, and merge
    tokens that land on the same display range (one identifier read as several words)."""
    text = spoken.text
    low = text.lower()
    cursor = 0
    words: list[dict] = []
    for tk in tokens:
        t = tk.text.strip()
        if not t or not re.search(r"\w", t):
            continue
        idx = low.find(t.lower(), cursor)
        if idx == -1 or idx - cursor > 60:
            continue
        a, b = idx, idx + len(t)
        cursor = b
        if text.startswith("](/", b):  # misaki's inline pronunciation: its phonemes are not words
            cursor = text.index(")", b) + 1
        d0, d1 = spoken.to_display(a, b)
        if words and words[-1]["c0"] == d0 and words[-1]["c1"] == d1:
            words[-1]["e"] = round(tk.end, 3)
            continue
        if words and d0 < words[-1]["c1"]:  # overlapping display range: extend the previous word
            words[-1]["c1"] = max(words[-1]["c1"], d1)
            words[-1]["e"] = round(tk.end, 3)
            continue
        words.append({"s": round(tk.start, 3), "e": round(tk.end, 3), "c0": d0, "c1": d1})
    return words


LEAD_INTO_PAUSE = 0.4  # seconds a cue may move earlier, into the silence before its word


def cue_time(char_at: int, words: list[dict], duration: float, text_len: int) -> float:
    """When the pointer should move for a cue at a display offset: the start of the first word
    at or after it, or, when that word follows a pause (a new sentence), as the pause begins,
    so the viewer is looking there when the speaker starts."""
    prev_end = 0.0
    for w in words:
        if w["c1"] > char_at:
            return max(prev_end, w["s"] - LEAD_INTO_PAUSE) if w["s"] - prev_end > 0.15 else w["s"]
        prev_end = w["e"]
    if text_len:
        return duration * min(1.0, char_at / text_len)
    return 0.0
