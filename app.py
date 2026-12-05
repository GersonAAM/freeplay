from __future__ import annotations

import sqlite3
import sys
import time
from enum import StrEnum
from pathlib import Path
from typing import Callable

from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.coordinate import Coordinate
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Input,
    Label,
    OptionList,
    Static,
)
from textual.widgets.option_list import Option

from database import MusicDatabase, Playlist, Track, format_seconds
from lyrics_service import (
    LyricsDocument,
    LyricsService,
    LyricsViewWidget,
    is_verified_lyrics_payload,
    max_lrc_timestamp,
    parse_lyrics_payload,
)
from player import (
    EQ_BAND_LABELS,
    EQ_MAX_DB,
    EQ_MIN_DB,
    AudioPlayer,
    LoopMode,
    QueueItem,
    QueueSource,
)
from visualizer import (
    AudioCaptureEngine,
    AudioVisualizerWidget,
    ColorMode,
    ShapeMode,
    SolidColorPreset,
)
from youtube_service import ResolvedStream, YouTubeService, is_youtube_url


# Pide confirmación antes de borrados destructivos (playlist completa o canción de la Biblioteca).
# Ponlo en False si prefieres el comportamiento anterior (borrado inmediato).
CONFIRM_DESTRUCTIVE_DELETES = True


class SearchMode(StrEnum):
    LOCAL = "local"
    YOUTUBE = "youtube"


class ViewKind(StrEnum):
    LIBRARY = "library"
    QUEUE = "queue"
    PLAYLIST = "playlist"
    SEARCH_RESULTS = "search"
    LYRICS = "lyrics"
    VISUALIZER = "visualizer"


class WindowLayoutMode(StrEnum):
    FULL = "full"
    SOLO_VISUAL = "solo-visual"
    MINI_BAR = "mini-bar"


class TrackProgressBar(Static):
    """Barra de progreso ASCII/Unicode simétrica (━━━━━━━━━━━━) con soporte de clic para seek."""

    def __init__(self, on_seek: Callable[[float], None], id: str | None = None) -> None:
        super().__init__(id=id, markup=False)
        self._on_seek = on_seek
        self._ratio: float = 0.0
        self._drawn: bool = False

    def set_ratio(self, ratio: float) -> None:
        clamped = max(0.0, min(1.0, ratio))
        if abs(clamped - self._ratio) >= 0.001 or not self._drawn:
            self._ratio = clamped
            self._redraw()

    def on_resize(self) -> None:
        self._redraw()

    def _redraw(self) -> None:
        w = max(8, self.size.width)
        filled = int(round(self._ratio * w))
        filled = max(0, min(w, filled))
        bar = Text()
        if filled > 0:
            bar.append("━" * max(0, filled - 1), style="bold #cba6f7")
            bar.append("●", style="bold #f5c2e7")
        if filled < w:
            bar.append("─" * (w - filled), style="#313244")
        self._drawn = True
        self.update(bar)

    def on_click(self, event: events.Click) -> None:
        w = max(1, self.size.width)
        self._on_seek(max(0.0, min(1.0, event.x / w)))


class EqualizerModal(ModalScreen[None]):
    """Modal interactivo en ASCII para el Ecualizador de 5 Bandas en Tiempo Real."""

    BINDINGS = [
        Binding("escape,e,enter", "close_modal", "Cerrar"),
        Binding("left,h", "prev_band", "Banda Ant."),
        Binding("right,l", "next_band", "Banda Sig."),
        Binding("up,k", "gain_up", "+1 dB"),
        Binding("down,j", "gain_down", "-1 dB"),
        Binding("pageup", "gain_up_fast", "+3 dB"),
        Binding("pagedown", "gain_down_fast", "-3 dB"),
        Binding("1", "preset_flat", "Plano"),
        Binding("2", "preset_bass", "Bass Boost"),
        Binding("3", "preset_vocal", "Vocal"),
        Binding("4", "preset_treble", "Agudos"),
    ]

    def __init__(self, player: AudioPlayer) -> None:
        super().__init__()
        self.player = player
        self.selected_band: int = 0

    def compose(self) -> ComposeResult:
        with Vertical(classes="eq-dialog"):
            yield Label(
                Text("[=] Ecualizador de 5 Bandas en Tiempo Real (mpv lavfi)"),
                classes="modal-title",
            )
            yield Label(
                Text("Flechas [Izq/Der] Banda  |  [Arr/Aba] -12dB a +12dB  |  [1-4] Presets"),
                classes="modal-subtitle",
            )
            yield Static(id="eq-sliders-canvas")
            with Horizontal(id="eq-presets-row"):
                yield Button(Text("[1] Plano"), id="btn-eq-flat", classes="eq-preset-btn")
                yield Button(Text("[2] Bass Boost"), id="btn-eq-bass", classes="eq-preset-btn")
                yield Button(Text("[3] Vocal"), id="btn-eq-vocal", classes="eq-preset-btn")
                yield Button(Text("[4] Agudos"), id="btn-eq-treble", classes="eq-preset-btn")
            with Horizontal(classes="modal-actions"):
                yield Label(id="eq-preset-status")
                yield Button(Text("[Cerrar]"), variant="primary", id="btn-eq-close")

    def on_mount(self) -> None:
        self._render_sliders()

    def _render_sliders(self) -> None:
        gains = self.player.eq_gains
        preset = self.player.eq_preset_name
        canvas = Text()

        # 13 niveles verticales de +12 dB a -12 dB (paso visual de 2 dB)
        levels = list(range(EQ_MAX_DB, EQ_MIN_DB - 1, -2))
        col_w = 9

        for lvl in levels:
            if lvl in (12, 6, 0, -6, -12):
                scale_lbl = f"{lvl:+3d}dB " if lvl != 0 else "  0dB "
            else:
                scale_lbl = "      "
            canvas.append(scale_lbl, style="dim")

            for b_idx, gain in enumerate(gains):
                is_sel = b_idx == self.selected_band
                # Determinar si el cursor [=] cae en esta fila (redondeando al par más cercano)
                knob_lvl = int(round(gain / 2.0) * 2)
                knob_lvl = max(EQ_MIN_DB, min(EQ_MAX_DB, knob_lvl))

                if lvl == knob_lvl:
                    token = "[=]" if is_sel else "[-]"
                    pad_l = (col_w - len(token)) // 2
                    pad_r = col_w - len(token) - pad_l
                    fill_ch = "-" if lvl == 0 else " "
                    canvas.append(fill_ch * pad_l, style="#45475a")
                    canvas.append(
                        token,
                        style="bold #cba6f7" if is_sel else "bold #89dceb",
                    )
                    canvas.append(fill_ch * pad_r, style="#45475a")
                elif lvl == 0:
                    half = col_w // 2
                    canvas.append("-" * half, style="#45475a")
                    canvas.append("#" if gain != 0 else "+", style="#6c7086")
                    canvas.append("-" * (col_w - half - 1), style="#45475a")
                else:
                    in_bar = (gain > 0 and 0 < lvl < knob_lvl) or (
                        gain < 0 and knob_lvl < lvl < 0
                    )
                    half = col_w // 2
                    canvas.append(" " * half)
                    if in_bar:
                        bar_color = "#a6e3a1" if gain > 0 else "#f9e2af"
                        canvas.append("#", style=f"bold {bar_color}" if is_sel else bar_color)
                    else:
                        canvas.append("|", style="#585b70" if is_sel else "#3b3854")
                    canvas.append(" " * (col_w - half - 1))
            canvas.append("\n")

        # Fila de valores numéricos en dB
        canvas.append("      ")
        for b_idx, gain in enumerate(gains):
            val_str = f"{gain:+d}dB" if gain != 0 else "0dB"
            centered = val_str.center(col_w)
            style = "bold #cba6f7" if b_idx == self.selected_band else "#cdd6f4"
            canvas.append(centered, style=style)
        canvas.append("\n")

        # Fila de frecuencias
        canvas.append("      ")
        for b_idx, freq_lbl in enumerate(EQ_BAND_LABELS):
            tag = f">{freq_lbl}<" if b_idx == self.selected_band else freq_lbl
            centered = tag.center(col_w)
            style = "bold #cba6f7" if b_idx == self.selected_band else "dim"
            canvas.append(centered, style=style)

        self.query_one("#eq-sliders-canvas", Static).update(canvas)
        self.query_one("#eq-preset-status", Label).update(
            Text(f"Perfil activo: [{preset}]")
        )

        btn_map = {
            "#btn-eq-flat": "Plano",
            "#btn-eq-bass": "Bass Boost",
            "#btn-eq-vocal": "Vocal",
            "#btn-eq-treble": "Agudos",
        }
        for sel, p_name in btn_map.items():
            self.query_one(sel, Button).set_class(preset == p_name, "-selected")

    def action_close_modal(self) -> None:
        self.dismiss(None)

    def action_prev_band(self) -> None:
        self.selected_band = (self.selected_band - 1) % len(EQ_BAND_LABELS)
        self._render_sliders()

    def action_next_band(self) -> None:
        self.selected_band = (self.selected_band + 1) % len(EQ_BAND_LABELS)
        self._render_sliders()

    def action_gain_up(self) -> None:
        self.player.adjust_eq_band(self.selected_band, 1)
        self._render_sliders()

    def action_gain_down(self) -> None:
        self.player.adjust_eq_band(self.selected_band, -1)
        self._render_sliders()

    def action_gain_up_fast(self) -> None:
        self.player.adjust_eq_band(self.selected_band, 3)
        self._render_sliders()

    def action_gain_down_fast(self) -> None:
        self.player.adjust_eq_band(self.selected_band, -3)
        self._render_sliders()

    def action_preset_flat(self) -> None:
        self.player.apply_eq_preset("Plano")
        self._render_sliders()

    def action_preset_bass(self) -> None:
        self.player.apply_eq_preset("Bass Boost")
        self._render_sliders()

    def action_preset_vocal(self) -> None:
        self.player.apply_eq_preset("Vocal")
        self._render_sliders()

    def action_preset_treble(self) -> None:
        self.player.apply_eq_preset("Agudos")
        self._render_sliders()

    @on(Button.Pressed, "#btn-eq-flat")
    def _on_flat(self) -> None:
        self.action_preset_flat()

    @on(Button.Pressed, "#btn-eq-bass")
    def _on_bass(self) -> None:
        self.action_preset_bass()

    @on(Button.Pressed, "#btn-eq-vocal")
    def _on_vocal(self) -> None:
        self.action_preset_vocal()

    @on(Button.Pressed, "#btn-eq-treble")
    def _on_treble(self) -> None:
        self.action_preset_treble()

    @on(Button.Pressed, "#btn-eq-close")
    def _on_close_btn(self) -> None:
        self.dismiss(None)


