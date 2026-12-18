# NAS 部署：TUN 修复与按博主自动归档

配套文件：

```text
deploy/docker-compose.yaml   主容器 + 归档器 sidecar（env 驱动，无硬编码路径）
deploy/.env.example          端口 / 属主 / 数据目录 / 节奏
deploy/organizer/organize.py 归档脚本
```

```bash
cd deploy
cp .env.example .env         # 按需改端口、PUID/PGID、WX_DATA_DIR
docker compose up -d
```

打开 `http://<NAS-IP>:<WEB_PORT>`，桌面里扫码登录微信 → 开视频号。

---

## 一、视频号里没有下载按钮

### 现象

网页桌面能开、微信能登、视频能播，但视频号页面**没有下载按钮**，容器日志一片安静。

### 排查

容器内只有 `3000/3001`（网页桌面）在监听，下载器的 **API 2022 和代理 2023 都没起来**。

打开日志后拿到真实报错（`ENABLE_LOG=false` 时完全静默，这一步是关键）：

```
[ERROR] failed to start proxy service: tun.Start: tun.New: operation not permitted
```

### 根因

| 环节 | 状态 |
|---|---|
| `CAP_NET_ADMIN` + `/dev/net/tun` | ✅ 都配了 |
| 下载器进程（普通用户）建 TUN | ❌ `operation not permitted` |
| MITM 代理 2023 | ❌ 没监听 |
| 页面注入层 | ❌ 不存在 → 没有按钮 |

下载器二进制靠 `setcap cap_net_admin` 拿建 TUN 的权限，而**挂载卷带 `nosuid` 标志时文件 capability 会完全失效**。`/config` 通常是宿主机 ext4 目录直挂，很容易命中。

实测确认：root 建 TUN 成功，普通用户必然失败。

### 修复

```yaml
environment:
  WX_VIDEO_RUN_AS_ROOT: "true"   # 以真实 root 跑下载器
  ENABLE_LOG: "true"             # 别关日志
```

修好后的正常日志：

```
API service started successfully, address: http://0.0.0.0:2022
Proxy service started successfully, address: http://0.0.0.0:2023
TUN mode enabled, traffic will be auto-forwarded through virtual NIC
```

> **改完务必重开视频号窗口。** TUN 是路由层接管，已建立的旧连接不会自动迁移。

### 另一个坑：改 config.yaml 不生效

`hotReload: true` 只对 **API 下发**生效，**改文件不会被监听**，必须重启下载器进程。而重启时如果 `pkill -f wx_video_download` 匹配不全，老进程会活着继续用旧配置——表现就是「改了配置毫无变化」。

核对进程确实换了：

```bash
docker exec wx_download ps -eo pid,lstart,args | grep "wx_video_download --config"
```

---

## 二、按博主归档 + 日期 + 真实画质

### 为什么模板做不到

| 需求 | 模板能力 | 实测结果 |
|---|---|---|
| 按博主建子目录 | ❌ | 模板里的 `/` 被清洗成 `_`，`directories` 永远为空 |
| 日期 `20261213` | ❌ | `{{created_at}}` 只输出 10 位时间戳，无格式化 |
| 画质 `1080p` | ❌ | 只有 `{{spec}}`，且**它不代表清晰度** |

最后一条尤其反直觉。下载记录库 `content_video_variant` 里可见：多条视频的 `spec` **全是 `xWT111`**，真实分辨率却是 `720×1280`、`1080×2144`、`1080×1920` 三种。`spec` 是腾讯内部的码流编号，没有公开映射，**只能读真实宽高**。

### 方案：模板传参 + sidecar 归档

**第一步**，模板只负责把字段带出来（改 `config.yaml` 后重启下载器）：

```yaml
download:
  filenameTemplate: "{{author}}_{{created_at}}-{{filename}}_{{spec}}"
```

**第二步**，`deploy/organizer/organize.py` 轮询下载目录，整理成：

