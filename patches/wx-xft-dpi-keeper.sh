#!/bin/bash
# 持续把 XFCE 的 Xft DPI 固定为 128、光标固定为 24px。
# Selkies 连接时会把 Xft DPI 同步回 SELKIES_SCALING_DPI（96），WeChat 在 96 下只渲染 75% 宽度。
export DISPLAY="${DISPLAY:-:1}"
export XAUTHORITY="${XAUTHORITY:-/config/.XDG/Xauthority}"
export HOME="${HOME:-/config}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/config/.XDG}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=/config/.XDG/bus}"
export XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-/config/.config}"
while true; do
  v=$(xfconf-query -c xsettings -p /Xft/DPI 2>/dev/null || echo "")
  c=$(xfconf-query -c xsettings -p /Gtk/CursorThemeSize 2>/dev/null || echo "")
  r=$(xrdb -query 2>/dev/null | awk '/^Xft\.dpi:/{print $2; exit}')
  s=$(xrdb -query 2>/dev/null | awk '/^Xcursor\.size:/{print $2; exit}')
  if [ "$v" != "128" ] || [ "$r" != "128" ] || [ "$c" != "24" ] || [ "$s" != "24" ]; then
    [ "$v" != "128" ] && xfconf-query -c xsettings -p /Xft/DPI -s 128 >/dev/null 2>&1
    [ "$c" != "24" ] && xfconf-query -c xsettings -p /Gtk/CursorThemeSize -s 24 >/dev/null 2>&1
    if [ "$r" != "128" ] || [ "$s" != "24" ]; then
      printf 'Xft.dpi: 128\nXcursor.size: 24\n' | xrdb -merge >/dev/null 2>&1
    fi
  fi
  sleep 2
done
