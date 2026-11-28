#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
VERSION="1.0.0"
PKG_NAME="freeplay"
DEB_STAGE="$PROJECT_ROOT/build/deb/${PKG_NAME}_${VERSION}_all"

rm -rf "$DEB_STAGE"
mkdir -p \
    "$DEB_STAGE/DEBIAN" \
    "$DEB_STAGE/usr/share/freeplay" \
    "$DEB_STAGE/usr/share/applications" \
    "$PROJECT_ROOT/dist"

echo "[..] Compilando paquete Wheel de FreePlay..."
if command -v uv >/dev/null 2>&1; then
    uv build "$PROJECT_ROOT" --wheel --out-dir "$DEB_STAGE/usr/share/freeplay"
else
    python3 -m pip wheel --no-deps "$PROJECT_ROOT" -w "$DEB_STAGE/usr/share/freeplay"
fi

cp "$PROJECT_ROOT/styles.tcss" "$DEB_STAGE/usr/share/freeplay/styles.tcss"
cp "$PROJECT_ROOT/LICENSE" "$DEB_STAGE/usr/share/freeplay/LICENSE"

cat > "$DEB_STAGE/DEBIAN/control" <<EOF
Package: freeplay
Version: ${VERSION}
Section: sound
Priority: optional
Architecture: all
Maintainer: GersonAAM <gersonaam05@gmail.com>
Depends: python3 (>= 3.11), python3-venv, python3-pip, mpv, libmpv-dev | libmpv2 | libmpv1, ffmpeg, pulseaudio-utils
Homepage: https://github.com/GersonAAM/freeplay
Description: Reproductor de musica TUI con Radio Inteligente, EQ y Visualizador DSP
 FreePlay es un reproductor de musica ligero para terminal Linux con streaming
 de YouTube sin duplicados, descargas Offline por playlist, ecualizador en
 tiempo real de 5 bandas y analizador de espectro DSP (Barras y Circulo Braille).
EOF

cat > "$DEB_STAGE/DEBIAN/postinst" <<'EOF'
#!/usr/bin/env bash
set -e

VENV_DIR="/opt/freeplay/venv"
echo "[..] Configurando entorno de ejecucion de FreePlay en /opt/freeplay..."
mkdir -p /opt/freeplay
python3 -m venv "$VENV_DIR"
"$VENV_DIR/bin/pip" install --upgrade pip >/dev/null
"$VENV_DIR/bin/pip" install /usr/share/freeplay/freeplay-*.whl

cat > /usr/local/bin/freeplay <<'WRAP'
#!/usr/bin/env bash
exec /opt/freeplay/venv/bin/freeplay "$@"
WRAP
chmod 755 /usr/local/bin/freeplay
update-desktop-database /usr/share/applications 2>/dev/null || true
echo "[OK] FreePlay listo. Ejecuta: freeplay"
EOF
chmod 755 "$DEB_STAGE/DEBIAN/postinst"

cat > "$DEB_STAGE/DEBIAN/prerm" <<'EOF'
#!/usr/bin/env bash
set -e
rm -f /usr/local/bin/freeplay
rm -rf /opt/freeplay
EOF
chmod 755 "$DEB_STAGE/DEBIAN/prerm"

cat > "$DEB_STAGE/usr/share/applications/freeplay.desktop" <<'EOF'
[Desktop Entry]
Version=1.0
Type=Application
Name=FreePlay
GenericName=Reproductor de Musica en Terminal
Comment=Reproductor de musica TUI con Radio Inteligente, Modo Offline, EQ y Visualizador DSP
Exec=/usr/local/bin/freeplay
Icon=multimedia-audio-player
Terminal=true
Categories=AudioVideo;Audio;Player;ConsoleOnly;
Keywords=music;musica;youtube;mpv;player;tui;freeplay;
StartupNotify=false
EOF

OUT_DEB="$PROJECT_ROOT/dist/${PKG_NAME}_${VERSION}_all.deb"
dpkg-deb --build --root-owner-group "$DEB_STAGE" "$OUT_DEB"
echo "[OK] Paquete Debian generado en: $OUT_DEB"