```
downloads/
└── 示例博主/
    ├── 20261213_213536-示例标题_1080p.mp4      ← 日期_时间-标题_画质
    └── 20261208_091502-另一个标题_720p.mp4
```

文件名带秒级时间，同名直播回放天然不会撞车；旧的 `YYYYMMDD-标题_画质` 命名仍能被识别。

脚本做的事：

- 日期：10 位时间戳按 **UTC+8** 换算成 `YYYYMMDD`（固定偏移，不依赖容器 tzdata）
- 画质：解析 mp4 的 `tkhd` box 读真实宽高，按短边归到 `1080p` / `720p`，**不需要 ffmpeg**
- 安全：mtime 小于 `SETTLE_SECONDS` 的文件跳过，不动正在写的半截文件
- 幂等：目标已存在则跳过；属主自动 chown 回 `PUID:PGID`

重启下载器使配置生效：

```bash
docker exec wx_download sh -c 'for p in $(pgrep -f "wx_video_download --config"); do kill -9 $p; done'
docker exec -d -u root wx_download sh -c \
  'WX_VIDEO_RUN_AS_ROOT=true ENABLE_LOG=true /usr/local/bin/wx-run-downloader > /config/logs/run.log 2>&1'
```

单独调试归档器：

```bash
docker exec wx_organizer python3 /app/organize.py --once   # 只跑一轮
docker logs -f wx_organizer
```

---

## 已验证的边界情况

| 场景 | 结果 |
|---|---|
| 博主名带下划线（`带_下划线_的博主`） | ✅ 正确切分博主与标题 |
| 标题带横线（`标题-里有横线`） | ✅ 正确保留 |
| 时间戳跨零点（`1797097913`） | ✅ 正确算成 `20261213` |
| 竖屏 1080×1920 / 1080×2144 | ✅ 统一标 `1080p` |
| 下载中的半截文件 | ✅ 静置 8 秒内不改动 |
| 目标文件已存在 | ✅ 跳过，不覆盖 |

## 注意

1. 新下载的文件会**先在下载根目录短暂出现**（约一个轮询周期），再进入子目录，属正常。
2. **同名同体积会被判重复**。归档器发现目标已存在且体积一致时，不再加后缀，而是把新来的那个挪进 `downloads/.trash/`，重复下载不会产生一串编号副本。`-HHMM` 后缀只在「同名但内容不同」时出现（比如同一天的两场不同直播）。
3. **不要改那个模板格式**，它是归档器的解析契约。想换命名规则请改 `organize.py` 的 `PATTERN` 与拼接逻辑。
4. 归档器以 root 跑只为 chown；不想要就把 `OWNER_UID` 设成 `none`。
5. 本仓库镜像与官方 `ltaoo/wx_channels_download` 的模板语法不通用，别照搬上游文档。

---

## 三、嗅探：博主更新后自动下载

下载器的代理层已经持有微信登录态，并对外暴露了两组接口，所以「嗅探」不必再开浏览器：

| 接口 | 作用 |
|---|---|
| `GET /api/channels/status` | 登录态是否可用 |
| `GET /api/channels/follow/list` | 关注列表（实时取自微信） |
| `GET /api/channels/contact/feed/list?username=<u>` | 某位博主的最新动态 |
| `POST /api/v1/download_task/create` | 建下载任务 |

`deploy/sniffer/sniffer.py` 就是个轮询器：拉关注列表 → 逐个拉动态 → 和本地 state 比对 → 对新视频建任务。下载和归档仍由下载器与 `organizer` 负责，嗅探器只做「发现」。

### 关键：建任务的 payload

动态对象**原样回传**，服务端靠 `objectDesc.media` 建任务。少了它只会得到
`构建下载任务失败: objectDesc.media is empty`：

```json
{
  "objects": [{
    "platform": "wxchannels",
    "content": <contact/feed/list 返回的那一整条 object>,
    "config": {},
    "build_from_fetch": true
  }]
}
```

