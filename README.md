# FreePlay

Reproductor de musica TUI ligero para Linux construido con `Textual`, `mpv`, `yt-dlp`, `numpy` y `SQLite`, disenado con estetica 100% ASCII simetrica.

## Caracteristicas Principales

- **Radio Automatica Anti-Clones:** Selecciona una pista sin ensuciar la cola con el resto de resultados de busqueda; genera mezclas continuas (`RD{ID}`) descartando versiones repetidas (`official video`, `lyrics`, `session`, etc.) mediante `difflib.SequenceMatcher`.
- **Modo Offline por Playlist (`[o]`):** Descarga tus playlists en segundo plano (`.opus` / `.m4a` sin perdida) y las reproduce instantaneamente desde disco sin conexion a internet.
- **Ecualizador de 5 Bandas en Tiempo Real (`[e]`):** Ajuste en caliente (`60Hz`, `230Hz`, `910Hz`, `3.6kHz`, `14kHz`) de `-12dB` a `+12dB` mediante filtros `lavfi` de `mpv`, con presets `Plano`, `Bass Boost`, `Vocal` y `Agudos`.
- **Letra Sincronizada y Modo Karaoke (`[k]` / `[v]` -> `[f]`):** Muestra el verso actual centrado estilo Spotify con resaltado progresivo palabra por palabra estilo Apple Music en canciones disponibles (via LRCLIB + subtitulos YouTube + cache offline en SQLite). Incluye modo **Karaoke** limpio dentro del visualizador y pantalla completa de solo letra con `[z]`. *(Nota: funcion base disponible actualmente para algunas canciones; sera mejorada proximamente).*
- **Visualizador DSP en Tiempo Real (`[v]`):** Captura de audio del sistema via PipeWire/PulseAudio (`parec` + `numpy.fft.rfft` a ~30 FPS) con modos **Barras Simetricas**, **Circulo de Onda Braille** y **Karaoke**, y paletas **Frecuencias**, **RGB** o **Solido**.
- **Modos de Ventana Flotante Minimalista:** Modo **Solo Visual (`[z]`)** al 100% de la ventana y modo **Solo Barra (`[x]`)**.

---

## Instalacion

### Opcion 1: Instalador Universal en 1 linea (Ubuntu, Arch, Fedora, Mint)

Detecta automaticamente `apt`, `pacman` o `dnf`, instala `mpv` + `ffmpeg` y configura el comando global `freeplay`:

```bash
curl -fsSL https://raw.githubusercontent.com/GersonAAM/freeplay/main/install.sh | bash
```

### Opcion 2: Ubuntu / Debian / Linux Mint (`sudo apt`)

Descarga el paquete `.deb` desde la seccion **Releases** de GitHub e instalalo con `apt` (resuelve todas las dependencias automaticamente):

```bash
curl -LO https://github.com/GersonAAM/freeplay/releases/latest/download/freeplay_1.0.0_all.deb
sudo apt install ./freeplay_1.0.0_all.deb
```

### Opcion 3: Arch Linux / EndeavourOS / Manjaro (`pacman` / `makepkg`)

Usando el `PKGBUILD` incluido (instala el paquete nativo con `pacman`):

```bash
git clone https://github.com/GersonAAM/freeplay.git
cd freeplay/packaging/arch
makepkg -si
```

---

## Uso en Terminal

```bash
freeplay                   # Abre la interfaz completa
freeplay daft punk         # Abre FreePlay buscando directamente en YouTube
freeplay -k                # Inicia en la pestana de Letra / Karaoke
freeplay -v                # Inicia en el Visualizador de Audio
freeplay -z                # Inicia en modo flotante Solo Visual (100% lienzo)
freeplay -x                # Inicia en modo Minimalista (solo barra inferior)
```

Tambien aparecera **FreePlay** directamente en el lanzador de aplicaciones de tu escritorio Linux.

## Atajos de Teclado

| Atajo | Accion |
| :--- | :--- |
| `[/]` | Enfocar barra de busqueda (`Local` / `YouTube`) |
| `[Enter]` | Reproducir pista seleccionada (activa Radio sin duplicados) |
| `[Space]` | Pausar / Reanudar |
| `[q]` / `[a]` / `[d]` | Agregar a la cola / Guardar en Playlist / Quitar |
| `[o]` | Descargar playlist seleccionada en **Modo Offline** (`[OFFLINE]`) |
| `[e]` | Abrir **Ecualizador de 5 Bandas** (`Flechas` y presets `[1]`-`[4]`) |
| `[k]` / `[r]` | Abrir / Cerrar pestana de **Letra sincronizada** (`[Arriba/Abajo]` salta de verso, `[r]` re-sincroniza) |
| `[v]` | Activar / Ocultar **Efecto Visual** |
| `[f]` / `[c]` | Cambiar Forma (`Barras` / `Circulo` / `Karaoke`) / Cambiar Color (`Frecuencias` / `RGB` / `Solido`) |
| `[z]` / `[x]` | Modo **Solo Visual** (100% ventana) / Modo **Solo Barra** |
| `[+]` / `[-]` / `[m]` | Subir volumen / Bajar volumen / Silenciar |
| `[Ctrl+C]` | Salir |

## Desinstalacion

```bash
curl -fsSL https://raw.githubusercontent.com/GersonAAM/freeplay/main/install.sh | bash -s -- --uninstall
# O si instalaste con apt / pacman:
# sudo apt remove freeplay
# sudo pacman -R freeplay
```

## Licencia

Distribuido bajo la licencia [MIT](LICENSE).
