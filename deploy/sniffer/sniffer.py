#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
微信视频号「嗅探」——关注博主有新视频、或你赞过/看过新视频时自动下载

数据来源全部复用下载器已持有的微信登录态，不需要浏览器：
    GET  /api/channels/status                       登录态是否可用
    GET  /api/channels/follow/list                  关注列表
    GET  /api/channels/contact/feed/list?username=  某个博主的最新动态
    GET  /api/channels/interactioned/list?flag=7    互动（赞过）列表
    GET  /api/channels/play/history                 播放历史
    POST /api/v1/download_task/create               建下载任务

配置由 WebUI 写入 /state/config.json，每轮重读，改完无需重启：
    {
      "settings": {"poll_seconds": 900, "max_per_run": 5, "backfill": false},
      "accounts": {"<username>": {"enabled": true, "nickname": "..."}},
      "liked":    {"enabled": false, "flag": 7},
      "history":  {"enabled": false}
    }

命令行：
    python3 sniffer.py --once     只跑一轮
    python3 sniffer.py --init     只记基线，不下载
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=int(os.environ.get("TZ_OFFSET_HOURS", "8"))))
API = os.environ.get("API_BASE", "http://127.0.0.1:2022").rstrip("/")
STATE_DIR = os.environ.get("STATE_DIR", "/state")
CONFIG_FILE = os.path.join(STATE_DIR, "config.json")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
TRIGGER_FILE = os.path.join(STATE_DIR, "trigger")
DOWNLOADS_DIR = os.environ.get("DOWNLOADS_DIR", "/downloads")

# 环境变量作为兜底默认值（没有 WebUI 时也能用）
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "900"))
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "5"))
BACKFILL = os.environ.get("BACKFILL", "false").strip().lower() in ("1", "true", "yes", "on")
DRY_RUN = os.environ.get("DRY_RUN", "false").strip().lower() in ("1", "true", "yes", "on")
SEEN_TTL_DAYS = int(os.environ.get("SEEN_TTL_DAYS", "60"))

VIDEO_MEDIA_TYPE = 4      # 微信动态里 4=视频，9=图片/直播封面
STATE_VERSION = 2


def log(msg):
    print(f"[sniffer {datetime.now(TZ).strftime('%m-%d %H:%M:%S')}] {msg}", flush=True)