这样 `{{author}}` / `{{created_at}}` / `{{filename}}` / `{{spec}}` 四个变量才能取到值，归档器的命名契约才成立。
只发 `create_by_url` + 裸视频 URL 是行不通的：能下下来，但拿不到作者和时间，文件名会退化。

### 过滤规则

动态里 `objectDesc.mediaType` 为 `4` 才是视频（`9` 是图片/直播封面）。脚本只处理 `mediaType==4` 且 `media[0].url` 非空的条目，因此直播卡片、图文不会被误下。

### 首次基线

`BACKFILL=false`（默认）时，第一次见到某个博主只记录当前已有视频、不下载，之后只下新出现的。
否则一上线就会把该博主的历史视频全拉一遍。想补历史就设 `BACKFILL=true`。

### 启动

```bash
cd deploy
docker compose up -d sniffer
docker logs -f wx_sniffer
```

`sniffer` 和主容器在同一个 compose 项目里，直接用 `http://wx-download:2022` 访问，不需要把 API 端口暴露到宿主。

> 早期版本的 compose 曾用 `network_mode: "container:wx_download"` 绕开「主容器不由 compose 管理」的问题。现在四个服务同属一个项目，这段已经去掉；如果你是从旧配置迁移过来的，直接 `docker compose up -d` 让它把网络换成项目内网即可。

### 调参与排错

| 变量 | 默认 | 说明 |
|---|---|---|
| `SNIFFER_POLL_SECONDS` | 900 | 轮询间隔 |
| `SNIFFER_MAX_PER_RUN` | 5 | 单博主每轮最多建几个任务，防止突发刷屏 |
| `SNIFFER_BACKFILL` | false | 首次是否补历史 |
| `SNIFFER_INCLUDE` / `SNIFFER_EXCLUDE` | 空 | 按昵称白/黑名单 |
| `SNIFFER_DRY_RUN` | false | 只打印不下载，先观察一阵再开 |

手动跑一轮（只打印，不动手）：

```bash
docker exec wx_sniffer python3 /app/sniffer.py --once
docker run --rm --network container:wx_download \
  -v $PWD/sniffer:/app:ro -v $PWD/sniffer-state:/state \
  -e API_BASE=http://127.0.0.1:2022 -e DRY_RUN=true \
  --entrypoint python3 <image> /app/sniffer.py --once
```

- `--init`：只记基线不下载
- state 在 `${WX_DATA_DIR}/sniffer-state/state.json`，删掉即重新建基线
- 建任务失败不会写进 state，下一轮自动重试；成功才记，避免漏

---

## 四、WebUI 控制台（独立小镜像，宿主机端口由 `WEBUI_PORT` 决定）

> 四个服务已经收进**同一个 compose 项目**（`name: wxdownload`），`docker compose up -d` 一把起全栈，服务间用 `http://wx-download:2022` 走项目内网络，不再需要 `docker network connect` 或 `network_mode: container:` 这些绕法。
>
> 注意：首次把已在跑的主容器纳入 compose 管理时，compose 会因为 env 变化重建它一次——微信登录态存在 `/config` 里通常能留住，但保险起见重建后去网页微信里确认一下登录状态。换来的是**重启后依然带 `WX_VIDEO_RUN_AS_ROOT`**，不会再出现「改了配置重启又没下载按钮」。

命令行调参太笨，加一个零依赖的网页控制台：`deploy/webui/webui.py`，只用标准库，`http.server` 起在容器 3003，宿主机端口由 `WEBUI_PORT` 决定（示例值见 `.env.example`）。

```bash
docker network create wxnet                       # 一次性
docker network connect wxnet wx_download          # 给运行中的主容器加一块网卡
cd deploy && docker compose up -d webui
# 浏览器打开 http://<NAS-IP>:<WEBUI_PORT>
```

`docker network connect` 是**热操作**：加网卡不重建容器，微信登录态不受影响。这也正是它不能改用别的方式的原因——把主容器纳入 compose 管理会触发重建。

### 镜像分成两个

