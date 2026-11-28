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

    def __init__(self, on_eof: Callable[[], None]) -> None:
        import mpv  # type: ignore[import-untyped]

        self._mpv_mod = mpv
        self._on_eof = on_eof
        self._player = mpv.MPV(
            video=False,
            ytdl=False,
            terminal=False,
            input_default_bindings=False,
            input_vo_keyboard=False,
            volume=75,
        )

        @self._player.event_callback("end-file")
        def _handle_end_file(event: object) -> None:
            reason = self._extract_end_reason(event)
            if reason == "eof":
                self._on_eof()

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

    def play_url(self, url: str, headers: dict[str, str]) -> None:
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
        self._player.command("stop")

    def get_time_pos(self) -> float:
        val = self._player.time_pos
        return float(val) if val is not None else 0.0

    def get_duration(self) -> float:
        val = self._player.duration
        return float(val) if val is not None else 0.0

    def is_idle(self) -> bool:
        return bool(self._player.idle_active)

    def set_volume(self, volume: int) -> None:
        self._player.volume = volume

    def get_volume(self) -> int:
        val = self._player.volume
        return int(round(val)) if val is not None else 75

    def set_mute(self, muted: bool) -> None:
        self._player.mute = muted

    def get_mute(self) -> bool:
        return bool(self._player.mute)

    def seek(self, seconds: float) -> None:
        try:
            self._player.seek(seconds, reference="relative")
        except Exception:
            pass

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

    def __init__(self, on_eof: Callable[[], None]) -> None:
        mpv_bin = shutil.which("mpv")
        if not mpv_bin:
            raise RuntimeError(
                "No se encontro el binario 'mpv'. Instalalo en Fedora con: sudo dnf install mpv"
            )
        self._on_eof = on_eof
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
                        if msg.get("event") == "end-file" and msg.get("reason") == "eof":
                            self._on_eof()
        except OSError:
            pass

    def _command(self, *args: object) -> object:
        with self._lock:
            self._req_id += 1
            req_id = self._req_id
            payload = (
                json.dumps({"command": list(args), "request_id": req_id}).encode("utf-8") + b"\n"
            )
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(0.5)
                    s.connect(str(self._socket_path))
                    s.sendall(payload)
                    buf = b""
                    while True:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            try:
                                msg = json.loads(line.decode("utf-8", errors="ignore"))
                            except json.JSONDecodeError:
                                continue
                            if msg.get("request_id") == req_id:
                                return msg.get("data")
            except OSError:
                return None
        return None

    def play_url(self, url: str, headers: dict[str, str]) -> None:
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
        self._command("stop")

    def get_time_pos(self) -> float:
        val = self._command("get_property", "time-pos")
        return float(val) if isinstance(val, (int, float)) else 0.0

    def get_duration(self) -> float:
        val = self._command("get_property", "duration")
        return float(val) if isinstance(val, (int, float)) else 0.0

    def is_idle(self) -> bool:
        val = self._command("get_property", "idle-active")
        return True if val is None else bool(val)

    def set_volume(self, volume: int) -> None:
        self._command("set_property", "volume", volume)

    def get_volume(self) -> int:
        val = self._command("get_property", "volume")
        return int(round(val)) if isinstance(val, (int, float)) else 75

    def set_mute(self, muted: bool) -> None:
        self._command("set_property", "mute", muted)

    def get_mute(self) -> bool:
        return bool(self._command("get_property", "mute"))

    def seek(self, seconds: float) -> None:
        self._command("seek", seconds, "relative")

    def seek_absolute(self, seconds: float) -> None:
        self._command("seek", max(0.0, seconds), "absolute")

    def shutdown(self) -> None:
        self._running = False
        try:
            self._command("quit")
        except Exception:
            pass
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._socket_path.unlink(missing_ok=True)


