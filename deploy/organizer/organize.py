#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
微信视频号下载文件整理器

监听 /downloads 根目录，把工具产出的
    {author}_{created_at}-{filename}_{spec}.mp4
整理成
    /downloads/{author}/{YYYYMMDD}-{filename}_{1080p}.mp4

- 日期来自文件名里的 10 位 unix 时间戳（本地时区）
- 分辨率直接解析 mp4 的 tkhd box，不依赖 ffmpeg
- 文件写入中（mtime 太新）会跳过，避免动到半截文件
"""
import os
import re
import struct
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))   # 固定 UTC+8，不依赖容器的 tzdata
ROOT = "/downloads"
OWNER_UID = 1000                     # 归档后文件属主 UID（与 PUID 保持一致）
OWNER_GID = 1000
SETTLE_SECONDS = 8          # mtime 超过这么久才认为是下载完成的
TRASH_TTL_HOURS = int(os.environ.get("TRASH_TTL_HOURS", "24"))  # .trash 保留时长，0=不清理
POLL_SECONDS = 10

# 只依赖文件名模板的形状，不假设 spec 长什么样：
#     {作者}_{时间戳}-{标题}_{任意码流标识}.{扩展名}
# 作者可含下划线，标题可含下划线/横线，spec 允许 xWT111 / xV0 / v2 / (1) 之类。
PATTERN = re.compile(
    r"^(?P<author>.+?)_(?P<ts>\d{10,13})-(?P<title>.+)_(?P<spec>[^_/\\]{1,20})\.(?P<ext>[A-Za-z0-9]{1,5})$"
)


def ts_seconds(raw):
    """时间是 10 位秒或 13 位毫秒，统一成秒。"""
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return 0
    return v // 1000 if v > 10 ** 11 else v


def log(msg):
    print(f"[organize] {msg}", flush=True)


def clean_component(name, fallback="未命名"):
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
            if box_size < 8:
                return None
            if box_type in (b"moov", b"trak", b"mdia"):
                found = walk(buf, i + 8, i + box_size)
                if found:
                    return found
            if box_type == b"tkhd":
                version = buf[i + 8]
                base = i + 8 + 4  # 跳过 version+flags 到 creation_time
                off = base + (32 if version == 1 else 20) + 16  # 到 width 字段前的固定长度
                # 更稳妥：宽高在 tkhd 末尾 8 字节
                w = struct.unpack(">I", buf[i + box_size - 8:i + box_size - 4])[0] >> 16
                h = struct.unpack(">I", buf[i + box_size - 4:i + box_size])[0] >> 16
                if w and h:
                    return w, h
                return None
            i += box_size
        return None

    return walk(data, 0, len(data))


def quality_label(width, height):
    short = min(width, height)
    for threshold in (2160, 1440, 1080, 720, 540, 480, 360):
        if short >= threshold:
            return f"{threshold}p"
    return f"{short}p"


def purge_trash():
    """清理 .trash 里超过保留期的条目：重复文件、手动挪走的旧文件。"""
    if TRASH_TTL_HOURS <= 0:
        return
    trash = os.path.join(ROOT, ".trash")
    cutoff = time.time() - TRASH_TTL_HOURS * 3600
    if not os.path.isdir(trash):
        return                      # 没有 .trash 目录属正常
    removed = freed = 0
    # 递归处理：.trash 里可能整目录挪进来（比如不再同步的博主）
    for root, dirs, files in os.walk(trash, topdown=False):
        for name in files:
            path = os.path.join(root, name)
            try:
                st = os.stat(path)
                if st.st_mtime > cutoff:
                    continue
                os.remove(path)
                removed += 1
                freed += st.st_size
            except OSError:
                continue
        if root != trash:
            try:
                os.rmdir(root)      # 空了就顺手删掉空目录
            except OSError:
                pass
    if removed:
        log(f"purged {removed} item(s) from .trash, freed {freed // 1048576} MB")


def main():
    log(f"started, watching {ROOT}")
    while True:
        purge_trash()
        try:
            entries = list(os.scandir(ROOT))
        except OSError as e:
            log(f"scan failed: {e}")
            time.sleep(POLL_SECONDS)
            continue

        now = time.time()
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                continue
            m = PATTERN.match(entry.name)
            if not m:
                continue
            try:
                if now - entry.stat().st_mtime < SETTLE_SECONDS:
                    continue
            except OSError:
                continue

            author = clean_component(m.group("author"))
            title = clean_component(m.group("title"))
            ext = m.group("ext").lower()
            try:
                # 日期+时间：同名直播回放靠秒级时间戳就能区分，不再依赖冲突后缀
                date_str = datetime.fromtimestamp(ts_seconds(m.group("ts")), CST) \
                    .strftime("%Y%m%d_%H%M%S")
            except (ValueError, OSError, OverflowError):
                date_str = datetime.now(CST).strftime("%Y%m%d_%H%M%S")

            dims = mp4_dimensions(entry.path)
            label = quality_label(*dims) if dims else m.group("spec")

            target_dir = os.path.join(ROOT, author)
            target = os.path.join(target_dir, f"{date_str}-{title}_{label}.{ext}")

            if os.path.abspath(entry.path) == os.path.abspath(target):
                continue
            if os.path.exists(target):
                # 同名且体积一致 → 是同一个文件（重复下载/复制），挪进 .trash，不加后缀
                try:
                    if os.path.getsize(target) == os.path.getsize(entry.path):
                        trash = os.path.join(ROOT, ".trash")
                        os.makedirs(trash, exist_ok=True)
                        os.replace(entry.path, os.path.join(trash, entry.name))
                        log(f"duplicate (same size) -> .trash/{entry.name}")
                        continue
                except OSError:
                    pass
                # 直播回放标题通常全都一样（如「欢迎来到我的直播间」），同日多条会撞名。
                # 用同一个时间戳补时分，仍冲突再加序号。
                base = f"{date_str}-{title}_{label}"
                target = os.path.join(target_dir, f"{base}.{ext}")
                seq = 2
                while os.path.exists(target):
                    target = os.path.join(target_dir, f"{base}-{seq}.{ext}")
                    seq += 1
            try:
                os.makedirs(target_dir, exist_ok=True)
                os.replace(entry.path, target)
                # 主容器以 root 下载，这里把属主改回 NAS 用户，便于在文件管理器里操作
                for p in (target_dir, target):
                    try:
                        os.chown(p, OWNER_UID, OWNER_GID)
                    except OSError:
                        pass
                log(f"{entry.name}  ->  {author}/{os.path.basename(target)}  ({dims})")
            except OSError as e:
                log(f"move failed for {entry.name}: {e}")

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
