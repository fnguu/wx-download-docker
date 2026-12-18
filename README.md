# wx-download-docker

**微信视频号下载器 · Docker 版（linux/amd64）** —— 网页微信 + 下载器 + 按博主自动归档 + 嗅探自动下载 + WebUI 控制台。

> 本项目是上游 [ltaoo/wx_channels_download](https://github.com/ltaoo/wx_channels_download) 的 **Docker 封装与部署方案**，不是它的替代品。
>
> 上游只发布 **arm64** 镜像，x86 的 NAS / 服务器拉下来根本跑不起来。本仓库补上 `linux/amd64` 这一块，并把在 NAS 上长期运行需要的东西（归档、嗅探、控制台、排错）一起做齐。

---

## 镜像

```text
ghcr.io/fnguu/wx_video_download:latest
```

约 3.6GB，内容：LinuxServer Webtop（XFCE 虚拟桌面）+ 微信 Linux 客户端 + SunnyNet 根证书 + 下载器二进制 + 自动启动脚本。构建由 [GitHub Actions](.github/workflows/build-image.yml) 完成，推送到 `main` 或手动触发都会重建。

### 为什么镜像里要装整个桌面

这个下载器**不是「贴个链接就能下」的爬虫**。它的工作方式是在微信内置浏览器里注入下载按钮，再用本地 MITM 代理截获视频流。所以容器里必须真的跑起 Linux 版微信，浏览器通过 `:3000` 操作那个虚拟桌面。

这也是它只能在自己的登录态下工作的原因——所有能力（包括后面的嗅探）都依赖容器里那套已经登录的微信会话。

---

## 能做什么

| 能力 | 说明 |
|---|---|
| 网页微信 | 浏览器打开网页版入口，桌面里用微信，视频号里出现下载按钮 |
| 下载 | 点按钮即下，支持多清晰度，串行执行（默认同时 1 个任务） |
| 按博主归档 | `博主名/日期-标题_画质.mp4`，画质按**解析真实宽高**判定 |
| 嗅探 | 关注的博主动态、**直播回放**、赞过（全局、默认关），有新的就自动下载 |
| WebUI | 勾选哪些博主需要同步、开关来源、设置时间窗、立即扫描 |
| 逐博主开关 | 每人独立开关「视频 / 回放」，并可设回补天数：0 = 只同步新的，3 = 连最近 3 天一起下 |

---

## 快速开始（NAS）

```bash
git clone https://github.com/fnguu/wx-download-docker.git
cd wx-download-docker/deploy

cp .env.example .env           # 改端口、PUID/PGID、数据目录、镜像地址
mkdir -p data/{config,downloads,organizer,sniffer,sniffer-state,webui}

docker compose up -d
```

| 地址 | 用途 |
|---|---|
| `http://<NAS-IP>:<WEB_PORT>` | 网页微信（HTTP，默认 3000；首次进桌面扫码登录） |
| `https://<NAS-IP>:<WEB_HTTPS_PORT>` | 网页微信（HTTPS，默认 3001；自签证书，首次需点「继续前往」） |
| `http://<NAS-IP>:<WEBUI_PORT>` | 嗅探控制台（默认 3002；容器内 3003） |

四个服务在同一个 compose 项目里，`docker compose up -d` 一把起全栈：

```text
wx-download   网页微信 + 下载器          ← 大镜像，重建需重新扫码
organizer     下载完成后归档
sniffer       嗅探（关注 / 赞过 / 看过 / 直播回放）
webui         嗅探控制台                 ← python:3.12-alpine，与主镜像解耦
```

控制台是独立小镜像，改它只重建一个容器，不会碰微信登录态：

```bash
docker compose up -d webui
```

部署细节、踩坑记录、接口契约、排错表都在 **[docs/nas-deploy.md](docs/nas-deploy.md)**。建议至少读一遍前两节，否则很可能卡在「下载按钮不出现」。

---

## 三个必看的坑

1. **下载按钮不出现** —— 不是页面问题，是容器里 TUN 建不起来。`/config` 若在带 `nosuid` 的挂载上，二进制的 `setcap` 会失效，普通用户建 TUN 直接报 `operation not permitted`，而且默认日志是关的、什么都看不到。必须 `WX_VIDEO_RUN_AS_ROOT: "true"` + `ENABLE_LOG: "true"`（compose 里已经写好）。

2. **改 `config.yaml` 不生效** —— `hotReload` 只对 API 下发有效，改文件必须重启下载器进程；而 `pkill -f wx_video_download` 经常杀不干净，老进程会继续用旧配置。核对 `ps -o lstart` 才算数。

3. **模板引擎建不了子目录** —— `filenameTemplate` 里的 `/` 会被清洗成 `_`，`{{created_at}}` 只输出时间戳，`{{spec}}` 也不代表清晰度（同一个 `xWT111` 实测对应 720p/1080p 多种分辨率）。所以归档交给独立的 `organizer` 容器按真实宽高处理。

---

## 仓库结构

```text
.github/workflows/build-image.yml   构建 amd64 镜像推 GHCR
Dockerfile                          多阶段构建：编译下载器 → 组装运行镜像（含 Selkies 补丁）
publish.sh                          一键推送触发构建
patches/                            构建期补丁：Selkies 前端/启动脚本、WeChat DPI 与光标固定
deploy/
  docker-compose.yaml               单项目全栈
  .env.example                      端口 / 属主 / 数据目录 / 镜像
  organizer/organize.py             归档：按博主分目录、日期前缀、真实画质
  sniffer/sniffer.py                嗅探：四类来源 + 时间窗
  webui/webui.py                    控制台（零依赖，标准库）
docs/nas-deploy.md                  部署与排错全过程
```

---

## 构建镜像

- 手动：Actions → `build-image` → Run workflow（可指定上游分支/标签）
- 自动：推送到 `main` 触发
- 单次约 10–15 分钟；apt 那层有 registry 缓存，重复构建会快很多

workflow 做的事：释放 runner 磁盘 → 从 codeload 拉上游源码到 `src/` → 下载微信 deb（腾讯官方 CDN，约 220MB）→ buildx 构建 amd64 → 推 GHCR（`latest` + `b<N>`）。

也可以在本机推：

```bash
bash publish.sh            # 自动 git init / commit / push 到 fnguu/wx-download-docker
```

---

## 注意

- 在 Docker 里登录微信属于非常用设备，**有风控/封号风险，建议用小号**。
- 一个容器一个账号，`/config` 不要复制给另一个号使用。
- 本仓库只包含构建脚本与部署代码，**不分发微信安装包**，也不绕过任何付费内容；使用时请遵守相关法律法规与上游许可。
- 视频号是腾讯的服务，接口随时可能变。本项目依赖的手段（注入 + MITM）属于对抗性方案，上游更新后可能需要重新适配。

## 致谢

- 下载器本体：[ltaoo/wx_channels_download](https://github.com/ltaoo/wx_channels_download)
- 运行底座：[linuxserver/docker-webtop](https://github.com/linuxserver/docker-webtop)、[selkies](https://github.com/selkies-project/selkies)
