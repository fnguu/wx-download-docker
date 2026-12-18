#!/usr/bin/env python3
"""镜像构建期补丁（Dockerfile 调用，运行于 linuxserver/webtop 基础镜像内）。

1. selkies-core.js：去掉前端对 window.isSecureContext 的硬检查，
   让 HTTP 端口也能进入桌面（无 WebCodecs 时自动退回 WebSocket / JPEG 推流）。
2. svc-selkies/run：默认从磁盘加载前端（SELKIES_WEB_ROOT），并使用 jpeg 编码器，
   这样磁盘上被修补过的 selkies-core.js 才会真正生效，且 HTTP 访问可用。
"""
import pathlib
import sys

WEB_JS = pathlib.Path("/usr/share/selkies/web/selkies-core.js")
RUN_SH = pathlib.Path("/etc/s6-overlay/s6-rc.d/svc-selkies/run")


def patch_web_js():
    src = WEB_JS.read_text(encoding="utf-8")
    old = "function wl(){return Vs(),window.isSecureContext?"
    new = "function wl(){return Vs(),!0?"
    if new in src:
        print("selkies-core.js: already patched")
        return
    if old not in src:
        sys.exit("selkies-core.js: isSecureContext 检查未找到，Selkies 前端版本可能已变化")
    WEB_JS.write_text(src.replace(old, new, 1), encoding="utf-8")
    print("selkies-core.js: patched")


def patch_run_script():
    src = RUN_SH.read_text(encoding="utf-8")
    if "SELKIES_WEB_ROOT=" in src:
        print("svc-selkies/run: already patched")
        return
    anchor = "# Start Selkies"
    if anchor not in src:
        sys.exit("svc-selkies/run: 未找到 '# Start Selkies' 锚点，基础镜像脚本可能已变化")
    inject = (
        'export SELKIES_WEB_ROOT="${SELKIES_WEB_ROOT:-/usr/share/selkies/web}"\n'
        'export SELKIES_ENCODER="${SELKIES_ENCODER:-jpeg}"\n'
    )
    RUN_SH.write_text(src.replace(anchor, inject + anchor, 1), encoding="utf-8")
    print("svc-selkies/run: patched")


if __name__ == "__main__":
    patch_web_js()
    patch_run_script()
