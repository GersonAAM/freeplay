from __future__ import annotations

import colorsys
import math
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Callable

import numpy as np
from rich.text import Text
from textual.binding import Binding
from textual.timer import Timer
from textual.widgets import Static

from database import Track
from lyrics_service import (
    LyricsDocument,
    compute_karaoke_frame_key,
    find_active_line_index,
    render_karaoke_view,
)

SAMPLE_RATE = 44100
FFT_WINDOW_SIZE = 2048
CHUNK_SAMPLES = 1470  # ~33.3 ms a 44.1 kHz (~30 FPS)
CHUNK_BYTES = CHUNK_SAMPLES * 2  # s16le mono
NUM_BANDS = 48

# Compensación de relación de aspecto de celda en fuente de terminal (ancho:alto ~ 1:1.9)
TERMINAL_ASPECT_RATIO = 1.9

BLOCK_CHARS = " ▁▂▃▄▅▆▇█"

# Mapa de bits Braille Unicode (\u2800 - \u28ff) para subcelda (dy en 0..3, dx en 0..1)
_BRAILLE_DOTS = (
    (0x01, 0x08),
    (0x02, 0x10),
    (0x04, 0x20),
    (0x40, 0x80),
)
_BRAILLE_LUT = np.array(_BRAILLE_DOTS, dtype=np.uint16)
_CIRCLE_STEPS = 720
_PACTL_BIN: str | None = shutil.which("pactl")
_PAREC_BIN: str | None = shutil.which("parec")


class ShapeMode(StrEnum):
    BARS = "Barras Simetricas"
    CIRCLE = "Circulo de Onda"
    KARAOKE = "Karaoke"


class ColorMode(StrEnum):
    FRECUENCIAS = "Frecuencias"
    RGB = "RGB"
    SOLIDO = "Solido"


class SolidColorPreset(StrEnum):
    LAVANDA = "Lavanda"
    CIAN = "Cian"
    ESMERALDA = "Esmeralda"
    AMBAR = "Ambar"


SOLID_PALETTE_HEX: dict[SolidColorPreset, str] = {
    SolidColorPreset.LAVANDA: "#cba6f7",
    SolidColorPreset.CIAN: "#00e5ff",
    SolidColorPreset.ESMERALDA: "#10b981",
    SolidColorPreset.AMBAR: "#f59e0b",
}


@dataclass(slots=True)
class SpectrumSnapshot:
    bands: np.ndarray  # shape (NUM_BANDS,), valores en [0.0, 1.0]
    sub_bass: float
    bass: float
    mids: float
    highs: float
    rms: float


def _discover_monitor_sources() -> list[str]:
    """Descubre fuentes .monitor activas en PipeWire / PulseAudio."""
    candidates: list[str] = []
    pactl_bin = _PACTL_BIN or shutil.which("pactl")
    if pactl_bin:
        try:
            res = subprocess.run(
                [pactl_bin, "get-default-sink"],
                capture_output=True,
                text=True,
                timeout=0.8,
                check=False,
            )
            default_sink = res.stdout.strip()
            if default_sink and " " not in default_sink:
                candidates.append(f"{default_sink}.monitor")
        except Exception:
            pass

        try:
            res = subprocess.run(
                [pactl_bin, "list", "short", "sources"],
                capture_output=True,
                text=True,
                timeout=0.8,
                check=False,
            )
            for line in res.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[1].endswith(".monitor"):
                    if parts[1] not in candidates:
                        candidates.append(parts[1])
        except Exception:
            pass

    if "@DEFAULT_MONITOR@" not in candidates:
        candidates.append("@DEFAULT_MONITOR@")
    return candidates


