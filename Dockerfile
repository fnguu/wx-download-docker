# syntax=docker/dockerfile:1

# 多阶段构建：阶段 1 编译 wx_video_download，阶段 2 组装带微信 + 虚拟桌面的运行镜像
# 国内拉不动镜像时，用 --build-arg 把下面两个换成加速地址
ARG BASE_IMAGE=lscr.io/linuxserver/webtop:ubuntu-xfce
ARG GOLANG_IMAGE=golang:1.24-bookworm

FROM ${GOLANG_IMAGE} AS builder
ARG TARGETARCH
ARG WX_TAGS=with_gvisor,sqlite_only,embed_frontend_inject
WORKDIR /src
COPY src/ /src/
RUN set -eux; \
    CGO_ENABLED=0 GOOS=linux GOARCH="${TARGETARCH:-amd64}" GOFLAGS=-mod=mod \
    bash build/build-go.sh -trimpath -tags "${WX_TAGS}" \
      -ldflags="-s -w -X main.Mode=release" \
      -o /out/wx_video_download .

FROM ${BASE_IMAGE} AS hwcap-builder
# 部分网络环境只放行 HTTPS，这里的 sed 无害：Ubuntu 官方源同时支持 https
RUN set -eux; \
    sed -i 's|http://archive.ubuntu.com|https://archive.ubuntu.com|g; s|http://security.ubuntu.com|https://security.ubuntu.com|g' \
        /etc/apt/sources.list.d/*.sources /etc/apt/sources.list 2>/dev/null || true; \
    apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && \
    rm -rf /var/lib/apt/lists/*
COPY src/docker/webtop/hwcap/ /tmp/hwcap/
RUN mkdir -p /out && \
    gcc -O2 -Wall -Wextra -Werror -fPIC -shared -o /out/wx-hide-sve-sme.so /tmp/hwcap/hide-sve-sme.c -ldl && \
    gcc -O2 -Wall -Wextra -Werror -DWX_HWCAP_PROBE -o /out/wx-needs-sme-workaround /tmp/hwcap/hide-sve-sme.c

FROM ${BASE_IMAGE}

# 微信 Linux 安装包，由 build.sh 下载到构建上下文根目录
ARG WECHAT_DEB=WeChatLinux_x86_64.deb

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=zh_CN.UTF-8 \
    LC_ALL=zh_CN.UTF-8 \
    LIBGL_ALWAYS_SOFTWARE=1 \
    WX_IN_DOCKER=1 \
    WX_VIDEO_HOME=/config/wx_video_download \
    WX_VIDEO_SEED_HOME=/usr/local/share/wx_video_download \
    WX_CHANNELS_DOWNLOAD_CONFIG_FILEPATH=/config/wx_video_download/config.yaml \
    WECHAT_BIN=/usr/bin/wechat \
    SELKIES_SCALING_DPI=96 \
    SELKIES_CURSOR_SIZE=24 \
    SELKIES_WEB_ROOT=/usr/share/selkies/web \
    SELKIES_ENCODER=jpeg

COPY --from=hwcap-builder /out/wx-hide-sve-sme.so /usr/local/lib/wx-hide-sve-sme.so
COPY --from=hwcap-builder /out/wx-needs-sme-workaround /usr/local/libexec/wx-needs-sme-workaround

# 代理根证书（wx_video_download 通过 MITM 拦截微信流量）
COPY src/docs/public/SunnyNet.cer /usr/local/share/ca-certificates/SunnyNet.crt
COPY ${WECHAT_DEB} /tmp/wechat.deb

RUN set -eux; \
    sed -i 's|http://archive.ubuntu.com|https://archive.ubuntu.com|g; s|http://security.ubuntu.com|https://security.ubuntu.com|g' \
        /etc/apt/sources.list.d/*.sources /etc/apt/sources.list 2>/dev/null || true; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        ca-certificates locales procps psmisc iproute2 iptables nftables sudo \
        libcap2-bin xdotool xclip libnss3-tools \
        fonts-wqy-zenhei fonts-wqy-microhei fonts-noto-cjk fonts-noto-color-emoji \
        libnss3 libgbm1 libasound2t64 libxss1 libatomic1 libxdamage1 libxkbcommon-x11-0 \
        libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-render-util0 libxcb-xkb1 \
        libxcb-cursor0 libgtk-3-0t64 libatk1.0-0t64 libatk-bridge2.0-0t64 libatspi2.0-0t64 \
        libcups2t64 libxcomposite1 libxrandr2 libxfixes3 libxtst6 libxshmfence1 libdrm2; \
    apt-get install -y --no-install-recommends /tmp/wechat.deb; \
    sed -i 's/# *zh_CN.UTF-8 UTF-8/zh_CN.UTF-8 UTF-8/' /etc/locale.gen; \
    locale-gen; \
    update-ca-certificates; \
    mkdir -p /etc/pki/nssdb; \
    if [ ! -f /etc/pki/nssdb/cert9.db ]; then certutil -d sql:/etc/pki/nssdb -N --empty-password; fi; \
    certutil -d sql:/etc/pki/nssdb -D -n SunnyRoot >/dev/null 2>&1 || true; \
    certutil -d sql:/etc/pki/nssdb -D -n SunnyNet >/dev/null 2>&1 || true; \
    certutil -d sql:/etc/pki/nssdb -A -n SunnyNet -t "CT,C,C" -i /usr/local/share/ca-certificates/SunnyNet.crt; \
    rm -f /tmp/wechat.deb; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

COPY --from=builder /out/wx_video_download /usr/local/share/wx_video_download/wx_video_download
COPY src/internal/config/config.template.yaml /usr/local/share/wx_video_download/config.yaml
COPY src/docker/webtop/rootfs/ /
# Selkies 显示与 HTTP 兼容补丁（构建期固化，不依赖宿主机挂载）
COPY patches/wx-start-wechat /usr/local/bin/wx-start-wechat
COPY patches/wx-xft-dpi-keeper.sh /usr/local/bin/wx-xft-dpi-keeper.sh
COPY patches/patch-selkies.py /usr/local/bin/patch-selkies.py

# 让 API / 代理监听 0.0.0.0，并默认开启 TUN，供容器内微信与桌面共用
RUN set -eux; \
    sed -i '/^api:/,/^[^[:space:]]/s/^\(  hostname:[[:space:]]*\).*/\1"0.0.0.0"/' /usr/local/share/wx_video_download/config.yaml; \
    sed -i '/^proxy:/,/^[^[:space:]]/s/^\(  hostname:[[:space:]]*\).*/\1"0.0.0.0"/' /usr/local/share/wx_video_download/config.yaml; \
    sed -i '/^proxy:/,/^[^[:space:]]/s/^\(  tun:[[:space:]]*\).*/\1true/' /usr/local/share/wx_video_download/config.yaml; \
    : > /usr/local/share/wx_video_download/global.js; \
    chmod +x /usr/local/share/wx_video_download/wx_video_download; \
    setcap cap_net_admin,cap_net_raw+ep /usr/local/share/wx_video_download/wx_video_download || true; \
    chmod +x /usr/local/bin/wx-* /custom-cont-init.d/*; \
    python3 /usr/local/bin/patch-selkies.py; \
    rm -f /usr/local/bin/patch-selkies.py

EXPOSE 3000 3001 2022 2023
