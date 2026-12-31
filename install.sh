#!/usr/bin/env bash
# Установка IP Changer для Linux. Запускать из распакованной папки релиза:
#   ./install.sh        (можно sudo ./install.sh — тогда сразу выдаст CAP_NET_ADMIN ядру)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_ROOT="${XDG_DATA_HOME:-$HOME/.local/share}"
APP_DIR="$DATA_ROOT/IPChanger/app"
BIN_DIR="$HOME/.local/bin"
DESKTOP_DIR="$DATA_ROOT/applications"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/IPChanger"

say() { printf '%s\n' "$*"; }

if [ "$(uname -s)" != "Linux" ] || [ "$(uname -m)" != "x86_64" ]; then
    say "IP Changer: эта сборка только для Linux x86_64."
    exit 1
fi

if [ ! -f "$HERE/IPChanger" ] || [ ! -f "$HERE/bin/sing-box" ]; then
    say "Ошибка: рядом со скриптом нет IPChanger и bin/sing-box. Распакуйте архив целиком."
    exit 1
fi

say "Установка в $APP_DIR …"
mkdir -p "$APP_DIR/bin" "$APP_DIR/assets" "$BIN_DIR" "$DESKTOP_DIR" "$CONFIG_DIR"

install -m 755 "$HERE/IPChanger" "$APP_DIR/IPChanger"
install -m 755 "$HERE/bin/sing-box" "$APP_DIR/bin/sing-box"
if [ -f "$HERE/bin/libcronet.so" ]; then
    install -m 644 "$HERE/bin/libcronet.so" "$APP_DIR/bin/libcronet.so"
fi
if [ -f "$HERE/bin/LICENSE-sing-box.txt" ]; then
    install -m 644 "$HERE/bin/LICENSE-sing-box.txt" "$APP_DIR/bin/LICENSE-sing-box.txt"
fi
if [ -f "$HERE/assets/app.ico" ]; then
    install -m 644 "$HERE/assets/app.ico" "$APP_DIR/assets/app.ico"
fi
if [ -f "$HERE/assets/app.png" ]; then
    install -m 644 "$HERE/assets/app.png" "$APP_DIR/assets/app.png"
fi
if [ -f "$HERE/README.txt" ]; then
    install -m 644 "$HERE/README.txt" "$APP_DIR/README.txt"
fi

# Ядру нужен CAP_NET_ADMIN для TUN-режима. setcap сохраняется между
# автообновлениями, пока файл bin/sing-box не меняется.
if command -v setcap >/dev/null 2>&1; then
    if [ "$(id -u)" = "0" ]; then
        setcap cap_net_admin+ep "$APP_DIR/bin/sing-box" && say "Права CAP_NET_ADMIN выданы ядру bin/sing-box."
    elif sudo -n true 2>/dev/null; then
        sudo setcap cap_net_admin+ep "$APP_DIR/bin/sing-box" && say "Права CAP_NET_ADMIN выданы ядру bin/sing-box."
    else
        say "Выдайте ядру право на TUN (один раз):"
        say "    sudo setcap cap_net_admin+ep \"$APP_DIR/bin/sing-box\""
        say "или запускайте программу от root: sudo \"$APP_DIR/IPChanger\""
    fi
else
    say "Утилита setcap не найдена (пакет libcap2-bin). Установите её и выполните:"
    say "    sudo setcap cap_net_admin+ep \"$APP_DIR/bin/sing-box\""
fi

# Ярлык в меню приложений
if [ -f "$HERE/IPChanger.desktop" ]; then
    sed "s|@APP_DIR@|$APP_DIR|g" "$HERE/IPChanger.desktop" > "$DESKTOP_DIR/ipchanger.desktop"
    chmod 644 "$DESKTOP_DIR/ipchanger.desktop"
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
    fi
fi

# Команда ipchanger в PATH (необязательно)
ln -sf "$APP_DIR/IPChanger" "$BIN_DIR/ipchanger" 2>/dev/null || true

say ""
say "Готово. Запуск: меню приложений → IP Changer, либо $APP_DIR/IPChanger"
say "Конфиг: $CONFIG_DIR/config.json (создаётся при сохранении в «Настройках»)."
say "Данные и журнал: $DATA_ROOT/IPChanger/"
