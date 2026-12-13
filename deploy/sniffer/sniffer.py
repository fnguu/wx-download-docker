#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
微信视频号「嗅探」——关注博主有新视频时自动下载

原理：下载器自带代理拦截层已经持有微信登录态，它对外暴露了两组接口
    GET  /api/channels/follow/list                     关注列表（来自微信）
    GET  /api/channels/contact/feed/list?username=...  某个博主的最新动态
    POST /api/v1/download_task/create                  建下载任务
所以嗅探不需要再碰微信客户端，也不用浏览器，只要定时比对「动态里有什么」和
「已经下过什么」。

工作流（每一轮）：
    1. 探测微信登录态是否可用
    2. 拉关注列表
    3. 逐个博主拉最新动态，筛出视频
    4. 与本地 state 比对，找出新出现的
    5. 对新视频建下载任务（下载器自己下载，organizer 负责归档）
    6. 记录 state，等待下一轮

首次见到某个博主时默认只记基线不下载（BACKFILL=false），
避免一上线就把历史视频全拉一遍。

环境变量：
    API_BASE          下载器 API，默认 http://127.0.0.1:2022
    STATE_FILE        state 路径，默认 /state/state.json
    POLL_SECONDS      轮询间隔，默认 900（15 分钟）
    BACKFILL          首次见到博主时是否补下历史，默认 false
    MAX_PER_RUN       单个博主每轮最多建几个任务，默认 5
    INCLUDE           只嗅探这些博主（昵称或 username，逗号分隔），默认全部
    EXCLUDE           跳过这些博主，默认无
    SEEN_TTL_DAYS     seen 记录保留天数，默认 60
    DRY_RUN           只打印不建任务，默认 false

命令行：
    python3 sniffer.py --once      只跑一轮
    python3 sniffer.py --init      只记基线，不下载（等同于 BACKFILL=false 跑一轮）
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
STATE_FILE = os.environ.get("STATE_FILE", "/state/state.json")
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "900"))
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "5"))
SEEN_TTL_DAYS = int(os.environ.get("SEEN_TTL_DAYS", "60"))
BACKFILL = os.environ.get("BACKFILL", "false").strip().lower() in ("1", "true", "yes", "on")
DRY_RUN = os.environ.get("DRY_RUN", "false").strip().lower() in ("1", "true", "yes", "on")
INCLUDE = [s.strip() for s in os.environ.get("INCLUDE", "").split(",") if s.strip()]
EXCLUDE = [s.strip() for s in os.environ.get("EXCLUDE", "").split(",") if s.strip()]

VIDEO_MEDIA_TYPE = 4      # 微信动态里 4=视频，9=图片/直播封面
STATE_VERSION = 1


def log(msg):
    ts = datetime.now(TZ).strftime("%m-%d %H:%M:%S")
    print(f"[sniffer {ts}] {msg}", flush=True)


def api(path, data=None, timeout=60):
    """调用下载器 API，返回解析后的 JSON；失败返回 {'_err': ...}。"""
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
    except Exception as e:
        return {"_err": str(e)}


# ---------- state ----------

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        if isinstance(st.get("accounts"), dict):
            return st
    except (OSError, ValueError):
        pass
    return {"version": STATE_VERSION, "accounts": {}}


def save_state(st):
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def prune_seen(st):
    cutoff = time.time() - SEEN_TTL_DAYS * 86400
    for rec in st["accounts"].values():
        seen = rec.get("seen") or {}
        rec["seen"] = {k: v for k, v in seen.items() if v >= cutoff}


# ---------- feed ----------

def pick_creators():
    r = api("/api/channels/follow/list")
    if r.get("_err"):
        log(f"拉关注列表失败: {r['_err']}")
        return []
    data = ((r.get("data") or {}).get("data") or {})
    lst = data.get("contactList") or []
    out = []
    for c in lst:
        uname = c.get("username") or ""
        nick = c.get("nickname") or uname
        if not uname:
            continue
        if INCLUDE and not any(k in (nick, uname) or k in nick for k in INCLUDE):
            continue
        if EXCLUDE and any(k in (nick, uname) or k in nick for k in EXCLUDE):
            continue
        out.append({"username": uname, "nickname": nick})
    return out