def api(path, data=None, timeout=90):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(
        API + path, data=body,
        headers={"Content-Type": "application/json"},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as f:
            return json.loads(f.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        return {"_err": f"HTTP {e.code}"}
    except Exception as e:                                  # noqa: BLE001
        return {"_err": str(e)}


# ---------- 读写 ----------

def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else default
    except (OSError, ValueError):
        return default


def atomic_write(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def norm_accounts(accs, default_replay=False):
    """账号配置统一成 {video, replay, days}；兼容旧的 {enabled}。"""
    out = {}
    for u, rec in (accs or {}).items():
        rec = dict(rec or {})
        if "video" not in rec:
            rec["video"] = bool(rec.pop("enabled", True))
        try:
            days = max(0, int(rec.get("days") or 0))
        except (TypeError, ValueError):
            days = 0
        out[u] = {
            "video": bool(rec.get("video", True)),
            "replay": bool(rec.get("replay", default_replay)),
            "days": days,
            "nickname": rec.get("nickname") or u,
        }
    return out


def load_config():
    cfg = load_json(CONFIG_FILE, {})
    settings = cfg.get("settings") or {}
    return {
        "poll_seconds": int(settings.get("poll_seconds") or POLL_SECONDS),
        "max_per_run": int(settings.get("max_per_run") or MAX_PER_RUN),
        "backfill": bool(settings["backfill"]) if "backfill" in settings else BACKFILL,
        "accounts": norm_accounts(cfg.get("accounts") or {},
                                  bool((cfg.get("replay") or {}).get("enabled"))),
        "liked": cfg.get("liked") or {"enabled": False, "flag": 7},
        "history": cfg.get("history") or {"enabled": False},
        "replay": cfg.get("replay") or {"enabled": False},
        "replay_max_per_run": int(settings.get("replay_max_per_run") or 1),
        # 发布时间窗（天）：0 = 不限。只影响"要不要下"，不影响基线记录
        "video_days": int(settings.get("video_days") or 0),
        "replay_days": int(settings.get("replay_days") or 0),
        "redownload_missing": bool(settings.get("redownload_missing") or False),
    }


def load_state():
    st = load_json(STATE_FILE, {})
    if not isinstance(st.get("accounts"), dict):
        st = {"version": STATE_VERSION, "accounts": {}}
    st.setdefault("version", STATE_VERSION)
    for k in ("liked", "history", "replay"):
        st.setdefault(k, {"seen": {}, "initialized": False})
        st[k].setdefault("seen", {})
    return st


def prune(st):
    cutoff = time.time() - SEEN_TTL_DAYS * 86400
    for rec in st["accounts"].values():
        rec["seen"] = {k: v for k, v in (rec.get("seen") or {}).items() if v >= cutoff}
    for k in ("liked", "history", "replay"):
        st[k]["seen"] = {kk: v for kk, v in (st[k].get("seen") or {}).items() if v >= cutoff}


# ---------- 解析 ----------

def unwrap_objects(resp):
    """不同接口把数组放在 object 或 objects 里，统一取出来。"""
    d = ((resp.get("data") or {}).get("data") or {})
    for key in ("object", "objects"):
        v = d.get(key)
        if isinstance(v, list):
            return v
    return []


def as_video(obj):
    desc = obj.get("objectDesc") or {}
    media = desc.get("media") or []
    if not media:
        return None
    if desc.get("mediaType") != VIDEO_MEDIA_TYPE:
        return None
    m0 = media[0]
    if not m0.get("url"):
        return None
    eid = str(obj.get("id") or "")
    if not eid:
        return None
    try:
        ct = int(obj.get("createtime") or 0)
    except (TypeError, ValueError):
        ct = 0
    return {
        "external_id": eid,
        "title": (desc.get("description") or "").replace("\n", " ").strip(),
        "createtime": ct,
        "author": obj.get("nickname") or "",
        "obj": obj,                            # 原样回传，服务端依赖 objectDesc.media
    }


def delete_tasks_for(external_id):
    """删掉该内容已有的下载任务，让「重新下载缺失」能绕过服务端的重复拦截。"""
    r = api("/api/v1/download_task/list?page=1&page_size=500", timeout=60)
    if r.get("_err"):
        return 0
    cid = f"wxchannels:{external_id}"
    ids = [t["id"] for t in ((r.get("data") or {}).get("list") or [])
           if t.get("content_id") == cid]
    if not ids:
        return 0
    api("/api/v1/download_task/delete", {"task_ids": ids, "delete_files": False}, timeout=60)
    return len(ids)


def create_task(video, force=False):
    if force:
        n = delete_tasks_for(video["external_id"])
        if n:
            log(f"  清理旧任务 {n} 个（重新下载缺失）")
    payload = {"objects": [{
        "platform": "wxchannels",
        "content": video["obj"],
        "config": {},
        "build_from_fetch": True,
    }]}
    r = api("/api/v1/download_task/create", payload, timeout=180)
    if r.get("_err"):
        return None, r["_err"]
    tasks = ((r.get("data") or {}).get("tasks") or [])
    if not tasks:
        return None, "无返回任务"
    t = tasks[0]
    if t.get("code") != 0:
        return None, t.get("msg") or "建任务失败"
    return (t.get("data") or {}).get("id"), None


# ---------- 三类来源 ----------

def handle_source(videos, seen, skipped, first_time, max_days, max_per_run,
                  label, init_only=False, force_ids=None):
    """比对「已下载(seen)」「基线跳过(skipped)」，决定下哪些。返回 (新建数, 候选数)。

    max_days == 0 ：只同步新内容。首次见到的整批记为 skipped，之后只挑没见过的。
    max_days >  0 ：最近 N 天内的都纳入候选，**包括当初被基线跳过的**——
                    否则把 0 改成 3 什么也不会发生。已下载过的仍不重复下。
    """
    force_ids = force_ids or set()
    # 已下载过的默认不再碰；只有当「重下缺失」打开且文件确实不在时才回收
    not_downloaded = [v for v in videos
                      if v["external_id"] not in seen or v["external_id"] in force_ids]
    not_downloaded.sort(key=lambda v: v["createtime"])

    forced = [v for v in not_downloaded if v["external_id"] in force_ids]
    rest = [v for v in not_downloaded if v["external_id"] not in force_ids]
    if max_days > 0:
        # 重下缺失同样受天数窗口约束：窗口外的旧内容即使文件没了也不补，
        # 否则「5 天」形同虚设（历史回放会被一路拉回来）
        cutoff_f = int(time.time()) - max_days * 86400
        kept = [v for v in forced if (v["createtime"] or 0) >= cutoff_f]
        if len(kept) != len(forced):
            log(f"{label}: {len(forced) - len(kept)} 条缺失文件超出 {max_days} 天，不补下")
        forced = kept

    if init_only:
        for v in not_downloaded:
            skipped[v["external_id"]] = int(time.time())
        log(f"{label}: 只记基线 {len(not_downloaded)} 条（不下载）")
        return 0, len(not_downloaded)

    if max_days > 0:
        cutoff = int(time.time()) - max_days * 86400
        eligible = forced + [v for v in rest if (v["createtime"] or 0) >= cutoff]
        outside = len(rest) - (len(eligible) - len(forced))
        if outside:
            log(f"{label}: 跳过 {outside} 条超出 {max_days} 天")
        if not eligible:
            log(f"{label}: 最近 {max_days} 天内没有待下载内容（列表 {len(videos)} 条，"
                f"已下载 {len(seen)} 条）")
            return 0, 0
    else:
        if first_time:
            for v in rest:
                skipped[v["external_id"]] = int(time.time())
            log(f"{label}: 首次记录基线 {len(rest)} 条（只同步之后的新内容）")
            eligible = forced
            if not eligible:
                return 0, 0
        else:
            eligible = forced + [v for v in rest if v["external_id"] not in skipped]
        if not eligible:
            log(f"{label}: 无新视频（当前 {len(videos)} 条）")
            return 0, 0

    todo = eligible[:max_per_run]
    log(f"{label}: {len(eligible)} 条待下载，本轮处理 {len(todo)} 条")
    created = 0
    for v in todo:
        when = datetime.fromtimestamp(v["createtime"], TZ).strftime("%m-%d %H:%M") if v["createtime"] else "?"
        who = f"[{v['author']}] " if v["author"] else ""
        if DRY_RUN:
            log(f"  [dry-run] {who}{v['external_id']} {when} {v['title'][:30]}")
            seen[v["external_id"]] = int(time.time())
            continue
        task_id, err = create_task(v, force=v["external_id"] in force_ids)
        if err:
            log(f"  ✗ {who}{v['external_id']} {v['title'][:24]}: {err}")
            continue                     # 不记 seen，下一轮重试
        log(f"  ✓ task={task_id} {who}{when} {v['title'][:30]}")
        seen[v["external_id"]] = int(time.time())
        force_ids.discard(v["external_id"])
        created += 1
    return created, len(eligible)


def stem_of(v):
    """视频的「日期_时间」前缀，与归档器新命名保持一致。"""
    if not v.get("createtime"):
        return ""
    return datetime.fromtimestamp(v["createtime"], TZ).strftime("%Y%m%d_%H%M%S")


def date_of(v):
    if not v.get("createtime"):
        return ""
    return datetime.fromtimestamp(v["createtime"], TZ).strftime("%Y%m%d")


def title_key(v):
    """用于匹配旧命名（YYYYMMDD-标题_画质.mp4）的标题片段。"""
    t = (v.get("title") or "").replace("\n", " ").strip()
    for ch in '/\\:*?"<>|':
        t = t.replace(ch, "_")
    t = " ".join(t.split())
    return t[:10]


def existing_files():
    """下载目录下所有已归档文件名（两层：博主/文件）。失败返回 None。"""
    names = []
    try:
        for entry in os.scandir(DOWNLOADS_DIR):
            if not entry.is_dir(follow_symlinks=False) or entry.name.startswith("."):
                continue
            for f in os.scandir(entry.path):
                if f.is_file():
                    names.append(f.name)
    except OSError as e:
        log(f"扫描下载目录失败（重下缺失功能不可用）: {e}")
        return None
    return names


def file_present(v, names):
    """该视频对应的文件是否还在。

    同时兼容新旧命名：
        新  20261213_213536-标题_720p.mp4
        旧  20261213-标题_720p.mp4
    旧命名只到日，单独按日匹配会误判，所以再叠一层标题片段。
    """
    st = stem_of(v)
    if st and any(n.startswith(st + "-") for n in names):
        return True
    d = date_of(v)
    key = title_key(v)
    if d and key:
        return any(n.startswith(d + "-") and key in n for n in names)
    return False


def downloaded_ids():
    """从下载器任务列表反推「真正下载过」的 external_id 集合。"""
    r = api("/api/v1/download_task/list?page=1&page_size=500", timeout=60)
    if r.get("_err"):
        return None
    ids = set()
    for t in ((r.get("data") or {}).get("list") or []):
        cid = str(t.get("content_id") or "")
        if ":" in cid:
            ids.add(cid.split(":", 1)[1])
    return ids


def reconcile_seen(st):
    """把 state 里的 seen 校正成「确实有下载任务」的那部分，其余降级为 skipped。

    早期版本把基线整体写进 seen，导致改 days 后无从区分「下过」和「只是见过」。
    """
    done = downloaded_ids()
    if done is None:
        return
    moved = 0
    for rec in st["accounts"].values():
        for key, skip_key in (("seen", "skipped"), ("replay_seen", "replay_skipped")):
            seen = rec.get(key) or {}
            skipped = rec.setdefault(skip_key, {})
            for eid in [e for e in seen if e not in done]:
                skipped[eid] = seen.pop(eid)
                moved += 1
    for k in ("liked", "history"):
        seen = st[k].get("seen") or {}
        skipped = st[k].setdefault("skipped", {})
        for eid in [e for e in seen if e not in done]:
            skipped[eid] = seen.pop(eid)
            moved += 1
    if moved:
        log(f"state 校正：{moved} 条「只见过未下载」的记录改为可回补")


def run_once(st, init_only=False):
    cfg = load_config()
    status = api("/api/channels/status", timeout=20)
    if not ((status.get("data") or {}).get("available")):
        log("微信登录态不可用，本轮跳过")
        st["last_run"] = {"at": int(time.time()), "summary": "微信登录态不可用"}
        return 0

    if not st.get("reconciled"):
        reconcile_seen(st)
        st["reconciled"] = True

    created = 0
    notes = []
    names = existing_files() if cfg.get("redownload_missing") else None
    if cfg.get("redownload_missing") and names is None:
        log("下载目录不可读，本轮不做缺失检测")

    def missing_ids(videos, seen):
        """已标记下载但磁盘上找不到对应文件的 id。"""
        if names is None:
            return set()
        miss = {v["external_id"] for v in videos
                if v["external_id"] in seen and not file_present(v, names)}
        if miss:
            log(f"  检测到 {len(miss)} 条已下载但文件缺失，将重新下载")
        return miss

    for k in ("liked", "history", "replay"):      # 本轮计数归零，避免残留上一轮
        st[k]["last_count"] = 0

    # 1) 关注博主（逐人决定：视频 / 回放 / 天数）
    follow = api("/api/channels/follow/list", timeout=60)
    contacts = ((follow.get("data") or {}).get("data") or {}).get("contactList") or []
    accounts = cfg["accounts"] or {}
    for c in contacts:
        uname = c.get("username")
        if not uname:
            continue
        nick = c.get("nickname") or uname
        # 没有配置条目的博主默认不同步（新增关注需要在控制台手动打开）
        rec_cfg = accounts.get(uname) or {"video": False, "replay": False, "days": 0}
        if not (rec_cfg["video"] or rec_cfg["replay"]):
            continue
        days = rec_cfg["days"]
        rec = st["accounts"].setdefault(uname, {"nickname": nick, "seen": {},
                                                "replay_seen": {}, "skipped": {},
                                                "replay_skipped": {}})
        rec.setdefault("seen", {})
        rec.setdefault("replay_seen", {})
        rec.setdefault("skipped", {})
        rec.setdefault("replay_skipped", {})
        rec["nickname"] = nick
        first_video = not rec.get("initialized")
        rec["initialized"] = True
        first_replay = not rec.get("replay_initialized")
        rec["replay_initialized"] = True
        q = urllib.parse.quote(uname, safe="")

        # 1a) 普通视频
        if rec_cfg["video"]:
            vids = [v for v in (as_video(o) for o in unwrap_objects(
                api(f"/api/channels/contact/feed/list?username={q}"))) if v]
            n, found = handle_source(vids, rec["seen"], rec["skipped"], first_video,
                                     days, cfg["max_per_run"], nick, init_only,
                                     missing_ids(vids, rec["seen"]))
            created += n
            if found:
                notes.append(f"{nick}+{found}")

        # 1b) 直播回放（独立 seen 与独立上限，体积大）
        if rec_cfg["replay"]:
            rv = [v for v in (as_video(o) for o in unwrap_objects(
                api(f"/api/channels/live/replay/list?username={q}"))) if v]
            n2, found2 = handle_source(rv, rec["replay_seen"], rec["replay_skipped"],
                                       first_replay, days, cfg["replay_max_per_run"],
                                       f"{nick}·回放", init_only,
                                       missing_ids(rv, rec["replay_seen"]))
            st["replay"]["last_count"] = st["replay"].get("last_count", 0) + len(rv)
            st["replay"]["last_sync"] = int(time.time())
            created += n2
            if found2:
                notes.append(f"{nick}回放+{found2}")

        rec["last_sync"] = int(time.time())
        atomic_write(STATE_FILE, st)      # 逐个落盘，避免中途挂掉丢进度

    # 2) 赞过
    lk = cfg["liked"]
    if lk.get("enabled"):
        key = str(lk.get("flag", 7))
        vids = [v for v in (as_video(o) for o in unwrap_objects(
            api(f"/api/channels/interactioned/list?flag={key}"))) if v]
        n, found = handle_source(vids, st["liked"]["seen"],
                                 st["liked"].setdefault("skipped", {}),
                                 not st["liked"].get("initialized"),
                                 cfg["video_days"], cfg["max_per_run"], "赞过", init_only,
                                 missing_ids(vids, st["liked"]["seen"]))
        st["liked"]["initialized"] = True
        st["liked"]["last_sync"] = int(time.time())
        st["liked"]["last_count"] = len(vids)
        created += n
        if found:
            notes.append(f"赞过+{found}")
        atomic_write(STATE_FILE, st)

    # 3) 播放历史
    if cfg["history"].get("enabled"):
        vids = [v for v in (as_video(o) for o in unwrap_objects(
            api("/api/channels/play/history"))) if v]
        n, found = handle_source(vids, st["history"]["seen"],
                                 st["history"].setdefault("skipped", {}),
                                 not st["history"].get("initialized"),
                                 cfg["video_days"], cfg["max_per_run"], "看过", init_only,
                                 missing_ids(vids, st["history"]["seen"]))
        st["history"]["initialized"] = True
        st["history"]["last_sync"] = int(time.time())
        st["history"]["last_count"] = len(vids)
        created += n
        if found:
            notes.append(f"看过+{found}")
        atomic_write(STATE_FILE, st)

    summary = ("新建 " + str(created) + " 个任务" + ("（" + "、".join(notes) + "）" if notes else "")) \
        if created else ("发现更新：" + "、".join(notes) if notes else "无更新")
    st["last_run"] = {"at": int(time.time()), "summary": summary, "created": created}
    return created


def wait_next(seconds):
    """分段睡眠，期间检测 WebUI 写的 trigger 文件，可立即唤醒。"""
    deadline = time.time() + seconds
    try:
        mark = os.path.getmtime(TRIGGER_FILE)
    except OSError:
        mark = 0.0
    while time.time() < deadline:
        time.sleep(min(20, max(1, deadline - time.time())))
        try:
            if os.path.getmtime(TRIGGER_FILE) > mark:
                log("收到手动触发，立即执行")
                return
        except OSError:
            pass


def main():
    once = "--once" in sys.argv
    init_only = "--init" in sys.argv
    st = load_state()
    log(f"启动 api={API} state={STATE_DIR} dry_run={DRY_RUN}")
    while True:
        cfg = load_config()
        try:
            created = run_once(st, init_only=init_only)
            prune(st)
            st.setdefault("version", STATE_VERSION)
            atomic_write(STATE_FILE, st)
            log(f"本轮完成，新建 {created} 个任务")
        except Exception as e:                              # noqa: BLE001
            log(f"本轮异常 {type(e).__name__}: {e}")
            st["last_run"] = {"at": int(time.time()), "summary": f"异常：{e}"}
            atomic_write(STATE_FILE, st)
        if once or init_only:
            return
        wait_next(cfg["poll_seconds"])


if __name__ == "__main__":
    main()
