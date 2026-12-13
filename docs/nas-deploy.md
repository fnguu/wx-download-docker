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
    ├── 20261213-示例标题_1080p.mp4
    └── 20261208-另一个标题_720p.mp4
```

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
2. **不要改那个模板格式**，它是归档器的解析契约。想换命名规则请改 `organize.py` 的 `PATTERN` 与拼接逻辑。
3. 归档器以 root 跑只为 chown；不想要就把 `OWNER_UID` 设成 `none`。
4. 本仓库镜像与官方 `ltaoo/wx_channels_download` 的模板语法不通用，别照搬上游文档。