class AudioPlayer:
    """Controlador de reproducción local/streaming, ecualizador de 5 bandas y cola."""

    def __init__(self, on_track_finished: Callable[[], None] | None = None) -> None:
        self._lock = threading.RLock()
        self._on_track_finished = on_track_finished

        try:
            self._backend: _LibMpvBackend | _IpcMpvBackend = _LibMpvBackend(self._handle_eof)
            self.backend_name = "python-mpv"
        except (ImportError, OSError):
            self._backend = _IpcMpvBackend(self._handle_eof)
            self.backend_name = "mpv-ipc"

        self._linear_queue: list[Track] = []
        self._active_queue: list[Track] = []
        self._recent_history: deque[Track] = deque(maxlen=15)
        self._current_index: int = -1
        self._current_track: Track | None = None

        self._shuffle: bool = False
        self._loop_mode: LoopMode = LoopMode.OFF
        self._volume: int = 75
        self._muted: bool = False
        self._eq_gains: list[int] = [0, 0, 0, 0, 0]
        self._eq_preset_name: str = "Plano"
        self._backend.set_volume(self._volume)

    def _handle_eof(self) -> None:
        if self._on_track_finished is not None:
            self._on_track_finished()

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
            return list(self._active_queue)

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

    def remaining_in_queue(self) -> int:
        with self._lock:
            if not self._active_queue or self._current_index < 0:
                return 0
            return max(0, len(self._active_queue) - 1 - self._current_index)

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

    # --- Operaciones de cola ---

    def start_single_track(self, track: Track) -> Track:
        with self._lock:
            self._linear_queue = [track]
            self._active_queue = [track]
            self._current_index = 0
            self._current_track = track
            self._record_history_unlocked(track)
            return track

    def select_queue_index(self, index: int) -> Track | None:
        with self._lock:
            if not (0 <= index < len(self._active_queue)):
                return None
            chosen = self._active_queue[index]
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
            self._linear_queue = list(tracks)
            if self._shuffle and len(tracks) > 1:
                rest = [t for i, t in enumerate(tracks) if i != idx]
                random.shuffle(rest)
                self._active_queue = [chosen, *rest]
                self._current_index = 0
            else:
                self._active_queue = list(tracks)
                self._current_index = idx
            self._current_track = chosen
            self._record_history_unlocked(chosen)
            return chosen

    def enqueue(self, track: Track) -> int:
        with self._lock:
            self._linear_queue.append(track)
            self._active_queue.append(track)
            return len(self._active_queue)

    def enqueue_many(self, tracks: list[Track]) -> int:
        added = 0
        with self._lock:
            existing_ids = {t.youtube_id for t in self._active_queue}
            for track in tracks:
                if track.youtube_id in existing_ids:
                    continue
                existing_ids.add(track.youtube_id)
                self._linear_queue.append(track)
                self._active_queue.append(track)
                added += 1
        return added

    def clear_queue(self) -> None:
        with self._lock:
            self._linear_queue.clear()
            self._active_queue.clear()
            self._current_index = -1
            self._current_track = None
        self._backend.stop()

    def remove_from_queue(self, index: int) -> None:
        with self._lock:
            if 0 <= index < len(self._active_queue):
                removed = self._active_queue.pop(index)
                for lin_idx, item in enumerate(self._linear_queue):
                    if item.youtube_id == removed.youtube_id:
                        self._linear_queue.pop(lin_idx)
                        break
                if index < self._current_index:
                    self._current_index -= 1
                elif index == self._current_index:
                    self._backend.stop()
                    self._current_track = None
                    if self._active_queue:
                        self._current_index = min(index, len(self._active_queue) - 1)
                    else:
                        self._current_index = -1

    def peek_next_track(self, manual: bool = False) -> Track | None:
        with self._lock:
            if not self._active_queue:
                return None
            if not manual and self._loop_mode == LoopMode.ONE and self._current_track:
                return self._current_track

            next_idx = self._current_index + 1
            if next_idx < len(self._active_queue):
                return self._active_queue[next_idx]
            if self._loop_mode == LoopMode.QUEUE or (manual and self._loop_mode == LoopMode.ONE):
                return self._active_queue[0]
            return None

    def step_next(self, manual: bool = True) -> Track | None:
        with self._lock:
            if not self._active_queue:
                return None
            if not manual and self._loop_mode == LoopMode.ONE and self._current_track:
                return self._current_track

            next_idx = self._current_index + 1
            if next_idx < len(self._active_queue):
                self._current_index = next_idx
                self._current_track = self._active_queue[next_idx]
                self._record_history_unlocked(self._current_track)
                return self._current_track

            if self._loop_mode == LoopMode.QUEUE or (manual and self._loop_mode == LoopMode.ONE):
                if self._shuffle and len(self._active_queue) > 1:
                    random.shuffle(self._active_queue)
                self._current_index = 0
                self._current_track = self._active_queue[0]
                self._record_history_unlocked(self._current_track)
                return self._current_track

            self._current_track = None
            return None

    def step_previous(self) -> Track | None:
        if self._backend.get_time_pos() > 4.0 and self._current_track is not None:
            self._backend.seek(-self._backend.get_time_pos())
            return None

        with self._lock:
            if not self._active_queue:
                return None
            prev_idx = self._current_index - 1
            if prev_idx >= 0:
                self._current_index = prev_idx
                self._current_track = self._active_queue[prev_idx]
                self._record_history_unlocked(self._current_track)
                return self._current_track
            if self._loop_mode in {LoopMode.QUEUE, LoopMode.ONE}:
                self._current_index = len(self._active_queue) - 1
                self._current_track = self._active_queue[self._current_index]
                self._record_history_unlocked(self._current_track)
                return self._current_track
            return self._active_queue[0]

    # --- Reproducción inteligente (Offline Local-First + Streaming) ---

    def play_local_if_available(self, track: Track) -> bool:
        """Si ruta_local existe en disco, reproduce de inmediato sin consultar YouTube."""
        if not track.ruta_local:
            return False
        local_file = Path(track.ruta_local)
        if not local_file.is_file() or local_file.stat().st_size <= 0:
            return False
        with self._lock:
            self._current_track = track
            self._record_history_unlocked(track)
        self._backend.play_url(str(local_file), {})
        return True

    def start_resolved_stream(self, track: Track, resolved: ResolvedStream) -> None:
        with self._lock:
            if resolved.duration > 0 and track.duracion <= 0:
                track.duracion = resolved.duration
            self._current_track = track
            self._record_history_unlocked(track)
        self._backend.play_url(resolved.stream_url, resolved.http_headers)

    def toggle_pause(self) -> bool:
        paused = not self._backend.get_pause()
        self._backend.set_pause(paused)
        return paused

    def seek(self, delta_seconds: float) -> None:
        self._backend.seek(delta_seconds)

    def seek_ratio(self, ratio: float) -> None:
        dur = self._backend.get_duration()
        if dur <= 0 and self._current_track:
            dur = float(self._current_track.duracion)
        if dur > 0:
            self._backend.seek_absolute(max(0.0, min(1.0, ratio)) * dur)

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
            if not self._linear_queue:
                return self._shuffle

            current = self._current_track
            if self._shuffle:
                if current is not None:
                    past = self._active_queue[: self._current_index]
                    future = [
                        t
                        for t in self._active_queue[self._current_index + 1 :]
                        if t.youtube_id != current.youtube_id
                    ]
                    random.shuffle(future)
                    self._active_queue = [*past, current, *future]
                    self._current_index = len(past)
                else:
                    shuffled = list(self._linear_queue)
                    random.shuffle(shuffled)
                    self._active_queue = shuffled
            else:
                self._active_queue = list(self._linear_queue)
                if current is not None:
                    for i, t in enumerate(self._active_queue):
                        if t.youtube_id == current.youtube_id:
                            self._current_index = i
                            break
            return self._shuffle

    def cycle_loop(self) -> LoopMode:
        with self._lock:
            order = [LoopMode.OFF, LoopMode.QUEUE, LoopMode.ONE]
            nxt = (order.index(self._loop_mode) + 1) % len(order)
            self._loop_mode = order[nxt]
            return self._loop_mode

    def get_status(self) -> PlayerStatus:
        with self._lock:
            track = self._current_track
            vol = self._volume
            muted = self._muted
            shuffle = self._shuffle
            loop_mode = self._loop_mode

        idle = self._backend.is_idle()
        paused = self._backend.get_pause() if not idle else False
        time_pos = self._backend.get_time_pos() if not idle else 0.0
        mpv_dur = self._backend.get_duration() if not idle else 0.0
        duration = mpv_dur if mpv_dur > 0 else float(track.duracion if track else 0)
        ratio = (time_pos / duration) if duration > 0 else 0.0
        ratio = max(0.0, min(1.0, ratio))

        return PlayerStatus(
            current_track=track,
            is_playing=(track is not None and not idle and not paused),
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