def fetch_feed(username):
    q = urllib.parse.quote(username, safe="")
    r = api(f"/api/channels/contact/feed/list?username={q}")
    if r.get("_err"):
        log(f"拉动态失败 {username[:24]}: {r['_err']}")
        return []
    objs = ((r.get("data") or {}).get("data") or {}).get("object") or []
    return objs


def as_video(obj):
    """把动态对象规整成建任务需要的信息；不是视频则返回 None。"""
    desc = obj.get("objectDesc") or {}
    media = desc.get("media") or []
    if not media:
        return None
    if desc.get("mediaType") != VIDEO_MEDIA_TYPE:
        return None
    m0 = media[0]
    url = m0.get("url")
    if not url:
        return None
    eid = str(obj.get("id") or "")
    if not eid:
        return None
    createtime = obj.get("createtime")
    try:
        createtime = int(createtime) if createtime else 0
    except (TypeError, ValueError):
        createtime = 0
    return {
        "external_id": eid,
        "title": (desc.get("description") or "").replace("\n", " ").strip(),
        "createtime": createtime,
        "duration": m0.get("videoPlayLen") or 0,
        "obj": obj,           # 原样回传给 create，服务端靠 objectDesc.media 建任务
    }


def create_task(video, creator):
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
    d = t.get("data") or {}
    return d.get("id"), None


# ---------- main loop ----------

def run_once(st, init_only=False):
    status = api("/api/channels/status")
    if not ((status.get("data") or {}).get("available")):
        log("微信登录态不可用（/api/channels/status 非 available），本轮跳过")
        return 0

    creators = pick_creators()
    if not creators:
        log("关注列表为空或全部被过滤")
        return 0

    created_total = 0
    for c in creators:
        uname, nick = c["username"], c["nickname"]
        rec = st["accounts"].setdefault(uname, {"nickname": nick, "seen": {}})
        rec["nickname"] = nick
        first_time = not rec.get("initialized")
        rec["initialized"] = True

        vids = [v for v in (as_video(o) for o in fetch_feed(uname)) if v]
        # 新的在前，建任务按时间正序更符合预期
        vids.sort(key=lambda v: v["createtime"])
        new = [v for v in vids if v["external_id"] not in rec["seen"]]

        if init_only or (first_time and not BACKFILL):
            for v in new:
                rec["seen"][v["external_id"]] = int(time.time())
            log(f"{nick}: 首次记录基线 {len(new)} 条（不下载）")
            continue

        if not new:
            log(f"{nick}: 无新视频（当前 {len(vids)} 条）")
            continue

        todo = new[:MAX_PER_RUN]
        log(f"{nick}: 发现 {len(new)} 条新视频，本轮处理 {len(todo)} 条")
        for v in todo:
            when = datetime.fromtimestamp(v["createtime"], TZ).strftime("%m-%d %H:%M") if v["createtime"] else "?"
            if DRY_RUN:
                log(f"  [dry-run] 将下载 {v['external_id']} {when} {v['title'][:30]}")
                rec["seen"][v["external_id"]] = int(time.time())
                continue
            task_id, err = create_task(v, c)
            if err:
                log(f"  ✗ {v['external_id']} {v['title'][:24]}: {err}")
                continue          # 不记 seen，下一轮重试
            log(f"  ✓ task={task_id} {when} {v['title'][:30]}")
            rec["seen"][v["external_id"]] = int(time.time())
            created_total += 1

        rec["last_sync"] = int(time.time())
        save_state(st)      # 每个博主处理完就落盘，避免中途挂掉丢进度

    return created_total


def main():
    once = "--once" in sys.argv
    init_only = "--init" in sys.argv
    st = load_state()
    log(f"启动  api={API} poll={POLL_SECONDS}s backfill={BACKFILL} "
        f"max_per_run={MAX_PER_RUN} dry_run={DRY_RUN} file={STATE_FILE}")
    while True:
        try:
            n = run_once(st, init_only=init_only)
            prune_seen(st)
            save_state(st)
            if n:
                log(f"本轮共建 {n} 个下载任务")
        except Exception as e:                        # noqa: BLE001
            log(f"本轮异常: {type(e).__name__}: {e}")
        if once or init_only:
            return
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