| 服务 | 镜像 | 说明 |
|---|---|---|
| `wx-download` | `ghcr.io/fnguu/wx_video_download`（约 3.6GB） | 网页微信 + 下载器，**重建就要重新扫码登录** |
| `webui` | `python:3.12-alpine`（约 50MB） | 只跑标准库，与主镜像完全解耦 |

所以改控制台只要：

```bash
docker compose up -d webui     # 只重建 webui，主容器不动
```

**不要用 `docker compose up -d` 不带服务名**去做日常小改——那会检查全部服务，只要主镜像的 `latest` 变了就会重建主容器。主镜像更新（上游改版、重新构建）才会牵动登录态，那是不可避免的。想彻底避免，可以把 `WX_IMAGE` 钉死成 `b<N>` 这种具体标签，需要升级时再改。

### 能做什么

| 区域 | 作用 |
|---|---|
| 同步这些博主 | 从微信关注列表读出来，逐个开关；**新关注的博主默认「视频 / 回放」都关闭**，需要在控制台手动打开。已取关的会留在列表里并带一个「删除」键 |
| 同步来源 | 「赞过的视频」（全局、默认关）+ 每个博主独立的「视频 / 回放」开关 |
| 节奏 | 轮询间隔、单博主每轮上限、回放每轮上限、**视频/回放只看最近 N 天**、新博主是否补历史 |
| 立即扫描 | 不用等下一拍，写 `trigger` 文件让嗅探器立刻跑一轮 |

新增关注不必改配置：点「重新读取关注列表」即可，新博主默认开启。取关的博主会保留在列表里并标「已取关」，不会静默消失。

### 三个共享文件

都在 `${WX_DATA_DIR}/sniffer-state/`：

| 文件 | 写入方 | 说明 |
|---|---|---|
| `config.json` | WebUI | 博主开关、来源开关、节奏。嗅探器每轮重读，改完无需重启 |
| `state.json` | 嗅探器 | 各来源已同步进度、上次运行摘要 |
| `trigger` | WebUI | 「立即扫描」，嗅探器每 20 秒检查一次 mtime |

### 逐博主的开关与天数

每个主播一行，右侧三个控件：

| 控件 | 作用 |
|---|---|
| 视频 | 是否同步该博主的普通视频 |
| 回放 | 是否同步该博主的直播回放 |
| 天数 | `0` = 只同步之后发布的新内容；`N > 0` = 连最近 N 天内的也一起下，之后继续同步新的 |

天数填 0 时，首次见到该博主只记基线、不下载，避免一上线把历史全拉一遍；填 3 则是「有界的回补」——只补 3 天内的，超出窗口的会每轮提示跳过，把 N 调大仍能补下来。

实现上 state 区分两份记录：`seen`（真的建过下载任务）与 `skipped`（基线/超窗跳过）。**从 0 改成 N 时，之前被基线跳过的会重新进入候选**，已下载过的不重复下。早期版本把两者混在一个 `seen` 里，导致「改成 3 却什么都不下」，启动时会用下载任务列表做一次自动校正（日志里会出现「state 校正：N 条…」）。

### 关于码流标识 `spec`

文件名里的 `spec` 会变：早期只有 `xWT111`，后来同一接口开始返回 `xV0`。归档器如果写死 `xWT\d+`，新标识的文件永远匹配不上——它会一直躺在下载根目录，既没归档，又会被「重下缺失」当成丢失，**反复重下**（实测因此产生过两份 5GB 回放）。

现在改成**按模板形状匹配**，完全不假设 `spec` 长什么样：

```text
{作者}_{10~13 位时间戳}-{标题}_{任意码流标识}.{扩展名}
```

- 作者可含下划线，标题可含下划线与横线
- `spec` 只要是 20 字符内、不含下划线/斜杠就行（`xWT111`、`xV0`、`v9beta`、`xV0(1)` 都认）
- 时间戳支持 13 位毫秒，自动折成秒
- 扩展名不限死 `mp4`，`mov/m4v/ts` 等 1–5 位字母数字都行

