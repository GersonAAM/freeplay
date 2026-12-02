from __future__ import annotations

import json
import os
import random
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Callable

from database import Track
from youtube_service import ResolvedStream

EQ_FREQS: tuple[int, ...] = (60, 230, 910, 3600, 14000)
EQ_BAND_LABELS: tuple[str, ...] = ("60Hz", "230Hz", "910Hz", "3.6kHz", "14kHz")
EQ_MIN_DB: int = -12
EQ_MAX_DB: int = 12

EQ_PRESETS: dict[str, tuple[int, int, int, int, int]] = {
    "Plano": (0, 0, 0, 0, 0),
    "Bass Boost": (7, 5, 0, 0, 1),
    "Vocal": (-2, 1, 5, 4, 1),
    "Agudos": (-1, 0, 1, 5, 8),
}


def build_mpv_equalizer_af(gains: Sequence[int | float]) -> str:
    """Construye la cadena lavfi de 5 bandas para mpv en tiempo real."""
    if all(abs(g) < 0.05 for g in gains):
        return ""
    filters = [
        f"equalizer=f={freq}:t=q:w=1:g={int(round(g))}"
        for freq, g in zip(EQ_FREQS, gains)
    ]
    return f"lavfi=[{','.join(filters)}]"


class LoopMode(StrEnum):
    OFF = "Off"
    QUEUE = "Cola"
    ONE = "1"


class QueueSource(StrEnum):
    CONTEXT = "context"  # Pista elegida manualmente o desde playlist/biblioteca
    USER = "user"        # Añadida explícitamente con [q] "Añadir a la cola"
    RADIO = "radio"      # Recomendación automática (siempre al final)


@dataclass(slots=True)
class QueueItem:
    track: Track
    source: QueueSource


@dataclass(slots=True)
class PlayerStatus:
    current_track: Track | None
    is_playing: bool
    is_paused: bool
    time_pos: float
    duration: float
    progress_ratio: float
    volume: int
    muted: bool
    shuffle: bool
    loop_mode: LoopMode


class _LibMpvBackend:
    """Backend primario basado en python-mpv (libmpv)."""

    def __init__(
        self,
        on_eof: Callable[[int], None],
        on_playback_restart: Callable[[int], None] | None = None,
    ) -> None:
        import mpv  # type: ignore[import-untyped]

        self._on_eof = on_eof
        self._on_playback_restart = on_playback_restart
        self._state_lock = threading.Lock()
        self._play_seq: int = 0
        self._file_loaded: bool = False
        self._pending_seek_sec: float = 0.0
        self._player = mpv.MPV(
            video=False,
            ytdl=False,
            terminal=False,
            input_default_bindings=False,
            input_vo_keyboard=False,
            volume=75,
        )

        @self._player.event_callback("start-file")
        def _handle_start_file(_event: object) -> None:
            with self._state_lock:
                self._file_loaded = False

        @self._player.event_callback("file-loaded")
        def _handle_file_loaded(_event: object) -> None:
            with self._state_lock:
                self._file_loaded = True
                seek_target = self._pending_seek_sec
                self._pending_seek_sec = 0.0
            if seek_target > 0.2:
                try:
                    self._player.seek(seek_target, reference="absolute")
                except Exception:
                    pass

        @self._player.event_callback("playback-restart")
        def _handle_playback_restart(_event: object) -> None:
            with self._state_lock:
                self._file_loaded = True
                seq = self._play_seq
            if seq > 0 and self._on_playback_restart is not None:
                self._on_playback_restart(seq)

        @self._player.event_callback("end-file")
        def _handle_end_file(event: object) -> None:
            reason = self._extract_end_reason(event)
            with self._state_lock:
                self._file_loaded = False
                seq = self._play_seq
            if reason == "eof" and seq > 0:
                self._on_eof(seq)

    @staticmethod
    def _extract_end_reason(event: object) -> str:
        try:
            if isinstance(event, dict):
                data = event.get("event") or event
                val = data.get("reason")
            else:
                ev_data = getattr(event, "data", None)
                val = getattr(ev_data, "reason", None)
            if isinstance(val, bytes):
                return val.decode("utf-8", errors="ignore").lower()
            if isinstance(val, str):
                return val.lower()
            if val == 0:
                return "eof"
        except Exception:
            pass
        return "other"

    def play_url(
        self,
        url: str,
        headers: dict[str, str],
        play_seq: int = 0,
        start_sec: float = 0.0,
    ) -> None:
        with self._state_lock:
            self._play_seq = play_seq
            self._file_loaded = False
            self._pending_seek_sec = max(0.0, float(start_sec))
        if headers:
            self._player["http-header-fields"] = [f"{k}: {v}" for k, v in headers.items()]
        else:
            self._player["http-header-fields"] = []
        self._player.pause = False
        self._player.play(url)

    def set_audio_filter(self, af_chain: str) -> None:
        try:
            self._player["af"] = af_chain
        except Exception:
            pass

    def set_pause(self, paused: bool) -> None:
        self._player.pause = paused

    def get_pause(self) -> bool:
        return bool(self._player.pause)

    def stop(self) -> None:
        with self._state_lock:
            self._play_seq = 0
            self._file_loaded = False
            self._pending_seek_sec = 0.0
        self._player.command("stop")

    def get_time_pos(self) -> float:
        val = getattr(self._player, "playback_time", None)
        if val is None:
            val = self._player.time_pos
        return float(val) if val is not None else 0.0

    def get_duration(self) -> float:
        val = self._player.duration
        return float(val) if val is not None else 0.0

    def is_idle(self) -> bool:
        return bool(self._player.idle_active)

    def get_playback_snapshot(self) -> tuple[bool, bool, bool, bool, float | None, float]:
        """Retorna (idle, paused, core_idle, file_loaded, raw_time, duration)."""
        with self._state_lock:
            file_loaded = self._file_loaded
        idle = bool(self._player.idle_active)
        if idle:
            return (True, False, True, False, None, 0.0)
        paused = bool(self._player.pause)
        core_idle = bool(getattr(self._player, "core_idle", False))
        raw_pb = getattr(self._player, "playback_time", None)
        if raw_pb is None:
            raw_pb = self._player.time_pos
        raw_time = float(raw_pb) if raw_pb is not None else None
        dur_val = self._player.duration
        duration = float(dur_val) if dur_val is not None else 0.0
        return (False, paused, core_idle, file_loaded, raw_time, duration)

    def set_volume(self, volume: int) -> None:
        self._player.volume = volume

    def set_mute(self, muted: bool) -> None:
        self._player.mute = muted

    def seek_absolute(self, seconds: float) -> None:
        try:
            self._player.seek(max(0.0, seconds), reference="absolute")
        except Exception:
            pass

    def shutdown(self) -> None:
        try:
            self._player.terminate()
        except Exception:
            pass


