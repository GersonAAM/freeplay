#!/usr/bin/env bash
set -euo pipefail

REPO="${FREEPLAY_REPO:-GersonAAM/freeplay}"
INSTALL_HOME="${XDG_DATA_HOME:-$HOME/.local/share}/freeplay"
VENV_DIR="$INSTALL_HOME/venv"
BIN_DIR="$HOME/.local/bin"
DESKTOP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"

if [[ "${1:-}" == "--uninstall" ]]; then
    echo "[-] Desinstalando FreePlay..."
    rm -rf "$VENV_DIR"
    rm -f "$BIN_DIR/freeplay" "$DESKTOP_DIR/freeplay.desktop"
    echo "[OK] FreePlay desinstalado (tus playlists en $INSTALL_HOME/musica.db se conservaron)."
    exit 0
fi

echo "[*] Detectando gestor de paquetes del sistema..."
if command -v apt-get >/dev/null 2>&1; then
    echo "[..] Instalando dependencias del sistema con apt (Ubuntu/Debian)..."
    sudo apt-get update
    sudo apt-get install -y git python3 python3-venv python3-pip mpv libmpv-dev ffmpeg pulseaudio-utils
elif command -v pacman >/dev/null 2>&1; then
    echo "[..] Instalando dependencias del sistema con pacman (Arch Linux)..."
    sudo pacman -Sy --needed --noconfirm git python mpv ffmpeg libpulse
elif command -v dnf >/dev/null 2>&1; then
    echo "[..] Instalando dependencias del sistema con dnf (Fedora)..."
    sudo dnf install -y git python3 mpv mpv-libs ffmpeg-free pulseaudio-utils
else
    echo "[!] Gestor no reconocido. Asegurate de tener instalados: python3, mpv, ffmpeg y parec."
fi

echo "[..] Creando entorno aislado en $VENV_DIR..."
mkdir -p "$INSTALL_HOME" "$BIN_DIR" "$DESKTOP_DIR"
python3 -m venv "$VENV_DIR"
"$VENV_DIR/bin/pip" install --upgrade pip setuptools wheel >/dev/null

# Si se ejecuta desde un clon local usa el directorio actual; si es via curl instala desde GitHub
if [[ -f "pyproject.toml" && -f "app.py" ]]; then
    echo "[..] Instalando FreePlay desde el directorio local..."
    "$VENV_DIR/bin/pip" install .
else
    echo "[..] Descargando e instalando FreePlay desde GitHub ($REPO)..."
    "$VENV_DIR/bin/pip" install "git+https://github.com/${REPO}.git"
fi

ln -sf "$VENV_DIR/bin/freeplay" "$BIN_DIR/freeplay"

cat > "$DESKTOP_DIR/freeplay.desktop" <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=FreePlay
GenericName=Reproductor de Musica en Terminal
Comment=Reproductor de musica TUI con Radio Inteligente, Modo Offline, EQ y Visualizador DSP
Exec=$BIN_DIR/freeplay
Icon=multimedia-audio-player
Terminal=true
Categories=AudioVideo;Audio;Player;ConsoleOnly;
Keywords=music;musica;youtube;mpv;player;tui;freeplay;
StartupNotify=false
EOF

update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true

# Asegurar que ~/.local/bin este en PATH para Bash, Zsh y Fish
if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
    [[ -f "$HOME/.bashrc" ]] && grep -q '.local/bin' "$HOME/.bashrc" || echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$HOME/.bashrc"
    [[ -f "$HOME/.zshrc" ]] && grep -q '.local/bin' "$HOME/.zshrc" || echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$HOME/.zshrc"
    if command -v fish >/dev/null 2>&1; then
        fish -c "fish_add_path -g ~/.local/bin" 2>/dev/null || true
    fi
fi

echo ""
echo "[OK] FreePlay instalado correctamente."
echo "     Ejecuta en tu terminal:  freeplay"