此外缺失判定会同时看两处：

- 根目录里下载器原始的 `{博主}_{时间戳}-...` 文件（刚下完、还没归档）
- 博主子目录里归档后的 `YYYYMMDD_HHMMSS-...` 文件

另外加了 30 分钟冷却：同一个视频不会在短时间内被反复强制重下。

### 已下载的不会重下；要补就开「重新下载缺失文件」

默认行为：只要建过下载任务（`seen` 有记录），**永不重下**，哪怕文件被你删了。

「重新下载缺失文件」打开后，每轮会扫一遍下载目录，按归档后的文件名反查（新命名 `YYYYMMDD_HHMMSS-标题_画质.mp4`，同时兼容旧的 `YYYYMMDD-标题_画质.mp4`），找不到就重新下载。

注意它**同样受天数窗口约束**：5 天窗口下，两个月前的回放即使文件没了也不会被补回来，否则窗口就形同虚设。日志里会写「N 条缺失文件超出 5 天，不补下」。

两个实现细节，避免踩坑：

- 嗅探器需要**只读挂载下载目录**（compose 里已加 `downloads:/downloads:ro`），否则扫不到文件、这个功能静默失效
- 下载器本身会拦「已存在该下载内容」（409），所以强制重下前会先删掉旧的下载任务记录（`delete_files: false`），再重建任务

### `.trash` 自动清理

归档器把重复文件、以及「重下缺失」回收时产生的多余副本都挪进 `downloads/.trash/`（可恢复、不直接删）。这些文件默认保留 **24 小时**后自动清掉，递归处理子目录（整目录挪进来的博主也会被清空并删除空目录）。

保留时长由 `TRASH_TTL_HOURS` 控制，设 0 关闭自动清理：

```yaml
    environment:
      TRASH_TTL_HOURS: "24"
```

日志里会写 `purged N item(s) from .trash, freed X MB`。

### 新增关注默认关闭

新出现在关注列表里的博主，`video` 与 `replay` 都初始化为 `false`。这是有意的：关注一个博主不等于要把他的历史全下下来，先在控制台看一眼再决定开哪个。

同理，`sniffer` 侧对「关注了但配置里没有条目」的博主也按不同步处理，两边默认值保持一致。

### 清理已取关

不再关注的博主会留在列表里（灰字 + 「已取关」角标），行尾有一个「删除」键，删掉只是把它从 `config.json` 移除：

- 已下载的文件不受影响
- `state.json` 里的同步进度保留，日后重新关注不会把旧视频再下一遍

### 关注列表读不到时

`/api/channels/follow/list` 依赖容器里的微信**打开过视频号页面**（注入器挂上）。没打开时它会返回：

```
{"code":400,"msg":"please initialize the client socket connection first"}
```

此时控制台顶部会显示「微信未连接」并解释原因，列表回退到下载器本地库里的已知博主（带「缓存」标记、头像仍可显示），**不会**把所有人误标成「已取关」。

恢复方法：在网页微信里点开一次「视频号」，之后状态自动转正常。

### 关于「直播回放」

回放走 `GET /api/channels/live/replay/list?username=<u>`，和普通动态一样是 `mediaType:4`（`videoType:2`），返回的是这位博主的历史直播列表，实测一个号能到 60 条。

三个必须注意的点：

1. **体积大**。11 分钟约 100MB，最长的一条 257 分钟——4 小时的回放 2GB 起。所以回放有**独立上限** `replay_max_per_run`（默认 1），和普通视频的 `max_per_run` 分开算。
2. **标题全一样**。直播间回放通常都叫「欢迎来到我的直播间」，同日多条会撞名。归档器遇到目标已存在时不再跳过，而是补时分后缀：`20261013-欢迎来到我的直播间_720p-2328.mp4`，仍冲突再加 `-2`、`-3`。这条规则对普通视频同样生效。
3. **首次只记基线**。和博主同步一样，开启后第一轮只把现有回放记下来，不下载，之后只下新出现的。

