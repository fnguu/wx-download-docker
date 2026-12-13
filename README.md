# wx-download-image

用 GitHub Actions 构建 **微信视频号下载器**（[ltaoo/wx_channels_download](https://github.com/ltaoo/wx_channels_download)）的 `linux/amd64` Docker 镜像，推到 GHCR。

上游只发布 arm64 镜像，而 x86 的 NAS / 服务器跑不了，这个仓库就是补上 amd64 这一块。

## 产物

```text
ghcr.io/fnguu/wx_video_download:latest
```

镜像内容：LinuxServer Webtop（XFCE 虚拟桌面）+ 微信 Linux 客户端 + SunnyNet 根证书 + 下载器二进制 + 自动启动脚本。约 3.6GB。

## 为什么镜像里要装整个桌面

这个下载器不是"贴个链接就能下"的爬虫，而是**在微信内置浏览器注入下载按钮 + 本地 MITM 代理截视频流**。所以容器里必须真的跑起 Linux 版微信，浏览器通过 `:3000` 操作那个虚拟桌面。

## 构建

- 手动：Actions → `build-image` → Run workflow（可填上游分支/标签）
- 自动：推送到 `main` 时触发
- 单次耗时约 10–15 分钟；apt 那一层有 registry 缓存，重复构建会快很多

workflow 做的事：释放 runner 磁盘 → 从 codeload 拉上游源码到 `src/` → 下载微信 deb（腾讯官方 CDN，220MB）→ buildx 构建 amd64 → 推 GHCR（`latest` + `b<N>`）。

## 在 NAS 上用（以绿联 DXP4800 Plus / UGOS Pro 为例）

```yaml
services:
  wx-download:
    image: ghcr.io/fnguu/wx_video_download:latest
    container_name: wx_download
    hostname: wx-linux          # 别改，微信用它算设备指纹
    restart: unless-stopped
    shm_size: 1gb
    security_opt:
      - seccomp:unconfined
    cap_add:
      - NET_ADMIN
    devices:
      - /dev/net/tun:/dev/net/tun
    environment:
      PUID: 1000
      PGID: 1000
      TZ: Asia/Shanghai
      RESOLUTION: 1600x900x24
      WECHAT_AUTOSTART: "true"
      WX_VIDEO_AUTOSTART: "true"
      # 关键两行：/config 若在 nosuid 挂载上，二进制的 setcap 会失效，
      # 普通用户建 TUN 报 tun.New: operation not permitted → 视频号里没有下载按钮
      WX_VIDEO_RUN_AS_ROOT: "true"
      ENABLE_LOG: "true"
    ports:
      - "3000:3000"
    volumes:
      - /volume1/docker/wx-download/data/wx_account1:/config
```

```bash
sudo docker compose up -d
# 浏览器打开 http://NAS的IP:3000，桌面里扫码登录微信 → 打开视频号 → 视频下方出现下载按钮
# 下载目录：/volume1/docker/wx-download/data/wx_account1/Downloads
```

没有 `/dev/net/tun` 或没加 `NET_ADMIN` 都会失败——TUN 是微信流量进代理的唯一可靠通道。

**光有这两项还不够**：`/config` 落在带 `nosuid` 的挂载上时，下载器二进制的 `setcap cap_net_admin` 会失效，普通用户建 TUN 直接报 `operation not permitted`，表现为「桌面正常、视频能播、就是没有下载按钮」，而且日志默认是关的、什么都看不到。必须加 `WX_VIDEO_RUN_AS_ROOT: "true"` + `ENABLE_LOG: "true"`。

完整的 compose（含上面两行、端口/属主/目录全部走 env）在 [`deploy/docker-compose.yaml`](deploy/docker-compose.yaml)，排错全过程和「按博主自动归档」方案见 **[docs/nas-deploy.md](docs/nas-deploy.md)**：

```bash
cd deploy && cp .env.example .env && docker compose up -d
```

归档效果——按博主建子目录、日期前缀、按**实际分辨率**标画质（`spec=xWT111` 并不代表固定清晰度，实测同一 spec 有 720p/1080p 多种）：

```text
downloads/
└── 博主名/
    ├── 20261213-视频标题_1080p.mp4
    └── 20261208-另一条_720p.mp4
```

还能再加一个 `sniffer` sidecar：轮询你关注的博主，**发了新视频就自动下载**，同样走上面的归档规则。

```bash
cd deploy && docker compose up -d sniffer   # 详情见 docs/nas-deploy.md 第三节
```

还能再加一个 `webui` sidecar：网页上勾选**哪些博主需要同步**、开关「赞过 / 看过 / 直播回放」来源、手动触发扫描。

```bash
docker network create wxnet && docker network connect wxnet wx_download
cd deploy && docker compose up -d webui     # http://<NAS-IP>:7441
```

## 开销

- 公开仓库的 Actions 与 GHCR 存储免费；镜像约 3.6GB
- 私有仓库的话：Actions 2000 分钟/月，GHCR 超 500MB 按 $0.25/GB 计费，且 NAS 拉取需要 `docker login ghcr.io`

## 注意

- 在 Docker 里登录微信属于非常用设备，有风控/封号风险，建议用小号
- 一个容器一个账号，`/config` 不要复制给另一个号
- 本仓库只包含构建脚本，不分发微信安装包；使用时请遵守相关法律法规与上游许可

## 第一次发布这个仓库

仓库已经建好（`fnguu/wx-download`），把本目录的 4 个文件推上去即可：

```bash
cd wx-download-docker/github
bash publish.sh            # 自动 git init / commit / push 到 fnguu/wx-download
```

推送后 Actions 立即开始构建，约 10–15 分钟。首次构建完成后：

```bash
docker pull ghcr.io/fnguu/wx_video_download:latest
```

若 `docker pull` 报 `denied`，说明包还是私有的：打开 https://github.com/users/fnguu/packages/container/wx_video_download/settings → Danger Zone → Change visibility → Public。