class AudioCaptureEngine:
    """Motor DSP de captura de audio en Linux (parec + numpy.fft.rfft) con fallback de amplitud."""

    def __init__(
        self,
        audio_state_fn: Callable[[], tuple[bool, float]],
    ) -> None:
        self._audio_state_fn = audio_state_fn

        self._lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[bytes] | None = None

        self._window = np.hanning(FFT_WINDOW_SIZE).astype(np.float32)
        self._freqs = np.fft.rfftfreq(FFT_WINDOW_SIZE, d=1.0 / SAMPLE_RATE)

        edges = np.geomspace(28.0, 15500.0, NUM_BANDS + 1)
        self._band_slices: list[tuple[int, int]] = []
        self._band_tilt = np.ones(NUM_BANDS, dtype=np.float32)
        for i in range(NUM_BANDS):
            lo = int(np.searchsorted(self._freqs, edges[i], side="left"))
            hi = int(np.searchsorted(self._freqs, edges[i + 1], side="right"))
            lo = max(1, min(lo, len(self._freqs) - 1))
            hi = max(lo + 1, min(hi, len(self._freqs)))
            self._band_slices.append((lo, hi))
            center_hz = math.sqrt(edges[i] * edges[i + 1])
            self._band_tilt[i] = float(np.clip((center_hz / 110.0) ** 0.36, 0.72, 3.4))

        self._running_peak: float = 0.08
        self._zero_snapshot = SpectrumSnapshot(
            bands=np.zeros(NUM_BANDS, dtype=np.float32),
            sub_bass=0.0,
            bass=0.0,
            mids=0.0,
            highs=0.0,
            rms=0.0,
        )
        self._latest = self._zero_snapshot

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._thread = threading.Thread(target=self._capture_loop, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            proc = self._proc
            self._proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def get_snapshot(self) -> SpectrumSnapshot:
        with self._lock:
            return self._latest

    def _spawn_parec(self, device: str) -> subprocess.Popen[bytes] | None:
        parec_bin = _PAREC_BIN or shutil.which("parec")
        if not parec_bin:
            return None
        try:
            proc = subprocess.Popen(
                [
                    parec_bin,
                    "--format=s16le",
                    f"--rate={SAMPLE_RATE}",
                    "--channels=1",
                    "--latency-msec=25",
                    "--process-time-msec=15",
                    f"--device={device}",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=CHUNK_BYTES * 2,
            )
            time.sleep(0.04)
            if proc.poll() is not None:
                return None
            return proc
        except OSError:
            return None

    def _compute_fft_snapshot(self, ring: np.ndarray) -> SpectrumSnapshot:
        rms = float(np.sqrt(np.mean(ring * ring)))
        if rms < 1.5e-4:
            self._running_peak = max(0.05, self._running_peak * 0.995)
            return self._zero_snapshot

        spectrum = np.abs(np.fft.rfft(ring * self._window)) / (FFT_WINDOW_SIZE * 0.5)

        raw_bands = np.empty(NUM_BANDS, dtype=np.float32)
        for i, (lo, hi) in enumerate(self._band_slices):
            slice_view = spectrum[lo:hi]
            energy = 0.65 * float(np.max(slice_view)) + 0.35 * float(np.mean(slice_view))
            raw_bands[i] = energy * self._band_tilt[i]

        compressed = np.log10(1.0 + raw_bands * 42.0).astype(np.float32)
        frame_max = float(np.max(compressed))
        self._running_peak = max(0.12, self._running_peak * 0.992, frame_max)
        norm_bands = np.clip(compressed / self._running_peak, 0.0, 1.0)

        sub_bass = float(0.65 * np.max(norm_bands[0:6]) + 0.35 * np.mean(norm_bands[0:6]))
        bass = float(0.65 * np.max(norm_bands[6:15]) + 0.35 * np.mean(norm_bands[6:15]))
        mids = float(0.65 * np.max(norm_bands[15:34]) + 0.35 * np.mean(norm_bands[15:34]))
        highs = float(
            0.65 * np.max(norm_bands[34:NUM_BANDS]) + 0.35 * np.mean(norm_bands[34:NUM_BANDS])
        )

        return SpectrumSnapshot(
            bands=norm_bands,
            sub_bass=sub_bass,
            bass=bass,
            mids=mids,
            highs=highs,
            rms=rms,
        )

    def _synthetic_amplitude_snapshot(self, t: float) -> SpectrumSnapshot:
        """Fallback suave basado en amplitud cuando parec no está disponible."""
        playing, gain = self._audio_state_fn()
        if not playing or gain <= 0.001:
            return self._zero_snapshot

        idx = np.linspace(0.0, 1.0, NUM_BANDS, dtype=np.float32)
        beat = max(0.0, math.sin(t * 4.4)) ** 3
        sub_pulse = max(0.0, math.sin(t * 2.2 + 0.4)) ** 2
        wave_a = 0.5 + 0.5 * np.sin(idx * 9.0 - t * 3.8)
        wave_b = 0.5 + 0.5 * np.cos(idx * 17.0 + t * 5.3)
        shimmer = 0.5 + 0.5 * np.sin(idx * 29.0 - t * 8.1)

        bass_env = np.exp(-idx * 3.2) * (0.45 + 0.55 * beat)
        mid_env = np.exp(-((idx - 0.45) ** 2) / 0.08) * (0.35 + 0.55 * wave_a * wave_b)
        high_env = (idx**1.3) * 0.48 * shimmer * (0.4 + 0.6 * sub_pulse)

        bands = np.clip((bass_env + mid_env + high_env) * (0.55 + 0.45 * gain), 0.0, 1.0).astype(
            np.float32
        )
        return SpectrumSnapshot(
            bands=bands,
            sub_bass=float(np.mean(bands[0:6])),
            bass=float(np.mean(bands[6:15])),
            mids=float(np.mean(bands[15:34])),
            highs=float(np.mean(bands[34:NUM_BANDS])),
            rms=0.18 * gain,
        )

    def _capture_loop(self) -> None:
        sources = _discover_monitor_sources()
        proc: subprocess.Popen[bytes] | None = None
        for src in sources:
            if not self._running:
                return
            proc = self._spawn_parec(src)
            if proc is not None:
                break

        with self._lock:
            self._proc = proc

        if proc is not None and proc.stdout is not None:
            ring = np.zeros(FFT_WINDOW_SIZE, dtype=np.float32)
            silent_while_playing = 0

            try:
                while self._running:
                    raw = proc.stdout.read(CHUNK_BYTES)
                    if not raw:
                        break
                    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
                    n = len(samples)
                    if n == 0:
                        continue
                    if n >= FFT_WINDOW_SIZE:
                        ring[:] = samples[-FFT_WINDOW_SIZE:]
                    else:
                        ring[:-n] = ring[n:]
                        ring[-n:] = samples

                    snap = self._compute_fft_snapshot(ring)
                    if snap.rms < 1e-5:
                        playing, gain = self._audio_state_fn()
                        if playing and gain > 0.02:
                            silent_while_playing += 1
                            if silent_while_playing > 75:
                                snap = self._synthetic_amplitude_snapshot(time.monotonic())
                        else:
                            silent_while_playing = 0
                    else:
                        silent_while_playing = 0

                    with self._lock:
                        self._latest = snap
            except Exception:
                pass
            finally:
                try:
                    proc.terminate()
                except Exception:
                    pass

        while self._running:
            snap = self._synthetic_amplitude_snapshot(time.monotonic())
            with self._lock:
                self._latest = snap
            time.sleep(1.0 / 30.0)


class AudioVisualizerWidget(Static):
    """Lienzo limpio de audio en tiempo real (~30 FPS) con Barras, Círculo Braille y Karaoke."""

    can_focus = True

    BINDINGS = [
        Binding("up", "karaoke_prev_verse", "Verso anterior", show=False),
        Binding("down", "karaoke_next_verse", "Verso siguiente", show=False),
    ]

    def __init__(
        self,
        engine: AudioCaptureEngine,
        playback_state_fn: Callable[[], tuple[Track | None, float, float, bool]] | None = None,
        lyrics_state_fn: Callable[[], tuple[LyricsDocument | None, bool]] | None = None,
        on_seek_seconds: Callable[[float], None] | None = None,
        id: str | None = None,
    ) -> None:
        super().__init__(id=id, markup=False)
        self.engine = engine
        self._playback_state_fn = playback_state_fn
        self._lyrics_state_fn = lyrics_state_fn
        self._on_seek_seconds = on_seek_seconds

        self.shape_mode: ShapeMode = ShapeMode.BARS
        self.color_mode: ColorMode = ColorMode.FRECUENCIAS
        self.solid_preset: SolidColorPreset = SolidColorPreset.LAVANDA

        self._smooth_bands = np.zeros(NUM_BANDS, dtype=np.float32)
        self._fall_vel = np.zeros(NUM_BANDS, dtype=np.float32)
        self._peak_caps = np.zeros(NUM_BANDS, dtype=np.float32)
        self._smooth_bass: float = 0.0

        # Geometría angular constante precalculada una sola vez para 30 FPS ligeros
        thetas = np.linspace(-math.pi, math.pi, _CIRCLE_STEPS, endpoint=False, dtype=np.float32)
        quad_phase = ((thetas * 2.0 + math.pi) % (2.0 * math.pi)) - math.pi
        u_sym = (np.abs(quad_phase) / math.pi).astype(np.float32)
        band_pos = u_sym * (NUM_BANDS - 1)
        idx_lo = np.floor(band_pos).astype(np.int32)

        self._thetas = thetas
        self._cos_t = np.cos(thetas).astype(np.float32)
        self._sin_t = np.sin(thetas).astype(np.float32)
        self._u_sym = u_sym
        self._idx_lo = idx_lo
        self._idx_hi = np.minimum(NUM_BANDS - 1, idx_lo + 1)
        self._frac = (band_pos - idx_lo).astype(np.float32)
        self._angle_norm = ((thetas + math.pi) / (2.0 * math.pi)).astype(np.float32)

        self._timer: Timer | None = None
        self._active: bool = False
        self._last_karaoke_key: tuple[object, ...] | None = None
        self._settled_idle_drawn: bool = False
        self._bar_src_x = np.linspace(0.0, 1.0, NUM_BANDS)
        self._buf_shape: tuple[int, int] = (0, 0)
        self._buf_masks = np.zeros((1, 1), dtype=np.uint16)
        self._buf_freq = np.zeros((1, 1), dtype=np.float32)
        self._buf_energy = np.zeros((1, 1), dtype=np.float32)
        self._buf_angle = np.zeros((1, 1), dtype=np.float32)

    def on_mount(self) -> None:
        self._timer = self.set_interval(1.0 / 30.0, self._tick_frame, pause=True)

    def on_resize(self) -> None:
        self._last_karaoke_key = None
        self._settled_idle_drawn = False
        if self._active:
            self._tick_frame()

    def _sync_capture_engine(self) -> None:
        if self._active and self.shape_mode != ShapeMode.KARAOKE:
            self.engine.start()
        else:
            self.engine.stop()

    def set_active(self, active: bool) -> None:
        if self._active == active:
            self._sync_capture_engine()
            return
        self._active = active
        self._last_karaoke_key = None
        self._settled_idle_drawn = False
        self._sync_capture_engine()
        if active:
            if self._timer is not None:
                self._timer.resume()
            self._tick_frame()
        else:
            if self._timer is not None:
                self._timer.pause()

    def set_shape_mode(self, mode: ShapeMode) -> None:
        self.shape_mode = mode
        self._last_karaoke_key = None
        self._settled_idle_drawn = False
        self._sync_capture_engine()
        if self._active:
            self._tick_frame()

    def cycle_shape(self) -> ShapeMode:
        order = [ShapeMode.BARS, ShapeMode.CIRCLE, ShapeMode.KARAOKE]
        nxt = (order.index(self.shape_mode) + 1) % len(order)
        self.set_shape_mode(order[nxt])
        return self.shape_mode

    def _jump_karaoke_verse(self, delta: int) -> None:
        if (
            self.shape_mode != ShapeMode.KARAOKE
            or self._on_seek_seconds is None
            or self._playback_state_fn is None
            or self._lyrics_state_fn is None
        ):
            return
        track, time_pos, _, _ = self._playback_state_fn()
        doc, loading = self._lyrics_state_fn()
        if track is None or loading or doc is None or not doc.lines:
            return
        cur_idx = find_active_line_index(doc, time_pos)
        target_idx = max(0, min(len(doc.lines) - 1, cur_idx + delta))
        self._on_seek_seconds(doc.lines[target_idx].start_sec)
        self._last_karaoke_key = None
        self._tick_frame()

    def action_karaoke_prev_verse(self) -> None:
        self._jump_karaoke_verse(-1)

    def action_karaoke_next_verse(self) -> None:
        self._jump_karaoke_verse(1)

    def cycle_color(self) -> ColorMode:
        order = [ColorMode.FRECUENCIAS, ColorMode.RGB, ColorMode.SOLIDO]
        nxt = (order.index(self.color_mode) + 1) % len(order)
        self.color_mode = order[nxt]
        self._last_karaoke_key = None
        self._settled_idle_drawn = False
        return self.color_mode

    def select_solid_preset(self, preset: SolidColorPreset) -> None:
        self.solid_preset = preset
        self.color_mode = ColorMode.SOLIDO
        self._last_karaoke_key = None
        self._settled_idle_drawn = False

    def _step_physics(self, snap: SpectrumSnapshot) -> None:
        target = snap.bands
        rising = target >= self._smooth_bands
        self._smooth_bands = np.where(
            rising,
            self._smooth_bands + 0.65 * (target - self._smooth_bands),
            self._smooth_bands,
        )
        self._fall_vel = np.where(rising, 0.008, np.minimum(0.09, self._fall_vel + 0.0045))
        falling_vals = np.maximum(target, self._smooth_bands - self._fall_vel)
        self._smooth_bands = np.where(rising, self._smooth_bands, falling_vals)
        self._smooth_bands = np.clip(self._smooth_bands, 0.0, 1.0)

        self._peak_caps = np.maximum(self._smooth_bands, self._peak_caps - 0.012)
        self._smooth_bass = 0.6 * self._smooth_bass + 0.4 * max(snap.sub_bass, snap.bass)

    def _resolve_color(
        self,
        freq_ratio: float,
        energy: float,
        pos_ratio: float,
        now_t: float,
        snap: SpectrumSnapshot,
    ) -> str:
        if self.color_mode == ColorMode.SOLIDO:
            return SOLID_PALETTE_HEX[self.solid_preset]

        if self.color_mode == ColorMode.RGB:
            hue = (pos_ratio - now_t * 0.22) % 1.0
            r, g, b = colorsys.hsv_to_rgb(hue, 0.82, min(1.0, 0.72 + 0.28 * energy))
            return f"#{int(r * 255):02x}{int(g * 255):02x}{int(b * 255):02x}"

        if freq_ratio < 0.30:
            boost = min(1.0, max(energy, snap.bass))
            r = 255
            g = int(20 + 45 * (1.0 - boost))
            b = int(95 + 125 * boost)
            return f"#{r:02x}{g:02x}{b:02x}"
        if freq_ratio < 0.68:
            boost = min(1.0, max(energy, snap.mids))
            r = 255
            g = int(125 + 115 * boost)
            b = int(15 + 45 * boost)
            return f"#{r:02x}{g:02x}{b:02x}"

        boost = min(1.0, max(energy, snap.highs))
        r = int(20 + 225 * (boost**1.5))
        g = int(215 + 40 * boost)
        b = 255
        return f"#{r:02x}{g:02x}{b:02x}"

    def _tick_frame(self) -> None:
        if not self._active:
            return
        w = self.size.width
        h = self.size.height
        if w < 6 or h < 3:
            return

        now_t = time.monotonic()
        if self.shape_mode == ShapeMode.KARAOKE:
            track, time_pos = None, 0.0
            if self._playback_state_fn is not None:
                track, time_pos, _, _ = self._playback_state_fn()
            doc, loading = (None, False)
            if self._lyrics_state_fn is not None:
                doc, loading = self._lyrics_state_fn()
            solid_hex = SOLID_PALETTE_HEX[self.solid_preset]
            if self.color_mode != ColorMode.RGB:
                k_key = compute_karaoke_frame_key(
                    w, h, track, doc, loading, time_pos, self.color_mode.value, solid_hex, False
                )
                if k_key == self._last_karaoke_key:
                    return
                self._last_karaoke_key = k_key
            canvas = render_karaoke_view(
                width=w,
                height=h,
                track=track,
                doc=doc,
                loading=loading,
                time_pos=time_pos,
                color_mode_name=self.color_mode.value,
                solid_hex=solid_hex,
                now_t=now_t,
                show_header=False,
            )
            self.update(canvas)
            return

        snap = self.engine.get_snapshot()
        self._step_physics(snap)

        is_idle_settled = (
            self.color_mode != ColorMode.RGB
            and snap.rms < 1e-5
            and float(np.max(self._smooth_bands)) < 0.002
            and float(np.max(self._peak_caps)) < 0.002
        )
        if is_idle_settled:
            if self._settled_idle_drawn:
                return
            self._settled_idle_drawn = True
        else:
            self._settled_idle_drawn = False

        if self.shape_mode == ShapeMode.BARS:
            canvas = self._render_symmetric_bars(w, h, snap, now_t)
        else:
            canvas = self._render_braille_circle(w, h, snap, now_t)

        self.update(canvas)

    def _render_symmetric_bars(
        self, width: int, height: int, snap: SpectrumSnapshot, now_t: float
    ) -> Text:
        """Lienzo limpio de barras simétricas (sin etiquetas ni telemetría)."""
        bar_rows = max(2, int(height * 0.84))
        pad_top = max(0, (height - bar_rows) // 2)

        step = 3 if width >= 76 else 2
        bar_w = 2 if step == 3 else 1
        half_count = max(2, min(NUM_BANDS, max(2, (width - 2)) // (2 * step)))

        dst_x = np.linspace(0.0, 1.0, half_count)
        half_vals = np.interp(dst_x, self._bar_src_x, self._smooth_bands)
        half_peaks = np.interp(dst_x, self._bar_src_x, self._peak_caps)

        mirrored_vals = np.concatenate([half_vals[::-1], half_vals])
        mirrored_peaks = np.concatenate([half_peaks[::-1], half_peaks])
        mirrored_freq = np.concatenate([dst_x[::-1], dst_x])
        total_bars = len(mirrored_vals)

        total_bars_width = total_bars * step - (step - bar_w)
        left_margin = max(0, (width - total_bars_width) // 2)

        bar_colors = [
            self._resolve_color(
                freq_ratio=float(mirrored_freq[i]),
                energy=float(mirrored_vals[i]),
                pos_ratio=i / max(1, total_bars - 1),
                now_t=now_t,
                snap=snap,
            )
            for i in range(total_bars)
        ]

        max_eighths = bar_rows * 8
        heights_8 = [int(round(float(v) * max_eighths)) for v in mirrored_vals]
        peaks_row = [
            min(bar_rows - 1, int(float(p) * (bar_rows - 0.01))) for p in mirrored_peaks
        ]

        out = Text()
        margin_str = " " * left_margin
        gap_str = " " * (step - bar_w)

        for _ in range(pad_top):
            out.append("\n")

        for r in range(bar_rows - 1, -1, -1):
            out.append(margin_str)
            row_base_8 = r * 8
            for b_idx in range(total_bars):
                rem = heights_8[b_idx] - row_base_8
                if rem >= 8:
                    out.append("█" * bar_w, style=bar_colors[b_idx])
                elif rem > 0:
                    out.append(BLOCK_CHARS[rem] * bar_w, style=bar_colors[b_idx])
                elif r == peaks_row[b_idx] and heights_8[b_idx] > 4:
                    out.append("▔" * bar_w, style="dim " + bar_colors[b_idx])
                elif r == 0:
                    out.append("▁" * bar_w, style="#3b3854")
                else:
                    out.append(" " * bar_w)

                if b_idx < total_bars - 1 and gap_str:
                    out.append(gap_str)
            if r > 0:
                out.append("\n")

        return out

    def _render_braille_circle(
        self, width: int, height: int, snap: SpectrumSnapshot, now_t: float
    ) -> Text:
        """Círculo geométricamente perfecto con corrección aspect_ratio = 1.9 y simetría radial."""
        canvas_h = max(3, height)
        sub_w = width * 2
        sub_h = canvas_h * 4

        aspect_ratio = TERMINAL_ASPECT_RATIO
        cx = width * 0.5
        cy = canvas_h * 0.5
        # Radio máximo en unidades de fila para encajar redondo en cualquier ventana
        max_r = min(cx / aspect_ratio, cy) * 0.92

        base_r = max_r * (0.56 + 0.10 * self._smooth_bass)
        max_disp = max_r * 0.28

        shape = (canvas_h, width)
        if self._buf_shape != shape:
            self._buf_shape = shape
            self._buf_masks = np.zeros(shape, dtype=np.uint16)
            self._buf_freq = np.zeros(shape, dtype=np.float32)
            self._buf_energy = np.zeros(shape, dtype=np.float32)
            self._buf_angle = np.zeros(shape, dtype=np.float32)
        else:
            self._buf_masks.fill(0)
            self._buf_freq.fill(0.0)
            self._buf_energy.fill(0.0)
            self._buf_angle.fill(0.0)

        masks = self._buf_masks
        cell_freq = self._buf_freq
        cell_energy = self._buf_energy
        cell_angle = self._buf_angle

        thetas = self._thetas
        u_sym = self._u_sym
        cos_t = self._cos_t
        sin_t = self._sin_t
        angle_norm = self._angle_norm

        radial_energy = (1.0 - self._frac) * self._smooth_bands[self._idx_lo] + (
            self._frac * self._smooth_bands[self._idx_hi]
        )

        harmonic = (
            0.045 * np.sin(thetas * 6.0 + now_t * 4.5) * (0.25 + radial_energy)
            + 0.030 * np.cos(thetas * 12.0 - now_t * 6.2) * radial_energy
        )
        r_outer = base_r + max_disp * (radial_energy + harmonic)
        r_inner = base_r * (0.66 - 0.14 * radial_energy)

        # Escritura vectorizada de bits Braille (x = cx + r * cos(theta) * aspect_ratio)
        for layer_idx, r_arr in enumerate((r_outer, r_outer - 0.25, r_inner)):
            x_char = cx + r_arr * cos_t * aspect_ratio
            y_char = cy + r_arr * sin_t

            px_arr = np.rint(x_char * 2.0).astype(np.int32)
            py_arr = np.rint(y_char * 4.0).astype(np.int32)
            valid = (px_arr >= 0) & (px_arr < sub_w) & (py_arr >= 0) & (py_arr < sub_h)

            vx = px_arr[valid]
            vy = py_arr[valid]
            cell_x = vx >> 1
            cell_y = vy >> 2
            dot_bits = _BRAILLE_LUT[vy & 3, vx & 1]

            np.bitwise_or.at(masks, (cell_y, cell_x), dot_bits)

            vu = u_sym[valid]
            ve = radial_energy[valid]
            va = angle_norm[valid]
            if layer_idx == 0:
                cell_freq[cell_y, cell_x] = vu
                cell_energy[cell_y, cell_x] = ve
                cell_angle[cell_y, cell_x] = va
            else:
                stronger = ve >= cell_energy[cell_y, cell_x]
                if np.any(stronger):
                    sy = cell_y[stronger]
                    sx = cell_x[stronger]
                    cell_freq[sy, sx] = vu[stronger]
                    cell_energy[sy, sx] = ve[stronger]
                    cell_angle[sy, sx] = va[stronger]

        # Filamentos radiales con la misma compensación geométrica aspect_ratio = 1.9
        for step_i in range(0, _CIRCLE_STEPS, 12):
            e_val = float(radial_energy[step_i])
            if e_val < 0.28:
                continue
            r_start = float(r_inner[step_i])
            r_end = float(r_outer[step_i])
            n_dots = max(2, int((r_end - r_start) * 2.2))
            c_val = float(cos_t[step_i])
            s_val = float(sin_t[step_i])
            u_val = float(u_sym[step_i])
            a_val = float(angle_norm[step_i])
            for k in range(1, n_dots):
                rk = r_start + (r_end - r_start) * (k / n_dots)
                x_c = cx + rk * c_val * aspect_ratio
                y_c = cy + rk * s_val
                px = int(round(x_c * 2.0))
                py = int(round(y_c * 4.0))
                if 0 <= px < sub_w and 0 <= py < sub_h:
                    cy_i = py >> 2
                    cx_i = px >> 1
                    masks[cy_i, cx_i] |= _BRAILLE_DOTS[py & 3][px & 1]
                    cell_freq[cy_i, cx_i] = u_val
                    cell_energy[cy_i, cx_i] = e_val
                    cell_angle[cy_i, cx_i] = a_val

        out = Text()
        for row_idx in range(canvas_h):
            row_masks = masks[row_idx]
            if np.any(row_masks):
                run_chars: list[str] = []
                run_style: str | None = None
                last_nonzero = int(np.max(np.nonzero(row_masks)[0]))

                for col_idx in range(last_nonzero + 1):
                    m = int(row_masks[col_idx])
                    if m == 0:
                        ch = " "
                        style = None
                    else:
                        ch = chr(0x2800 + m)
                        style = self._resolve_color(
                            freq_ratio=float(cell_freq[row_idx, col_idx]),
                            energy=float(cell_energy[row_idx, col_idx]),
                            pos_ratio=float(cell_angle[row_idx, col_idx]),
                            now_t=now_t,
                            snap=snap,
                        )

                    if style == run_style:
                        run_chars.append(ch)
                    else:
                        if run_chars:
                            out.append("".join(run_chars), style=run_style or "")
                        run_chars = [ch]
                        run_style = style

                if run_chars:
                    out.append("".join(run_chars), style=run_style or "")

            if row_idx < canvas_h - 1:
                out.append("\n")

        return out