### 关于「赞过」的实情

微信的互动列表在页面上下文里会带上自己的 `finderUsername`，而下载器的 HTTP 路由只透传 `flag`，所以 `interactioned/list` **很可能返回空数组**（`errCode:0` 但 `object:[]`，flag 0–10 全试过都一样）。

UI 里会如实显示「已记录 0 条」并给出提示：先在微信里打开一次「赞过」页面，让登录态带上该上下文再看。开关留着不影响其它功能，一旦接口有数据就会自动开始同步。

「看过（播放历史）」是通的（`play/history` 一次能返回 15 条左右），当作「赞过」不可用时的替补更实用。

### 排错

| 现象 | 处理 |
|---|---|
| 控制台打不开 | `docker logs wx_webui`；确认端口没被占用，`WEBUI_PORT` 可改 |
| 页面能开但博主列表空 | 主容器没接入 wxnet，或微信登录态失效（页面顶部徽标会显示「微信离线」） |
| 点「立即扫描」没反应 | 嗅探器日志应出现「收到手动触发，立即执行」；没有就查 `trigger` 文件是否与嗅探器同目录 |
| 改了开关没生效 | 点「保存开关」——开关只在保存时提交，不是即时生效 |

---

## 五、网页访问与显示（Selkies 补丁）

镜像里固化了几处 Selkies / 桌面显示补丁（源码在 `patches/`），compose 也给了对应默认值；从仓库直接部署即可得到一致的表现，不需要额外挂载宿主机脚本。

### 两个入口

| 地址 | 说明 |
|---|---|
| `http://<NAS-IP>:<WEB_PORT>`（默认 3000） | 普通浏览器直接打开；无 WebCodecs，自动走 WebSocket + JPEG 推流 |
| `https://<NAS-IP>:<WEB_HTTPS_PORT>`（默认 3001） | 容器自签证书（CN=localhost），首次需点「继续前往」 |

### 做了什么

- `SELKIES_SCALING_DPI=96`：锁定 Selkies 桌面缩放，浏览器页面缩放（devicePixelRatio 变化）不会再让整个桌面被放大。
- `SELKIES_CURSOR_SIZE=24` + `patches/wx-xft-dpi-keeper.sh`：光标固定 24px；同时把 XFCE `/Gtk/CursorThemeSize` 与 xrdb `Xcursor.size` 压在 24，避免历史 HiDPI 配置把光标放大。
- `patches/wx-start-wechat` + keeper：微信在 `Xft.dpi=96` 下只渲染 75% 宽度，所以启动微信前把 XFCE `/Xft/DPI` 与 xrdb `Xft.dpi` 设为 128，并由 keeper 每 2 秒纠回（Selkies 客户端连接时会把 DPI 同步回 96）。
- `SELKIES_WEB_ROOT=/usr/share/selkies/web`：让 Selkies 从磁盘加载前端，而不是二进制内嵌版本。
- `patches/patch-selkies.py`（构建期执行）：把磁盘前端 `selkies-core.js` 中的 `window.isSecureContext` 检查短路，HTTP 下不再报错黑屏；并给 `svc-selkies/run` 注入 `SELKIES_WEB_ROOT` / `SELKIES_ENCODER=jpeg` 默认导出。
- `SELKIES_ENCODER=jpeg`：HTTP 下没有 WebCodecs，固定 JPEG 推流；HTTPS 入口共用同一编码器。

### 注意

- 补丁全部在镜像构建时固化（`COPY patches/...` + `python3 /usr/local/bin/patch-selkies.py`），compose 不再需要挂载宿主机脚本。
- `patch-selkies.py` 找不到预期锚点时会直接让构建失败——基础镜像升级改动 Selkies 前端或启动脚本时能第一时间发现，而不是静默失效。
- 修改 `patches/` 或 `Dockerfile` 会触发镜像重建；只改 `deploy/`、`docs/`、`README.md` 不会触发构建。

