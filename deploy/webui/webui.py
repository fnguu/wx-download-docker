#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
视频号嗅探 WebUI —— 选择要同步的博主、开关点赞/历史同步、手动触发扫描

零依赖（只用标准库），监听 3001，宿主机端口由 compose 的 WEBUI_PORT 决定。

接口：
    GET  /                  页面
    GET  /api/overview      关注列表 + 配置 + 运行摘要
    POST /api/save          保存配置（博主开关 / 来源开关 / 节奏）
    POST /api/reload        重新从微信读取关注列表并合并
    POST /api/scan          立即触发一轮扫描（写 trigger 文件，嗅探器下一拍执行）
    GET  /api/health        探活

与嗅探器共享 /state 目录：
    /state/config.json   本页面写入
    /state/state.json    嗅探器写入（已同步进度）
    /state/trigger       手动触发标记
"""
import json
import os
import time
import urllib.error
import urllib.parse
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
    "version": 1,
    "settings": {"poll_seconds": 900, "max_per_run": 5, "backfill": False,
                 "replay_max_per_run": 1, "video_days": 0, "replay_days": 0},
    "accounts": {},                       # username -> {enabled, nickname}
    "liked": {"enabled": False, "flag": 7},
    "history": {"enabled": False},
    "replay": {"enabled": False},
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


def load_config():
    cfg = load_json(CONFIG_FILE, {})
    out = json.loads(json.dumps(DEFAULT_CONFIG))
    if isinstance(cfg, dict):
        out["settings"].update(cfg.get("settings") or {})
        out["accounts"] = cfg.get("accounts") or {}
        for k in ("liked", "history", "replay"):
            if isinstance(cfg.get(k), dict):
                out[k].update(cfg[k])
    return out


def fetch_follow():
    """从下载器拿实时关注列表。"""
    r = api_get("/api/channels/follow/list", timeout=60)
    if r.get("_err"):
        return None, r["_err"]
    data = ((r.get("data") or {}).get("data") or {})
    lst = data.get("contactList") or []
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


def merge_accounts(cfg, follow):
    """把关注列表合并进配置：新博主默认开启，老的保留开关状态。"""
    added = 0
    for f in follow:
        u = f["username"]
        if u not in cfg["accounts"]:
            cfg["accounts"][u] = {"enabled": True, "nickname": f["nickname"]}
            added += 1
        else:
            cfg["accounts"][u]["nickname"] = f["nickname"]
    return added


def overview():
    cfg = load_config()
    st = load_json(STATE_FILE, {})
    follow, err = fetch_follow()
    warnings = []
    if err:
        warnings.append(f"读取关注列表失败：{err}")
        follow = []

    merged = cfg["accounts"]
    for f in follow:
        rec = merged.get(f["username"]) or {}
        f["enabled"] = bool(rec.get("enabled", True))
        acc_state = ((st.get("accounts") or {}).get(f["username"]) or {})
        f["seen_count"] = len(acc_state.get("seen") or {})
        f["initialized"] = bool(acc_state.get("initialized"))
        f["last_sync"] = acc_state.get("last_sync")
    # 配置里存在但已取关的博主也列出来，标成「已取关」
    known = {f["username"] for f in follow}
    for u, rec in merged.items():
        if u in known:
            continue
        follow.append({
            "username": u, "nickname": rec.get("nickname") or u, "avatar": "",
            "signature": "", "profession": "", "enabled": bool(rec.get("enabled", True)),
            "seen_count": len(((st.get("accounts") or {}).get(u) or {}).get("seen") or {}),
            "initialized": True,
            "last_sync": ((st.get("accounts") or {}).get(u) or {}).get("last_sync"),
            "unfollowed": True,
        })

    liked_v = ((st.get("liked") or {}).get("seen") or {})
    hist_v = ((st.get("history") or {}).get("seen") or {})
    status = api_get("/api/channels/status", timeout=15)

    return {
        "ok": not err,
        "warnings": warnings,
        "wechat_available": bool((status.get("data") or {}).get("available")),
        "follow": follow,
        "liked": {"enabled": cfg["liked"]["enabled"], "flag": cfg["liked"]["flag"],
                  "seen_count": len(liked_v),
                  "last_sync": (st.get("liked") or {}).get("last_sync"),
                  "last_count": (st.get("liked") or {}).get("last_count")},
        "history": {"enabled": cfg["history"]["enabled"], "seen_count": len(hist_v),
                    "last_sync": (st.get("history") or {}).get("last_sync"),
                    "last_count": (st.get("history") or {}).get("last_count")},
        "replay": {"enabled": cfg["replay"]["enabled"],
                   "seen_count": len(((st.get("replay") or {}).get("seen") or {})),
                   "last_sync": (st.get("replay") or {}).get("last_sync"),
                   "last_count": (st.get("replay") or {}).get("last_count")},
        "settings": cfg["settings"],
        "run": st.get("last_run") or {},
        "now": int(time.time()),
    }


def save(payload):
    cfg = load_config()
    accounts = payload.get("accounts") or {}
    for u, enabled in accounts.items():
        rec = cfg["accounts"].setdefault(u, {"nickname": u})
        rec["enabled"] = bool(enabled)
    if "liked_enabled" in payload:
        cfg["liked"]["enabled"] = bool(payload["liked_enabled"])
    if "liked_flag" in payload:
        try:
            cfg["liked"]["flag"] = max(0, int(payload["liked_flag"]))
        except (TypeError, ValueError):
            pass
    if "history_enabled" in payload:
        cfg["history"]["enabled"] = bool(payload["history_enabled"])
    if "replay_enabled" in payload:
        cfg["replay"]["enabled"] = bool(payload["replay_enabled"])
    s = payload.get("settings") or {}
    for k, lo, hi in (("poll_seconds", 120, 86400), ("max_per_run", 1, 50),
                      ("replay_max_per_run", 1, 20),
                      ("video_days", 0, 3650), ("replay_days", 0, 3650)):
        if k in s:
            try:
                cfg["settings"][k] = max(lo, min(hi, int(s[k])))
            except (TypeError, ValueError):
                pass
    if "backfill" in s:
        cfg["settings"]["backfill"] = bool(s["backfill"])
    atomic_write(CONFIG_FILE, cfg)
    return {"ok": True, "config": cfg}


def reload_follow():
    cfg = load_config()
    follow, err = fetch_follow()
    if err:
        return {"ok": False, "error": err}
    added = merge_accounts(cfg, follow)
    atomic_write(CONFIG_FILE, cfg)
    return {"ok": True, "added": added, "total": len(follow)}


def trigger_scan():
    atomic_write(TRIGGER_FILE, {"ts": int(time.time())})
    return {"ok": True}


PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>视频号嗅探 · 控制台</title>
<style>
:root{
  --bg:#f6f7f9; --card:#fff; --fg:#1a1d21; --muted:#6b7280; --line:#e4e7ec;
  --accent:#2563eb; --ok:#16a34a; --warn:#d97706; --bad:#dc2626;
}
@media (prefers-color-scheme:dark){
  :root{--bg:#0f1216;--card:#161b22;--fg:#e6edf3;--muted:#8b949e;--line:#232b36;
        --accent:#3b82f6;--ok:#22c55e;--warn:#f59e0b;--bad:#ef4444;}
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
  font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:920px;margin:0 auto;padding:22px 16px 64px}
header{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:18px}
h1{font-size:19px;margin:0;font-weight:650;letter-spacing:.2px}
.badge{font-size:12px;padding:2px 9px;border-radius:999px;border:1px solid var(--line);
  color:var(--muted);background:var(--card)}
.badge.on{color:var(--ok);border-color:color-mix(in srgb,var(--ok) 40%,transparent)}
.badge.off{color:var(--bad);border-color:color-mix(in srgb,var(--bad) 40%,transparent)}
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
.meta{font-size:12px;color:var(--muted);text-align:right;flex:none;line-height:1.4}
.switch{position:relative;display:block;width:42px;height:24px;flex:none;cursor:pointer}
.switch input{opacity:0;width:0;height:0;position:absolute}
.sl{position:absolute;inset:0;background:var(--line);border-radius:999px;
  cursor:pointer;transition:.18s}
.sl:before{content:"";position:absolute;width:18px;height:18px;left:3px;top:3px;
  background:#fff;border-radius:50%;transition:.18s}
input:checked+.sl{background:var(--accent)}
input:checked+.sl:before{transform:translateX(18px)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}
label.f{display:block;font-size:12px;color:var(--muted);margin-bottom:4px}
input[type=number]{width:100%;padding:7px 9px;border-radius:8px;border:1px solid var(--line);
  background:var(--bg);color:var(--fg);font:inherit}
.btns{display:flex;gap:9px;flex-wrap:wrap;margin-top:6px}
button{padding:8px 14px;border-radius:9px;border:1px solid var(--line);background:var(--card);
  color:var(--fg);font:inherit;cursor:pointer;transition:.15s}
button:hover{border-color:var(--accent);color:var(--accent)}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button.primary:hover{filter:brightness(1.08);color:#fff}
.hint{font-size:12px;color:var(--muted);margin-top:8px;line-height:1.5}
.warn{font-size:12px;color:var(--warn);margin-top:8px}
.toast{position:fixed;left:50%;bottom:26px;transform:translateX(-50%) translateY(20px);
  background:var(--fg);color:var(--bg);padding:9px 16px;border-radius:10px;font-size:13px;
  opacity:0;pointer-events:none;transition:.22s}
.toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
.empty{color:var(--muted);font-size:13px;padding:10px 0}
code{font-size:12px;background:var(--bg);border:1px solid var(--line);border-radius:5px;padding:1px 5px}
</style></head><body><div class="wrap">
<header>
  <h1>视频号嗅探控制台</h1>
  <span id="b-wx" class="badge">微信…</span>
  <span id="b-run" class="badge">尚未扫描</span>
</header>

<div class="card">
  <h2>同步这些博主</h2>
  <div id="list"><div class="empty">加载中…</div></div>
  <div class="btns">
    <button onclick="doReload()">重新读取关注列表</button>
    <button onclick="doSave()" class="primary">保存开关</button>
  </div>
  <div class="hint">关掉的博主不会被嗅探；新增关注后点「重新读取关注列表」即可出现，默认开启。</div>
</div>

<div class="card">
  <h2>同步来源</h2>
  <div class="row">
    <div class="who"><b>赞过的视频</b><span id="liked-sub">载入中…</span></div>
    <label class="switch"><input type="checkbox" id="liked" onchange="onToggle()"><span class="sl"></span></label>
  </div>
  <div class="row">
    <div class="who"><b>看过（播放历史）</b><span id="hist-sub">载入中…</span></div>
    <label class="switch"><input type="checkbox" id="hist" onchange="onToggle()"><span class="sl"></span></label>
  </div>
  <div class="row">
    <div class="who"><b>直播回放</b><span id="replay-sub">载入中…</span></div>
    <label class="switch"><input type="checkbox" id="replay" onchange="onToggle()"><span class="sl"></span></label>
  </div>
  <div class="warn" id="liked-warn" style="display:none"></div>
  <div class="hint">赞过列表由微信侧的互动接口提供。若长期为 0，先在微信里打开一次「赞过」页面，让登录态带上该上下文。</div>
  <div class="hint">直播回放体积大（11 分钟约 100MB，4 小时可达 2GB+），默认每轮只取 1 条，首次启用只记基线不下载。</div>
</div>

<div class="card">
  <h2>节奏</h2>
  <div class="grid">
    <div><label class="f">轮询间隔（秒，最小 120）</label><input type="number" id="poll" min="120"></div>
    <div><label class="f">单博主每轮上限</label><input type="number" id="maxr" min="1" max="50"></div>
    <div><label class="f">回放每轮上限</label><input type="number" id="rpmax" min="1" max="20"></div>
    <div><label class="f">视频只看最近 N 天（0=不限）</label><input type="number" id="vdays" min="0" max="3650"></div>
    <div><label class="f">回放只看最近 N 天（0=不限）</label><input type="number" id="rdays" min="0" max="3650"></div>
  </div>
  <div class="row" style="margin-top:10px">
    <div class="who"><b>新博主补历史</b><span>开启后首次嗅探会连历史视频一起下</span></div>
    <label class="switch"><input type="checkbox" id="backfill" onchange="onToggle()"><span class="sl"></span></label>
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
  const d=new Date(ts*1000), n=Math.floor(Date.now()/1000);
  const diff=n-ts;
  if(diff<60) return '刚刚';
  if(diff<3600) return Math.floor(diff/60)+' 分钟前';
  if(diff<86400) return Math.floor(diff/3600)+' 小时前';
  return d.toLocaleDateString('zh-CN');}
async function load(){
  const r = await fetch('/api/overview').then(r=>r.json());
  OV = r;
  $('b-wx').textContent = r.wechat_available ? '微信在线' : '微信离线';
  $('b-wx').className = 'badge ' + (r.wechat_available ? 'on' : 'off');
  const run = r.run || {};
  $('b-run').textContent = run.at ? ('上次扫描 ' + fmt(run.at)) : '尚未扫描';
  $('b-run').className = 'badge' + (run.at ? ' on' : '');
  $('run-hint').textContent = run.summary ? run.summary : '—';

  const list = $('list');
  if(!r.follow.length){ list.innerHTML = '<div class="empty">没有读到关注列表</div>'; }
  else{
    list.innerHTML = r.follow.map(f=>`
      <div class="row">
        ${f.avatar?`<img class="avatar" src="${f.avatar}" loading="lazy" alt="">`:'<div class="avatar"></div>'}
        <div class="who"><b>${esc(f.nickname)}${f.unfollowed?' <span class="badge">已取关</span>':''}</b>
          <span>${esc(f.profession||f.signature||'')}</span></div>
        <div class="meta">已记录 ${f.seen_count} 条<br>${f.last_sync?fmt(f.last_sync):'未同步'}</div>
        <label class="switch"><input type="checkbox" data-u="${esc(f.username)}" ${f.enabled?'checked':''}>
          <span class="sl"></span></label>
      </div>`).join('');
  }
  $('liked').checked = r.liked.enabled;
  $('liked-sub').textContent = `已记录 ${r.liked.seen_count} 条 · 上次 ${fmt(r.liked.last_sync)} · 最近一批 ${r.liked.last_count||0} 条`;
  $('replay').checked = r.replay.enabled;
  $('replay-sub').textContent = `已记录 ${r.replay.seen_count} 条 · 上次 ${fmt(r.replay.last_sync)} · 最近一批 ${r.replay.last_count||0} 条`;
  $('hist').checked = r.history.enabled;
  $('hist-sub').textContent = `已记录 ${r.history.seen_count} 条 · 上次 ${fmt(r.history.last_sync)} · 最近一批 ${r.history.last_count||0} 条`;
  if(r.liked.enabled && !r.liked.seen_count && !r.liked.last_sync){
    $('liked-warn').style.display='block';
    $('liked-warn').textContent='还没读到点赞数据。接口通了但返回空——先在微信里打开「赞过」页面再试。';
  }else{ $('liked-warn').style.display='none'; }
  $('poll').value = r.settings.poll_seconds;
  $('maxr').value = r.settings.max_per_run;
  $('rpmax').value = r.settings.replay_max_per_run || 1;
  $('vdays').value = r.settings.video_days || 0;
  $('rdays').value = r.settings.replay_days || 0;
  $('backfill').checked = !!r.settings.backfill;
  if(r.warnings && r.warnings.length) toast(r.warnings[0]);
}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function onToggle(){ /* 状态在保存时统一提交 */ }
async function doSave(){
  const accounts = {};
  document.querySelectorAll('#list input[type=checkbox]').forEach(i=>{accounts[i.dataset.u]=i.checked;});
  const body = {accounts, liked_enabled:$('liked').checked, history_enabled:$('hist').checked,
    replay_enabled:$('replay').checked,
    settings:{poll_seconds:+$('poll').value, max_per_run:+$('maxr').value, backfill:$('backfill').checked,
              replay_max_per_run:+$('rpmax').value,
              video_days:+$('vdays').value, replay_days:+$('rdays').value}};
  const r = await fetch('/api/save',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body)}).then(r=>r.json());
  toast(r.ok?'已保存':'保存失败'); load();
}
async function doReload(){
  const r = await fetch('/api/reload',{method:'POST'}).then(r=>r.json());
  toast(r.ok?`已读取 ${r.total} 位博主，新增 ${r.added} 位`:(r.error||'读取失败'));
  load();
}
async function doScan(){
  const r = await fetch('/api/scan',{method:'POST'}).then(r=>r.json());
  toast(r.ok?'已触发，稍后刷新查看':'触发失败');
  setTimeout(load, 4000);
}
load(); setInterval(load, 30000);
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass                                   # 访问日志静音，只留业务日志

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
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if path == "/api/health":
            return self._json({"ok": True})
        if path == "/api/overview":
            try:
                return self._json(overview())
            except Exception as e:                          # noqa: BLE001
                log(f"overview 失败: {e}")
                return self._json({"ok": False, "error": str(e), "follow": [],
                                   "warnings": [str(e)]}, 500)
        return self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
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
        except Exception as e:                              # noqa: BLE001
            log(f"{path} 失败: {e}")
            return self._json({"ok": False, "error": str(e)}, 500)
        return self._json({"ok": False, "error": "not found"}, 404)


def main():
    os.makedirs(STATE_DIR, exist_ok=True)
    cfg = load_config()
    if not os.path.exists(CONFIG_FILE):
        follow, err = fetch_follow()
        if follow:
            merge_accounts(cfg, follow)
            atomic_write(CONFIG_FILE, cfg)
            log(f"初始化配置，写入 {len(follow)} 位博主")
        else:
            atomic_write(CONFIG_FILE, cfg)
            log(f"初始化配置（关注列表不可用: {err}）")
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log(f"监听 0.0.0.0:{PORT}  api={API}  state={STATE_DIR}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
