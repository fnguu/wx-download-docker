#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
微信视频号下载文件整理器（sidecar）

下载工具的 filenameTemplate 模板引擎能力有限：不能建子目录、不能格式化时间戳、
也拿不到真实分辨率。所以让它只负责「传参」，把文件名写成

    {author}_{created_at}-{filename}_{spec}.mp4

再由本脚本在下载目录里轮询，整理成

    {downloads}/{author}/{YYYYMMDD}-{filename}_{1080p}.mp4

- 日期：取自文件名里的 10 位 unix 时间戳，固定按 UTC+8 换算（不依赖容器 tzdata）
- 画质：直接解析 mp4 的 tkhd box 读真实宽高，不依赖 ffmpeg
- 安全：mtime 太新的文件跳过，避免动到下载中的半截文件
- 幂等：目标已存在则跳过，重复运行无副作用

环境变量：
    DOWNLOADS_DIR     下载目录，默认 /downloads
    OWNER_UID         落盘属主 uid，默认 1000（留空则不改属主）
    OWNER_GID         落盘属主 gid，默认 1000
    SETTLE_SECONDS    静置多久才认为下载完成，默认 8
    POLL_SECONDS      轮询间隔，默认 10
    TZ_OFFSET_HOURS   日期换算时区，默认 8

命令行：
    python3 organize.py --once    只跑一轮后退出（便于测试/定时任务）
"""
import os
import re
import struct
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone


def _env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


ROOT = os.environ.get("DOWNLOADS_DIR", "/downloads").rstrip("/") or "/downloads"


def _env_owner(name, default):
    """OWNER_UID 支持填 none/off 关闭 chown（例如下载器本来就以普通用户运行）。"""
    raw = os.environ.get(name, "").strip().lower()
    if raw in ("none", "off", "false"):
        return None
    return _env_int(name, default)


OWNER_UID = _env_owner("OWNER_UID", 1000)
OWNER_GID = _env_owner("OWNER_GID", 1000)
SETTLE_SECONDS = _env_int("SETTLE_SECONDS", 8)
POLL_SECONDS = _env_int("POLL_SECONDS", 10)
TZ = timezone(timedelta(hours=_env_int("TZ_OFFSET_HOURS", 8)))

PATTERN = re.compile(
    r"^(?P<author>.+?)_(?P<ts>\d{10})-(?P<title>.+)_(?P<spec>xWT\d+)\.(?P<ext>mp4|mov|m4v)$",
    re.IGNORECASE,
)


def log(msg):
    print(f"[organize] {msg}", flush=True)


def clean_component(name, fallback="untitled"):
    """去掉路径分隔符等非法字符，保留中文。"""
    name = unicodedata.normalize("NFC", name or "").strip()
    for ch in '/\\:*?"<>|':
        name = name.replace(ch, "_")
    name = re.sub(r"[\x00-\x1f]", "", name)
    name = re.sub(r"_+", "_", name).strip(" ._")
    return name[:120] or fallback


def mp4_dimensions(path):
    """解析 mp4 的 tkhd box 取宽高，失败返回 None。"""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            data = f.read(min(size, 4 * 1024 * 1024))
    except OSError:
        return None

    def walk(buf, start, end):
        i = start
        while i + 8 <= end:
            box_size = struct.unpack(">I", buf[i:i + 4])[0]
            box_type = buf[i + 4:i + 8]
            if box_size < 8 or i + box_size > end:
                return None
            if box_type in (b"moov", b"trak", b"mdia"):
                # moov 可能在文件尾部，本函数只读前 4MB，读不到就放弃
                found = walk(buf, i + 8, i + box_size)
                if found:
                    return found
            if box_type == b"tkhd":
                # 宽高固定在 tkhd 末尾 8 字节：16.16 定点数
                w = struct.unpack(">I", buf[i + box_size - 8:i + box_size - 4])[0] >> 16
                h = struct.unpack(">I", buf[i + box_size - 4:i + box_size])[0] >> 16
                return (w, h) if w and h else None
            i += box_size
        return None

    return walk(data, 0, len(data))


def quality_label(width, height):
    """按短边归到常见档位，竖屏 1080x1920 也记为 1080p。"""
    short = min(width, height)
    for threshold in (2160, 1440, 1080, 720, 540, 480, 360):
        if short >= threshold:
            return f"{threshold}p"
    return f"{short}p"


def process_once():
    """扫描一轮，返回处理的文件数。"""
    try:
        entries = list(os.scandir(ROOT))
    except OSError as e:
        log(f"scan failed: {e}")
        return 0

    handled = 0
    now = time.time()
    for entry in entries:
        if not entry.is_file(follow_symlinks=False):
            continue
        m = PATTERN.match(entry.name)
        if not m:
            continue
        try:
            if now - entry.stat().st_mtime < SETTLE_SECONDS:
                continue  # 可能还在写
        except OSError:
            continue

        author = clean_component(m.group("author"))
        title = clean_component(m.group("title"))
        ext = m.group("ext").lower()
        try:
            date_str = datetime.fromtimestamp(int(m.group("ts")), TZ).strftime("%Y%m%d")
        except (ValueError, OSError, OverflowError):
            date_str = datetime.now(TZ).strftime("%Y%m%d")

        dims = mp4_dimensions(entry.path)
        # 读不到宽高（半截/损坏文件）时退回 spec 原值，保留画质线索而不是丢掉
        label = quality_label(*dims) if dims else m.group("spec")

        target_dir = os.path.join(ROOT, author)
        target = os.path.join(target_dir, f"{date_str}-{title}_{label}.{ext}")

        if os.path.abspath(entry.path) == os.path.abspath(target):
            continue
        if os.path.exists(target):
            log(f"skip (exists): {target}")
            continue
        try:
            os.makedirs(target_dir, exist_ok=True)
            os.replace(entry.path, target)
            if OWNER_UID is not None and OWNER_GID is not None:
                # 主容器常以 root 下载，这里把属主改回普通用户，便于文件管理器里操作
                for p in (target_dir, target):
                    try:
                        os.chown(p, OWNER_UID, OWNER_GID)
                    except OSError:
                        pass
            log(f"{entry.name}  ->  {author}/{date_str}-{title}_{label}.{ext}  ({dims})")
            handled += 1
        except OSError as e:
            log(f"move failed for {entry.name}: {e}")
    return handled


def main():
    once = "--once" in sys.argv
    offset = int(TZ.utcoffset(None).total_seconds() // 3600)
    owner = "off" if OWNER_UID is None or OWNER_GID is None else f"{OWNER_UID}:{OWNER_GID}"
    log(f"started, watching {ROOT} (chown={owner}, tz=UTC{offset:+d})")
    while True:
        process_once()
        if once:
            return
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
