#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
视频号嗅探 WebUI —— 逐博主开关「视频 / 回放」，并设定回补天数

零依赖（只用标准库），监听 3001，宿主机端口由 compose 的 WEBUI_PORT 决定。

每个主播一行，右侧三个控件：
    视频   是否同步该博主的普通视频
    回放   是否同步该博主的直播回放
    天数   0 = 只同步新内容；N > 0 = 顺带把最近 N 天内的也下下来，之后继续同步新的

接口：
    GET  /                  页面
    GET  /api/overview      关注列表 + 配置 + 运行摘要
    POST /api/save          保存配置
    POST /api/reload        重新读取关注列表并合并
    POST /api/scan          立即触发一轮扫描（写 trigger 文件）
    POST /api/remove        {"username": ...} 把已取关的博主从配置里删掉
    GET  /api/health        探活

与嗅探器共享 /state 目录：
    /state/config.json   本页面写入
    /state/state.json    嗅探器写入（已同步进度）
    /state/trigger       手动触发标记

注意：`/api/channels/follow/list` 依赖容器内微信已把视频号页面打开过（注入器挂上）。
未挂上时该接口报 400 "please initialize the client socket connection first"，
此时本页回退到 `/api/account/list`（本地库里有过记录的博主）来渲染，
避免把所有人误标成「已取关」。
"""
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TZ = timezone(timedelta(hours=int(os.environ.get("TZ_OFFSET_HOURS", "8"))))
API = os.environ.get("API_BASE", "http://127.0.0.1:2022").rstrip("/")
STATE_DIR = os.environ.get("STATE_DIR", "/state")
CONFIG_FILE = os.path.join(STATE_DIR, "config.json")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
TRIGGER_FILE = os.path.join(STATE_DIR, "trigger")
PORT = int(os.environ.get("WEBUI_PORT", "3001"))

DEFAULT_CONFIG = {
    "version": 2,
    "settings": {"poll_seconds": 900, "max_per_run": 5, "replay_max_per_run": 1,
                 "video_days": 0, "replay_days": 0, "backfill": False,
                 "redownload_missing": False},
    "accounts": {},                       # username -> {video, replay, days, nickname}
    "liked": {"enabled": False, "flag": 7},
    "history": {"enabled": False},
    "replay": {"enabled": False},         # 仅作为新博主的默认回放开关
}


def log(msg):
    print(f"[webui {datetime.now(TZ).strftime('%m-%d %H:%M:%S')}] {msg}", flush=True)


def api_get(path, timeout=45):
    try:
        with urllib.request.urlopen(API + path, timeout=timeout) as f:
            return json.loads(f.read().decode("utf-8", "ignore"))
    except Exception as e:                                  # noqa: BLE001
        return {"_err": str(e)}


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


def norm_account(rec, default_replay=False):
    """把旧格式 {enabled} 迁移成 {video, replay, days}。"""
    rec = dict(rec or {})
    if "video" not in rec:
        rec["video"] = bool(rec.pop("enabled", True))
    rec["video"] = bool(rec.get("video", True))
    rec["replay"] = bool(rec.get("replay", default_replay))
    try:
        rec["days"] = max(0, int(rec.get("days") or 0))
    except (TypeError, ValueError):
        rec["days"] = 0
    rec.pop("enabled", None)
    return rec


def load_config():
    cfg = load_json(CONFIG_FILE, {})
    out = json.loads(json.dumps(DEFAULT_CONFIG))
    if isinstance(cfg, dict):
        out["settings"].update(cfg.get("settings") or {})
        for k in ("liked", "history", "replay"):
            if isinstance(cfg.get(k), dict):
                out[k].update(cfg[k])
        dflt_replay = bool(out["replay"].get("enabled"))
        for u, rec in (cfg.get("accounts") or {}).items():
            out["accounts"][u] = norm_account(rec, dflt_replay)
    return out


def fetch_follow():
    """实时关注列表。失败返回 (None, 原因)。"""
    r = api_get("/api/channels/follow/list", timeout=60)
    if r.get("_err"):
        return None, r["_err"]
    if r.get("code") not in (0, None):
        return None, r.get("msg") or f"code={r.get('code')}"
    data = ((r.get("data") or {}).get("data") or {})
    lst = data.get("contactList") or []
    if not lst:
        return None, "关注列表为空"
    out = []
    for c in lst:
        u = c.get("username")
        if not u:
            continue
        auth = (c.get("authInfo") or {})
        out.append({
            "username": u,
            "nickname": c.get("nickname") or u,
            "avatar": c.get("headUrl") or "",
            "signature": c.get("signature") or "",
            "profession": auth.get("authProfession") or "",
        })
    return out, None


def fetch_known_accounts():
    """回退：从下载器本地库拿已知博主（带头像），用于关注列表不可用时渲染。"""
    r = api_get("/api/account/list", timeout=40)
    if r.get("_err"):
        return []
    lst = ((r.get("data") or {}).get("list") or [])
    out = []
    for a in lst:
        u = a.get("external_id") or ""
        if not u:
            continue
        out.append({
            "username": u,
            "nickname": a.get("nickname") or u,
            "avatar": a.get("avatar_url") or "",
            "signature": a.get("signature") or "",
            "profession": "",
            "stale": True,          # 来自本地缓存，不是实时关注列表
        })
    return out


def merge_accounts(cfg, rows):
    added = 0
    dflt_replay = bool(cfg["replay"].get("enabled"))
    for f in rows:
        u = f["username"]
        if u not in cfg["accounts"]:
            # 新增关注一律默认关闭，避免刚关注就被整库拉一遍
            cfg["accounts"][u] = norm_account({"video": False, "replay": False}, False)
            added += 1
        cfg["accounts"][u]["nickname"] = f["nickname"]
    return added


def overview():
    cfg = load_config()
    st = load_json(STATE_FILE, {})
    follow, err = fetch_follow()
    stale = False
    if err:
        follow = fetch_known_accounts()
        stale = bool(follow)

    rows = []
    known = set()
    for f in follow:
        u = f["username"]
        known.add(u)
        rec = cfg["accounts"].get(u) or norm_account({"video": False, "replay": False}, False)
        acc_state = ((st.get("accounts") or {}).get(u) or {})
        rows.append({
            "username": u,
            "nickname": f["nickname"],
            "avatar": f.get("avatar") or "",
            "signature": f.get("signature") or "",
            "profession": f.get("profession") or "",
            "video": rec["video"],
            "replay": rec["replay"],
            "days": rec["days"],
            "seen_count": len(acc_state.get("seen") or {}),
            "last_sync": acc_state.get("last_sync"),
            "stale": bool(f.get("stale")),
        })
    # 只有在「成功拿到实时关注列表」时，才能判定某人已取关
    if not err:
        for u, rec in cfg["accounts"].items():
            if u in known:
                continue
            acc_state = ((st.get("accounts") or {}).get(u) or {})
            st_nick = ((st.get("accounts") or {}).get(u) or {}).get("nickname")
            rows.append({
                "username": u,
                "nickname": rec.get("nickname") or st_nick or (u[:10] + "…" + u[-6:]),
                "avatar": "",
                "signature": "", "profession": "",
                "video": rec["video"], "replay": rec["replay"], "days": rec["days"],
                "seen_count": len(acc_state.get("seen") or {}),
                "last_sync": acc_state.get("last_sync"),
                "unfollowed": True, "stale": False,
            })

    liked_v = ((st.get("liked") or {}).get("seen") or {})
    hist_v = ((st.get("history") or {}).get("seen") or {})
    status = api_get("/api/channels/status", timeout=15)
    available = bool((status.get("data") or {}).get("available"))

    return {
        "ok": True,
        "wechat_available": available,
        "follow_error": err,
        "stale_list": stale,
        "follow": rows,
        "liked": {"enabled": cfg["liked"]["enabled"], "flag": cfg["liked"]["flag"],
                  "seen_count": len(liked_v),
                  "last_sync": (st.get("liked") or {}).get("last_sync"),
                  "last_count": (st.get("liked") or {}).get("last_count")},
        "history": {"enabled": cfg["history"]["enabled"], "seen_count": len(hist_v),
                    "last_sync": (st.get("history") or {}).get("last_sync"),
                    "last_count": (st.get("history") or {}).get("last_count")},
        "settings": cfg["settings"],
        "run": st.get("last_run") or {},
        "now": int(time.time()),
    }


def save(payload):
    cfg = load_config()
    for u, rec in (payload.get("accounts") or {}).items():
        cur = cfg["accounts"].get(u) or norm_account({}, bool(cfg["replay"].get("enabled")))
        if "video" in rec:
            cur["video"] = bool(rec["video"])
        if "replay" in rec:
            cur["replay"] = bool(rec["replay"])
        if "days" in rec:
            try:
                cur["days"] = max(0, min(3650, int(rec["days"])))
            except (TypeError, ValueError):
                pass
        cfg["accounts"][u] = cur
    if "liked_enabled" in payload:
        cfg["liked"]["enabled"] = bool(payload["liked_enabled"])
    if "liked_flag" in payload:
        try:
            cfg["liked"]["flag"] = max(0, int(payload["liked_flag"]))
        except (TypeError, ValueError):
            pass
    if "history_enabled" in payload:
        cfg["history"]["enabled"] = bool(payload["history_enabled"])
    s = payload.get("settings") or {}
    if "redownload_missing" in s:
        cfg["settings"]["redownload_missing"] = bool(s["redownload_missing"])
    for k, lo, hi in (("poll_seconds", 120, 86400), ("max_per_run", 1, 50),
                      ("replay_max_per_run", 1, 20)):
        if k in s:
            try:
                cfg["settings"][k] = max(lo, min(hi, int(s[k])))
            except (TypeError, ValueError):
                pass
    cfg["version"] = 2
    atomic_write(CONFIG_FILE, cfg)
    return {"ok": True}


def reload_follow():
    cfg = load_config()
    rows, err = fetch_follow()
    if err:
        rows = fetch_known_accounts()
        if not rows:
            return {"ok": False, "error": err}
        added = merge_accounts(cfg, rows)
        atomic_write(CONFIG_FILE, cfg)
        return {"ok": True, "added": added, "total": len(rows), "stale": True, "error": err}
    added = merge_accounts(cfg, rows)
    atomic_write(CONFIG_FILE, cfg)
    return {"ok": True, "added": added, "total": len(rows)}


def remove_account(payload):
    """把某个博主从配置里删掉（已取关的清理用）。state 保留，日后重新关注不会重复下载。"""
    u = (payload or {}).get("username")
    if not u:
        return {"ok": False, "error": "username required"}
    cfg = load_config()
    if u not in cfg["accounts"]:
        return {"ok": False, "error": "not in config"}
    cfg["accounts"].pop(u, None)
    atomic_write(CONFIG_FILE, cfg)
    return {"ok": True, "removed": u}


def trigger_scan():
    atomic_write(TRIGGER_FILE, {"ts": int(time.time())})
    return {"ok": True}


PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>视频号嗅探 · 控制台</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--fg:#1a1d21;--muted:#6b7280;--line:#e4e7ec;
  --accent:#2563eb;--ok:#16a34a;--warn:#d97706;--bad:#dc2626;}
@media (prefers-color-scheme:dark){
  :root{--bg:#0f1216;--card:#161b22;--fg:#e6edf3;--muted:#8b949e;--line:#232b36;
        --accent:#3b82f6;--ok:#22c55e;--warn:#f59e0b;--bad:#ef4444;}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
  font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:980px;margin:0 auto;padding:22px 16px 64px}
header{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:14px}
h1{font-size:19px;margin:0;font-weight:650}
.badge{font-size:12px;padding:2px 9px;border-radius:999px;border:1px solid var(--line);
  color:var(--muted);background:var(--card)}
.badge.on{color:var(--ok);border-color:color-mix(in srgb,var(--ok) 40%,transparent)}
.badge.off{color:var(--bad);border-color:color-mix(in srgb,var(--bad) 40%,transparent)}
.banner{border:1px solid color-mix(in srgb,var(--warn) 45%,transparent);
  background:color-mix(in srgb,var(--warn) 10%,var(--card));
  color:var(--fg);border-radius:12px;padding:10px 14px;margin-bottom:14px;font-size:13px}
.banner b{color:var(--warn)}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;
  padding:16px 18px;margin-bottom:14px}
.card>h2{font-size:13px;margin:0 0 12px;color:var(--muted);font-weight:600;
  text-transform:uppercase;letter-spacing:.6px}
.row{display:flex;align-items:center;gap:12px;padding:10px 0;border-bottom:1px solid var(--line)}
.row:last-child{border-bottom:0}
.avatar{width:38px;height:38px;border-radius:50%;object-fit:cover;background:var(--line);flex:none}
.who{flex:1;min-width:0}
.who b{display:block;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.who span{display:block;font-size:12px;color:var(--muted);white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis}
.ctl{display:flex;align-items:flex-start;gap:12px;flex:none}
.tog{display:flex;flex-direction:column;align-items:center;gap:4px;
  font-size:11px;color:var(--muted);line-height:1}
.days{width:58px;text-align:center;padding:5px 4px;border-radius:7px;
  border:1px solid var(--line);background:var(--bg);color:var(--fg);font:inherit;font-size:13px}
.meta{font-size:11px;color:var(--muted);text-align:right;flex:none;line-height:1.45;min-width:74px}
.switch{position:relative;display:block;width:40px;height:22px;flex:none;cursor:pointer}
.switch input{opacity:0;width:0;height:0;position:absolute}
.sl{position:absolute;inset:0;background:var(--line);border-radius:999px;transition:.18s}
.sl:before{content:"";position:absolute;width:16px;height:16px;left:3px;top:3px;
  background:#fff;border-radius:50%;transition:.18s}
input:checked+.sl{background:var(--accent)}
input:checked+.sl:before{transform:translateX(18px)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}
label.f{display:block;font-size:12px;color:var(--muted);margin-bottom:4px}
input[type=number].big{width:100%;padding:7px 9px;border-radius:8px;border:1px solid var(--line);
  background:var(--bg);color:var(--fg);font:inherit}
.btns{display:flex;gap:9px;flex-wrap:wrap;margin-top:10px}
button{padding:8px 14px;border-radius:9px;border:1px solid var(--line);background:var(--card);
  color:var(--fg);font:inherit;cursor:pointer;transition:.15s}
button:hover{border-color:var(--accent);color:var(--accent)}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button.primary:hover{filter:brightness(1.08);color:#fff}
.hint{font-size:12px;color:var(--muted);margin-top:8px;line-height:1.55}
.toast{position:fixed;left:50%;bottom:26px;transform:translateX(-50%) translateY(20px);
  background:var(--fg);color:var(--bg);padding:9px 16px;border-radius:10px;font-size:13px;
  opacity:0;pointer-events:none;transition:.22s;z-index:9}
.toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
.empty{color:var(--muted);font-size:13px;padding:10px 0}
.del{font-size:11px;padding:4px 9px;border-radius:7px;border:1px solid var(--line);
  background:var(--card);color:var(--muted);cursor:pointer;flex:none}
.del:hover{border-color:var(--bad);color:var(--bad)}
@media(max-width:600px){.ctl{gap:8px}.meta{display:none}.days{width:48px}}
</style></head><body><div class="wrap">
<header>
  <h1>视频号嗅探控制台</h1>
  <span id="b-wx" class="badge">微信…</span>
  <span id="b-run" class="badge">尚未扫描</span>
</header>

<div class="banner" id="banner" style="display:none"></div>

<div class="card">
  <h2>同步这些博主</h2>
  <div id="list"><div class="empty">加载中…</div></div>
  <div class="btns">
    <button onclick="doReload()">重新读取关注列表</button>
    <button onclick="doSave()" class="primary">保存</button>
  </div>
  <div class="hint">每行右侧依次是 <b>视频</b>、<b>回放</b>、<b>天数</b>。天数 <code>0</code> = 只同步新内容；填 <code>3</code> = 连最近 3 天内的也一起下，之后继续同步新的。</div>
</div>

<div class="card">
  <h2>其它来源</h2>
  <div class="row">
    <div class="who"><b>赞过的视频</b><span id="liked-sub">载入中…</span></div>
    <div class="ctl"><div class="tog"><span>同步</span>
      <label class="switch"><input type="checkbox" id="liked"><span class="sl"></span></label></div></div>
  </div>
  <div class="row">
    <div class="who"><b>看过（播放历史）</b><span id="hist-sub">载入中…</span></div>
    <div class="ctl"><div class="tog"><span>同步</span>
      <label class="switch"><input type="checkbox" id="hist"><span class="sl"></span></label></div></div>
  </div>
  <div class="hint">这两项与具体博主无关，属全局来源；首次启用只记基线不下载。</div>
</div>

<div class="card">
  <h2>节奏</h2>
  <div class="grid">
    <div><label class="f">轮询间隔（秒，最小 120）</label><input type="number" class="big" id="poll" min="120"></div>
    <div><label class="f">单博主每轮上限</label><input type="number" class="big" id="maxr" min="1" max="50"></div>
    <div><label class="f">回放每轮上限</label><input type="number" class="big" id="rpmax" min="1" max="20"></div>
  </div>
  <div class="row" style="margin-top:12px">
    <div class="who"><b>重新下载缺失文件</b><span>关闭时：标记为已下载的永不重下（就算文件被删）</span></div>
    <div class="ctl"><div class="tog"><span>开启</span>
      <label class="switch"><input type="checkbox" id="redl"><span class="sl"></span></label></div></div>
  </div>
  <div class="btns">
    <button onclick="doSave()" class="primary">保存设置</button>
    <button onclick="doScan()">立即扫描一轮</button>
  </div>
  <div class="hint" id="run-hint">—</div>
</div>
</div>
<div class="toast" id="toast"></div>

<script>
let OV = null;
const $ = id => document.getElementById(id);
function toast(m){const t=$('toast');t.textContent=m;t.classList.add('show');
  clearTimeout(t._h);t._h=setTimeout(()=>t.classList.remove('show'),1900);}
function fmt(ts){ if(!ts) return '—';
  const n=Math.floor(Date.now()/1000), d=n-ts;
  if(d<60) return '刚刚';
  if(d<3600) return Math.floor(d/60)+' 分钟前';
  if(d<86400) return Math.floor(d/3600)+' 小时前';
  return new Date(ts*1000).toLocaleDateString('zh-CN');}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}

async function load(){
  let r;
  try{ r = await fetch('/api/overview').then(x=>x.json()); }
  catch(e){ toast('读取失败：'+e); return; }
  OV = r;
  $('b-wx').textContent = r.wechat_available ? '微信在线' : '微信未连接';
  $('b-wx').className = 'badge ' + (r.wechat_available ? 'on' : 'off');

  const run = r.run || {};
  $('b-run').textContent = run.at ? ('上次扫描 ' + fmt(run.at)) : '尚未扫描';
  $('b-run').className = 'badge' + (run.at ? ' on' : '');
  $('run-hint').textContent = run.summary || '—';

  const bn = $('banner');
  if(r.follow_error){
    bn.style.display='block';
    bn.innerHTML = '<b>读不到实时关注列表</b>：' + esc(r.follow_error) +
      '<br>通常是因为容器里的微信还没打开过视频号页面（注入器未挂上）。在网页微信里点开一次「视频号」即可恢复。' +
      (r.stale_list ? '<br>下面列表来自本地缓存，头像与关注状态可能不是最新。' : '');
  }else{ bn.style.display='none'; }

  const list = $('list');
  if(!r.follow.length){
    list.innerHTML = '<div class="empty">没有可显示的博主</div>';
  }else{
    list.innerHTML = r.follow.map(f=>`
      <div class="row">
        ${f.avatar?`<img class="avatar" src="${esc(f.avatar)}" loading="lazy" alt="">`:'<div class="avatar"></div>'}
        <div class="who"><b>${esc(f.nickname)}${f.unfollowed?' <span class="badge">已取关</span>':''}${f.stale?' <span class="badge">缓存</span>':''}</b>
          <span>${esc(f.profession||f.signature||'')}</span></div>
        <div class="ctl">
          <div class="tog"><span>视频</span>
            <label class="switch"><input type="checkbox" data-u="${esc(f.username)}" data-k="video" ${f.video?'checked':''}><span class="sl"></span></label></div>
          <div class="tog"><span>回放</span>
            <label class="switch"><input type="checkbox" data-u="${esc(f.username)}" data-k="replay" ${f.replay?'checked':''}><span class="sl"></span></label></div>
          <div class="tog"><span>天数</span>
            <input class="days" type="number" min="0" max="3650" value="${f.days||0}" data-u="${esc(f.username)}" data-k="days"></div>
        </div>
        <div class="meta">已记录 ${f.seen_count} 条<br>${f.last_sync?fmt(f.last_sync):'未同步'}</div>
        ${f.unfollowed?`<button class="del" title="从列表移除" onclick="doRemove('${esc(f.username)}')">删除</button>`:''}
      </div>`).join('');
  }

  $('liked').checked = r.liked.enabled;
  $('liked-sub').textContent = `已记录 ${r.liked.seen_count} 条 · 上次 ${fmt(r.liked.last_sync)}`;
  $('hist').checked = r.history.enabled;
  $('hist-sub').textContent = `已记录 ${r.history.seen_count} 条 · 上次 ${fmt(r.history.last_sync)}`;
  $('poll').value = r.settings.poll_seconds;
  $('maxr').value = r.settings.max_per_run;
  $('rpmax').value = r.settings.replay_max_per_run || 1;
  $('redl').checked = !!r.settings.redownload_missing;
}

async function doSave(){
  const accounts = {};
  document.querySelectorAll('#list .ctl input').forEach(i=>{
    const u = i.dataset.u, k = i.dataset.k;
    if(!accounts[u]) accounts[u] = {};
    accounts[u][k] = (k === 'days') ? (+i.value || 0) : i.checked;
  });
  const body = {accounts,
    liked_enabled:$('liked').checked, history_enabled:$('hist').checked,
    settings:{poll_seconds:+$('poll').value, max_per_run:+$('maxr').value,
              replay_max_per_run:+$('rpmax').value,
              redownload_missing:$('redl').checked}};
  const r = await fetch('/api/save',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body)}).then(x=>x.json());
  toast(r.ok?'已保存':'保存失败'); load();
}
async function doReload(){
  const r = await fetch('/api/reload',{method:'POST'}).then(x=>x.json());
  if(!r.ok){ toast('读取失败：'+(r.error||'')); }
  else if(r.stale){ toast('微信未连接，已用本地缓存补全 '+r.total+' 位'); }
  else{ toast('已读取 '+r.total+' 位，新增 '+r.added+' 位'); }
  load();
}
async function doRemove(u){
  if(!confirm('从列表移除这个博主？\n（只删配置，不影响已下载的文件；以后重新关注也不会重复下载）')) return;
  const r = await fetch('/api/remove',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({username:u})}).then(x=>x.json());
  toast(r.ok?'已移除':('移除失败：'+(r.error||''))); load();
}
async function doScan(){
  const r = await fetch('/api/scan',{method:'POST'}).then(x=>x.json());
  toast(r.ok?'已触发，稍后刷新':'触发失败');
  setTimeout(load, 4000);
}
load(); setInterval(load, 30000);
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if path == "/api/health":
            return self._json({"ok": True})
        if path == "/api/overview":
            try:
                return self._json(overview())
            except Exception as e:                          # noqa: BLE001
                log(f"overview 失败: {e}")
                return self._json({"ok": False, "error": str(e), "follow": []}, 500)
        return self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            return self._json({"ok": False, "error": "bad json"}, 400)
        try:
            if path == "/api/save":
                return self._json(save(payload))
            if path == "/api/reload":
                return self._json(reload_follow())
            if path == "/api/scan":
                return self._json(trigger_scan())
            if path == "/api/remove":
                return self._json(remove_account(payload))
        except Exception as e:                              # noqa: BLE001
            log(f"{path} 失败: {e}")
            return self._json({"ok": False, "error": str(e)}, 500)
        return self._json({"ok": False, "error": "not found"}, 404)


def main():
    os.makedirs(STATE_DIR, exist_ok=True)
    if not os.path.exists(CONFIG_FILE):
        cfg = load_config()
        rows, err = fetch_follow()
        if not rows:
            rows = fetch_known_accounts()
        merge_accounts(cfg, rows)
        atomic_write(CONFIG_FILE, cfg)
        log(f"初始化配置，写入 {len(rows)} 位博主" +
            (f"（关注列表不可用: {err}）" if err else ""))
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log(f"监听 0.0.0.0:{PORT}  api={API}  state={STATE_DIR}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