class NewPlaylistModal(ModalScreen[str | None]):
    """Modal para crear una nueva playlist en SQLite."""

    BINDINGS = [Binding("escape", "cancel", "Cancelar")]

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-dialog"):
            yield Label(Text("[+] Nueva Playlist"), classes="modal-title")
            yield Input(
                placeholder="Nombre de la playlist (ej. Synthwave, Estudio...)",
                id="playlist-name-input",
            )
            with Horizontal(classes="modal-actions"):
                yield Button(Text("[Cancelar]"), id="btn-cancel")
                yield Button(Text("[Crear]"), variant="primary", id="btn-confirm")

    def on_mount(self) -> None:
        self.query_one("#playlist-name-input", Input).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#btn-cancel")
    def _cancel_btn(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#btn-confirm")
    @on(Input.Submitted, "#playlist-name-input")
    def _submit(self) -> None:
        value = self.query_one("#playlist-name-input", Input).value.strip()
        if value:
            self.dismiss(value)


class SaveTrackModal(ModalScreen[tuple[str, int | str] | None]):
    """Modal 100% ASCII para guardar una canción en la Biblioteca o en una Playlist."""

    BINDINGS = [Binding("escape", "cancel", "Cancelar")]

    def __init__(self, track: Track, playlists: list[Playlist]) -> None:
        super().__init__()
        self.track = track
        self.playlists = playlists

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-dialog"):
            yield Label(Text("[+] Guardar Cancion"), classes="modal-title")
            yield Label(
                Text(f"{self.track.titulo} | {self.track.canal}"),
                classes="modal-subtitle",
            )
            options = [Option(Text("[*] Solo en Biblioteca (Todas)"), id="lib")]
            for pl in self.playlists:
                off_tag = " [OFFLINE]" if pl.offline else ""
                options.append(
                    Option(
                        Text(f":: {pl.nombre} ({pl.total_canciones}){off_tag}"),
                        id=f"pl:{pl.id}",
                    )
                )
            yield OptionList(*options, id="save-playlist-options")
            yield Input(
                placeholder="O escribe aqui para crear y guardar en nueva playlist...",
                id="quick-new-playlist",
            )
            with Horizontal(classes="modal-actions"):
                yield Button(Text("[Cancelar]"), id="btn-save-cancel")

    def on_mount(self) -> None:
        self.query_one("#save-playlist-options", OptionList).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#btn-save-cancel")
    def _on_cancel(self) -> None:
        self.dismiss(None)

    @on(OptionList.OptionSelected, "#save-playlist-options")
    def _on_option_chosen(self, event: OptionList.OptionSelected) -> None:
        opt_id = event.option.id or "lib"
        if opt_id == "lib":
            self.dismiss(("library", 0))
        elif opt_id.startswith("pl:"):
            self.dismiss(("playlist", int(opt_id.split(":", 1)[1])))

    @on(Input.Submitted, "#quick-new-playlist")
    def _on_new_playlist_submit(self, event: Input.Submitted) -> None:
        name = event.value.strip()
        if name:
            self.dismiss(("new_playlist", name))


class ConfirmDeleteModal(ModalScreen[bool]):
    """Modal de confirmación para borrados destructivos. Devuelve True si se confirma."""

    BINDINGS = [
        Binding("escape,n", "cancel", "Cancelar"),
        Binding("y,s", "confirm", "Confirmar"),
    ]

    def __init__(self, title: str, message: str, detail: str = "") -> None:
        super().__init__()
        self._dlg_title = title
        self._dlg_message = message
        self._dlg_detail = detail

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-dialog"):
            yield Label(Text(self._dlg_title), classes="modal-title")
            yield Label(Text(self._dlg_message), id="confirm-message")
            if self._dlg_detail:
                yield Label(Text(self._dlg_detail), id="confirm-detail")
            with Horizontal(classes="modal-actions"):
                yield Button(Text("[Cancelar]"), id="btn-confirm-cancel")
                yield Button(Text("[Eliminar]"), id="btn-confirm-ok")

    def on_mount(self) -> None:
        # El foco empieza en "Cancelar": un Enter accidental nunca borra nada.
        self.query_one("#btn-confirm-cancel", Button).focus()

    def action_cancel(self) -> None:
        self.dismiss(False)

    def action_confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#btn-confirm-cancel")
    def _on_cancel_pressed(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#btn-confirm-ok")
    def _on_ok_pressed(self) -> None:
        self.dismiss(True)


def _resolve_css_path() -> str:
    candidates = (
        Path(__file__).resolve().parent / "styles.tcss",
        Path(sys.prefix) / "styles.tcss",
        Path("/usr/share/freeplay/styles.tcss"),
    )
    for path in candidates:
        if path.is_file():
            return str(path)
    return str(candidates[0])


class YouTubeMusicTUI(App[None]):
    """Reproductor TUI Offline-First con Radio Anti-Clones, EQ 5 Bandas y Visualizador DSP."""

    CSS_PATH = _resolve_css_path()
    # Estilos de los widgets nuevos (colores literales: las variables $ de styles.tcss
    # no se comparten entre fuentes CSS distintas).
    CSS = """
    #btn-delete-playlist {
        width: 100%;
        min-width: 0;
        height: 1;
        margin: 0;
        text-align: left;
        content-align: left middle;
        background: transparent;
        color: #f38ba8;
        border: none;
        padding: 0 1;
        text-style: bold;
    }
    #btn-delete-playlist:hover, #btn-delete-playlist:focus {
        background: #f38ba8 24%;
        color: #cdd6f4;
    }
    #btn-delete-track {
        width: auto;
        min-width: 0;
        height: 1;
        margin: 0 0 0 1;
        padding: 0 1;
        border: none;
        background: #1e1e2e;
        color: #f38ba8;
        text-style: bold;
    }
    #btn-delete-track:hover, #btn-delete-track:focus {
        background: #f38ba8 24%;
        color: #cdd6f4;
        text-style: bold;
    }
    #confirm-message {
        width: 100%;
        height: auto;
        color: #cdd6f4;
        margin-bottom: 1;
        text-wrap: wrap;
    }
    #confirm-detail {
        width: 100%;
        height: auto;
        color: #a6adc8;
        text-wrap: wrap;
    }
    #btn-confirm-ok {
        background: #f38ba8;
        color: #11111b;
        text-style: bold;
    }
    #btn-confirm-ok:hover, #btn-confirm-ok:focus {
        background: #f38ba8 80%;
        color: #11111b;
    }
    """
    TITLE = "FreePlay"

    BINDINGS = [
        Binding("k", "toggle_lyrics", "Letra", show=True),
        Binding("r", "refresh_lyrics", "Re-sincronizar", show=False),
        Binding("left_square_bracket", "lyrics_earlier", "Letra -0.5s", show=False),
        Binding("right_square_bracket", "lyrics_later", "Letra +0.5s", show=False),
        Binding("v", "toggle_visualizer", "Visualizador", show=True),
        Binding("f", "cycle_viz_shape", "Forma", show=True),
        Binding("c", "cycle_viz_color", "Color", show=True),
        Binding("z", "toggle_solo_visual", "Solo Visual", show=True),
        Binding("x", "toggle_mini_bar", "Solo Barra", show=True),
        Binding("e", "open_equalizer", "EQ", show=True),
        Binding("o", "download_offline_playlist", "Offline", show=True),
        Binding("slash", "focus_search", "Buscar", show=True),
        Binding("space", "toggle_pause", "Pausa", show=True),
        Binding("q", "enqueue_selected", "Cola", show=False),
        Binding("a", "save_selected", "Guardar", show=False),
        Binding("n", "new_playlist", "Nueva Playlist", show=False),
        Binding("m", "toggle_mute", "Mute", show=False),
        Binding("plus,equal", "volume_up", "Vol +", show=False),
        Binding("minus", "volume_down", "Vol -", show=False),
        Binding("s", "toggle_shuffle", "Shuffle", show=False),
        Binding("l", "cycle_loop", "Loop", show=False),
        Binding("greater_than,period", "next_track", "Siguiente", show=False),
        Binding("less_than,comma", "prev_track", "Anterior", show=False),
        Binding("d", "delete_context_item", "Quitar/Borrar", show=False),
        Binding("delete", "remove_from_playlist", "Quitar de Playlist", show=True),
        Binding("1", "solid_lavanda", "Solido Lavanda", show=False),
        Binding("2", "solid_cian", "Solido Cian", show=False),
        Binding("3", "solid_esmeralda", "Solido Esmeralda", show=False),
        Binding("4", "solid_ambar", "Solido Ambar", show=False),
        Binding("escape", "focus_main_content", "Volver", show=False),
        Binding("ctrl+c", "quit", "Salir", show=True, priority=True),
    ]

    def __init__(
        self,
        initial_query: str | None = None,
        start_mode: str = "normal",
    ) -> None:
        super().__init__()
        self._initial_query = initial_query.strip() if initial_query else None
        self._start_mode = start_mode
        self.db = MusicDatabase()
        self.yt = YouTubeService()
        self.lyrics_service = LyricsService()
        self.player = AudioPlayer(on_track_finished=self._on_mpv_eof)
        self.audio_engine = AudioCaptureEngine(
            audio_state_fn=self.player.get_audio_activity,
        )

        self.search_mode: SearchMode = SearchMode.YOUTUBE
        self.active_view: ViewKind = ViewKind.LIBRARY
        self._previous_non_viz_view: ViewKind = ViewKind.LIBRARY
        self.window_mode: WindowLayoutMode = WindowLayoutMode.FULL
        self._view_before_minimal: ViewKind = ViewKind.LIBRARY

        self.active_playlist_id: int | None = None
        self.active_playlist_name: str = ""
        self._downloading_playlists: set[int] = set()

        self.displayed_tracks: list[Track] = []
        self._current_table_title: str = "Biblioteca (Todas)"
        self.last_search_tracks: list[Track] = []
        self.last_search_label: str = ""
        self._search_is_playlist: bool = False

        self._play_token: int = 0
        self._radio_token: int = 0
        self._auto_radio_enabled: bool = False
        self._radio_fetching: bool = False
        self._preloaded_target_id: str | None = None
        self._consecutive_errors: int = 0

        self._lyrics_token: int = 0
        self._current_lyrics: LyricsDocument | None = None
        self._lyrics_loading: bool = False
        self._lyrics_offset_sec: float = 0.0

        # Estado responsivo y caché de polling / UI / sesión
        self._width_tier: str = "full"
        self._col_keys: list[object] = []
        self._last_elapsed_txt: str = "00:00"
        self._last_total_txt: str = "00:00"
        self._last_paused_state: bool | None = None
        self._marked_row_idx: int | None = None
        self._last_table_width: int = -1
        self._last_vol_ui_state: tuple[int, bool, str] | None = None
        self._playback_origin: str = "library"
        self._origin_playlist_id: int | None = None
        self._origin_playlist_name: str = ""
        self._last_search_query: str = ""
        self._last_session_save_mono: float = 0.0

    def compose(self) -> ComposeResult:
        with Horizontal(id="main-workspace"):
            # 1. Sidebar Izquierda Simétrica
            with Vertical(id="sidebar"):
                yield Label(Text("NAVEGACION"), classes="sidebar-section-title")
                with Vertical(id="nav-fixed"):
                    yield Button(
                        Text("[*] Biblioteca"),
                        id="btn-nav-library",
                        classes="nav-btn -active",
                    )
                    yield Button(
                        Text("[>] Cola (0)"),
                        id="btn-nav-queue",
                        classes="nav-btn",
                    )
                    yield Button(
                        Text("[k] Letra"),
                        id="btn-nav-lyrics",
                        classes="nav-btn",
                    )
                    yield Button(
                        Text("[v] Visualizador"),
                        id="btn-nav-visualizer",
                        classes="nav-btn",
                    )
                    yield Button(
                        Text("[=] Ecualizador"),
                        id="btn-nav-eq",
                        classes="nav-btn",
                    )
                    yield Button(
                        Text("[+] Nueva Playlist"),
                        id="btn-new-playlist",
                    )
                    yield Button(
                        Text("[x] Borrar Lista"),
                        id="btn-delete-playlist",
                    )
                yield Label(Text("PLAYLISTS"), classes="sidebar-section-title")
                yield OptionList(id="playlists-list")

            # 2. Panel Central
            with Vertical(id="center-pane"):
                with Horizontal(id="search-bar"):
                    yield Input(
                        placeholder="Buscar en YouTube o pegar enlace de cancion / playlist...",
                        id="search-input",
                    )
                    with Horizontal(id="mode-selector"):
                        yield Button(
                            Text("[Local]"),
                            id="btn-mode-local",
                            classes="mode-btn",
                        )
                        yield Button(
                            Text("[YouTube]"),
                            id="btn-mode-youtube",
                            classes="mode-btn -selected",
                        )

                with Horizontal(id="view-header"):
                    yield Label(Text("Biblioteca (Todas) (0)"), id="view-title")
                    yield Label(
                        Text("[Enter] Play  [q] Encolar  [a] Guardar"),
                        id="view-hint",
                    )
                    yield Button(Text("[d] Eliminar"), id="btn-delete-track")

                yield DataTable(id="tracks-table", cursor_type="row", zebra_stripes=True)

                # Pestaña de letra sincronizada (Spotify párrafo + Apple Music palabra por palabra)
                with Vertical(id="lyrics-pane", classes="-hidden"):
                    yield LyricsViewWidget(
                        playback_state_fn=self._get_playback_state_for_lyrics,
                        lyrics_state_fn=self._get_lyrics_state,
                        on_seek_seconds=self.player.seek_to_seconds,
                        id="lyrics-view",
                    )

                # Lienzo del visualizador 100% limpio (Barras, Círculo Braille y Karaoke)
                with Vertical(id="visualizer-pane", classes="-hidden"):
                    yield AudioVisualizerWidget(
                        engine=self.audio_engine,
                        playback_state_fn=self._get_playback_state_for_lyrics,
                        lyrics_state_fn=self._get_lyrics_state,
                        on_seek_seconds=self.player.seek_to_seconds,
                        id="audio-visualizer",
                    )

        # 3. Barra Inferior Simétrica (1fr | 2fr | 1fr)
        with Horizontal(id="player-bar"):
            with Vertical(id="now-playing-box"):
                yield Static(Text("Sin reproduccion activa"), id="np-title")
                yield Static(Text("Selecciona o busca una pista"), id="np-channel")

            with Vertical(id="transport-box"):
                with Horizontal(id="transport-buttons"):
                    yield Button(Text("[Shuffle]"), id="btn-shuffle", classes="ctrl-btn")
                    yield Button(Text("[|<]"), id="btn-prev", classes="ctrl-btn")
                    yield Button(Text("[Play]"), id="btn-play-pause", classes="ctrl-btn")
                    yield Button(Text("[>|]"), id="btn-next", classes="ctrl-btn")
                    yield Button(Text("[Loop: Off]"), id="btn-loop", classes="ctrl-btn")
                with Horizontal(id="progress-row"):
                    yield Label(Text("00:00"), id="time-elapsed")
                    yield TrackProgressBar(on_seek=self._on_progress_seek, id="track-progress")
                    yield Label(Text("00:00"), id="time-total")

            with Horizontal(id="volume-box"):
                yield Button(Text("[-]"), id="btn-vol-down", classes="vol-btn")
                yield Static(id="vol-label")
                yield Button(Text("[+]"), id="btn-vol-up", classes="vol-btn")
                yield Button(Text("[Mute]"), id="btn-mute", classes="vol-btn")

        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#tracks-table", DataTable)
        self._col_keys = list(table.add_columns("#", "Titulo", "Canal", "Duracion"))
        self._apply_responsive_layout(self.size.width, self.size.height)
        self._refresh_playlists_sidebar()

        restored = False
        if not self._initial_query:
            restored = self._restore_session_state()

        if not restored:
            self._load_library_view()
            self._update_volume_ui(self.player.volume, self.player.is_muted)

        table.focus()
        self.set_interval(0.25, self._poll_player_status)

        if self._start_mode == "visualizer":
            self.action_toggle_visualizer()
        elif self._start_mode == "karaoke":
            self.action_toggle_lyrics()
        elif self._start_mode == "solo-visual":
            self.action_toggle_solo_visual()
        elif self._start_mode == "mini":
            self.action_toggle_mini_bar()

        if self._initial_query:
            self.query_one("#search-input", Input).value = self._initial_query
            self._search_youtube_worker(self._initial_query)

    def on_resize(self, event: events.Resize) -> None:
        self._apply_responsive_layout(event.size.width, event.size.height)

    def _apply_responsive_layout(self, width: int, height: int) -> None:
        scr = self.screen
        scr.set_class(width < 98, "-compact-w")
        scr.set_class(width < 78, "-narrow-w")
        scr.set_class(height < 24, "-compact-h")

        new_tier = "narrow" if width < 78 else ("compact" if width < 98 else "full")
        if new_tier != self._width_tier:
            self._width_tier = new_tier
            self._sync_responsive_labels()
        self._resize_table_columns(width)

    def _sync_responsive_labels(self) -> None:
        tier = self._width_tier
        if tier == "narrow":
            self.query_one("#btn-nav-library", Button).label = Text("[*] Biblio")
            self.query_one("#btn-nav-lyrics", Button).label = Text("[k] Letra")
            self.query_one("#btn-nav-visualizer", Button).label = Text("[v] Visual")
            self.query_one("#btn-nav-eq", Button).label = Text("[=] EQ")
            self.query_one("#btn-new-playlist", Button).label = Text("[+] Playlist")
            self.query_one("#btn-mode-local", Button).label = Text("[Loc]")
            self.query_one("#btn-mode-youtube", Button).label = Text("[YT]")
        elif tier == "compact":
            self.query_one("#btn-nav-library", Button).label = Text("[*] Biblioteca")
            self.query_one("#btn-nav-lyrics", Button).label = Text("[k] Letra")
            self.query_one("#btn-nav-visualizer", Button).label = Text("[v] Visual")
            self.query_one("#btn-nav-eq", Button).label = Text("[=] EQ")
            self.query_one("#btn-new-playlist", Button).label = Text("[+] Playlist")
            self.query_one("#btn-mode-local", Button).label = Text("[Local]")
            self.query_one("#btn-mode-youtube", Button).label = Text("[YouTube]")
        else:
            self.query_one("#btn-nav-library", Button).label = Text("[*] Biblioteca")
            self.query_one("#btn-nav-lyrics", Button).label = Text("[k] Letra")
            self.query_one("#btn-nav-visualizer", Button).label = Text("[v] Visualizador")
            self.query_one("#btn-nav-eq", Button).label = Text("[=] Ecualizador")
            self.query_one("#btn-new-playlist", Button).label = Text("[+] Nueva Playlist")
            self.query_one("#btn-mode-local", Button).label = Text("[Local]")
            self.query_one("#btn-mode-youtube", Button).label = Text("[YouTube]")

        self._refresh_queue_badge()
        self._update_shuffle_loop_labels()
        self._update_volume_ui(self.player.volume, self.player.is_muted)

    def _update_shuffle_loop_labels(self) -> None:
        shuf_btn = self.query_one("#btn-shuffle", Button)
        loop_btn = self.query_one("#btn-loop", Button)
        enabled = self.player.shuffle_enabled
        mode = self.player.loop_mode
        if self._width_tier == "compact":
            shuf_btn.label = Text("[Shuf:On]" if enabled else "[Shuf]")
            loop_btn.label = Text(f"[Loop:{mode.value}]")
        else:
            shuf_btn.label = Text("[Shuffle: On]" if enabled else "[Shuffle]")
            loop_btn.label = Text(f"[Loop: {mode.value}]")

    def _resize_table_columns(self, term_width: int) -> None:
        if len(self._col_keys) != 4 or term_width == self._last_table_width:
            return
        self._last_table_width = term_width
        table = self.query_one("#tracks-table", DataTable)
        sidebar_w = 19 if term_width < 78 else (22 if term_width < 98 else 26)
        avail = max(32, term_width - sidebar_w - 10)
        num_w = 4
        dur_w = 7
        rem = max(18, avail - num_w - dur_w - 6)
        title_w = max(10, int(rem * 0.60))
        chan_w = max(8, rem - title_w)
        widths = (num_w, title_w, chan_w, dur_w)
        for key, col_w in zip(self._col_keys, widths):
            col = table.columns.get(key)
            if col is not None:
                col.auto_width = False
                col.width = col_w
        table.refresh()

    def _save_session_state(self) -> None:
        """Persiste de forma atómica y ligera la última canción buscada o playlist activa."""
        queue_items = self.player.queue_items
        cur_track = self.player.current_track
        if not queue_items and cur_track is None and not self.last_search_tracks:
            return

        _, pos, dur, _ = self.player.get_smooth_playback_state()
        if dur > 0 and dur - pos < 3.0:
            pos = 0.0

        cur_idx = self.player.current_index
        if cur_idx < 0 and cur_track is not None:
            for i, item in enumerate(queue_items):
                if item.track.youtube_id == cur_track.youtube_id:
                    cur_idx = i
                    break

        serialized_queue = [
            self.db.track_to_session_dict(item.track, source=item.source.value)
            for item in queue_items[:300]
        ]
        serialized_search = [
            self.db.track_to_session_dict(t)
            for t in self.last_search_tracks[:30]
        ]

        payload: dict[str, object] = {
            "version": 1,
            "origin": self._playback_origin,
            "playlist_id": self._origin_playlist_id,
            "playlist_name": self._origin_playlist_name,
            "search_query": self._last_search_query,
            "search_label": self.last_search_label,
            "search_is_playlist": self._search_is_playlist,
            "search_tracks": serialized_search,
            "auto_radio": self._auto_radio_enabled,
            "current_index": cur_idx,
            "position_sec": round(max(0.0, pos), 2),
            "queue": serialized_queue,
            "shuffle": self.player.shuffle_enabled,
            "loop_mode": self.player.loop_mode.value,
            "volume": self.player.volume,
            "muted": self.player.is_muted,
            "eq_gains": self.player.eq_gains,
            "eq_preset": self.player.eq_preset_name,
        }
        self.db.save_session_state(payload)
        self._last_session_save_mono = time.monotonic()

    def _restore_session_state(self) -> bool:
        """Restaura al abrir la última canción buscada o playlist en pausa lista (0 red/CPU)."""
        data = self.db.load_session_state()
        if not data:
            return False

        raw_vol = data.get("volume", 75)
        raw_muted = bool(data.get("muted", False))
        try:
            vol = max(0, min(100, int(raw_vol)))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            vol = 75
        self.player.set_volume_and_mute(vol, raw_muted)

        raw_eq = data.get("eq_gains")
        if isinstance(raw_eq, list) and len(raw_eq) == len(EQ_BAND_LABELS):
            try:
                self.player.set_eq_gains(
                    [int(g) for g in raw_eq],
                    preset_name=str(data.get("eq_preset") or "Plano"),
                )
            except Exception:
                pass

        shuffle = bool(data.get("shuffle", False))
        raw_loop = str(data.get("loop_mode") or LoopMode.OFF.value)
        loop_mode = next((m for m in LoopMode if m.value == raw_loop), LoopMode.OFF)
        self.player.set_shuffle_and_loop(shuffle, loop_mode)

        shuf_btn = self.query_one("#btn-shuffle", Button)
        shuf_btn.set_class(shuffle, "-toggled")
        loop_btn = self.query_one("#btn-loop", Button)
        loop_btn.set_class(loop_mode != LoopMode.OFF, "-toggled")
        self._update_shuffle_loop_labels()
        self._update_volume_ui(vol, raw_muted)

        raw_queue = data.get("queue")
        restored_items: list[QueueItem] = []
        if isinstance(raw_queue, list):
            for entry in raw_queue[:300]:
                tr, src_name = self.db.track_from_session_dict(entry)
                if tr is None:
                    continue
                src = next((s for s in QueueSource if s.value == src_name), QueueSource.CONTEXT)
                restored_items.append(QueueItem(track=tr, source=src))

        raw_search = data.get("search_tracks")
        restored_search: list[Track] = []
        if isinstance(raw_search, list):
            for entry in raw_search[:30]:
                tr, _ = self.db.track_from_session_dict(entry)
                if tr is not None:
                    restored_search.append(tr)

        if not restored_items and not restored_search:
            return False

        all_tracks = [i.track for i in restored_items] + restored_search
        self.db.hydrate_local_paths(all_tracks)

        origin = str(data.get("origin") or "library")
        pl_id_raw = data.get("playlist_id")
        pl_id = int(pl_id_raw) if isinstance(pl_id_raw, int) else None
        pl_name = str(data.get("playlist_name") or "")
        self._playback_origin = origin
        self._origin_playlist_id = pl_id
        self._origin_playlist_name = pl_name
        self._auto_radio_enabled = bool(data.get("auto_radio", False))
        self._last_search_query = str(data.get("search_query") or "")
        self.last_search_label = str(data.get("search_label") or "")
        self._search_is_playlist = bool(data.get("search_is_playlist", False))
        self.last_search_tracks = restored_search

        try:
            cur_idx = int(data.get("current_index", 0))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            cur_idx = 0
        try:
            pos_sec = max(0.0, float(data.get("position_sec", 0.0)))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            pos_sec = 0.0

        chosen: Track | None = None
        if restored_items:
            unshuffled_ctx = [i.track for i in restored_items if i.source == QueueSource.CONTEXT]
            chosen = self.player.restore_session_queue(
                restored_items,
                cur_idx,
                unshuffled_ctx,
                position_sec=pos_sec,
            )
            self._refresh_queue_badge()

        # Restaurar la vista correspondiente (Playlist o Búsqueda o Cola/Biblioteca)
        if origin == "playlist" and pl_id is not None:
            pl_meta = self.db.get_playlist(pl_id)
            if pl_meta is not None:
                self._load_playlist_view(pl_meta.id, pl_meta.nombre)
                olist = self.query_one("#playlists-list", OptionList)
                for opt_idx in range(olist.option_count):
                    opt = olist.get_option_at_index(opt_idx)
                    if opt.id and opt.id.startswith(f"pl:{pl_meta.id}:"):
                        olist.highlighted = opt_idx
                        break
            else:
                self._load_library_view()
        elif origin == "search" and restored_search:
            self.active_view = ViewKind.SEARCH_RESULTS
            self._previous_non_viz_view = ViewKind.SEARCH_RESULTS
            self.active_playlist_id = None
            self._set_visualizer_visibility(False)
            self._set_sidebar_highlight(ViewKind.SEARCH_RESULTS)
            if self._last_search_query:
                self.query_one("#search-input", Input).value = self._last_search_query
            self._render_tracks_table(
                self.last_search_label or "Ultima Busqueda",
                restored_search,
            )
        elif restored_items and chosen is not None and self.db.get_song_by_youtube_id(chosen.youtube_id) is None:
            self._load_queue_view()
        else:
            self._load_library_view()

        if chosen is not None:
            table = self.query_one("#tracks-table", DataTable)
            for row_i, tr in enumerate(self.displayed_tracks):
                if tr.youtube_id == chosen.youtube_id:
                    table.move_cursor(row=row_i)
                    break

            dur = float(chosen.duracion or 0)
            resume_pos = self.player.get_smooth_playback_state()[1]
            ratio = max(0.0, min(1.0, resume_pos / dur)) if dur > 0 else 0.0
            self.query_one("#np-title", Static).update(Text(f"[||] {chosen.titulo}"))
            self.query_one("#np-channel", Static).update(
                Text(self._format_channel_status(chosen, is_local=chosen.tiene_archivo_local))
            )
            self.query_one("#track-progress", TrackProgressBar).set_ratio(ratio)
            elapsed_txt = format_seconds(resume_pos)
            total_txt = format_seconds(dur)
            self._last_elapsed_txt = elapsed_txt
            self._last_total_txt = total_txt
            self.query_one("#time-elapsed", Label).update(Text(elapsed_txt))
            self.query_one("#time-total", Label).update(Text(total_txt))
            self._update_transport_buttons(paused=True)

            # Cargar letra verificada en caché offline en 0ms sin lanzar red en arranque
            stored_lrc = self.db.get_song_lyrics(chosen.youtube_id)
            if stored_lrc and is_verified_lyrics_payload(stored_lrc):
                doc = parse_lyrics_payload(
                    chosen.youtube_id,
                    stored_lrc,
                    duration=dur,
                    source="Offline",
                )
                self.lyrics_service.put_cached(doc)
                self._current_lyrics = doc
                self._lyrics_loading = False

            self.notify(
                f"[*] Sesion restaurada: {chosen.titulo} ({elapsed_txt}) -- [Espacio] para continuar",
                timeout=3.2,
            )
        return True

    def on_unmount(self) -> None:
        self._save_session_state()
        self.audio_engine.stop()
        self.player.shutdown()

    # =========================================================================
    # Modos de Ventana Minimalista ([z] Solo Visual y [x] Solo Barra)
    # =========================================================================

    def _apply_window_layout_classes(self) -> None:
        scr = self.screen
        scr.set_class(
            self.window_mode == WindowLayoutMode.SOLO_VISUAL, "-mode-solo-visual"
        )
        scr.set_class(
            self.window_mode == WindowLayoutMode.MINI_BAR, "-mode-mini-bar"
        )

    def action_toggle_solo_visual(self) -> None:
        """[z] Alterna el modo Solo Visual (100% lienzo de audio o solo letra Karaoke)."""
        viz_widget = self.query_one("#audio-visualizer", AudioVisualizerWidget)
        if self.window_mode == WindowLayoutMode.SOLO_VISUAL:
            self.window_mode = WindowLayoutMode.FULL
            self._apply_window_layout_classes()
            if self._view_before_minimal == ViewKind.VISUALIZER:
                self.active_view = ViewKind.VISUALIZER
                self._set_sidebar_highlight(ViewKind.VISUALIZER)
                self._set_center_panel_mode(ViewKind.VISUALIZER)
            elif self._view_before_minimal == ViewKind.LYRICS:
                self._load_lyrics_view()
            else:
                self._previous_non_viz_view = self._view_before_minimal
                self._restore_previous_table_view()
            return

        if self.window_mode == WindowLayoutMode.FULL:
            self._view_before_minimal = self.active_view
            if self.active_view == ViewKind.LYRICS:
                viz_widget.set_shape_mode(ShapeMode.KARAOKE)

        self.window_mode = WindowLayoutMode.SOLO_VISUAL
        self.active_view = ViewKind.VISUALIZER
        self._set_center_panel_mode(ViewKind.VISUALIZER)
        self._apply_window_layout_classes()
        viz_widget.focus()

    def action_toggle_mini_bar(self) -> None:
        """[x] Alterna el modo Minimalista / Solo Barra de Reproducción."""
        viz_widget = self.query_one("#audio-visualizer", AudioVisualizerWidget)
        lyrics_widget = self.query_one("#lyrics-view", LyricsViewWidget)
        if self.window_mode == WindowLayoutMode.MINI_BAR:
            self.window_mode = WindowLayoutMode.FULL
            self._apply_window_layout_classes()
            if self._view_before_minimal == ViewKind.VISUALIZER:
                self.active_view = ViewKind.VISUALIZER
                self._set_sidebar_highlight(ViewKind.VISUALIZER)
                self._set_center_panel_mode(ViewKind.VISUALIZER)
            elif self._view_before_minimal == ViewKind.LYRICS:
                self._load_lyrics_view()
            else:
                self._previous_non_viz_view = self._view_before_minimal
                self._restore_previous_table_view()
            return

        if self.window_mode == WindowLayoutMode.FULL:
            self._view_before_minimal = self.active_view

        viz_widget.set_active(False)
        lyrics_widget.set_active(False)
        self.window_mode = WindowLayoutMode.MINI_BAR
        self._apply_window_layout_classes()
        self.query_one("#btn-play-pause", Button).focus()

    # =========================================================================
    # Gestión de Vistas, Sidebar, Pestaña Letra y Modo Efecto Visual
    # =========================================================================

    def _set_sidebar_highlight(self, target: ViewKind) -> None:
        self.query_one("#btn-nav-library", Button).set_class(
            target == ViewKind.LIBRARY, "-active"
        )
        self.query_one("#btn-nav-queue", Button).set_class(
            target == ViewKind.QUEUE, "-active"
        )
        self.query_one("#btn-nav-lyrics", Button).set_class(
            target == ViewKind.LYRICS, "-active"
        )
        self.query_one("#btn-nav-visualizer", Button).set_class(
            target == ViewKind.VISUALIZER, "-active"
        )

    def _set_center_panel_mode(self, view: ViewKind) -> None:
        table = self.query_one("#tracks-table", DataTable)
        lyrics_pane = self.query_one("#lyrics-pane", Vertical)
        lyrics_widget = self.query_one("#lyrics-view", LyricsViewWidget)
        viz_pane = self.query_one("#visualizer-pane", Vertical)
        viz_widget = self.query_one("#audio-visualizer", AudioVisualizerWidget)
        hint = self.query_one("#view-hint", Label)

        show_viz = view == ViewKind.VISUALIZER
        show_lyrics = view == ViewKind.LYRICS
        show_table = not show_viz and not show_lyrics

        table.set_class(not show_table, "-hidden")
        lyrics_pane.set_class(not show_lyrics, "-hidden")
        viz_pane.set_class(not show_viz, "-hidden")

        lyrics_widget.set_active(show_lyrics)
        viz_widget.set_active(show_viz)

        if show_viz:
            mode_lbl = viz_widget.shape_mode.value
            self.query_one("#view-title", Label).update(Text(f"Visualizador :: {mode_lbl}"))
            hint.update(
                Text("[f] Forma/Karaoke  [c] Color  [z] Solo Visual  [v] Volver")
            )
            viz_widget.focus()
        elif show_lyrics:
            self._update_lyrics_header_title()
            self._update_contextual_hint()
            lyrics_widget.focus()
        else:
            self._update_contextual_hint()
        self._sync_delete_track_button(view)

    def _set_visualizer_visibility(self, show_viz: bool) -> None:
        self._set_center_panel_mode(
            ViewKind.VISUALIZER if show_viz else self.active_view
        )

    def _update_lyrics_header_title(self) -> None:
        if self.active_view != ViewKind.LYRICS:
            return
        cur = self.player.current_track
        if cur is None:
            self.query_one("#view-title", Label).update(Text("Letra :: Sin reproduccion"))
            return
        if self._lyrics_loading:
            self.query_one("#view-title", Label).update(
                Text(f"Letra :: {cur.titulo} [Cargando]")
            )
            return
        src = self._current_lyrics.source if self._current_lyrics else "Sin letra"
        sync_tag = "Sincronizada" if (self._current_lyrics and self._current_lyrics.synced) else src
        self.query_one("#view-title", Label).update(
            Text(f"Letra :: {cur.titulo} [{sync_tag}]")
        )

    def _update_contextual_hint(self) -> None:
        hint = self.query_one("#view-hint", Label)
        if self.active_view == ViewKind.PLAYLIST:
            hint.update(Text("[Enter] Play  [o] Offline  [q] Encolar"))
        elif self.active_view == ViewKind.QUEUE:
            hint.update(Text("[Enter] Saltar  [s] Aleatorio  [l] Bucle"))
        elif self.active_view == ViewKind.SEARCH_RESULTS:
            hint.update(Text("[Enter] Play + Radio  [q] Encolar  [a] Guardar"))
        elif self.active_view == ViewKind.LYRICS:
            hint.update(
                Text("[Arriba/Abajo] Verso  [[ / ]] Ajuste +/-0.5s  [r] Re-sincronizar  [z] Solo Letra")
            )
        else:
            hint.update(Text("[Enter] Play  [q] Encolar  [a] Guardar"))

    def _load_lyrics_view(self) -> None:
        if self.window_mode != WindowLayoutMode.FULL:
            self.window_mode = WindowLayoutMode.FULL
            self._apply_window_layout_classes()
        if self.active_view not in {ViewKind.VISUALIZER, ViewKind.LYRICS}:
            self._previous_non_viz_view = self.active_view
        self.active_view = ViewKind.LYRICS
        self._set_sidebar_highlight(ViewKind.LYRICS)
        self._set_center_panel_mode(ViewKind.LYRICS)

    def _refresh_queue_badge(self) -> None:
        count = len(self.player.queue)
        self.query_one("#btn-nav-queue", Button).label = Text(f"[>] Cola ({count})")

    def _refresh_playlists_sidebar(self) -> None:
        olist = self.query_one("#playlists-list", OptionList)
        prev_idx = olist.highlighted
        olist.clear_options()
        playlists = self.db.list_playlists()
        if not playlists:
            olist.add_option(Option(Text("(Sin playlists aun)"), id="empty", disabled=True))
            return
        for pl in playlists:
            off_tag = " [OFFLINE]" if pl.offline else ""
            olist.add_option(
                Option(
                    Text(f":: {pl.nombre} ({pl.total_canciones}){off_tag}"),
                    id=f"pl:{pl.id}:{pl.nombre}",
                )
            )
        if prev_idx is not None and 0 <= prev_idx < len(playlists):
            olist.highlighted = prev_idx

    def _render_tracks_table(
        self,
        title: str,
        tracks: list[Track],
        queue_sources: list[QueueSource] | None = None,
    ) -> None:
        self._current_table_title = title
        self.displayed_tracks = list(tracks)
        if self.active_view not in {ViewKind.VISUALIZER, ViewKind.LYRICS}:
            self.query_one("#view-title", Label).update(Text(f"{title} ({len(tracks)})"))

        table = self.query_one("#tracks-table", DataTable)
        table.clear()
        self._marked_row_idx = None
        current_yt = (
            self.player.current_track.youtube_id if self.player.current_track else None
        )
        current_idx = self.player.current_index if queue_sources is not None else -1
        for idx, track in enumerate(tracks, start=1):
            is_current = (
                (idx - 1 == current_idx)
                if queue_sources is not None
                else bool(current_yt and track.youtube_id == current_yt)
            )
            if is_current and self._marked_row_idx is None:
                self._marked_row_idx = idx - 1
            marker = "[>]" if is_current else str(idx)
            local_badge = " [OFFLINE]" if track.tiene_archivo_local else ""
            channel_display = track.canal
            if queue_sources is not None and (idx - 1) < len(queue_sources):
                src = queue_sources[idx - 1]
                if src == QueueSource.USER:
                    channel_display = f"{track.canal} [Cola]"
                elif src == QueueSource.RADIO:
                    channel_display = f"{track.canal} [Radio]"
            table.add_row(
                Text(marker),
                Text(f"{track.titulo}{local_badge}"),
                Text(channel_display),
                Text(track.duracion_formateada),
                key=f"{idx - 1}:{track.youtube_id}",
            )
        self._sync_delete_track_button(self.active_view)

    def _load_library_view(self, local_filter: str = "") -> None:
        if self.window_mode != WindowLayoutMode.FULL:
            self.window_mode = WindowLayoutMode.FULL
            self._apply_window_layout_classes()
        self.active_view = ViewKind.LIBRARY
        self._previous_non_viz_view = ViewKind.LIBRARY
        self.active_playlist_id = None
        self._set_visualizer_visibility(False)
        self._set_sidebar_highlight(ViewKind.LIBRARY)
        songs = self.db.get_all_songs(local_filter)
        label = (
            f"Biblioteca | Filtro: '{local_filter}'"
            if local_filter
            else "Biblioteca (Todas)"
        )
        self._render_tracks_table(label, songs)

    def _load_queue_view(self) -> None:
        if self.window_mode != WindowLayoutMode.FULL:
            self.window_mode = WindowLayoutMode.FULL
            self._apply_window_layout_classes()
        self.active_view = ViewKind.QUEUE
        self._previous_non_viz_view = ViewKind.QUEUE
        self.active_playlist_id = None
        self._set_visualizer_visibility(False)
        self._set_sidebar_highlight(ViewKind.QUEUE)
        self._refresh_queue_badge()
        suffix = " :: Radio" if self._auto_radio_enabled else ""
        items = self.player.queue_items
        self._render_tracks_table(
            f"Cola Actual{suffix}",
            [item.track for item in items],
            queue_sources=[item.source for item in items],
        )

    def _load_playlist_view(
        self, playlist_id: int, nombre: str, local_filter: str = ""
    ) -> None:
        if self.window_mode != WindowLayoutMode.FULL:
            self.window_mode = WindowLayoutMode.FULL
            self._apply_window_layout_classes()
        self.active_view = ViewKind.PLAYLIST
        self._previous_non_viz_view = ViewKind.PLAYLIST
        self.active_playlist_id = playlist_id
        self.active_playlist_name = nombre
        self._set_visualizer_visibility(False)
        self._set_sidebar_highlight(ViewKind.PLAYLIST)

        pl_meta = self.db.get_playlist(playlist_id)
        off_tag = " [OFFLINE]" if (pl_meta and pl_meta.offline) else ""
        songs = self.db.get_playlist_songs(playlist_id, local_filter)
        label = (
            f"Playlist: {nombre}{off_tag} | Filtro: '{local_filter}'"
            if local_filter
            else f"Playlist: {nombre}{off_tag}"
        )
        self._render_tracks_table(label, songs)

    def _restore_previous_table_view(self) -> None:
        target = self._previous_non_viz_view
        if target == ViewKind.QUEUE:
            self._load_queue_view()
        elif target == ViewKind.PLAYLIST and self.active_playlist_id is not None:
            self._load_playlist_view(self.active_playlist_id, self.active_playlist_name)
        elif target == ViewKind.SEARCH_RESULTS and self.last_search_tracks:
            self._set_visualizer_visibility(False)
            self.active_view = ViewKind.SEARCH_RESULTS
            self._set_sidebar_highlight(ViewKind.SEARCH_RESULTS)
            self._render_tracks_table(self.last_search_label, self.last_search_tracks)
        else:
            self._load_library_view()
        self.query_one("#tracks-table", DataTable).focus()

    def _set_search_mode(self, mode: SearchMode) -> None:
        self.search_mode = mode
        self.query_one("#btn-mode-local", Button).set_class(
            mode == SearchMode.LOCAL, "-selected"
        )
        self.query_one("#btn-mode-youtube", Button).set_class(
            mode == SearchMode.YOUTUBE, "-selected"
        )
        inp = self.query_one("#search-input", Input)
        if mode == SearchMode.LOCAL:
            inp.placeholder = "Filtrar en biblioteca local o pegar enlace de YouTube..."
            current_val = inp.value.strip()
            if current_val and not is_youtube_url(current_val):
                if self.active_view == ViewKind.PLAYLIST and self.active_playlist_id is not None:
                    self._load_playlist_view(
                        self.active_playlist_id, self.active_playlist_name, current_val
                    )
                else:
                    self._load_library_view(current_val)
        else:
            inp.placeholder = "Buscar en YouTube o pegar enlace de cancion / playlist..."

    # =========================================================================
    # Eventos de Interfaz (Sidebar, Búsqueda y Selección de Pista)
    # =========================================================================

    @on(Button.Pressed, "#btn-nav-library")
    def _on_library_pressed(self) -> None:
        self._load_library_view()

    @on(Button.Pressed, "#btn-nav-queue")
    def _on_queue_pressed(self) -> None:
        self._load_queue_view()

    @on(Button.Pressed, "#btn-nav-lyrics")
    def _on_lyrics_pressed(self) -> None:
        self._load_lyrics_view()

    @on(Button.Pressed, "#btn-nav-visualizer")
    def _on_visualizer_pressed(self) -> None:
        self.action_toggle_visualizer()

    @on(Button.Pressed, "#btn-nav-eq")
    def _on_eq_pressed(self) -> None:
        self.action_open_equalizer()

    @on(Button.Pressed, "#btn-new-playlist")
    def _on_new_playlist_pressed(self) -> None:
        self.action_new_playlist()

    @on(Button.Pressed, "#btn-delete-playlist")
    def _on_delete_playlist_pressed(self) -> None:
        self._request_delete_playlist()

    @on(Button.Pressed, "#btn-delete-track")
    def _on_delete_track_pressed(self) -> None:
        self._request_delete_track()

    @on(OptionList.OptionSelected, "#playlists-list")
    def _on_playlist_selected(self, event: OptionList.OptionSelected) -> None:
        opt_id = event.option.id or ""
        if not opt_id.startswith("pl:"):
            return
        _, raw_id, name = opt_id.split(":", 2)
        self._load_playlist_view(int(raw_id), name)

    @on(Button.Pressed, "#btn-mode-local")
    def _on_mode_local(self) -> None:
        self._set_search_mode(SearchMode.LOCAL)

    @on(Button.Pressed, "#btn-mode-youtube")
    def _on_mode_youtube(self) -> None:
        self._set_search_mode(SearchMode.YOUTUBE)

    @on(Input.Changed, "#search-input")
    def _on_search_input_changed(self, event: Input.Changed) -> None:
        if self.search_mode == SearchMode.LOCAL and not is_youtube_url(event.value):
            if self.active_view == ViewKind.PLAYLIST and self.active_playlist_id is not None:
                self._load_playlist_view(
                    self.active_playlist_id, self.active_playlist_name, event.value
                )
            else:
                self._load_library_view(event.value)

    @on(Input.Submitted, "#search-input")
    def _on_search_submitted(self, event: Input.Submitted) -> None:
        query = event.value.strip()
        if not query:
            if self.search_mode == SearchMode.LOCAL:
                self._load_library_view()
            return

        if is_youtube_url(query) or self.search_mode == SearchMode.YOUTUBE:
            self.notify(f"[..] Consultando YouTube: {query[:44]}...", timeout=2.5)
            self._search_youtube_worker(query)
        else:
            if self.active_view == ViewKind.PLAYLIST and self.active_playlist_id is not None:
                self._load_playlist_view(
                    self.active_playlist_id, self.active_playlist_name, query
                )
            else:
                self._load_library_view(query)
            self.query_one("#tracks-table", DataTable).focus()

    @on(DataTable.RowSelected, "#tracks-table")
    def _on_row_selected(self, event: DataTable.RowSelected) -> None:
        row_idx = event.cursor_row
        if not (0 <= row_idx < len(self.displayed_tracks)):
            return
        self._activate_row_selection(row_idx)

    def _activate_row_selection(self, row_idx: int) -> None:
        target_track = self.displayed_tracks[row_idx]

        if self.active_view == ViewKind.QUEUE:
            chosen = self.player.select_queue_index(row_idx)
            if chosen is not None:
                self._start_playback(chosen)
                self._maybe_replenish_radio()
            return

        is_single_choice = (
            self.active_view == ViewKind.SEARCH_RESULTS and not self._search_is_playlist
        ) or len(self.displayed_tracks) == 1

        self._radio_token += 1
        self._radio_fetching = False

        if self.active_view == ViewKind.PLAYLIST and self.active_playlist_id is not None:
            self._playback_origin = "playlist"
            self._origin_playlist_id = self.active_playlist_id
            self._origin_playlist_name = self.active_playlist_name
        elif self.active_view == ViewKind.SEARCH_RESULTS:
            self._playback_origin = "search"
            self._origin_playlist_id = None
            self._origin_playlist_name = ""
        else:
            self._playback_origin = "library"
            self._origin_playlist_id = None
            self._origin_playlist_name = ""

        if is_single_choice:
            self._auto_radio_enabled = True
            chosen = self.player.start_single_track(target_track)
            self._refresh_queue_badge()
            self._start_playback(chosen)
            self._trigger_radio_recommendations(chosen, self._radio_token)
        else:
            self._auto_radio_enabled = False
            chosen = self.player.set_queue_and_select(self.displayed_tracks, row_idx)
            self._refresh_queue_badge()
            if chosen is not None:
                self._start_playback(chosen)

    # =========================================================================
    # Controles del Reproductor (Barra Inferior)
    # =========================================================================

    def _on_progress_seek(self, ratio: float) -> None:
        self.player.seek_ratio(ratio)

    @on(Button.Pressed, "#btn-play-pause")
    def _btn_play_pause(self) -> None:
        self.action_toggle_pause()

    @on(Button.Pressed, "#btn-prev")
    def _btn_prev(self) -> None:
        self.action_prev_track()

    @on(Button.Pressed, "#btn-next")
    def _btn_next(self) -> None:
        self.action_next_track()

    @on(Button.Pressed, "#btn-shuffle")
    def _btn_shuffle(self) -> None:
        self.action_toggle_shuffle()

    @on(Button.Pressed, "#btn-loop")
    def _btn_loop(self) -> None:
        self.action_cycle_loop()

    @on(Button.Pressed, "#btn-vol-down")
    def _btn_vol_down(self) -> None:
        self.action_volume_down()

    @on(Button.Pressed, "#btn-vol-up")
    def _btn_vol_up(self) -> None:
        self.action_volume_up()

    @on(Button.Pressed, "#btn-mute")
    def _btn_mute(self) -> None:
        self.action_toggle_mute()

    # =========================================================================
    # Acciones: Visualizador, Ecualizador [e] y Modo Offline [o]
    # =========================================================================

    def _get_selected_track(self) -> tuple[int, Track] | None:
        if self.active_view in {ViewKind.VISUALIZER, ViewKind.LYRICS}:
            return None
        table = self.query_one("#tracks-table", DataTable)
        idx = table.cursor_row
        if 0 <= idx < len(self.displayed_tracks):
            return idx, self.displayed_tracks[idx]
        return None

    def action_toggle_lyrics(self) -> None:
        """[k] Abre o cierra la pestaña de Letra sincronizada."""
        if self.window_mode == WindowLayoutMode.SOLO_VISUAL:
            self.window_mode = WindowLayoutMode.FULL
            self._apply_window_layout_classes()
            self._load_lyrics_view()
            return
        if self.window_mode == WindowLayoutMode.MINI_BAR:
            self.window_mode = WindowLayoutMode.FULL
            self._apply_window_layout_classes()

        if self.active_view == ViewKind.LYRICS:
            self._restore_previous_table_view()
        else:
            self._load_lyrics_view()

    def action_toggle_visualizer(self) -> None:
        if self.window_mode == WindowLayoutMode.SOLO_VISUAL:
            self.action_toggle_solo_visual()
            return
        if self.window_mode == WindowLayoutMode.MINI_BAR:
            self.window_mode = WindowLayoutMode.FULL
            self._apply_window_layout_classes()

        if self.active_view == ViewKind.VISUALIZER:
            self._restore_previous_table_view()
        else:
            if self.active_view != ViewKind.LYRICS:
                self._previous_non_viz_view = self.active_view
            self.active_view = ViewKind.VISUALIZER
            self._set_sidebar_highlight(ViewKind.VISUALIZER)
            self._set_center_panel_mode(ViewKind.VISUALIZER)

    def action_cycle_viz_shape(self) -> None:
        viz = self.query_one("#audio-visualizer", AudioVisualizerWidget)
        shape = viz.cycle_shape()
        if self.active_view == ViewKind.VISUALIZER and self.window_mode != WindowLayoutMode.SOLO_VISUAL:
            self.query_one("#view-title", Label).update(Text(f"Visualizador :: {shape.value}"))
        if self.window_mode != WindowLayoutMode.SOLO_VISUAL:
            self.notify(f"[f] Modo visual: {shape.value}", timeout=1.6)

    def action_cycle_viz_color(self) -> None:
        viz = self.query_one("#audio-visualizer", AudioVisualizerWidget)
        mode = viz.cycle_color()
        extra = f" ({viz.solid_preset.value})" if mode == ColorMode.SOLIDO else ""
        if self.window_mode != WindowLayoutMode.SOLO_VISUAL:
            self.notify(f"[c] Color: {mode.value}{extra}", timeout=1.6)

    def action_solid_lavanda(self) -> None:
        self.query_one("#audio-visualizer", AudioVisualizerWidget).select_solid_preset(
            SolidColorPreset.LAVANDA
        )

    def action_solid_cian(self) -> None:
        self.query_one("#audio-visualizer", AudioVisualizerWidget).select_solid_preset(
            SolidColorPreset.CIAN
        )

    def action_solid_esmeralda(self) -> None:
        self.query_one("#audio-visualizer", AudioVisualizerWidget).select_solid_preset(
            SolidColorPreset.ESMERALDA
        )

    def action_solid_ambar(self) -> None:
        self.query_one("#audio-visualizer", AudioVisualizerWidget).select_solid_preset(
            SolidColorPreset.AMBAR
        )

    def action_open_equalizer(self) -> None:
        """[e] Abre el modal de Ecualizador de 5 Bandas en Tiempo Real."""
        self.push_screen(EqualizerModal(self.player))

    def _resolve_target_playlist_for_offline(self) -> tuple[int, str] | None:
        playlists_widget = self.query_one("#playlists-list", OptionList)
        if self.focused is playlists_widget and playlists_widget.highlighted is not None:
            opt = playlists_widget.get_option_at_index(playlists_widget.highlighted)
            if opt.id and opt.id.startswith("pl:"):
                _, raw_id, name = opt.id.split(":", 2)
                return int(raw_id), name

        if self.active_view == ViewKind.PLAYLIST and self.active_playlist_id is not None:
            return self.active_playlist_id, self.active_playlist_name

        if playlists_widget.highlighted is not None:
            opt = playlists_widget.get_option_at_index(playlists_widget.highlighted)
            if opt.id and opt.id.startswith("pl:"):
                _, raw_id, name = opt.id.split(":", 2)
                return int(raw_id), name
        return None

    def action_download_offline_playlist(self) -> None:
        """[o] Descarga en segundo plano las canciones de la playlist seleccionada."""
        target = self._resolve_target_playlist_for_offline()
        if target is None:
            self.notify(
                "Selecciona una playlist en el panel izquierdo o abrela antes de presionar [o].",
                severity="warning",
                timeout=3.0,
            )
            return

        pl_id, pl_name = target
        if pl_id in self._downloading_playlists:
            self.notify(f"[..] La playlist '{pl_name}' ya se esta descargando.", timeout=2.0)
            return

        songs = self.db.get_playlist_songs(pl_id)
        if not songs:
            self.notify(f"La playlist '{pl_name}' no tiene canciones.", severity="warning")
            return

        self._downloading_playlists.add(pl_id)
        self.notify(
            f"[..] Iniciando descarga Offline de '{pl_name}' ({len(songs)} pistas)...",
            timeout=2.5,
        )
        self._download_playlist_worker(pl_id, pl_name, songs)

    @work(thread=True)
    def _download_playlist_worker(
        self, playlist_id: int, playlist_name: str, songs: list[Track]
    ) -> None:
        total = len(songs)
        completed = 0
        failed = 0

        try:
            for idx, track in enumerate(songs, start=1):
                self.call_from_thread(
                    self.notify,
                    f"[..] Offline '{playlist_name}' [{idx}/{total}]: {track.titulo[:34]}",
                    timeout=1.8,
                )
                try:
                    saved_path = self.yt.download_track_offline(track)
                    self.db.set_song_local_path(track.youtube_id, str(saved_path))
                    track.ruta_local = str(saved_path)
                    # Cachear también la letra sincronizada para reproducción Offline
                    if not track.letra_lrc and not self.db.get_song_lyrics(track.youtube_id):
                        try:
                            doc = self.lyrics_service.fetch_lyrics(track)
                            if doc.raw_text:
                                self.db.save_song_lyrics_if_exists(track.youtube_id, doc.raw_text)
                                track.letra_lrc = doc.raw_text
                        except Exception:
                            pass
                    completed += 1
                except Exception:
                    failed += 1

            is_fully_offline = completed == total and total > 0
            self.db.set_playlist_offline(playlist_id, is_fully_offline)
        finally:
            self.call_from_thread(
                self._on_offline_download_finished,
                playlist_id,
                playlist_name,
                completed,
                total,
                failed,
            )

    def _on_offline_download_finished(
        self,
        playlist_id: int,
        playlist_name: str,
        completed: int,
        total: int,
        failed: int,
    ) -> None:
        self._downloading_playlists.discard(playlist_id)
        self._refresh_playlists_sidebar()
        if self.active_view == ViewKind.PLAYLIST and self.active_playlist_id == playlist_id:
            self._load_playlist_view(playlist_id, playlist_name)
        elif self.active_view == ViewKind.LIBRARY:
            self._load_library_view()

        if failed == 0:
            self.notify(
                f"[+] Playlist '{playlist_name}' guardada [OFFLINE] ({completed}/{total}).",
                timeout=3.5,
            )
        else:
            self.notify(
                f"[!] Offline '{playlist_name}': {completed}/{total} descargadas ({failed} fallos).",
                severity="warning",
                timeout=4.0,
            )

    def action_focus_search(self) -> None:
        if self.window_mode != WindowLayoutMode.FULL:
            self.window_mode = WindowLayoutMode.FULL
            self._apply_window_layout_classes()
        self.query_one("#search-input", Input).focus()

    def action_focus_main_content(self) -> None:
        if self.window_mode == WindowLayoutMode.MINI_BAR:
            self.query_one("#btn-play-pause", Button).focus()
        elif self.active_view == ViewKind.VISUALIZER:
            self.query_one("#audio-visualizer", AudioVisualizerWidget).focus()
        elif self.active_view == ViewKind.LYRICS:
            self.query_one("#lyrics-view", LyricsViewWidget).focus()
        else:
            self.query_one("#tracks-table", DataTable).focus()

    def action_toggle_pause(self) -> None:
        if self.player.current_track is None:
            sel = self._get_selected_track()
            if sel is not None:
                idx, _ = sel
                self._activate_row_selection(idx)
            return
        if self.player.has_pending_resume:
            resume_sec = self.player.consume_pending_resume()
            self._start_playback(self.player.current_track, start_at_sec=resume_sec)
            return
        paused = self.player.toggle_pause()
        self._update_transport_buttons(paused=paused)

    def action_enqueue_selected(self) -> None:
        sel = self._get_selected_track()
        if sel is None:
            self.notify("Selecciona una pista en la tabla para encolarla.", severity="warning")
            return
        _, track = sel
        self.db.hydrate_local_paths([track])
        pos_ahead, started_now = self.player.enqueue_user(track)
        self._refresh_queue_badge()

        if started_now:
            self._radio_token += 1
            self._radio_fetching = False
            self._auto_radio_enabled = True
            if self.active_view == ViewKind.PLAYLIST and self.active_playlist_id is not None:
                self._playback_origin = "playlist"
                self._origin_playlist_id = self.active_playlist_id
                self._origin_playlist_name = self.active_playlist_name
            elif self.active_view == ViewKind.SEARCH_RESULTS:
                self._playback_origin = "search"
                self._origin_playlist_id = None
                self._origin_playlist_name = ""
            else:
                self._playback_origin = "library"
                self._origin_playlist_id = None
                self._origin_playlist_name = ""
            self._start_playback(track)
            self._maybe_replenish_radio()
            self.notify(f"[>] Reproduciendo: {track.titulo}", timeout=2.2)
            return

        if pos_ahead == 1:
            self._preloaded_target_id = None

        if self.active_view == ViewKind.QUEUE:
            self._load_queue_view()

        if pos_ahead == 1:
            self.notify(f"[+] Encolada siguiente (#1): {track.titulo}", timeout=2.2)
        else:
            self.notify(
                f"[+] Encolada (#{pos_ahead} tras actual): {track.titulo}", timeout=2.2
            )

    def action_save_selected(self) -> None:
        sel = self._get_selected_track()
        track = sel[1] if sel is not None else self.player.current_track
        if track is None:
            self.notify(
                "No hay ninguna pista activa o seleccionada para guardar.", severity="warning"
            )
            return
        playlists = self.db.list_playlists()

        def _after_modal(result: tuple[str, int | str] | None) -> None:
            if result is None:
                return
            kind, payload = result
            try:
                if kind == "library":
                    self.db.upsert_song(track)
                    self.notify(f"[*] Guardada en Biblioteca: {track.titulo}")
                elif kind == "playlist":
                    pl_id = int(payload)
                    added = self.db.add_song_to_playlist(pl_id, track)
                    if added:
                        self.notify(f"[+] Guardada en playlist: {track.titulo}")
                    else:
                        self.notify("La cancion ya estaba en esa playlist.")
                elif kind == "new_playlist":
                    new_pl = self.db.create_playlist(str(payload))
                    self.db.add_song_to_playlist(new_pl.id, track)
                    self.notify(f"[+] Playlist '{new_pl.nombre}' creada con '{track.titulo}'.")
                self._refresh_playlists_sidebar()
                if self.active_view == ViewKind.LIBRARY:
                    self._load_library_view()
            except (ValueError, sqlite3.IntegrityError) as exc:
                self.notify(f"[!] Error al guardar: {exc}", severity="error")

        self.push_screen(SaveTrackModal(track, playlists), _after_modal)

    def action_new_playlist(self) -> None:
        def _on_created(name: str | None) -> None:
            if not name:
                return
            try:
                pl = self.db.create_playlist(name)
                self._refresh_playlists_sidebar()
                self.notify(f"[+] Playlist '{pl.nombre}' creada.")
            except sqlite3.IntegrityError:
                self.notify(f"[!] Ya existe una playlist llamada '{name}'.", severity="error")
            except ValueError as exc:
                self.notify(str(exc), severity="error")

        self.push_screen(NewPlaylistModal(), _on_created)

    # =========================================================================
    # Eliminación de playlists y canciones
    # =========================================================================

    def _sync_delete_track_button(self, view: ViewKind | None = None) -> None:
        """Ajusta etiqueta y visibilidad del botón de borrado según la vista activa."""
        view = view or self.active_view
        btn = self.query_one("#btn-delete-track", Button)
        if view == ViewKind.LIBRARY:
            btn.label = Text("[d] Eliminar")
        elif view in {ViewKind.PLAYLIST, ViewKind.QUEUE}:
            btn.label = Text("[d] Quitar")
        btn.set_class(
            view not in {ViewKind.LIBRARY, ViewKind.PLAYLIST, ViewKind.QUEUE},
            "-hidden",
        )

    def _is_modal_open(self) -> bool:
        # Los atajos globales siguen activos bajo un modal; evitamos apilar confirmaciones.
        return isinstance(self.screen, ModalScreen)

    def _focus_tracks_table(self) -> None:
        if self.active_view not in {ViewKind.VISUALIZER, ViewKind.LYRICS}:
            self.query_one("#tracks-table", DataTable).focus()

    def _restore_table_cursor(self, row: int) -> None:
        """Mantiene el cursor cerca de donde estaba tras recargar la tabla."""
        table = self.query_one("#tracks-table", DataTable)
        if table.row_count > 0:
            table.move_cursor(row=max(0, min(row, table.row_count - 1)), animate=False)

    def _confirm_then(
        self,
        title: str,
        message: str,
        detail: str,
        on_confirm: Callable[[], None],
    ) -> None:
        if not CONFIRM_DESTRUCTIVE_DELETES:
            on_confirm()
            return

        def _on_answer(confirmed: bool | None) -> None:
            if confirmed:
                on_confirm()

        self.push_screen(ConfirmDeleteModal(title, message, detail), _on_answer)

    # --- Playlists ---------------------------------------------------------

    def _request_delete_playlist(self) -> None:
        """Borra la playlist abierta / resaltada en la barra lateral (con confirmación)."""
        if self._is_modal_open():
            return
        target = self._resolve_target_playlist_for_offline()
        if target is None:
            self.notify(
                "Selecciona una playlist en la barra lateral para borrarla.",
                severity="warning",
            )
            return
        pl_id, name = target
        if pl_id in self._downloading_playlists:
            self.notify(
                f"[..] '{name}' se esta descargando. Espera a que termine para borrarla.",
                severity="warning",
            )
            return
        self._confirm_then(
            "[x] Borrar Playlist",
            f"Eliminar la playlist '{name}'?",
            "Las canciones seguiran en tu Biblioteca.",
            lambda: self._delete_playlist(pl_id, name),
        )

    def _delete_playlist(self, pl_id: int, name: str) -> None:
        self.db.delete_playlist(pl_id)
        if self._origin_playlist_id == pl_id:
            self._playback_origin = "library"
            self._origin_playlist_id = None
            self._origin_playlist_name = ""
        if self.active_playlist_id == pl_id:
            self.active_playlist_id = None
            self.active_playlist_name = ""
            if self.active_view == ViewKind.PLAYLIST:
                self._load_library_view()
            elif self._previous_non_viz_view == ViewKind.PLAYLIST:
                self._previous_non_viz_view = ViewKind.LIBRARY
        self._refresh_playlists_sidebar()
        self.notify(f"[-] Playlist '{name}' eliminada.")

    # --- Canciones ---------------------------------------------------------

    def _request_delete_track(self) -> None:
        """Quita/elimina la canción seleccionada según la vista (cola, playlist o biblioteca)."""
        if self._is_modal_open():
            return
        sel = self._get_selected_track()
        if sel is None:
            self.notify("Selecciona una cancion de la lista.", severity="warning")
            return
        row, track = sel

        if self.active_view == ViewKind.QUEUE:
            self._remove_from_queue(row, track)
        elif (
            self.active_view == ViewKind.PLAYLIST
            and self.active_playlist_id is not None
            and track.id is not None
        ):
            self._remove_from_active_playlist(row, track)
        elif self.active_view == ViewKind.LIBRARY and track.id is not None:
            self._confirm_then(
                "[x] Eliminar Cancion",
                f"Eliminar '{track.titulo}' de la Biblioteca?",
                "Tambien se quitara de todas las playlists que la contengan.",
                lambda: self._delete_song_from_library(row, track),
            )
        else:
            self.notify(
                "Esta vista no permite eliminar canciones (usa [a] para guardarlas).",
                severity="warning",
            )

    def _remove_from_queue(self, row: int, track: Track) -> None:
        was_current, next_track = self.player.remove_from_queue(row)
        self._refresh_queue_badge()
        self._load_queue_view()
        self.notify(f"[-] Quitada de la cola: {track.titulo}")
        if was_current:
            if next_track is not None:
                self._start_playback(next_track)
                self._maybe_replenish_radio()
            else:
                self._reset_now_playing_ui()
        self._restore_table_cursor(row)
        self._focus_tracks_table()

    def _remove_from_active_playlist(self, row: int, track: Track) -> None:
        if self.active_playlist_id is None or track.id is None:
            return
        self.db.remove_song_from_playlist(self.active_playlist_id, track.id)
        self._refresh_playlists_sidebar()
        self._load_playlist_view(self.active_playlist_id, self.active_playlist_name)
        self.notify(f"[-] Quitada de '{self.active_playlist_name}': {track.titulo}")
        self._restore_table_cursor(row)
        self._focus_tracks_table()

    def _delete_song_from_library(self, row: int, track: Track) -> None:
        if track.id is None:
            return
        self.db.delete_song(track.id)
        self._refresh_playlists_sidebar()
        self._load_library_view()
        self.notify(f"[-] Eliminada de Biblioteca: {track.titulo}")
        self._restore_table_cursor(row)
        self._focus_tracks_table()

    # --- Atajos de teclado -------------------------------------------------

    def action_remove_from_playlist(self) -> None:
        """[Supr] Quita la canción seleccionada de la playlist activa."""
        if self._is_modal_open():
            return
        if self.active_view != ViewKind.PLAYLIST or self.active_playlist_id is None:
            self.notify("Abre una playlist para quitar canciones.")
            return
        sel = self._get_selected_track()
        if sel is None or sel[1].id is None:
            return
        self._remove_from_active_playlist(*sel)

    def action_delete_context_item(self) -> None:
        """[d] Con la lista de playlists enfocada borra la playlist; si no, la canción."""
        playlists_widget = self.query_one("#playlists-list", OptionList)
        if self.focused is playlists_widget and playlists_widget.highlighted is not None:
            self._request_delete_playlist()
        else:
            self._request_delete_track()

    def action_next_track(self) -> None:
        nxt = self.player.step_next(manual=True)
        if nxt is not None:
            self._start_playback(nxt)
            self._maybe_replenish_radio()
        elif self._auto_radio_enabled and self.player.queue:
            seed = self.player.queue[-1]
            self.notify("[..] Generando mas pistas de Radio Automatica...", timeout=2.0)
            self._trigger_radio_recommendations(seed, self._radio_token, auto_play_on_arrival=True)
        else:
            self.notify("Fin de la cola de reproduccion.", timeout=2.0)

    def action_prev_track(self) -> None:
        prev = self.player.step_previous()
        if prev is not None:
            self._start_playback(prev)

    def action_toggle_shuffle(self) -> None:
        enabled = self.player.toggle_shuffle()
        btn = self.query_one("#btn-shuffle", Button)
        btn.set_class(enabled, "-toggled")
        self._update_shuffle_loop_labels()
        if self.active_view == ViewKind.QUEUE:
            self._load_queue_view()
        estado = "activado" if enabled else "desactivado"
        self.notify(f"Modo aleatorio {estado}.", timeout=1.8)

    def action_cycle_loop(self) -> None:
        mode = self.player.cycle_loop()
        btn = self.query_one("#btn-loop", Button)
        self._update_shuffle_loop_labels()
        btn.set_class(mode != LoopMode.OFF, "-toggled")

    def action_volume_up(self) -> None:
        vol = self.player.change_volume(5)
        self._update_volume_ui(vol, self.player.is_muted)

    def action_volume_down(self) -> None:
        vol = self.player.change_volume(-5)
        self._update_volume_ui(vol, self.player.is_muted)

    def action_toggle_mute(self) -> None:
        muted = self.player.toggle_mute()
        self._update_volume_ui(self.player.volume, muted)

    # =========================================================================
    # Workers: Búsqueda, Radio Anti-Clones y Reproducción Inteligente Offline/JIT
    # =========================================================================

    @work(thread=True, exclusive=True, group="yt_search")
    def _search_youtube_worker(self, query_or_url: str) -> None:
        try:
            label, tracks = self.yt.search_or_extract(query_or_url, max_results=10)
            self.db.hydrate_local_paths(tracks)
        except ValueError as exc:
            self.call_from_thread(self.notify, f"[!] {exc}", severity="error", timeout=4.0)
            return
        except Exception as exc:
            self.call_from_thread(
                self.notify,
                f"[!] Error de red o extraccion en YouTube: {exc}",
                severity="error",
                timeout=4.5,
            )
            return

        def _apply_results() -> None:
            if self.window_mode != WindowLayoutMode.FULL:
                self.window_mode = WindowLayoutMode.FULL
                self._apply_window_layout_classes()
            self.active_view = ViewKind.SEARCH_RESULTS
            self._previous_non_viz_view = ViewKind.SEARCH_RESULTS
            self.active_playlist_id = None
            self._set_visualizer_visibility(False)
            self._set_sidebar_highlight(ViewKind.SEARCH_RESULTS)
            self._last_search_query = query_or_url
            self.last_search_label = label
            self.last_search_tracks = tracks
            self._search_is_playlist = label.startswith("Playlist YT:")
            self._render_tracks_table(label, tracks)
            self.query_one("#tracks-table", DataTable).focus()
            if not tracks:
                self.notify("No se encontraron resultados.", severity="warning")
            else:
                self.notify(
                    f"[*] {len(tracks)} resultado(s) listos. [Enter] reproduce sin encolar el resto.",
                    timeout=2.5,
                )

        self.call_from_thread(_apply_results)

    def _trigger_radio_recommendations(
        self,
        seed_track: Track,
        session_token: int,
        auto_play_on_arrival: bool = False,
    ) -> None:
        if not self._auto_radio_enabled or self._radio_fetching:
            return
        self._radio_fetching = True
        self._fetch_radio_worker(seed_track, session_token, auto_play_on_arrival)

    def _maybe_replenish_radio(self) -> None:
        """Solo pide recomendaciones cuando se termina la cola del usuario y quedan <= 2 de radio."""
        if not self._auto_radio_enabled or self._radio_fetching:
            return
        if self.player.non_radio_remaining() > 0:
            return
        if self.player.radio_remaining() <= 2:
            queue = self.player.queue
            seed = queue[-1] if queue else self.player.current_track
            if seed is not None:
                self._trigger_radio_recommendations(seed, self._radio_token)

    @work(thread=True, exclusive=True, group="yt_radio")
    def _fetch_radio_worker(
        self,
        seed_track: Track,
        session_token: int,
        auto_play_on_arrival: bool = False,
    ) -> None:
        try:
            history = self.player.recent_history
            current = self.player.current_track or seed_track
            queued = self.player.queue
            recs = self.yt.obtener_recomendaciones(
                video_id=seed_track.youtube_id,
                pista_actual=current,
                historial_reciente=history,
                cola_actual=queued,
                max_extract=20,
                similarity_threshold=0.72,
            )[:8]
            self.db.hydrate_local_paths(recs)
        except Exception:
            recs = []

        self.call_from_thread(
            self._commit_radio_recommendations,
            recs,
            session_token,
            auto_play_on_arrival,
        )

    def _commit_radio_recommendations(
        self,
        recs: list[Track],
        session_token: int,
        auto_play_on_arrival: bool,
    ) -> None:
        self._radio_fetching = False
        if session_token != self._radio_token or not self._auto_radio_enabled:
            return
        if not recs:
            return

        added = self.player.enqueue_radio(recs)
        self._refresh_queue_badge()
        if self.active_view == ViewKind.QUEUE:
            self._refresh_playing_or_queue_table()

        if added > 0 and self.window_mode != WindowLayoutMode.SOLO_VISUAL:
            self.notify(f"[+] Radio Automatica: +{added} pistas al final de la cola", timeout=2.2)

        if auto_play_on_arrival and self.player.current_track is None:
            nxt = self.player.step_next(manual=False)
            if nxt is not None:
                self._start_playback(nxt)

    def _format_channel_status(self, track: Track, is_local: bool = False) -> str:
        tags: list[str] = []
        if is_local:
            tags.append("[OFFLINE]")
        if self._auto_radio_enabled:
            tags.append("[Radio]")
        return f"{track.canal} :: {' '.join(tags)}" if tags else track.canal

    def _get_lyrics_state(self) -> tuple[LyricsDocument | None, bool]:
        return (self._current_lyrics, self._lyrics_loading)

    def _get_playback_state_for_lyrics(self) -> tuple[Track | None, float, float, bool]:
        track, pos, dur, playing = self.player.get_smooth_playback_state()
        if track is None:
            return (None, 0.0, 0.0, False)
        adj_pos = max(0.0, pos + self._lyrics_offset_sec)
        if dur > 0:
            adj_pos = min(dur, adj_pos)
        return (track, adj_pos, dur, playing)

    def _nudge_lyrics_offset(self, delta_sec: float) -> None:
        if self.player.current_track is None:
            return
        self._lyrics_offset_sec = max(-30.0, min(30.0, round(self._lyrics_offset_sec + delta_sec, 2)))
        lw = self.query_one("#lyrics-view", LyricsViewWidget)
        lw._last_frame_key = None
        if self.active_view == ViewKind.LYRICS:
            lw._tick_frame()
        viz = self.query_one("#audio-visualizer", AudioVisualizerWidget)
        viz._last_karaoke_key = None
        if self.active_view == ViewKind.VISUALIZER and viz.shape_mode == ShapeMode.KARAOKE:
            viz._tick_frame()
        if self.window_mode != WindowLayoutMode.SOLO_VISUAL:
            sign = "+" if self._lyrics_offset_sec > 0 else ""
            self.notify(
                f"[~] Sincronizacion de letra: {sign}{self._lyrics_offset_sec:.1f}s",
                timeout=1.6,
            )

    def action_lyrics_earlier(self) -> None:
        """[[] Retrasa/adelanta -0.5s la sincronizacion de letra."""
        self._nudge_lyrics_offset(-0.5)

    def action_lyrics_later(self) -> None:
        """[]] Ajusta +0.5s la sincronizacion de letra."""
        self._nudge_lyrics_offset(0.5)

    def _load_lyrics_for_track(self, track: Track, force_refresh: bool = False) -> None:
        """Carga letra verificada desde RAM/SQLite en 0ms, o re-verifica en segundo plano."""
        self._lyrics_token += 1
        token = self._lyrics_token
        legacy_fallback: str | None = None
        if not force_refresh:
            self._lyrics_offset_sec = 0.0

        if force_refresh:
            self.lyrics_service.invalidate(track.youtube_id)
        else:
            cached = self.lyrics_service.get_cached(track.youtube_id)
            if cached is not None:
                self._current_lyrics = cached
                self._lyrics_loading = False
                self._update_lyrics_header_title()
                return

            stored_lrc = track.letra_lrc or self.db.get_song_lyrics(track.youtube_id)
            if stored_lrc:
                if is_verified_lyrics_payload(stored_lrc):
                    doc = parse_lyrics_payload(
                        track.youtube_id,
                        stored_lrc,
                        duration=float(track.duracion or 0),
                        source="Offline",
                    )
                    self.lyrics_service.put_cached(doc)
                    self._current_lyrics = doc
                    self._lyrics_loading = False
                    self._update_lyrics_header_title()
                    return
                # Caché legado v1 sin etiqueta [fp_ver:2]: validar cordura temporal y re-verificar
                dur = float(track.duracion or 0)
                if dur <= 0 or max_lrc_timestamp(stored_lrc) <= dur + 18.0:
                    legacy_fallback = stored_lrc
                else:
                    self.db.clear_song_lyrics(track.youtube_id)
                    track.letra_lrc = None

        self._current_lyrics = None
        self._lyrics_loading = True
        self._update_lyrics_header_title()
        self._fetch_lyrics_worker(
            track,
            token,
            force_refresh=force_refresh or (legacy_fallback is not None),
            legacy_fallback=legacy_fallback,
        )

    @work(thread=True, group="lyrics_fetch")
    def _fetch_lyrics_worker(
        self,
        track: Track,
        token: int,
        force_refresh: bool = False,
        legacy_fallback: str | None = None,
    ) -> None:
        if token != self._lyrics_token:
            return
        try:
            doc = self.lyrics_service.fetch_lyrics(
                track,
                duration_hint=float(track.duracion or 0),
                force_refresh=force_refresh,
            )
            if doc.raw_text:
                self.db.save_song_lyrics_if_exists(track.youtube_id, doc.raw_text)
                track.letra_lrc = doc.raw_text
            elif doc.network_verified:
                self.db.clear_song_lyrics(track.youtube_id)
                track.letra_lrc = None
            elif legacy_fallback:
                doc = parse_lyrics_payload(
                    track.youtube_id,
                    legacy_fallback,
                    duration=float(track.duracion or 0),
                    source="Offline",
                )
        except Exception:
            if legacy_fallback:
                doc = parse_lyrics_payload(
                    track.youtube_id,
                    legacy_fallback,
                    duration=float(track.duracion or 0),
                    source="Offline",
                )
            else:
                doc = LyricsDocument(
                    youtube_id=track.youtube_id,
                    synced=False,
                    source="Sin letra",
                    lines=[],
                    raw_text="",
                    network_verified=False,
                )
        if token != self._lyrics_token:
            return
        self.call_from_thread(self._commit_lyrics_result, doc, token)

    def action_refresh_lyrics(self) -> None:
        """[r] Fuerza la re-sincronización de la letra de la canción actual ignorando caché."""
        cur = self.player.current_track
        if cur is None:
            self.notify("[!] No hay ninguna cancion en reproduccion.", severity="warning", timeout=2.2)
            return
        self._load_lyrics_for_track(cur, force_refresh=True)
        if self.active_view == ViewKind.LYRICS:
            self.query_one("#lyrics-view", LyricsViewWidget)._tick_frame()
        elif self.active_view == ViewKind.VISUALIZER:
            viz = self.query_one("#audio-visualizer", AudioVisualizerWidget)
            if viz.shape_mode == ShapeMode.KARAOKE:
                viz._tick_frame()
        if self.window_mode != WindowLayoutMode.SOLO_VISUAL:
            self.notify(f"[..] Re-sincronizando letra: {cur.titulo}", timeout=2.0)

    def _commit_lyrics_result(self, doc: LyricsDocument, token: int) -> None:
        if token != self._lyrics_token:
            return
        self._current_lyrics = doc
        self._lyrics_loading = False
        self._update_lyrics_header_title()
        if self.active_view == ViewKind.LYRICS:
            self.query_one("#lyrics-view", LyricsViewWidget)._tick_frame()
        elif self.active_view == ViewKind.VISUALIZER:
            viz = self.query_one("#audio-visualizer", AudioVisualizerWidget)
            if viz.shape_mode == ShapeMode.KARAOKE:
                viz._tick_frame()

    def _start_playback(self, track: Track, start_at_sec: float = 0.0) -> None:
        self._play_token += 1
        token = self._play_token
        self._preloaded_target_id = None
        pos = max(0.0, float(start_at_sec))

        # Corte atómico: detiene la pista anterior y resetea el reloj antes de cargar letra o stream
        self.player.prepare_track_switch(track, start_at_sec=pos)
        dur = float(track.duracion or 0)
        init_ratio = max(0.0, min(1.0, pos / dur)) if dur > 0 else 0.0
        self.query_one("#track-progress", TrackProgressBar).set_ratio(init_ratio)
        elapsed_txt = format_seconds(pos)
        if self._last_elapsed_txt != elapsed_txt:
            self._last_elapsed_txt = elapsed_txt
            self.query_one("#time-elapsed", Label).update(Text(elapsed_txt))
        self._load_lyrics_for_track(track)

        # Si la pista no trae ruta_local en memoria, consultar SQLite o disco offline
        if not track.tiene_archivo_local:
            db_song = self.db.get_song_by_youtube_id(track.youtube_id)
            if db_song and db_song.tiene_archivo_local:
                track.ruta_local = db_song.ruta_local
            else:
                disk_hit = self.yt.find_existing_offline_file(track.youtube_id)
                if disk_hit is not None:
                    track.ruta_local = str(disk_hit)

        # Reproducción Inteligente Offline-First: reproducir desde disco sin red si existe
        if self.player.play_local_if_available(track, start_at_sec=pos):
            self._consecutive_errors = 0
            self.query_one("#np-title", Static).update(Text(track.titulo))
            self.query_one("#np-channel", Static).update(
                Text(self._format_channel_status(track, is_local=True))
            )
            self._update_transport_buttons(paused=False)
            self._refresh_playing_or_queue_table()
            self._maybe_replenish_radio()
            self._save_session_state()
            return

        self.query_one("#np-title", Static).update(Text(f"[..] Cargando: {track.titulo}"))
        self.query_one("#np-channel", Static).update(
            Text(self._format_channel_status(track, is_local=False))
        )
        self._refresh_playing_or_queue_table()
        self._save_session_state()
        self._resolve_and_play_worker(track, token, start_at_sec=pos)

    @work(thread=True, exclusive=True, group="yt_stream_play")
    def _resolve_and_play_worker(
        self, track: Track, token: int, start_at_sec: float = 0.0
    ) -> None:
        try:
            was_cached = self.yt.has_valid_preload(track.youtube_id)
            resolved = self.yt.resolve_audio_stream(track)
        except Exception as exc:
            self.call_from_thread(self._on_stream_error, track, str(exc), token)
            return

        self.call_from_thread(
            self._commit_resolved_stream, track, resolved, token, was_cached, start_at_sec
        )

    def _commit_resolved_stream(
        self,
        track: Track,
        resolved: ResolvedStream,
        token: int,
        was_cached: bool,
        start_at_sec: float = 0.0,
    ) -> None:
        if token != self._play_token:
            return

        self._consecutive_errors = 0
        self.player.start_resolved_stream(track, resolved, start_at_sec=start_at_sec)
        self.query_one("#np-title", Static).update(Text(track.titulo))
        self.query_one("#np-channel", Static).update(
            Text(self._format_channel_status(track, is_local=False))
        )
        self._update_transport_buttons(paused=False)

        self._refresh_playing_or_queue_table()
        self._maybe_replenish_radio()
        if was_cached and self.window_mode != WindowLayoutMode.SOLO_VISUAL:
            self.notify(f"[>] Reproduciendo (precargada): {track.titulo}", timeout=1.8)

    def _on_stream_error(self, track: Track, err_msg: str, token: int) -> None:
        if token != self._play_token:
            return
        self._consecutive_errors += 1
        self.query_one("#np-title", Static).update(Text(f"[!] Error: {track.titulo}"))
        self.notify(
            f"[!] No se pudo reproducir '{track.titulo}': {err_msg}",
            severity="error",
            timeout=4.0,
        )
        if self._consecutive_errors >= 3:
            self._update_transport_buttons(paused=True)
            self.notify(
                "[!] Salto automatico detenido tras 3 errores consecutivos.",
                severity="warning",
                timeout=3.5,
            )
            return

        nxt = self.player.step_next(manual=False)
        if nxt is not None and nxt.youtube_id != track.youtube_id:
            self._start_playback(nxt)
        else:
            self._reset_now_playing_ui()

    @work(thread=True, exclusive=True, group="yt_preload")
    def _preload_next_worker(self, next_track: Track) -> None:
        try:
            self.yt.preload_stream(next_track)
        except Exception:
            pass

    # =========================================================================
    # Transición EOF, Barra de Progreso y Estado del Reproductor
    # =========================================================================

    def _on_mpv_eof(self) -> None:
        try:
            self.call_from_thread(self._advance_on_track_end)
        except RuntimeError:
            pass

    def _advance_on_track_end(self) -> None:
        nxt = self.player.step_next(manual=False)
        if nxt is not None:
            self._start_playback(nxt)
            self._maybe_replenish_radio()
        elif self._auto_radio_enabled and self.player.queue:
            seed = self.player.queue[-1]
            self._trigger_radio_recommendations(
                seed, self._radio_token, auto_play_on_arrival=True
            )
        else:
            self._reset_now_playing_ui()

    def _reset_now_playing_ui(self) -> None:
        self._lyrics_token += 1
        self._current_lyrics = None
        self._lyrics_loading = False
        self.query_one("#np-title", Static).update(Text("Sin reproduccion activa"))
        self.query_one("#np-channel", Static).update(Text("Selecciona o busca una pista"))
        self.query_one("#track-progress", TrackProgressBar).set_ratio(0.0)
        self.query_one("#time-elapsed", Label).update(Text("00:00"))
        self.query_one("#time-total", Label).update(Text("00:00"))
        self._update_transport_buttons(paused=True)

    def _refresh_playing_or_queue_table(self) -> None:
        table = self.query_one("#tracks-table", DataTable)
        if self.active_view == ViewKind.QUEUE:
            saved_cursor = table.cursor_row
            suffix = " :: Radio Automatica" if self._auto_radio_enabled else ""
            items = self.player.queue_items
            self._render_tracks_table(
                f"Cola Actual{suffix}",
                [item.track for item in items],
                queue_sources=[item.source for item in items],
            )
            if 0 <= saved_cursor < len(self.displayed_tracks):
                table.move_cursor(row=saved_cursor)
            return

        # Actualización O(1) del indicador [>] sin vaciar ni recrear filas
        current_yt = (
            self.player.current_track.youtube_id if self.player.current_track else None
        )
        new_idx: int | None = None
        if current_yt:
            for i, tr in enumerate(self.displayed_tracks):
                if tr.youtube_id == current_yt:
                    new_idx = i
                    break

        old_idx = self._marked_row_idx
        if old_idx == new_idx:
            return

        row_count = table.row_count
        if old_idx is not None and 0 <= old_idx < row_count:
            try:
                table.update_cell_at(Coordinate(old_idx, 0), Text(str(old_idx + 1)))
            except Exception:
                pass
        if new_idx is not None and 0 <= new_idx < row_count:
            try:
                table.update_cell_at(Coordinate(new_idx, 0), Text("[>]"))
            except Exception:
                pass
        self._marked_row_idx = new_idx

    def _update_transport_buttons(self, paused: bool) -> None:
        if paused == self._last_paused_state:
            return
        self._last_paused_state = paused
        btn = self.query_one("#btn-play-pause", Button)
        btn.label = Text("[Play]" if paused else "[Pause]")

    def _update_volume_ui(self, volume: int, muted: bool) -> None:
        state_key = (volume, muted, self._width_tier)
        if state_key == self._last_vol_ui_state:
            return
        self._last_vol_ui_state = state_key
        vol_lbl = self.query_one("#vol-label", Static)
        mute_btn = self.query_one("#btn-mute", Button)
        mute_btn.set_class(muted, "-muted")

        compact_vol = self._width_tier != "full"
        if compact_vol:
            mute_btn.label = Text("[M]" if not muted else "[X]")
            txt = Text()
            if muted:
                txt.append("MUTE", style="bold #f38ba8")
            else:
                txt.append(f"{volume:>3}%", style="bold #cdd6f4")
            vol_lbl.update(txt)
            return

        mute_btn.label = Text("[Muted]" if muted else "[Mute]")
        segments = 6
        filled = int(round((volume / 100.0) * segments))
        filled = max(0, min(segments, filled))

        txt = Text()
        if muted:
            txt.append("─" * segments, style="#45475a")
            txt.append(f" {volume:>3}%", style="bold #f38ba8")
        else:
            if filled > 0:
                txt.append("━" * filled, style="bold #cba6f7")
            if filled < segments:
                txt.append("─" * (segments - filled), style="#313244")
            txt.append(f" {volume:>3}%", style="#cdd6f4")
        vol_lbl.update(txt)

    def _poll_player_status(self) -> None:
        if not self.is_running:
            return
        status = self.player.get_status()
        try:
            pbar = self.query_one("#track-progress", TrackProgressBar)
            elapsed_lbl = self.query_one("#time-elapsed", Label)
            total_lbl = self.query_one("#time-total", Label)
        except Exception:
            return

        if status.current_track is None:
            pbar.set_ratio(0.0)
            if self._last_elapsed_txt != "00:00":
                self._last_elapsed_txt = "00:00"
                elapsed_lbl.update(Text("00:00"))
            if self._last_total_txt != "00:00":
                self._last_total_txt = "00:00"
                total_lbl.update(Text("00:00"))
            return

        if status.duration > 0 and status.current_track.duracion <= 0:
            status.current_track.duracion = int(round(status.duration))
            if (
                self._current_lyrics is not None
                and self._current_lyrics.youtube_id == status.current_track.youtube_id
                and not self._current_lyrics.synced
                and self._current_lyrics.raw_text
            ):
                self._current_lyrics = parse_lyrics_payload(
                    status.current_track.youtube_id,
                    self._current_lyrics.raw_text,
                    duration=status.duration,
                    source=self._current_lyrics.source,
                )

        pbar.set_ratio(status.progress_ratio)
        elapsed_txt = format_seconds(status.time_pos)
        total_txt = format_seconds(status.duration)
        if elapsed_txt != self._last_elapsed_txt:
            self._last_elapsed_txt = elapsed_txt
            elapsed_lbl.update(Text(elapsed_txt))
        if total_txt != self._last_total_txt:
            self._last_total_txt = total_txt
            total_lbl.update(Text(total_txt))
        self._update_transport_buttons(paused=not status.is_playing)

        if status.is_playing and status.progress_ratio >= 0.70:
            self._maybe_replenish_radio()

        if status.is_playing and (time.monotonic() - self._last_session_save_mono) >= 15.0:
            self._save_session_state()

        if status.is_playing and status.progress_ratio >= 0.80:
            nxt = self.player.peek_next_track(manual=False)
            if (
                nxt is not None
                and not nxt.tiene_archivo_local
                and nxt.youtube_id != self._preloaded_target_id
                and not self.yt.has_valid_preload(nxt.youtube_id)
            ):
                self._preloaded_target_id = nxt.youtube_id
                self._preload_next_worker(nxt)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        prog="freeplay",
        description="FreePlay :: Reproductor de musica TUI con Radio Inteligente, Offline, EQ y Visualizador DSP.",
    )
    parser.add_argument(
        "query",
        nargs="*",
        help="Busqueda opcional en YouTube o enlace directo para abrir al iniciar.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "-k",
        "--karaoke",
        action="store_true",
        help="Iniciar directamente en la pestana de Letra / Karaoke sincronizado.",
    )
    mode_group.add_argument(
        "-v",
        "--visualizer",
        action="store_true",
        help="Iniciar directamente en la vista del visualizador de audio.",
    )
    mode_group.add_argument(
        "-z",
        "--solo-visual",
        action="store_true",
        help="Iniciar en modo ventana flotante Solo Visual (100%% visualizador).",
    )
    mode_group.add_argument(
        "-x",
        "--mini",
        action="store_true",
        help="Iniciar en modo Minimalista (solo barra inferior).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version="freeplay 1.0.0",
    )

    args = parser.parse_args()
    initial_query = " ".join(args.query).strip() if args.query else None
    start_mode = "normal"
    if args.solo_visual:
        start_mode = "solo-visual"
    elif args.karaoke:
        start_mode = "karaoke"
    elif args.visualizer:
        start_mode = "visualizer"
    elif args.mini:
        start_mode = "mini"

    app = YouTubeMusicTUI(initial_query=initial_query, start_mode=start_mode)
    app.run()


if __name__ == "__main__":
    main()