class _IpcMpvBackend:
    """Backend alternativo por subproceso mpv + socket JSON IPC (/tmp/mpv-socket)."""

    def __init__(
        self,
        on_eof: Callable[[int], None],
        on_playback_restart: Callable[[int], None] | None = None,
    ) -> None:
        mpv_bin = shutil.which("mpv")
        if not mpv_bin:
            raise RuntimeError(
                "No se encontro el binario 'mpv'. Instalalo en Fedora con: sudo dnf install mpv"
            )
        self._on_eof = on_eof
        self._on_playback_restart = on_playback_restart
        self._state_lock = threading.Lock()
        self._play_seq: int = 0
        self._file_loaded: bool = False
        self._pending_seek_sec: float = 0.0
        self._cmd_sock: socket.socket | None = None
        self._cmd_buf: bytes = b""
        self._socket_path = Path(f"/tmp/mpv-socket-{os.getpid()}")
        if self._socket_path.exists():
            self._socket_path.unlink(missing_ok=True)

        self._proc = subprocess.Popen(
            [
                mpv_bin,
                "--no-video",
                "--no-terminal",
                "--idle=yes",
                "--ytdl=no",
                "--volume=75",
                f"--input-ipc-server={self._socket_path}",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        deadline = time.time() + 4.0
        while not self._socket_path.exists() and time.time() < deadline:
            time.sleep(0.05)
        if not self._socket_path.exists():
            self.shutdown()
            raise RuntimeError("No se pudo inicializar el socket IPC de mpv.")

        self._lock = threading.Lock()
        self._req_id = 0
        self._running = True
        self._event_thread = threading.Thread(target=self._listen_events, daemon=True)
        self._event_thread.start()

    def _listen_events(self) -> None:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.connect(str(self._socket_path))
                buf = b""
                while self._running:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if not line.strip():
                            continue
                        try:
                            msg = json.loads(line.decode("utf-8", errors="ignore"))
                        except json.JSONDecodeError:
                            continue
                        ev_name = msg.get("event")
                        if ev_name == "start-file":
                            with self._state_lock:
                                self._file_loaded = False
                        elif ev_name == "file-loaded":
                            with self._state_lock:
                                self._file_loaded = True
                                seek_target = self._pending_seek_sec
                                self._pending_seek_sec = 0.0
                            if seek_target > 0.2:
                                self._command("seek", seek_target, "absolute")
                        elif ev_name == "playback-restart":
                            with self._state_lock:
                                self._file_loaded = True
                                seq = self._play_seq
                            if seq > 0 and self._on_playback_restart is not None:
                                self._on_playback_restart(seq)
                        elif ev_name == "end-file":
                            with self._state_lock:
                                self._file_loaded = False
                                seq = self._play_seq
                            if msg.get("reason") == "eof" and seq > 0:
                                self._on_eof(seq)
        except OSError:
            pass

    def _close_cmd_sock_unlocked(self) -> None:
        if self._cmd_sock is not None:
            try:
                self._cmd_sock.close()
            except OSError:
                pass
            self._cmd_sock = None
        self._cmd_buf = b""

    def _command(self, *args: object) -> object:
        with self._lock:
            self._req_id += 1
            req_id = self._req_id
            payload = (
                json.dumps({"command": list(args), "request_id": req_id}).encode("utf-8") + b"\n"
            )
            for _attempt in range(2):
                try:
                    if self._cmd_sock is None:
                        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        s.settimeout(0.5)
                        s.connect(str(self._socket_path))
                        self._cmd_sock = s
                        self._cmd_buf = b""
                    self._cmd_sock.sendall(payload)
                    while True:
                        while b"\n" in self._cmd_buf:
                            line, self._cmd_buf = self._cmd_buf.split(b"\n", 1)
                            try:
                                msg = json.loads(line.decode("utf-8", errors="ignore"))
                            except json.JSONDecodeError:
                                continue
                            if msg.get("request_id") == req_id:
                                return msg.get("data")
                        chunk = self._cmd_sock.recv(4096)
                        if not chunk:
                            self._close_cmd_sock_unlocked()
                            break
                        self._cmd_buf += chunk
                except OSError:
                    self._close_cmd_sock_unlocked()
        return None

    def play_url(
        self,
        url: str,
        headers: dict[str, str],
        play_seq: int = 0,
        start_sec: float = 0.0,
    ) -> None:
        with self._state_lock:
            self._play_seq = play_seq
            self._file_loaded = False
            self._pending_seek_sec = max(0.0, float(start_sec))
        self._command(
            "set_property",
            "http-header-fields",
            [f"{k}: {v}" for k, v in headers.items()] if headers else [],
        )
        self._command("set_property", "pause", False)
        self._command("loadfile", url, "replace")

    def set_audio_filter(self, af_chain: str) -> None:
        self._command("set_property", "af", af_chain)

    def set_pause(self, paused: bool) -> None:
        self._command("set_property", "pause", paused)

    def get_pause(self) -> bool:
        return bool(self._command("get_property", "pause"))

    def stop(self) -> None:
        with self._state_lock:
            self._play_seq = 0
            self._file_loaded = False
            self._pending_seek_sec = 0.0
        self._command("stop")

    def get_time_pos(self) -> float:
        val = self._command("get_property", "playback-time")
        if not isinstance(val, (int, float)):
            val = self._command("get_property", "time-pos")
        return float(val) if isinstance(val, (int, float)) else 0.0

    def get_duration(self) -> float:
        val = self._command("get_property", "duration")
        return float(val) if isinstance(val, (int, float)) else 0.0

    def is_idle(self) -> bool:
        val = self._command("get_property", "idle-active")
        return True if val is None else bool(val)

    def get_playback_snapshot(self) -> tuple[bool, bool, bool, bool, float | None, float]:
        with self._state_lock:
            file_loaded = self._file_loaded
        idle = self.is_idle()
        if idle:
            return (True, False, True, False, None, 0.0)
        paused = self.get_pause()
        core_val = self._command("get_property", "core-idle")
        core_idle = bool(core_val) if core_val is not None else False
        raw_pb = self._command("get_property", "playback-time")
        if not isinstance(raw_pb, (int, float)):
            raw_pb = self._command("get_property", "time-pos")
        raw_time = float(raw_pb) if isinstance(raw_pb, (int, float)) else None
        duration = self.get_duration()
        return (False, paused, core_idle, file_loaded, raw_time, duration)

    def set_volume(self, volume: int) -> None:
        self._command("set_property", "volume", volume)

    def set_mute(self, muted: bool) -> None:
        self._command("set_property", "mute", muted)

    def seek_absolute(self, seconds: float) -> None:
        self._command("seek", max(0.0, seconds), "absolute")

    def shutdown(self) -> None:
        self._running = False
        try:
            self._command("quit")
        except Exception:
            pass
        with self._lock:
            self._close_cmd_sock_unlocked()
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._socket_path.unlink(missing_ok=True)


class AudioPlayer:
    """Controlador de reproducción local/streaming, ecualizador de 5 bandas y cola prioritaria."""

    def __init__(self, on_track_finished: Callable[[], None] | None = None) -> None:
        self._lock = threading.RLock()
        self._on_track_finished = on_track_finished

        try:
            try:
                self._backend: _LibMpvBackend | _IpcMpvBackend = _LibMpvBackend(
                    self._handle_eof, self._handle_playback_restart
                )
            except TypeError:
                self._backend = _LibMpvBackend(self._handle_eof)  # type: ignore[call-arg]
            self.backend_name = "python-mpv"
        except (ImportError, OSError):
            try:
                self._backend = _IpcMpvBackend(
                    self._handle_eof, self._handle_playback_restart
                )
            except TypeError:
                self._backend = _IpcMpvBackend(self._handle_eof)  # type: ignore[call-arg]
            self.backend_name = "mpv-ipc"

        self._queue_items: list[QueueItem] = []
        self._unshuffled_context: list[Track] = []
        self._recent_history: deque[Track] = deque(maxlen=15)
        self._current_index: int = -1
        self._current_track: Track | None = None

        self._shuffle: bool = False
        self._loop_mode: LoopMode = LoopMode.OFF
        self._volume: int = 75
        self._muted: bool = False
        self._eq_gains: list[int] = [0, 0, 0, 0, 0]
        self._eq_preset_name: str = "Plano"
        self._play_seq_counter: int = 0
        self._active_play_seq: int = 0
        self._last_eof_dispatched_seq: int = -1
        self._loading_stream: bool = False
        self._pending_resume_sec: float | None = None
        self._clock_pos: float = 0.0
        self._clock_mono: float = time.monotonic()
        self._clock_dur: float = 0.0
        self._clock_playing: bool = False
        self._backend.set_volume(self._volume)

    def _handle_eof(self, seq: int = 0) -> None:
        with self._lock:
            if self._loading_stream or self._active_play_seq <= 0:
                return
            if seq > 0 and seq != self._active_play_seq:
                return
            if self._last_eof_dispatched_seq == self._active_play_seq:
                return
            self._last_eof_dispatched_seq = self._active_play_seq
            self._clock_playing = False
            self._clock_mono = time.monotonic()
        if self._on_track_finished is not None:
            self._on_track_finished()

    def _handle_playback_restart(self, seq: int = 0) -> None:
        with self._lock:
            if self._loading_stream or (seq > 0 and seq != self._active_play_seq):
                return
            track = self._current_track
        if track is None or not hasattr(self._backend, "get_playback_snapshot"):
            return
        try:
            idle, paused, core_idle, file_loaded, raw_time, mpv_dur = (
                self._backend.get_playback_snapshot()
            )
        except Exception:
            return
        now = time.monotonic()
        with self._lock:
            if self._loading_stream or (seq > 0 and seq != self._active_play_seq):
                return
            if not idle and file_loaded and raw_time is not None:
                self._clock_pos = max(0.0, raw_time)
                if mpv_dur > 0:
                    self._clock_dur = mpv_dur
                self._clock_playing = not paused and not core_idle
                self._clock_mono = now

    def _record_history_unlocked(self, track: Track) -> None:
        self._recent_history = deque(
            (t for t in self._recent_history if t.youtube_id != track.youtube_id),
            maxlen=15,
        )
        self._recent_history.append(track)

    # --- Propiedades de la cola, historial y ecualizador ---

    @property
    def queue(self) -> list[Track]:
        with self._lock:
            return [item.track for item in self._queue_items]

    @property
    def queue_items(self) -> list[QueueItem]:
        with self._lock:
            return list(self._queue_items)

    @property
    def recent_history(self) -> list[Track]:
        with self._lock:
            return list(self._recent_history)

    @property
    def current_index(self) -> int:
        with self._lock:
            return self._current_index

    @property
    def current_track(self) -> Track | None:
        with self._lock:
            return self._current_track

    @property
    def shuffle_enabled(self) -> bool:
        with self._lock:
            return self._shuffle

    @property
    def loop_mode(self) -> LoopMode:
        with self._lock:
            return self._loop_mode

    @property
    def eq_gains(self) -> list[int]:
        with self._lock:
            return list(self._eq_gains)

    @property
    def eq_preset_name(self) -> str:
        with self._lock:
            return self._eq_preset_name

    @property
    def volume(self) -> int:
        with self._lock:
            return self._volume

    @property
    def is_muted(self) -> bool:
        with self._lock:
            return self._muted

    @property
    def has_pending_resume(self) -> bool:
        with self._lock:
            return self._pending_resume_sec is not None and self._current_track is not None

    def consume_pending_resume(self) -> float:
        with self._lock:
            val = self._pending_resume_sec
            self._pending_resume_sec = None
            return max(0.0, float(val)) if val is not None else 0.0

    def set_volume_and_mute(self, volume: int, muted: bool) -> None:
        clamped = max(0, min(100, int(volume)))
        with self._lock:
            self._volume = clamped
            self._muted = bool(muted)
        self._backend.set_volume(clamped)
        self._backend.set_mute(bool(muted))

    def set_shuffle_and_loop(self, shuffle: bool, loop_mode: LoopMode) -> None:
        with self._lock:
            self._shuffle = bool(shuffle)
            self._loop_mode = loop_mode

    def restore_session_queue(
        self,
        items: list[QueueItem],
        current_index: int,
        unshuffled_context: list[Track],
        position_sec: float = 0.0,
    ) -> Track | None:
        """Restaura cola y posición guardada en pausa lista (sin consultar mpv ni red)."""
        with self._lock:
            if not items:
                return None
            idx = max(0, min(current_index, len(items) - 1))
            chosen = items[idx].track
            pos = max(0.0, float(position_sec))
            dur = float(chosen.duracion or 0)
            if dur > 0 and pos >= max(0.0, dur - 2.0):
                pos = 0.0
            self._queue_items = list(items)
            self._unshuffled_context = (
                list(unshuffled_context)
                if unshuffled_context
                else [i.track for i in items if i.source == QueueSource.CONTEXT]
            )
            self._current_index = idx
            self._current_track = chosen
            self._loading_stream = False
            self._active_play_seq = 0
            self._clock_pos = pos
            self._clock_dur = dur
            self._clock_playing = False
            self._clock_mono = time.monotonic()
            self._pending_resume_sec = pos
            self._record_history_unlocked(chosen)
            return chosen

    def remaining_in_queue(self) -> int:
        with self._lock:
            if not self._queue_items or self._current_index < 0:
                return 0
            return max(0, len(self._queue_items) - 1 - self._current_index)

    def non_radio_remaining(self) -> int:
        """Pistas pendientes (usuario o contexto/playlist) después de la pista actual."""
        with self._lock:
            if not self._queue_items or self._current_index < 0:
                return 0
            return sum(
                1
                for item in self._queue_items[self._current_index + 1 :]
                if item.source != QueueSource.RADIO
            )

    def radio_remaining(self) -> int:
        """Recomendaciones automáticas pendientes al final de la cola."""
        with self._lock:
            if not self._queue_items or self._current_index < 0:
                return 0
            return sum(
                1
                for item in self._queue_items[self._current_index + 1 :]
                if item.source == QueueSource.RADIO
            )

    # --- Ecualizador de 5 bandas en tiempo real ---

    def set_eq_gains(self, gains: Sequence[int], preset_name: str = "Personalizado") -> list[int]:
        if len(gains) != len(EQ_FREQS):
            raise ValueError("Se requieren exactamente 5 bandas de ecualizacion.")
        clamped = [max(EQ_MIN_DB, min(EQ_MAX_DB, int(g))) for g in gains]
        af_str = build_mpv_equalizer_af(clamped)
        with self._lock:
            self._eq_gains = clamped
            self._eq_preset_name = preset_name
        self._backend.set_audio_filter(af_str)
        return list(clamped)

    def adjust_eq_band(self, band_index: int, delta_db: int) -> list[int]:
        with self._lock:
            if not (0 <= band_index < len(self._eq_gains)):
                return list(self._eq_gains)
            updated = list(self._eq_gains)
            updated[band_index] = max(EQ_MIN_DB, min(EQ_MAX_DB, updated[band_index] + delta_db))
        matched_preset = "Personalizado"
        for name, vals in EQ_PRESETS.items():
            if tuple(updated) == vals:
                matched_preset = name
                break
        return self.set_eq_gains(updated, preset_name=matched_preset)

    def apply_eq_preset(self, preset_name: str) -> list[int]:
        vals = EQ_PRESETS.get(preset_name, EQ_PRESETS["Plano"])
        return self.set_eq_gains(vals, preset_name=preset_name)

    # --- Operaciones de cola prioritaria (USER FIFO > CONTEXT > RADIO al final) ---

    def start_single_track(self, track: Track) -> Track:
        with self._lock:
            self._queue_items = [QueueItem(track=track, source=QueueSource.CONTEXT)]
            self._unshuffled_context = [track]
            self._current_index = 0
            self._current_track = track
            self._record_history_unlocked(track)
            return track

    def select_queue_index(self, index: int) -> Track | None:
        with self._lock:
            if not (0 <= index < len(self._queue_items)):
                return None
            chosen = self._queue_items[index].track
            self._current_index = index
            self._current_track = chosen
            self._record_history_unlocked(chosen)
            return chosen

    def set_queue_and_select(self, tracks: list[Track], start_index: int = 0) -> Track | None:
        with self._lock:
            if not tracks:
                self.clear_queue()
                return None
            idx = max(0, min(start_index, len(tracks) - 1))
            chosen = tracks[idx]
            self._unshuffled_context = list(tracks)
            if self._shuffle and len(tracks) > 1:
                rest = [t for i, t in enumerate(tracks) if i != idx]
                random.shuffle(rest)
                self._queue_items = [
                    QueueItem(track=t, source=QueueSource.CONTEXT) for t in [chosen, *rest]
                ]
                self._current_index = 0
            else:
                self._queue_items = [
                    QueueItem(track=t, source=QueueSource.CONTEXT) for t in tracks
                ]
                self._current_index = idx
            self._current_track = chosen
            self._record_history_unlocked(chosen)
            return chosen

    def enqueue_user(self, track: Track) -> tuple[int, bool]:
        """Inserta una pista añadida manualmente justo tras la actual en orden FIFO.

        Retorna `(posicion_adelante, started_now)`:
        - Si no había reproducción activa, la inicia de inmediato y retorna `(0, True)`.
        - Si hay reproducción activa, la inserta después de las pistas `USER` ya añadidas
          y siempre ANTES de `CONTEXT` pendientes o recomendaciones `RADIO`.
        """
        with self._lock:
            if not self._queue_items or self._current_track is None:
                if not self._queue_items:
                    self._queue_items = [QueueItem(track=track, source=QueueSource.CONTEXT)]
                    self._unshuffled_context = [track]
                    self._current_index = 0
                else:
                    self._queue_items.append(QueueItem(track=track, source=QueueSource.CONTEXT))
                    self._unshuffled_context.append(track)
                    self._current_index = len(self._queue_items) - 1
                self._current_track = track
                self._record_history_unlocked(track)
                return (0, True)

            # Si esta canción ya estaba más abajo como recomendación RADIO, retirarla para evitar duplicado
            self._queue_items = [
                item
                for idx, item in enumerate(self._queue_items)
                if not (
                    idx > self._current_index
                    and item.source == QueueSource.RADIO
                    and item.track.youtube_id == track.youtube_id
                )
            ]

            insert_at = self._current_index + 1
            while (
                insert_at < len(self._queue_items)
                and self._queue_items[insert_at].source == QueueSource.USER
            ):
                insert_at += 1

            self._queue_items.insert(insert_at, QueueItem(track=track, source=QueueSource.USER))
            return (insert_at - self._current_index, False)

    def enqueue_radio(self, tracks: Sequence[Track]) -> int:
        """Añade recomendaciones automáticas siempre al final absoluto de la cola."""
        added = 0
        with self._lock:
            existing_ids = {item.track.youtube_id for item in self._queue_items}
            if self._current_track is not None:
                existing_ids.add(self._current_track.youtube_id)
            for track in tracks:
                if track.youtube_id in existing_ids:
                    continue
                existing_ids.add(track.youtube_id)
                self._queue_items.append(QueueItem(track=track, source=QueueSource.RADIO))
                added += 1
        return added

    def enqueue(self, track: Track) -> int:
        """Alias compatible que delega a `enqueue_user`."""
        return self.enqueue_user(track)[0]

    def enqueue_many(self, tracks: list[Track]) -> int:
        """Alias compatible que delega a `enqueue_radio`."""
        return self.enqueue_radio(tracks)

    def clear_queue(self) -> None:
        with self._lock:
            self._queue_items.clear()
            self._unshuffled_context.clear()
            self._current_index = -1
            self._current_track = None
            self._clock_pos = 0.0
            self._clock_dur = 0.0
            self._clock_playing = False
            self._clock_mono = time.monotonic()
        self._backend.stop()

    def remove_from_queue(self, index: int) -> tuple[bool, Track | None]:
        """Elimina una pista de la cola.

        Retorna `(era_actual, siguiente_pista_a_reproducir)`.
        """
        with self._lock:
            if not (0 <= index < len(self._queue_items)):
                return (False, None)
            removed = self._queue_items.pop(index)
            if removed.source == QueueSource.CONTEXT:
                for ctx_idx, ctx_track in enumerate(self._unshuffled_context):
                    if ctx_track.youtube_id == removed.track.youtube_id:
                        self._unshuffled_context.pop(ctx_idx)
                        break

            if index < self._current_index:
                self._current_index -= 1
                return (False, None)

            if index == self._current_index:
                self._backend.stop()
                if index < len(self._queue_items):
                    self._current_index = index
                    self._current_track = self._queue_items[index].track
                    self._record_history_unlocked(self._current_track)
                    return (True, self._current_track)
                self._current_index = len(self._queue_items) - 1
                self._current_track = None
                return (True, None)

            return (False, None)

    def peek_next_track(self, manual: bool = False) -> Track | None:
        with self._lock:
            if not self._queue_items:
                return None
            if not manual and self._loop_mode == LoopMode.ONE and self._current_track:
                return self._current_track

            next_idx = self._current_index + 1
            if next_idx < len(self._queue_items):
                return self._queue_items[next_idx].track
            if self._loop_mode == LoopMode.QUEUE or (manual and self._loop_mode == LoopMode.ONE):
                return self._queue_items[0].track
            return None

    def step_next(self, manual: bool = True) -> Track | None:
        with self._lock:
            if not self._queue_items:
                return None
            if not manual and self._loop_mode == LoopMode.ONE and self._current_track:
                return self._current_track

            next_idx = self._current_index + 1
            if next_idx < len(self._queue_items):
                self._current_index = next_idx
                self._current_track = self._queue_items[next_idx].track
                self._record_history_unlocked(self._current_track)
                return self._current_track

            if self._loop_mode == LoopMode.QUEUE or (manual and self._loop_mode == LoopMode.ONE):
                if self._shuffle and len(self._queue_items) > 1:
                    non_radio = [i for i in self._queue_items if i.source != QueueSource.RADIO]
                    radio = [i for i in self._queue_items if i.source == QueueSource.RADIO]
                    random.shuffle(non_radio)
                    self._queue_items = [*non_radio, *radio]
                self._current_index = 0
                self._current_track = self._queue_items[0].track
                self._record_history_unlocked(self._current_track)
                return self._current_track

            self._current_track = None
            return None

    def step_previous(self) -> Track | None:
        if self._current_track is not None and self._backend.get_time_pos() > 4.0:
            self.seek_to_seconds(0.0)
            return None

        with self._lock:
            if not self._queue_items:
                return None
            # Estado post-EOF: volver a reproducir la última pista válida
            if self._current_track is None:
                target_idx = (
                    self._current_index
                    if 0 <= self._current_index < len(self._queue_items)
                    else len(self._queue_items) - 1
                )
                self._current_index = target_idx
                self._current_track = self._queue_items[target_idx].track
                self._record_history_unlocked(self._current_track)
                return self._current_track

            prev_idx = self._current_index - 1
            if prev_idx >= 0:
                self._current_index = prev_idx
                self._current_track = self._queue_items[prev_idx].track
                self._record_history_unlocked(self._current_track)
                return self._current_track

            if self._loop_mode in {LoopMode.QUEUE, LoopMode.ONE}:
                self._current_index = len(self._queue_items) - 1
                self._current_track = self._queue_items[self._current_index].track
                self._record_history_unlocked(self._current_track)
                return self._current_track

            self._current_index = 0
            self._current_track = self._queue_items[0].track
            self._clock_pos = 0.0
            self._clock_mono = time.monotonic()
            self._backend.seek_absolute(0.0)
            return None

    # --- Reproducción inteligente (Offline Local-First + Streaming) ---

    def _invoke_backend_play(
        self,
        url: str,
        headers: dict[str, str],
        play_seq: int,
        start_sec: float = 0.0,
    ) -> None:
        try:
            self._backend.play_url(url, headers, play_seq=play_seq, start_sec=start_sec)
        except TypeError:
            try:
                self._backend.play_url(url, headers, play_seq=play_seq)  # type: ignore[call-arg]
            except TypeError:
                self._backend.play_url(url, headers)  # type: ignore[call-arg]

    def prepare_track_switch(self, track: Track, start_at_sec: float = 0.0) -> int:
        """Corta de inmediato el audio anterior, resetea el reloj y desarma EOFs rezagados."""
        pos = max(0.0, float(start_at_sec))
        with self._lock:
            self._play_seq_counter += 1
            seq = self._play_seq_counter
            self._active_play_seq = 0
            self._loading_stream = True
            self._pending_resume_sec = None
            self._current_track = track
            self._clock_pos = pos
            self._clock_dur = float(track.duracion or 0)
            self._clock_playing = False
            self._clock_mono = time.monotonic()
        self._backend.stop()
        return seq

    def play_local_if_available(self, track: Track, start_at_sec: float = 0.0) -> bool:
        """Si ruta_local existe en disco, reproduce de inmediato sin consultar YouTube."""
        if not track.ruta_local:
            return False
        local_file = Path(track.ruta_local)
        if not local_file.is_file() or local_file.stat().st_size <= 0:
            return False
        pos = max(0.0, float(start_at_sec))
        with self._lock:
            self._play_seq_counter += 1
            seq = self._play_seq_counter
            self._active_play_seq = seq
            self._loading_stream = False
            self._pending_resume_sec = None
            self._current_track = track
            self._record_history_unlocked(track)
            self._clock_pos = pos
            self._clock_dur = float(track.duracion or 0)
            self._clock_playing = False
            self._clock_mono = time.monotonic()
        self._invoke_backend_play(str(local_file), {}, seq, start_sec=pos)
        return True

    def start_resolved_stream(
        self,
        track: Track,
        resolved: ResolvedStream,
        start_at_sec: float = 0.0,
    ) -> None:
        pos = max(0.0, float(start_at_sec))
        with self._lock:
            if resolved.duration > 0 and track.duracion <= 0:
                track.duracion = resolved.duration
            self._play_seq_counter += 1
            seq = self._play_seq_counter
            self._active_play_seq = seq
            self._loading_stream = False
            self._pending_resume_sec = None
            self._current_track = track
            self._record_history_unlocked(track)
            self._clock_pos = pos
            self._clock_dur = float(track.duracion or resolved.duration or 0)
            self._clock_playing = False
            self._clock_mono = time.monotonic()
        self._invoke_backend_play(resolved.stream_url, resolved.http_headers, seq, start_sec=pos)

    def toggle_pause(self) -> bool:
        paused = not self._backend.get_pause()
        self._backend.set_pause(paused)
        now = time.monotonic()
        with self._lock:
            if self._clock_playing:
                self._clock_pos += max(0.0, now - self._clock_mono)
            self._clock_playing = not paused and self._current_track is not None
            self._clock_mono = now
        return paused

    def seek_to_seconds(self, seconds: float) -> None:
        target = max(0.0, float(seconds))
        self._backend.seek_absolute(target)
        with self._lock:
            self._clock_pos = target
            self._clock_mono = time.monotonic()

    def seek_ratio(self, ratio: float) -> None:
        dur = self._backend.get_duration()
        if dur <= 0 and self._current_track:
            dur = float(self._current_track.duracion)
        if dur > 0:
            self.seek_to_seconds(max(0.0, min(1.0, ratio)) * dur)

    def change_volume(self, delta: int) -> int:
        with self._lock:
            self._volume = max(0, min(100, self._volume + delta))
            vol = self._volume
        self._backend.set_volume(vol)
        return vol

    def toggle_mute(self) -> bool:
        with self._lock:
            self._muted = not self._muted
            muted = self._muted
        self._backend.set_mute(muted)
        return muted

    def toggle_shuffle(self) -> bool:
        with self._lock:
            self._shuffle = not self._shuffle
            if not self._queue_items:
                return self._shuffle

            if self._current_track is None or self._current_index < 0:
                user_items = [i for i in self._queue_items if i.source == QueueSource.USER]
                radio_items = [i for i in self._queue_items if i.source == QueueSource.RADIO]
                if self._shuffle:
                    ctx_items = [i for i in self._queue_items if i.source == QueueSource.CONTEXT]
                    random.shuffle(ctx_items)
                else:
                    ctx_items = [
                        QueueItem(track=t, source=QueueSource.CONTEXT)
                        for t in self._unshuffled_context
                    ]
                self._queue_items = [*user_items, *ctx_items, *radio_items]
                self._current_index = -1
                return self._shuffle

            past = self._queue_items[: self._current_index]
            current_item = self._queue_items[self._current_index]
            tail = self._queue_items[self._current_index + 1 :]

            # Preservar bloque prioritario USER intacto justo después de la pista actual
            user_end = 0
            while user_end < len(tail) and tail[user_end].source == QueueSource.USER:
                user_end += 1
            user_block = tail[:user_end]
            after_user = tail[user_end:]

            future_ctx = [i for i in after_user if i.source == QueueSource.CONTEXT]
            future_radio = [i for i in after_user if i.source == QueueSource.RADIO]
            extra_user = [i for i in after_user if i.source == QueueSource.USER]

            if self._shuffle:
                random.shuffle(future_ctx)
                self._queue_items = [
                    *past,
                    current_item,
                    *user_block,
                    *extra_user,
                    *future_ctx,
                    *future_radio,
                ]
                self._current_index = len(past)
            else:
                ctx_idx = next(
                    (
                        i
                        for i, t in enumerate(self._unshuffled_context)
                        if t.youtube_id == current_item.track.youtube_id
                    ),
                    None,
                )
                if ctx_idx is not None and current_item.source == QueueSource.CONTEXT:
                    restored_past = [
                        QueueItem(track=t, source=QueueSource.CONTEXT)
                        for t in self._unshuffled_context[:ctx_idx]
                    ]
                    restored_future = [
                        QueueItem(track=t, source=QueueSource.CONTEXT)
                        for t in self._unshuffled_context[ctx_idx + 1 :]
                    ]
                    self._queue_items = [
                        *restored_past,
                        current_item,
                        *user_block,
                        *extra_user,
                        *restored_future,
                        *future_radio,
                    ]
                    self._current_index = len(restored_past)
                else:
                    remaining_ids = {i.track.youtube_id for i in future_ctx}
                    ordered_ctx = [
                        QueueItem(track=t, source=QueueSource.CONTEXT)
                        for t in self._unshuffled_context
                        if t.youtube_id in remaining_ids
                    ]
                    self._queue_items = [
                        *past,
                        current_item,
                        *user_block,
                        *extra_user,
                        *ordered_ctx,
                        *future_radio,
                    ]
                    self._current_index = len(past)
            return self._shuffle

    def cycle_loop(self) -> LoopMode:
        with self._lock:
            order = [LoopMode.OFF, LoopMode.QUEUE, LoopMode.ONE]
            nxt = (order.index(self._loop_mode) + 1) % len(order)
            self._loop_mode = order[nxt]
            return self._loop_mode

    def get_audio_activity(self) -> tuple[bool, float]:
        """Consulta ligera para el visualizador DSP sin leer time_pos ni duration."""
        with self._lock:
            track = self._current_track
            vol = self._volume
            muted = self._muted
        if track is None or muted or vol <= 0:
            return (False, 0.0)
        if self._backend.is_idle() or self._backend.get_pause():
            return (False, 0.0)
        return (True, vol / 100.0)

    def get_smooth_playback_state(self) -> tuple[Track | None, float, float, bool]:
        """Retorna (track, time_pos_interpolado, duracion, is_playing) sin llamadas IPC."""
        with self._lock:
            track = self._current_track
            pos = self._clock_pos
            dur = self._clock_dur
            playing = self._clock_playing
            stamp = self._clock_mono
        if track is None:
            return (None, 0.0, 0.0, False)
        if playing:
            pos += max(0.0, time.monotonic() - stamp)
            if dur > 0:
                pos = min(dur, pos)
        return (track, max(0.0, pos), dur, playing)

    def get_status(self) -> PlayerStatus:
        with self._lock:
            track = self._current_track
            vol = self._volume
            muted = self._muted
            shuffle = self._shuffle
            loop_mode = self._loop_mode
            loading = self._loading_stream
            pending_resume = self._pending_resume_sec
            saved_pos = self._clock_pos
            seq_before = self._active_play_seq

        # Atajo en reposo: 0 llamadas IPC/FFI cuando no hay pista activa
        if track is None:
            return PlayerStatus(
                current_track=None,
                is_playing=False,
                is_paused=False,
                time_pos=0.0,
                duration=0.0,
                progress_ratio=0.0,
                volume=vol,
                muted=muted,
                shuffle=shuffle,
                loop_mode=loop_mode,
            )

        # Atajo de sesión restaurada en pausa lista: 0 llamadas IPC/FFI hasta pulsar Espacio
        if pending_resume is not None:
            dur = float(track.duracion or 0)
            ratio = max(0.0, min(1.0, pending_resume / dur)) if dur > 0 else 0.0
            return PlayerStatus(
                current_track=track,
                is_playing=False,
                is_paused=True,
                time_pos=pending_resume,
                duration=dur,
                progress_ratio=ratio,
                volume=vol,
                muted=muted,
                shuffle=shuffle,
                loop_mode=loop_mode,
            )

        if loading:
            dur = float(track.duracion or 0)
            ratio = max(0.0, min(1.0, saved_pos / dur)) if dur > 0 else 0.0
            with self._lock:
                self._clock_dur = dur
                self._clock_playing = False
                self._clock_mono = time.monotonic()
            return PlayerStatus(
                current_track=track,
                is_playing=False,
                is_paused=False,
                time_pos=saved_pos,
                duration=dur,
                progress_ratio=ratio,
                volume=vol,
                muted=muted,
                shuffle=shuffle,
                loop_mode=loop_mode,
            )

        if hasattr(self._backend, "get_playback_snapshot"):
            idle, paused, core_idle, file_loaded, raw_time, mpv_dur = (
                self._backend.get_playback_snapshot()
            )
            duration = (
                mpv_dur
                if (file_loaded and mpv_dur > 0)
                else float(track.duracion if track else 0)
            )
            if not idle and file_loaded and raw_time is not None:
                time_pos = max(0.0, raw_time)
                actually_playing = not paused and not core_idle
            else:
                time_pos = saved_pos if not idle else 0.0
                actually_playing = False
            ui_playing = not idle and not paused
        else:
            idle = self._backend.is_idle()
            paused = self._backend.get_pause() if not idle else False
            time_pos = self._backend.get_time_pos() if not idle else 0.0
            mpv_dur = self._backend.get_duration() if not idle else 0.0
            duration = mpv_dur if mpv_dur > 0 else float(track.duracion if track else 0)
            actually_playing = not idle and not paused
            ui_playing = actually_playing

        ratio = (time_pos / duration) if duration > 0 else 0.0
        ratio = max(0.0, min(1.0, ratio))

        with self._lock:
            if not self._loading_stream and self._active_play_seq == seq_before:
                self._clock_pos = time_pos
                self._clock_dur = duration
                self._clock_playing = actually_playing
                self._clock_mono = time.monotonic()

        return PlayerStatus(
            current_track=track,
            is_playing=ui_playing,
            is_paused=paused,
            time_pos=time_pos,
            duration=duration,
            progress_ratio=ratio,
            volume=vol,
            muted=muted,
            shuffle=shuffle,
            loop_mode=loop_mode,
        )

    def shutdown(self) -> None:
        self._backend.shutdown()
