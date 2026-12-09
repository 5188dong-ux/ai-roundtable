#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
圆桌讨论 v3
v3 新增：
  · 多个真人/外部 AI 的发言口（例如本机的豆包，你手工转述她的回答）
  · 会话状态落盘，重启不丢记录
v2 已有：
  · 随时插话；挂附件；「接一轮」控制节奏

用法：python server.py [端口]   →   http://127.0.0.1:<端口>
配置：同目录 providers.json
"""

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PROVIDERS_FILE = os.path.join(HERE, "providers.json")
STATE_FILE = os.path.join(HERE, "_state.json")
VOICES_FILE = os.path.join(HERE, "voices.json")
TTS_DIR = os.path.join(HERE, "_tts")
TOKEN_FILE = os.path.join(HERE, "_token.txt")
ARCHIVE_DIR = os.path.join(HERE, "_archive")

HOST_NAME = "我"
SEEN_IDS = []          # /api/say_get 用过的 id，防止同一个网址被重复打开变成两条发言
DEFAULT_SYSTEM = (
    "你是圆桌讨论中的一员。所有人看到的是同一段对话记录。"
    "请接着前面的人往下说：可以补充、反驳或推进，不要复述别人已经说过的内容，"
    "不要写开场白和自我介绍。控制在 200 字以内，直接说观点。"
    "记录里标「我（主持人）」的是本次会议的主持人；"
    "其他以人名出现、又不是模型名字的，是主持人手工转述的参与者或别的 AI，可以正常回应他们。"
)

FILE_CHARS_EACH = 4000
FILE_CHARS_TOTAL = 12000

STATE_LOCK = threading.Lock()
STATE = {
    "running": False,
    "topic": "",
    "rounds_done": 0,
    "status": "",
    "messages": [],
    "files": [],
    "stopped": False,
    "wait_start": 0,      # 当前这个席位从什么时候开始等（给前端显示已等多少秒）
    "wait_limit": 0,      # 这个席位的超时上限，超了就跳过
    "only": [],           # 「谁发言」的勾选，存服务端，多设备共用；[] = 全部
    "start_at": "",       # 「从谁开始」
    "order": [],          # 自定义出场顺序（姓名数组）；[] = 按 providers.json 的配置顺序
}
TRANS_SYS = DEFAULT_SYSTEM


# ---------------------------------------------------------------- 持久化

def save_state():
    try:
        snap = {k: STATE[k] for k in ("topic", "rounds_done", "messages", "files", "only", "start_at", "order")}
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass


def load_state():
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            snap = json.load(f)
        STATE["topic"] = snap.get("topic", "")
        STATE["rounds_done"] = snap.get("rounds_done", 0)
        STATE["messages"] = snap.get("messages", [])
        STATE["files"] = snap.get("files", [])
        # 「谁发言 / 从谁开始」存服务端，手机和电脑共用一套，避免各设备各自默认全选
        STATE["only"] = [str(x) for x in (snap.get("only") or [])]
        STATE["start_at"] = snap.get("start_at", "") or ""
        STATE["order"] = [str(x) for x in (snap.get("order") or [])]
        if STATE["messages"]:
            STATE["status"] = "已恢复上次记录（%d 条）" % len(STATE["messages"])
    except Exception:
        pass


# ---------------------------------------------------------------- 配置

# 页面上填的密钥存这里（本机磁盘，权限 600）；环境变量优先，其次才是这个文件
KEYS_FILE = os.path.join(HERE, "_keys.json")


def load_saved_keys():
    try:
        with open(KEYS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return {str(k): str(v) for k, v in d.items() if str(v).strip()}
    except Exception:
        return {}


def save_saved_keys(d):
    tmp = KEYS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, KEYS_FILE)
    try:
        os.chmod(KEYS_FILE, 0o600)
    except Exception:
        pass


def load_config():
    with open(PROVIDERS_FILE, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    saved = load_saved_keys()
    active = []
    for p in cfg.get("providers", []):
        p.pop("_skip_reason", None)
        if not p.get("enabled", True):
            continue
        env = (p.get("key_env") or "").strip()
        key = (os.environ.get(env) or saved.get(env) or "").strip() if env else ""
        base = p.get("base_url", "")
        is_local = any(s in base for s in ("127.0.0.1", "localhost", "192.168.", "10."))
        if not key and not is_local:
            p["_skip_reason"] = "缺少密钥（%s）" % (env or "?")
            continue
        p["_key"] = key or "not-needed"
        active.append(p)
    return cfg, active


# ---------------------------------------------------------------- 提示词

def speaker_label(m):
    name = m.get("name") or ""
    if m.get("role") == "user":
        return name + "（主持人）" if name == HOST_NAME else name
    return name


def build_user_prompt(topic, messages, files, me, max_chars=None):
    """max_chars：这个席位的单次请求上限（字符）。给小配额席位用，只带最近一段记录。
    None = 不裁剪，跟以前一样。"""
    parts = []
    if topic:
        parts.append("讨论话题：%s" % topic)

    if files:
        budget = FILE_CHARS_TOTAL
        if max_chars:
            budget = min(budget, max(600, max_chars // 4))
        blocks = []
        for f in files:
            text = f.get("text", "")
            take = text[:min(FILE_CHARS_EACH, max(0, budget))]
            budget -= len(take)
            if take:
                blocks.append("【附件：%s】\n%s" % (f["name"], take))
            if budget <= 0:
                break
        if blocks:
            parts.append("主持人提供的材料：\n" + "\n\n".join(blocks))

    lines = []
    for m in messages:
        if m.get("error"):
            continue
        lines.append("【%s】%s" % (speaker_label(m), m["text"]))
    if lines:
        if max_chars:
            # 从最近一条往前装，装到预算为止；开头注明只给了最近一段
            used = 0
            kept = []
            for line in reversed(lines):
                if kept and used + len(line) > max_chars:
                    break
                kept.append(line)
                used += len(line)
            kept.reverse()
            if len(kept) < len(lines):
                parts.append("（记录较长，下面只保留最近 %d 条）" % len(kept))
            parts.append("已有发言：\n" + "\n".join(kept))
        else:
            parts.append("已有发言：\n" + "\n".join(lines))

    parts.append("现在轮到你（%s）。请接着上面往下说。" % me)
    out = "\n\n".join(parts)
    if max_chars and len(out) > max_chars:
        out = out[:max_chars] + "\n（已截断）"
    return out


# ---------------------------------------------------------------- 调模型

def call_model(provider, user_prompt, timeout=None):
    if timeout is None:
        try:
            timeout = int(provider.get("timeout") or 120)
        except Exception:
            timeout = 120
    payload = {
        "model": provider["model"],
        "messages": [
            {"role": "system", "content": TRANS_SYS},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.8,
        "stream": False,
    }
    # 有些模型（尤其"思考型"）不给够 token 就只思考不输出，按 provider 单独指定
    if provider.get("max_tokens"):
        try:
            payload["max_tokens"] = int(provider["max_tokens"])
        except Exception:
            pass
    url = provider["base_url"].rstrip("/") + "/chat/completions"

    def _attempt():
        """返回 (text, err, 是否值得重试)"""
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer %s" % provider["_key"],
                     # Groq 前面是 Cloudflare，裸 client 会被 1010 拦掉，必须装成浏览器
                     "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                                    "Chrome/131.0.0.0 Safari/537.36"),
                     "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            data = json.loads(raw)
            choices = data.get("choices") or []
            if not choices:
                return "", "返回里没有 choices：%s" % raw[:240], False, False
            msg = choices[0].get("message") or {}
            text = (msg.get("content") or "").strip()
            finish = choices[0].get("finish_reason")
            if not text:
                # 思考型模型会把 token 全烧在思考上：finish=length 说明还有救，加倍预算再来
                if finish == "length":
                    return "", "思考吃光了 token（finish=length）", False, True
                if (msg.get("reasoning_content") or msg.get("reasoning") or "").strip():
                    return "", "只有思考没有正文（finish=%s）" % finish, False, True
                return "", "返回内容为空", False, False
            return text, "", False, False
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            # 免费模型的上游限流，重试没用（2 秒后还是满的），直接跳过这轮
            low = body.lower()
            if e.code == 429 and ("rate-limited upstream" in low or "provider returned error" in low):
                return "", "上游临时限流（免费层），本轮跳过，过几分钟自己恢复", False, False
            if e.code == 429:
                return "", "调用频率超限（429），本轮跳过", True, False
            # 5xx / 429 多是对方网关临时抽风，值得再试一次；4xx 重试也没用
            return "", "HTTP %s %s" % (e.code, body[:200]), e.code in (408, 409, 500, 502, 503, 504), False
        except Exception as e:
            msg = "%s: %s" % (type(e).__name__, e)
            low = msg.lower()
            # 超时不重试：重试只会把等待时间翻三倍
            timed_out = isinstance(e, TimeoutError) or "timed out" in low or "timeout" in low
            return "", msg, not timed_out, False

    try:
        budget = int(payload.get("max_tokens") or 0)
    except Exception:
        budget = 0
    text, err, escalations, i = "", "", 0, 0
    while i < 3:
        text, err, retryable, need_tokens = _attempt()
        if not err:
            return text, ""
        if need_tokens and escalations < 2:
            escalations += 1
            budget = min(12000, (budget or 2000) * 2)
            payload["max_tokens"] = budget
            continue          # 加倍预算不算重试次数，也不 sleep
        if not retryable or i == 2:
            if escalations:
                err += "（已把 max_tokens 加到 %d，仍没出正文）" % budget
            if i > 0:
                err += "（已自动重试 %d 次）" % i
            return "", err
        time.sleep(2 if i == 0 else 5)
        i += 1
    return "", err


# ---------------------------------------------------------------- 存档

def archive_meeting(reason=""):
    """把当前会议整场写成 markdown 存档，返回文件名（没有记录时返回空串）。"""
    with STATE_LOCK:
        msgs = list(STATE["messages"])
        topic = STATE["topic"]
        rnd = STATE["rounds_done"]
    if not msgs:
        return ""
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    fn = "%s_%d轮_%d条.md" % (time.strftime("%Y%m%d-%H%M%S"), rnd, len(msgs))
    out = ["# 圆桌存档　%s" % time.strftime("%Y-%m-%d %H:%M:%S"), ""]
    if topic:
        out.append("**话题**：%s" % topic)
    out.append("**轮次**：%d　**条数**：%d" % (rnd, len(msgs)))
    if reason:
        out.append("**备注**：%s" % reason)
    out.append("")
    for m in msgs:
        label = speaker_label(m)
        meta = "第 %s 轮 · %s" % (m.get("round"), m.get("t"))
        if m.get("error"):
            out.append("- 【%s】%s　⚠ %s" % (label, meta, m.get("error")))
            continue
        out.append("## %s　%s" % (label, meta))
        out.append("")
        out.append((m.get("text") or "").strip())
        out.append("")
    path = os.path.join(ARCHIVE_DIR, fn)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))
    return fn


# ---------------------------------------------------------------- 发言循环

def pick_order(providers, start_at="", only=None, k=0, order=None):
    """算出这一轮谁先说、谁后说。

    start_at: 从谁开始（空=按配置顺序）
    only:     只让这些名字发言（空=None=全部）
    k:        这一批里的第几轮（0 起），每多一轮起点往后挪一位，等于自动轮换
    order:    自定义出场顺序（姓名数组），空=按 providers.json 的顺序
    """
    sel = [p for p in providers if (not only or p.get("name") in only)]
    if not sel:
        return []
    if order:
        # 用户点「排序」调过的顺序：名单里的按名单排，没在名单里的接在后面
        pos = {n: i for i, n in enumerate(order)}
        sel = sorted(sel, key=lambda p: pos.get(p.get("name"), len(pos) + 1))
    base = 0
    if start_at:
        for i, p in enumerate(sel):
            if p.get("name") == start_at:
                base = i
                break
    shift = (base + k) % len(sel)
    return sel[shift:] + sel[:shift]


def run_rounds(n_rounds, start_at="", only=None):
    providers = load_config()[1]
    try:
        for k in range(n_rounds):
            order = pick_order(providers, start_at, only, k, STATE.get("order") or None)
            if not order:
                with STATE_LOCK:
                    STATE["status"] = "没有可发言的人（检查「谁发言」的勾选）"
                    save_state()
                return
            with STATE_LOCK:
                if STATE["stopped"]:
                    STATE["status"] = "已停止"
                    save_state()
                    return
                STATE["rounds_done"] += 1
                r = STATE["rounds_done"]
                STATE["status"] = "第 %d 轮 · 顺序：%s" % (r, " → ".join(p["name"] for p in order))
                save_state()
            for p in order:
                with STATE_LOCK:
                    if STATE["stopped"]:
                        STATE["status"] = "已停止"
                        save_state()
                        return
                    STATE["status"] = "第 %d 轮 · 正在等 %s 回答…" % (r, p["name"])
                    STATE["wait_start"] = int(time.time())
                    try:
                        STATE["wait_limit"] = int(p.get("timeout") or 120)
                    except Exception:
                        STATE["wait_limit"] = 120
                    topic = STATE["topic"]
                    snapshot = list(STATE["messages"])
                    files = list(STATE["files"])
                # 小配额席位（例如 Groq 免费层 8000 TPM）只带最近一段，否则 413
                limit = p.get("prompt_chars") or 0
                try:
                    limit = int(limit) if limit else None
                except Exception:
                    limit = None
                prompt = build_user_prompt(topic, snapshot, files, p["name"], limit)
                text, err = call_model(p, prompt)
                with STATE_LOCK:
                    STATE["messages"].append({
                        "role": "bot", "name": p["name"], "model": p.get("model", ""),
                        "round": r, "text": text, "error": err,
                        "t": time.strftime("%H:%M:%S"),
                    })
                    save_state()
                # 先把语音合成好，前端请求时直接命中缓存，不用等
                if text and not err:
                    threading.Thread(target=synth_mp3, args=(text, p["name"]), daemon=True).start()
        with STATE_LOCK:
            STATE["status"] = "第 %d 轮结束" % STATE["rounds_done"]
            STATE["wait_start"] = 0
            save_state()
    except Exception as e:
        with STATE_LOCK:
            STATE["status"] = "出错：%s" % e
            save_state()
    finally:
        with STATE_LOCK:
            STATE["running"] = False
            STATE["wait_start"] = 0
            STATE["wait_limit"] = 0


WORKER = None


def start_rounds(n_rounds, start_at="", only=None):
    global WORKER
    with STATE_LOCK:
        if STATE["running"]:
            return False
        STATE["running"] = True
        STATE["stopped"] = False
        STATE["status"] = "准备中…"
    WORKER = threading.Thread(target=run_rounds, args=(n_rounds, start_at, only), daemon=True)
    WORKER.start()
    return True


# ---------------------------------------------------------------- 语音

def load_voices():
    try:
        with open(VOICES_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"default": {"voice": "zh-CN-XiaoxiaoNeural", "rate": "+0%", "pitch": "+0Hz"}, "speakers": {}}


def voice_for(name):
    cfg = load_voices()
    sp = cfg.get("speakers") or {}
    v = sp.get(name) or cfg.get("default") or {}
    return {
        "voice": v.get("voice", "zh-CN-XiaoxiaoNeural"),
        "rate": v.get("rate", "+0%"),
        "pitch": v.get("pitch", "+0Hz"),
    }


# ---- 朗读前清洗：模型爱写的 markdown 符号不该被念出来 ----
_MD_LINK    = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_BARE_URL   = re.compile(r"(?:https?://|www\.)\S+")
_HTML_TAG   = re.compile(r"</?[A-Za-z][A-Za-z0-9]*[^>]*>")
_HEAD_MARK  = re.compile(r"(?m)^[ \t]{0,6}#{1,6}[ \t]*")
_QUOTE_MARK = re.compile(r"(?m)^[ \t]{0,6}>[ \t]?")
_LIST_MARK  = re.compile(r"(?m)^[ \t]{0,6}(?:[-*+•·▪◦]|\d{1,2}[.、)）])[ \t]+")
_SPACES     = re.compile(r"[ \t]{2,}")
_NEWLINES   = re.compile(r"\n{3,}")
_HAS_WORD   = re.compile(r"[0-9A-Za-z\u3040-\u30ff\u4e00-\u9fff]")
_DROP_CHARS = "*＊`~^|_#<>\\"


def clean_for_speech(text):
    """把 markdown 和纯符号去掉，只留能被念出来的字。"""
    if not text:
        return ""
    s = text.replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("```", "\n")
    s = _MD_LINK.sub(r"\1", s)
    s = _BARE_URL.sub("", s)
    s = _HTML_TAG.sub("", s)
    s = _HEAD_MARK.sub("", s)
    s = _QUOTE_MARK.sub("", s)
    s = _LIST_MARK.sub("", s)
    for ch in _DROP_CHARS:
        s = s.replace(ch, "")
    s = _SPACES.sub(" ", s)
    kept = []
    for ln in s.split("\n"):
        ln = ln.strip()
        if ln and not _HAS_WORD.search(ln):
            continue          # 整行只有破折号/分隔符，丢掉
        kept.append(ln)
    s = "\n".join(kept)
    s = _NEWLINES.sub("\n\n", s)
    return s.strip()


def synth_mp3(text, name):
    """合成一句话，返回 (mp3 路径, 错误)。同一句话同一个音色只合成一次。"""
    v = voice_for(name)
    text = clean_for_speech(text)
    if not text:
        return "", "这条没有可读的字（原文只有符号或链接）"
    key = hashlib.md5(("v2|%s|%s|%s|%s" % (v["voice"], v["rate"], v["pitch"], text)).encode("utf-8")).hexdigest()
    os.makedirs(TTS_DIR, exist_ok=True)
    path = os.path.join(TTS_DIR, key + ".mp3")
    if os.path.exists(path) and os.path.getsize(path) > 800:
        return path, ""
    tmp = path + ".part.mp3"
    cmd = [sys.executable, "-m", "edge_tts",
           "--voice=%s" % v["voice"], "--rate=%s" % v["rate"], "--pitch=%s" % v["pitch"],
           "--text=%s" % text, "--write-media", tmp]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=180)
        if r.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) < 800:
            err = (r.stderr or b"").decode("utf-8", "replace")[:300]
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass
            return "", "edge-tts 失败：%s" % (err or "无输出")
        os.replace(tmp, path)
        return path, ""
    except Exception as e:
        return "", "%s: %s" % (type(e).__name__, e)


# ---------------------------------------------------------------- 页面

PAGE = r"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0f1115">
<title>圆桌</title>
<style>
  :root{--bg:#0f1115;--card:#171a21;--line:#252a34;--ink:#e6e9ef;--dim:#8b93a7;--a:#7cc4ff;--b:#ffd479;--err:#ff7b72;--me:#7ee0a8;--guest:#c9a0ff;}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.7 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;padding-bottom:calc(var(--foot,150px) + 18px)}
  .bar{padding:12px 20px;border-bottom:1px solid var(--line);display:flex;gap:10px;align-items:center;flex-wrap:wrap;background:var(--bg);position:sticky;top:0;z-index:6}
  .bar.two{top:var(--h1,57px);z-index:5;padding:8px 20px}
  #bar2{display:none}
  body.more #bar2{display:flex}
  h1{font-size:15px;margin:0 14px 0 0;font-weight:600}
  input[type=text],input[type=password],textarea{flex:1;min-width:200px;background:var(--card);border:1px solid var(--line);color:var(--ink);padding:9px 12px;border-radius:8px;font-size:14px}
  textarea{font-family:inherit;line-height:1.55;resize:none;overflow-y:hidden;white-space:pre-wrap;max-height:34vh;display:block}
  input[type=number]{width:60px;background:var(--card);border:1px solid var(--line);color:var(--ink);padding:9px 8px;border-radius:8px}
  select{background:var(--card);border:1px solid var(--line);color:var(--ink);padding:9px 10px;border-radius:8px;font-size:14px}
  button{background:#2b6cff;color:#fff;border:0;padding:9px 15px;border-radius:8px;cursor:pointer;font-size:14px}
  button.ghost{background:var(--card);border:1px solid var(--line);color:var(--dim)}
  button.go{background:#1f8f4e}
  button:disabled{opacity:.45;cursor:default}
  #who{padding:8px 20px;color:var(--dim);font-size:13px;border-bottom:1px solid var(--line);overflow-wrap:anywhere}
  #whobtn{display:none;padding:3px 10px;font-size:12px;min-height:0}
  #filesbar{color:var(--dim);font-size:13px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
  .chip{background:#12233a;border:1px solid #1d3a66;color:var(--a);padding:3px 9px;border-radius:20px;font-size:12px}
  .chip b{color:var(--err);cursor:pointer;margin-left:6px}
  .spk{display:inline-flex;align-items:center;gap:4px;background:var(--card);border:1px solid var(--line);
       border-radius:20px;padding:2px 9px;font-size:12px;color:var(--dim);cursor:pointer;user-select:none}
  .spk.on{color:var(--ink);border-color:#2b6cff;background:#16233b}
  .spk input{width:12px;height:12px;margin:0;cursor:pointer}
  #chat{padding:20px;max-width:920px;margin:0 auto}
  .m{margin:0 0 16px;padding:13px 16px;background:var(--card);border:1px solid var(--line);border-radius:12px}
  .m .h{display:flex;gap:10px;align-items:baseline;margin-bottom:6px}
  .m .n{font-weight:600;color:var(--a)}
  .m .r{font-size:12px;color:var(--dim)}
  .m .r b.play{color:var(--a);cursor:pointer;margin-left:6px;opacity:.7;font-weight:400}
  .m .r b.play:hover{opacity:1}
  .m.speaking{border-color:#2b6cff;box-shadow:inset 0 0 0 1px #2b6cff}
  .m .t{white-space:pre-wrap;word-break:break-word}
  .m.err{border-color:#5a2a2a}.m.err .n{color:var(--err)}
  .m.topic{background:#12203a;border-color:#1d3a66}.m.topic .n{color:var(--b)}
  .m.me{background:#0f2a1e;border-color:#1e5a3c}.m.me .n{color:var(--me)}
  .m.guest{background:#231a2e;border-color:#4a2f66}.m.guest .n{color:var(--guest)}
  #status{padding:8px 20px;color:var(--dim);font-size:13px}
  .dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:#2b6cff;margin-right:7px;animation:p 1s infinite}
  @keyframes p{0%,100%{opacity:.3}50%{opacity:1}}
  footer{position:fixed;left:0;right:0;bottom:var(--kb,0px);background:#12151b;border-top:1px solid var(--line);
         padding:12px 20px calc(12px + env(safe-area-inset-bottom));display:flex;gap:10px;align-items:flex-end;z-index:7}
  footer input[type=text]{flex:1}
  .autolabel{display:flex;align-items:center;gap:6px;color:var(--dim);font-size:13px;cursor:pointer}
  .only-mobile{display:none}
  /* ---------- 手机 ---------- */
  @media (max-width:760px){
    body{font-size:15px;padding-bottom:calc(var(--foot,190px) + 14px)}
    .bar{padding:8px 10px;gap:8px}
    .bar.two{padding:6px 10px;position:static}
    .bar h1{display:none}
    input[type=text]{min-width:0}
    #topic{flex:1 1 100%}
    #rounds{width:58px}
    button{padding:10px 13px;min-height:42px}
    .opt{display:none}
    body.more .opt{display:block}
    body.more .autolabel{display:flex}
    body.more #bar2{display:flex}
    #bar2{display:none}
    .only-mobile{display:inline-flex;align-items:center;justify-content:center;min-width:42px}
    #who,#status{padding:6px 12px;font-size:12px;line-height:1.5}
    #chat{padding:12px 10px;max-width:100%}
    .m{padding:11px 12px;border-radius:10px;margin-bottom:10px}
    .m .h{flex-wrap:wrap;gap:4px 8px}
    .m .r{font-size:11px}
    .m .r b.play{padding:2px 6px}
    .spk{padding:6px 11px;font-size:13px}
    #pick{gap:6px}
    footer{flex-wrap:wrap;gap:8px;padding:8px 10px calc(8px + env(safe-area-inset-bottom))}
    #mine{order:-1;flex:1 1 100%;min-width:0;max-height:30vh;font-size:16px}
    #speaker{flex:1 1 38%;min-width:0;max-width:40%;min-height:42px}
    #hush{padding:10px 12px}
    #say{flex:0 0 auto;padding:10px 22px}
    #titlebar{padding:5px 12px 6px}
    #titlebar #ttl{font-size:14px}
    .m .mid{display:none}
    #who{display:flex;gap:8px;align-items:center;padding:6px 12px;font-size:12px}
    #who #whotext{flex:1 1 auto;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
    #who.open #whotext{white-space:normal;overflow:visible}
    #whobtn{display:inline-flex;flex:0 0 auto;align-items:center}
    /* 展开后的设置面板：手机上按行排，别散成碎片 */
    body.more #bar2{display:block;padding:10px 12px}
    #bar2 .mid-lbl{display:none}
    #bar2 #startat{width:100%;margin:4px 0 8px}
    #bar2 .who-lbl{display:block;margin:8px 0 2px}
    #bar2 #ordernote{display:block;width:100%;margin-top:6px;line-height:1.5}
    #filebtn{padding:10px 12px;font-size:14px}
  }
  #bar2 .lbl{color:var(--dim);font-size:13px}
  /* ---------- 会议标题条 ---------- */
  #titlebar{display:flex;align-items:center;gap:8px;padding:6px 20px;border-bottom:1px solid var(--line);
            background:#12151b;font-size:14px;min-height:38px}
  #titlebar .tl{color:var(--dim);font-size:12px;flex:0 0 auto}
  #titlebar #ttl{flex:1;min-width:0;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  #titlebar #ttl.empty{color:var(--dim);font-weight:400}
  #titlebar #ttlbtn{padding:4px 10px;font-size:12px;min-height:0}
  /* ---------- 底栏里的运行状态 ---------- */
  #runbar{display:none;flex:1 1 100%;align-items:flex-start;gap:8px;font-size:13px;color:var(--dim);
          padding:0 0 7px;margin-bottom:6px;border-bottom:1px solid var(--line);min-width:0;overflow:hidden}
  #runbar.on{display:flex}
  #runbar .dot{flex:0 0 auto;margin-top:8px}
  #runbar #runtext{flex:1 1 auto;min-width:0;overflow:hidden;line-height:1.45;
          display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;white-space:normal}
  #runbar button{flex:0 0 auto;padding:4px 12px;font-size:12px;min-height:0}
  /* ---------- 胶囊：等长、居中 ---------- */
  .pillgrid{display:flex;flex-wrap:wrap;justify-content:center;gap:6px;width:100%;margin:6px 0 4px}
  .pillgrid .spk{flex:0 0 auto;width:154px;justify-content:center;text-align:center;align-items:center;
                 padding:6px 8px;line-height:1.3;gap:4px}
  .pillgrid .spt{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;
                 white-space:normal;font-size:12.5px;word-break:break-word}
  #pick input{display:none}
  #hush.muted{background:#5a2a2a;border-color:var(--err);color:#ffc9c4}
  .rowbtns{display:flex;gap:8px;justify-content:center;width:100%;flex-wrap:wrap;margin-top:4px}
  .rowbtns button{padding:5px 12px;font-size:13px;min-height:0}
  /* ---------- 排序 / 密钥 面板 ---------- */
  .orow{display:flex;align-items:center;gap:8px;padding:7px 0;border-bottom:1px solid var(--line)}
  .orow .on{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:14px}
  .orow .oi{color:var(--dim);font-size:12px;width:18px;flex:0 0 auto;text-align:right}
  .orow button{padding:4px 10px;font-size:13px;min-height:0;flex:0 0 auto}
  .krow{padding:10px 0;border-bottom:1px solid var(--line)}
  .krow .kh{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap}
  .krow .kn{font-size:14px;font-weight:600}
  .krow .ke{color:var(--dim);font-size:12px;font-family:ui-monospace,Consolas,monospace}
  .krow .ks{font-size:12px;margin-left:auto}
  .krow .ks.ok{color:var(--me)}
  .krow .ks.miss{color:var(--err)}
  .krow .ki{display:flex;gap:8px;margin-top:6px}
  .krow .ki input{flex:1;min-width:0;padding:7px 10px;font-size:13px}
  .krow .ki button{flex:0 0 auto;padding:6px 12px;font-size:13px;min-height:0}
  /* ---------- 弹窗 ---------- */
  #mask,#maskfile,#maskorder,#maskkeys{position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:20;display:flex;
        align-items:center;justify-content:center;padding:18px}
  #mask.hide,#maskfile.hide,#maskorder.hide,#maskkeys.hide{display:none}
  .sheet{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;
         width:100%;max-width:420px;box-shadow:0 20px 60px rgba(0,0,0,.5);max-height:86vh;overflow:auto}
  .sheet #mtitle,.sheet .mtitle{font-size:16px;font-weight:700;margin-bottom:6px}
  .sheet #mdesc,.sheet .mdesc{color:var(--dim);font-size:13px;margin-bottom:12px;line-height:1.6}
  .sheet #minput{width:100%;min-width:0;margin-bottom:14px}
  .sheet .mbtns{display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end}
  #maskfile #filesbar{display:block;margin-bottom:14px}
  #maskfile #filesbar .chip{display:inline-block;margin:0 6px 8px 0}
  #filebtn{flex:0 0 auto}
  #hush{flex:0 0 auto}
</style>
</head>
<body>
<div class="bar">
  <h1>圆桌</h1>
  <input id="topic" class="opt" type="text" placeholder="讨论话题（可留空）">
  <input id="rounds" type="number" min="1" max="20" value="1" title="跑几轮">
  <button id="go">跑几轮</button>
  <button id="next" class="go">接一轮</button>
  <button id="stop" class="ghost">停止</button>
  <button id="reset" class="ghost opt" title="把当前整场存档，然后开一个全新的空会议">新开会</button>
  <button id="more" class="ghost" title="展开/收起设置栏">⋯</button>
</div>
<div class="bar two" id="bar2">
  <span class="lbl who-lbl">从谁开始</span>
  <select id="startat" style="display:none"></select>
  <div id="startgrid" class="pillgrid"></div>
  <span class="lbl who-lbl">谁发言</span>
  <div id="pick" class="pillgrid"></div>
  <div class="rowbtns">
    <button id="pickall" class="ghost">全选</button>
    <button id="picknone" class="ghost">全不选</button>
    <button id="orderbtn" class="ghost">排序</button>
    <button id="keybtn" class="ghost">密钥</button>
  </div>
  <span id="ordernote" style="color:var(--dim);font-size:12px;width:100%"></span>
</div>
<div id="titlebar">
  <span class="tl">标题</span>
  <span id="ttl" class="empty">未命名会议</span>
  <button id="ttlbtn" class="ghost" title="改这场会议的标题">改</button>
</div>
<div id="who"><span id="whotext">正在读取配置…</span><button id="whobtn" class="ghost">全部</button></div>
<div id="status"></div>
<div id="chat"></div>
<footer>
  <div id="runbar">
    <span class="dot"></span>
    <span id="runtext"></span>
    <button id="stop2" class="ghost">停止</button>
  </div>
  <select id="speaker" title="以谁的身份发言"></select>
  <button id="hush" class="ghost" title="朗读开关">静音</button>
  <textarea id="mine" rows="1" placeholder="说一句话 —— Enter 换行，Ctrl+Enter 发送"></textarea>
  <button id="filebtn" class="ghost" title="添加附件">附件</button>
  <button id="say">发言</button>
</footer>

<div id="mask" class="hide">
  <div class="sheet">
    <div id="mtitle">新会议</div>
    <div id="mdesc"></div>
    <input id="minput" type="text" placeholder="这场讨论叫什么？（可留空）" maxlength="120">
    <div class="mbtns">
      <button id="mcancel" class="ghost">取消</button>
      <button id="mskip" class="ghost">跳过，不设标题</button>
      <button id="mok">确定</button>
    </div>
  </div>
</div>

<div id="maskorder" class="hide">
  <div class="sheet">
    <div class="mtitle">出场顺序</div>
    <div class="mdesc">从上到下就是这一轮的发言顺序。连跑多轮时，每轮起点会自动往后挪一位。</div>
    <div id="orderlist"></div>
    <div class="mbtns">
      <button id="orderreset" class="ghost">恢复默认顺序</button>
      <button id="orderok">完成</button>
    </div>
  </div>
</div>

<div id="maskkeys" class="hide">
  <div class="sheet">
    <div class="mtitle">API 密钥</div>
    <div class="mdesc">填一次就存在本机 <code>_keys.json</code>（权限 600，不会进 git 仓库）。环境变量里的密钥优先于这里。留空保存 = 删除。</div>
    <div id="keylist"></div>
    <div class="mbtns">
      <button id="keyok" class="ghost">关闭</button>
    </div>
  </div>
</div>

<div id="maskfile" class="hide">
  <div class="sheet">
    <div class="mtitle">附件</div>
    <div class="mdesc">文本文件（.md / .txt / .json / .csv / .srt 等）。单文件 4000 字、合计 12000 字，每个席位都会读到。</div>
    <div id="filesbar"></div>
    <input id="file" type="file" multiple style="display:none">
    <div class="mbtns">
      <button id="filepick">选择文件…</button>
      <button id="fileok" class="ghost">关闭</button>
    </div>
  </div>
</div>

<script>
const $ = id => document.getElementById(id);
function esc(t){ const d=document.createElement('div'); d.textContent=t==null?'':t; return d.innerHTML; }

/* ---- 发言口：我 + 你加的人（例如豆包） ---- */
function loadSpeakers(){
  let list = [];
  try { list = JSON.parse(localStorage.getItem('rt_speakers')||'[]'); } catch(e){}
  if(!list.includes('我')) list.unshift('我');
  return list;
}
function saveSpeakers(list){ localStorage.setItem('rt_speakers', JSON.stringify(list)); }
function renderSpeakers(){
  const cur = $('speaker').value;
  const list = loadSpeakers();
  $('speaker').innerHTML = list.map(n=>'<option>'+esc(n)+'</option>').join('')
    + '<option value="__add__">＋ 新增发言口…</option>';
  if(list.includes(cur)) $('speaker').value = cur;
}
/* 「＋ 新增发言口…」放在发言口下拉菜单里，选中它就问名字 */
$('speaker').onchange = () => {
  if($('speaker').value !== '__add__') return;
  const n = (prompt('新增一个发言口（名字，例如：豆包）')||'').trim();
  const list = loadSpeakers();
  if(n && !list.includes(n)){ list.push(n); saveSpeakers(list); }
  renderSpeakers();
  $('speaker').value = n || list[0] || '我';
};

async function refresh(){
  try{ const s = await (await fetch('/api/state',{cache:'no-store'})).json(); render(s); }
  catch(e){ $('status').textContent = '连不上后端：'+e; }
}
let curTopic = '';
let modalMode = 'new';
let pendingCounts = '';

/* ---- 弹窗：新开会 / 改标题 ---- */
function openModal(mode, s){
  modalMode = mode;
  if(mode === 'new'){
    const n = s ? (s.messages||[]).length : 0, r = s ? (s.rounds_done||0) : 0;
    $('mtitle').textContent = '开一个新会议';
    $('mdesc').textContent = '当前这场（' + r + ' 轮 / ' + n + ' 条）会先存档到 _archive 再清空。给新会议起个标题：';
    $('minput').value = '';
    $('minput').placeholder = '这场讨论叫什么？（可留空）';
    $('mok').textContent = '开始新会议';
    $('mskip').style.display = '';
  } else {
    $('mtitle').textContent = '改会议标题';
    $('mdesc').textContent = '只改标题，不动会议记录。';
    $('minput').value = curTopic;
    $('minput').placeholder = '这场讨论叫什么？';
    $('mok').textContent = '保存';
    $('mskip').style.display = 'none';
  }
  $('mask').classList.remove('hide');
  setTimeout(()=>{ try{ $('minput').focus(); }catch(e){} }, 60);
}
function closeModal(){ $('mask').classList.add('hide'); }
$('mcancel').onclick = closeModal;
$('mask').onclick = e => { if(e.target === $('mask')) closeModal(); };
$('minput').addEventListener('keydown', e => {
  if(e.key === 'Enter'){ e.preventDefault(); $('mok').click(); }
});
$('mskip').onclick = () => { $('minput').value = ''; $('mok').click(); };
$('mok').onclick = async () => {
  const v = $('minput').value.trim();
  const mode = modalMode;
  closeModal();
  try{
    if(mode === 'new'){
      const res = await (await fetch('/api/newroom',{method:'POST',
        headers:{'Content-Type':'application/json; charset=utf-8'},
        body:JSON.stringify({topic:v})})).json();
      if(res.error){ alert(res.error); return; }
      if(res.archive) pendingCounts = res.archive;
    } else {
      await fetch('/api/topic',{method:'POST',
        headers:{'Content-Type':'application/json; charset=utf-8'},
        body:JSON.stringify({topic:v})});
    }
  }catch(e){ alert('操作失败：' + e); }
  refresh();
};
$('ttlbtn').onclick = () => openModal('title');
$('stop2').onclick = () => post('/api/stop');

function render(s){
  $('go').disabled = s.running; $('next').disabled = s.running; $('stop').disabled = !s.running;
  let st = s.status || '';
  let waited = 0;
  if(s.running && s.wait_start) waited = Math.max(0, Math.floor(Date.now()/1000) - s.wait_start);

  // 顶部只在「没在跑」时显示状态；运行中的进度放到固定底栏，长会也能一眼看到
  $('status').innerHTML = s.running ? '' : esc(st);

  const rb = $('runbar');
  if(s.running){
    rb.classList.add('on');
    let line = st;
    if(waited) line += '（已等 ' + waited + ' 秒' + (s.wait_limit ? '，最多 ' + s.wait_limit + ' 秒就跳过' : '') + '）';
    $('runtext').textContent = line;
  } else {
    rb.classList.remove('on');
  }

  // 会议标题
  curTopic = (s.topic || '').trim();
  $('ttl').textContent = curTopic || '未命名会议';
  $('ttl').classList.toggle('empty', !curTopic);
  document.title = (curTopic ? curTopic + ' · ' : '') + '圆桌';
  $('filesbar').innerHTML = (s.files||[]).map(f =>
    '<span class="chip">'+esc(f.name)+' · '+f.size+' 字<b data-f="'+esc(f.name)+'">×</b></span>').join('');

  let html = '';
  // 话题已经在顶部标题条里，聊天区不再重复一张卡片
  s.messages.forEach((m, idx) => {
    let cls = 'm', meta;
    if(m.role === 'user'){
      cls = (m.name === '我') ? 'm me' : 'm guest';
      meta = esc(m.t);
    } else {
      if(m.error) cls = 'm err';
      meta = '第 '+m.round+' 轮 · <span class="mid">'+esc(m.model||'')+' · </span>'+esc(m.t);
    }
    const playBtn = (m.error || !m.text) ? '' : '<b class="play" data-i="'+idx+'" title="朗读这条">▶</b>';
    html += '<div class="'+cls+'" data-mid="'+idx+'"><div class="h"><span class="n">'+esc(m.name)+'</span>'
          + '<span class="r">'+meta+' '+playBtn+'</span></div>'
          + '<div class="t">'+esc(m.error ? ('⚠ '+m.error) : m.text)+'</div></div>';
  });
  if(!s.messages.length && !s.topic && !(s.files||[]).length)
    html = '<div style="color:var(--dim);padding:26px 0">用法：<br>① 底部选一个发言口说话 —— 人或外部 AI 都能各占一个口<br>② 点「接一轮」—— 模型依次回应<br>③ 挂附件 —— 每个模型都读得到<br><br>左下「＋」可以新增发言口，比如豆包。</div>';
  $('chat').innerHTML = html;

  if(lastCount < 0){ lastCount = s.messages.length; window.scrollTo(0, document.body.scrollHeight); stickBottom = true; }
  else if(s.messages.length > lastCount){
    lastCount = s.messages.length;
    if(stickBottom) window.scrollTo(0, document.body.scrollHeight);
  }

  // 新消息自动朗读（首次打开不读历史）
  if(seenLen < 0){ seenLen = s.messages.length; }
  else if(s.messages.length > seenLen){
    if(isAuto()){
      for(let i=seenLen;i<s.messages.length;i++){
        const m = s.messages[i];
        if(m.text && !m.error) enqueue(i);
      }
    }
    seenLen = s.messages.length;
  }
}

/* ---- 朗读队列：一条读完自动读下一条 ---- */
const Q = [];
let playing = false, curA = null, seenLen = -1;
/* 朗读默认一直开着；「静音」是个开关，关掉后新发言也不再读，按钮变色变字 */
let muted = (localStorage.getItem('rt_muted') === '1');
function isAuto(){ return !muted; }
function paintMute(){
  const b = $('hush'); if(!b) return;
  b.classList.toggle('muted', muted);
  b.textContent = muted ? '朗读' : '静音';   // 两个字，按钮宽度不跳
  b.title = muted ? '现在是静音，点一下开始朗读' : '点一下静音：停止朗读，之后的新发言也不读';
}
function highlight(i, on){
  const el = document.querySelector('.m[data-mid="'+i+'"]');
  if(el) el.classList.toggle('speaking', on);
}
function enqueue(i){ if(!Q.includes(i)) Q.push(i); pump(); }
function pump(){
  if(playing || !Q.length) return;
  const i = Q.shift();
  playing = true;
  curA = new Audio('/api/tts?i=' + i);
  highlight(i, true);
  const done = () => { playing = false; highlight(i, false); curA = null; pump(); };
  curA.onended = done;
  curA.onerror = done;
  curA.play().catch(() => {
    $('status').textContent = '这条读不出来（合成失败），看后端日志或换音色';
    done();
  });
}
function stopSpeak(){
  Q.length = 0;
  if(curA){ try{ curA.pause(); }catch(e){} curA = null; }
  document.querySelectorAll('.m.speaking').forEach(e => e.classList.remove('speaking'));
  playing = false;
}
if($('hush')) $('hush').onclick = () => {
  muted = !muted;
  localStorage.setItem('rt_muted', muted ? '1' : '0');
  if(muted) stopSpeak();
  paintMute();
  if(!muted && $('status')) $('status').textContent = '已恢复朗读：下一条发言会自动读';
};
$('chat').onclick = (e) => {
  const t = e.target;
  if(t && t.classList && t.classList.contains('play')){
    stopSpeak();
    enqueue(parseInt(t.getAttribute('data-i'), 10));
  }
};
paintMute();

$('filesbar').onclick = async (e) => {
  const name = e.target.getAttribute && e.target.getAttribute('data-f');
  if(!name) return;
  await post('/api/unfile',{name});
};
$('file').onchange = async (e) => {
  for(const f of Array.from(e.target.files||[])){
    if(f.size > 400000){ alert(f.name+' 太大（上限约 400KB 文本）'); continue; }
    await post('/api/upload',{name:f.name, text:await f.text()});
  }
  e.target.value='';
};
async function post(url, body){
  await fetch(url,{method:'POST',headers:{'Content-Type':'application/json; charset=utf-8'},body:JSON.stringify(body||{})});
  refresh();
}
/* ---- 谁先说 / 谁发言 ---- */
function orderArgs(){
  const boxes = [...document.querySelectorAll('#pick input')];
  const names = boxes.filter(x => x.checked).map(x => x.dataset.name);
  return {start_at: ($('startat') && $('startat').value) || '',
          only: (boxes.length && names.length === boxes.length) ? [] : names,
          nsel: names.length, total: boxes.length};
}
/* 启动前先把勾选推到服务端（手机电脑共用一套），启动请求本身不带 only */
async function pushSelect(){
  const a = orderArgs();
  try{
    await fetch('/api/select', {method:'POST', headers:{'Content-Type':'application/json; charset=utf-8'},
      body: JSON.stringify({only: a.only, start_at: a.start_at})});
  }catch(e){}
}
async function previewOrder(){
  const a = orderArgs();
  if (!a.total) return;
  if (!a.nsel) { $('ordernote').textContent = '⚠ 一个发言口都没勾，选一个'; return; }
  try{
    const q = new URLSearchParams({start_at: a.start_at, only: a.only.join(','), k: '0'});
    const r = await (await fetch('/api/order?' + q, {cache:'no-store'})).json();
    $('ordernote').textContent = '本轮顺序：' + r.order.join(' → ');
  }catch(e){ $('ordernote').textContent = ''; }
}
function paintChips(){
  document.querySelectorAll('#pick .spk').forEach(l => {
    const cb = l.querySelector('input');
    l.classList.toggle('on', cb.checked);
  });
}
/* 「从谁开始」：等长胶囊，单选 */
function buildStartGrid(active){
  const options = [{name:'', label:'自动顺序'}].concat(active.map(x => ({name:x.name, label:x.name})));
  $('startgrid').innerHTML = options.map(o =>
    '<label class="spk" data-start="' + esc(o.name) + '" title="' + esc(o.label) + '"><span class="spt">' + esc(o.label) + '</span></label>').join('');
  paintStart();
  $('startgrid').onclick = (e) => {
    const el = e.target.closest('.spk'); if (!el) return;
    $('startat').value = el.dataset.start || '';
    localStorage.setItem('rt_startat', $('startat').value);
    paintStart();
    syncChips(true); previewOrder();
  };
}
function paintStart(){
  const cur = ($('startat') && $('startat').value) || '';
  document.querySelectorAll('#startgrid .spk').forEach(el => {
    el.classList.toggle('on', (el.dataset.start || '') === cur);
  });
}
function selNames(){
  return [...document.querySelectorAll('#pick input')].filter(x => x.checked).map(x => x.dataset.name);
}
/* 勾选改到服务端存，手机和电脑共用一套：否则新设备默认全勾，一点「接一轮」就把没勾的也拉进来 */
function syncChips(push){
  paintChips();
  const boxes = [...document.querySelectorAll('#pick input')];
  const names = selNames();
  const only = (boxes.length && names.length === boxes.length) ? [] : names;
  localStorage.setItem('rt_only', JSON.stringify(names));
  if (push !== false){
    fetch('/api/select', {method:'POST', headers:{'Content-Type':'application/json; charset=utf-8'},
      body: JSON.stringify({only: only, start_at: ($('startat') && $('startat').value) || ''})}).catch(()=>{});
  }
}
function buildOrder(active, srvOnly, srvStart){
  const savedStart = srvStart || localStorage.getItem('rt_startat') || '';
  let savedOnly = null;
  if (srvOnly && srvOnly.length) { savedOnly = srvOnly; }
  else if (srvOnly && srvOnly.length === 0) { savedOnly = null; }   // 服务端说「全部」
  $('startat').innerHTML = '<option value="">自动顺序</option>'
    + active.map(x => '<option value="' + esc(x.name) + '">' + esc(x.name) + '</option>').join('');
  if (savedStart) $('startat').value = savedStart;
  buildStartGrid(active);
  $('pick').innerHTML = active.map(x =>
    '<label class="spk on" title="' + esc(x.name) + '"><input type="checkbox" data-name="' + esc(x.name) + '" checked><span class="spt">' + esc(x.name) + '</span></label>').join('');
  if (savedOnly){
    document.querySelectorAll('#pick input').forEach(cb => { cb.checked = savedOnly.includes(cb.dataset.name); });
  }
  paintChips();
  $('startat').onchange = () => { localStorage.setItem('rt_startat', $('startat').value); paintStart(); syncChips(true); previewOrder(); };
  $('pick').onchange = () => { syncChips(true); previewOrder(); };
  previewOrder();
}
$('pickall').onclick = () => {
  document.querySelectorAll('#pick input').forEach(cb => { cb.checked = true; });
  syncChips(true); previewOrder();
};
$('picknone').onclick = () => {
  document.querySelectorAll('#pick input').forEach(cb => { cb.checked = false; });
  syncChips(true); previewOrder();
};
/* 排序：↑↓ 调出场顺序，存服务端 */
let orderDraft = [];
function renderOrderList(){
  $('orderlist').innerHTML = orderDraft.map((n, i) =>
    '<div class="orow"><span class="oi">' + (i + 1) + '</span><span class="on" title="' + esc(n) + '">' + esc(n) + '</span>'
    + '<button class="ghost" data-i="' + i + '" data-d="-1">↑</button>'
    + '<button class="ghost" data-i="' + i + '" data-d="1">↓</button></div>').join('');
}
$('orderbtn').onclick = async () => {
  let st = {}, prov = {};
  try { st = await (await fetch('/api/state',{cache:'no-store'})).json(); } catch(e){}
  try { prov = await (await fetch('/api/providers',{cache:'no-store'})).json(); } catch(e){}
  const names = (prov.active || []).map(x => x.name);
  const saved = (st.order || []).filter(n => names.includes(n));
  orderDraft = saved.concat(names.filter(n => !saved.includes(n)));
  renderOrderList();
  $('maskorder').classList.remove('hide');
};
$('orderlist').onclick = (e) => {
  const b = e.target.closest('button'); if (!b) return;
  const i = parseInt(b.dataset.i, 10), d = parseInt(b.dataset.d, 10);
  const j = i + d;
  if (j < 0 || j >= orderDraft.length) return;
  const t = orderDraft[i]; orderDraft[i] = orderDraft[j]; orderDraft[j] = t;
  renderOrderList();
};
$('orderok').onclick = async () => {
  $('maskorder').classList.add('hide');
  try {
    await fetch('/api/order_set', {method:'POST', headers:{'Content-Type':'application/json; charset=utf-8'},
      body: JSON.stringify({order: orderDraft})});
  } catch(e){}
  previewOrder();
};
$('orderreset').onclick = async () => {
  $('maskorder').classList.add('hide');
  try {
    await fetch('/api/order_set', {method:'POST', headers:{'Content-Type':'application/json; charset=utf-8'},
      body: JSON.stringify({order: []})});
  } catch(e){}
  previewOrder();
};
$('maskorder').onclick = e => { if (e.target === $('maskorder')) $('maskorder').classList.add('hide'); };
/* 密钥：填一次存本机 _keys.json */
async function renderKeys(){
  let d = {keys: []};
  try { d = await (await fetch('/api/keys',{cache:'no-store'})).json(); } catch(e){}
  if (!d.keys.length){ $('keylist').innerHTML = '<div class="mdesc">providers.json 里还没有配置 key_env 的席位。</div>'; return; }
  $('keylist').innerHTML = d.keys.map(k => {
    const st = k.in_env ? '<span class="ks ok">环境变量已设置</span>'
              : (k.in_file ? '<span class="ks ok">已保存</span>' : (k.local ? '<span class="ks ok">本机端点，不需要</span>' : '<span class="ks miss">未配置</span>'));
    return '<div class="krow"><div class="kh"><span class="kn">' + esc(k.name) + '</span>'
      + '<span class="ke">' + esc(k.env) + '</span>' + st + '</div>'
      + '<div class="ki"><input type="password" data-env="' + esc(k.env) + '" placeholder="粘贴 key，留空保存=删除" autocomplete="off">'
      + '<button class="ghost" data-save="' + esc(k.env) + '">保存</button></div></div>';
  }).join('');
}
$('keybtn').onclick = async () => { await renderKeys(); $('maskkeys').classList.remove('hide'); };
$('keylist').onclick = async (e) => {
  const b = e.target.closest('button[data-save]'); if (!b) return;
  const env = b.dataset.save;
  const inp = document.querySelector('#keylist input[data-env="' + env.replace(/"/g, '\\"') + '"]');
  const val = inp ? inp.value : '';
  b.disabled = true; b.textContent = '…';
  try {
    await fetch('/api/keys', {method:'POST', headers:{'Content-Type':'application/json; charset=utf-8'},
      body: JSON.stringify({env: env, value: val})});
    if (inp) inp.value = '';
    await renderKeys();
    refresh();
  } catch(err){ alert('保存失败：' + err); }
  b.disabled = false;
};
$('maskkeys').onclick = e => { if (e.target === $('maskkeys')) $('maskkeys').classList.add('hide'); };
$('keyok').onclick = () => $('maskkeys').classList.add('hide');
/* 附件：点「附件」弹面板，可增可删 */
$('filebtn').onclick = () => { $('maskfile').classList.remove('hide'); };
$('maskfile').onclick = e => { if (e.target === $('maskfile')) $('maskfile').classList.add('hide'); };
$('filepick').onclick = () => $('file').click();
$('fileok').onclick = () => $('maskfile').classList.add('hide');
function canStart(){
  const a = orderArgs();
  if (!a.nsel) { alert('至少勾一个发言口'); return false; }
  return true;
}
$('go').onclick = async () => {
  if (!canStart()) return;
  await pushSelect();
  post('/api/start', {topic:$('topic').value.trim(), rounds:parseInt($('rounds').value||'1',10)});
};
$('next').onclick = async () => {
  if (!canStart()) return;
  await pushSelect();
  post('/api/start', {topic:$('topic').value.trim(), rounds:1});
};
$('stop').onclick = () => post('/api/stop');
$('reset').onclick = async () => {
  let s = {};
  try { s = await (await fetch('/api/state',{cache:'no-store'})).json(); } catch(e){}
  if (s.running) { alert('正在跑，先点「停止」再开新会'); return; }
  openModal('new', s);
};
/* ---- 发言框：多行、自动长高，Enter 换行，Ctrl/⌘+Enter 发送 ---- */
function growBox(){
  const el = $('mine'); if(!el) return;
  el.style.height = 'auto';
  const cap = Math.round(window.innerHeight * 0.34);
  const h = Math.min(el.scrollHeight, cap);
  el.style.height = h + 'px';
  el.style.overflowY = (el.scrollHeight > cap) ? 'auto' : 'hidden';
}
$('mine').addEventListener('input', growBox);
$('say').onclick = () => {
  const el = $('mine');
  const t = el.value.trim(); if(!t) return;
  el.value = ''; growBox();
  post('/api/say',{text:t, name:$('speaker').value||'我'});
};
$('mine').addEventListener('keydown', e => {
  if(e.key === 'Enter' && (e.ctrlKey || e.metaKey)){ e.preventDefault(); $('say').click(); }
});
$('topic').addEventListener('keydown', e => { if(e.key==='Enter'){ e.preventDefault(); $('next').click(); } });

/* ---- 尺寸：贴顶栏的偏移、底栏高度、手机键盘 ---- */
function layoutFix(){
  const b1 = document.querySelector('.bar'), ft = document.querySelector('footer');
  document.documentElement.style.setProperty('--h1', (b1 ? b1.offsetHeight : 57) + 'px');
  document.documentElement.style.setProperty('--foot', (ft ? ft.offsetHeight : 150) + 'px');
  growBox && growBox();
}
window.addEventListener('resize', layoutFix);
addEventListener('load', layoutFix);
if(window.visualViewport){
  const vv = window.visualViewport;
  const kb = () => {
    let off = Math.round(window.innerHeight - vv.height - vv.offsetTop);
    if(window.innerWidth > 760 || off < 120) off = 0;   // 只认真正的软键盘，不认地址栏变化
    document.documentElement.style.setProperty('--kb', off + 'px');
    if(off) window.scrollTo(0, document.body.scrollHeight);
    layoutFix();
  };
  vv.addEventListener('resize', kb); vv.addEventListener('scroll', kb); kb();
}
/* 「⋯」展开时自动回到顶部（否则发言一多就得手动往上翻），收起后回到原来的位置 */
let scrollBeforeMore = 0;
if($('more')) $('more').onclick = () => {
  const opening = !document.body.classList.contains('more');
  const narrow = window.innerWidth <= 760;
  if(opening && narrow) scrollBeforeMore = window.scrollY;
  document.body.classList.toggle('more');
  setTimeout(() => {
    layoutFix();
    if(!narrow) return;                       // 桌面就地把设置栏收起/展开，不动阅读位置
    try {
      window.scrollTo({top: opening ? 0 : scrollBeforeMore, behavior: 'auto'});
    } catch(e) {
      window.scrollTo(0, opening ? 0 : scrollBeforeMore);
    }
  }, 0);
};

/* ---- 新消息自动跟到底（你自己往上翻的时候不打扰） ---- */
let lastCount = -1, stickBottom = true;
window.addEventListener('scroll', () => {
  stickBottom = (window.innerHeight + window.scrollY) >= (document.body.scrollHeight - 160);
}, {passive:true});

/* 设置栏默认：宽屏展开、窄屏收起 */
const wideDefault = () => window.innerWidth > 760;
document.body.classList.toggle('more', wideDefault());
let wasWide = wideDefault();
window.addEventListener('resize', () => {
  const wide = wideDefault();
  if (wide === wasWide) return;
  wasWide = wide;
  document.body.classList.toggle('more', wide);
  layoutFix();
});

(async () => {
  renderSpeakers();
  const p = await (await fetch('/api/providers',{cache:'no-store'})).json();
  $('whotext').textContent = '出场：' + p.active.map(x=>x.name).join('  ·  ')
    + (p.skipped.length ? '    未配置：' + p.skipped.map(x=>x.name+'（'+x.reason+'）').join('；') : '');
  $('whobtn').onclick = () => {
    const open = $('who').classList.toggle('open');
    $('whobtn').textContent = open ? '收起' : '全部';
  };
  let s0 = {};
  try { s0 = await (await fetch('/api/state',{cache:'no-store'})).json(); } catch(e){}
  buildOrder(p.active || [], s0.only, s0.start_at);
  refresh();
  setInterval(refresh, 1200);
})();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "RoundTable/3.0"

    def log_message(self, fmt, *args):
        pass

    def _allowed(self):
        """只放行本机与私有网段：本机回环、10/8、172.16/12、192.168/16、169.254/16。"""
        ip = (self.client_address or ("",))[0]
        if ip in ("::1", "localhost") or ip.startswith("127."):
            return True
        parts = ip.split(".")
        if len(parts) == 4 and all(p.isdigit() for p in parts):
            a, b = int(parts[0]), int(parts[1])
            return (a == 10 or (a == 192 and b == 168) or (a == 172 and 16 <= b <= 31)
                    or (a == 169 and b == 254))
        return False

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        # 浏览器里的外部 AI 走跨域 fetch 时不会被拦
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self._send(200, {})

    def do_GET(self):
        if not self._allowed():
            self._send(403, {"error": "只允许本机与局域网访问"})
            return
        if not self._gate():
            return
        if self.path.startswith("/api/state"):
            with STATE_LOCK:
                d = dict(STATE)
            port = self.server.server_address[1]
            d["lan"] = ["http://%s:%d" % (ip, port) for ip in lan_ips()]
            self._send(200, d)
        elif self.path.startswith("/api/say_get"):
            # 给「只能打开网址、发不了 POST」的 AI 用：一条 GET 就能发言
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            text = (qs.get("text", [""])[0] or "").strip()
            name = (qs.get("name", ["外部AI"])[0] or "外部AI").strip()[:40] or "外部AI"
            uid = (qs.get("id", [""])[0] or "").strip()[:80]
            if not text:
                self._send(400, {"error": "text 为空"})
                return
            if uid:
                with STATE_LOCK:
                    if uid in SEEN_IDS:
                        self._send(200, {"ok": True, "dup": True, "round": STATE["rounds_done"]})
                        return
                    SEEN_IDS.append(uid)
                    if len(SEEN_IDS) > 300:
                        del SEEN_IDS[:-300]
            with STATE_LOCK:
                STATE["messages"].append({
                    "role": "user", "name": name, "model": "",
                    "round": STATE["rounds_done"], "text": text, "error": "",
                    "t": time.strftime("%H:%M:%S"),
                })
                save_state()
                rnd = STATE["rounds_done"]
            threading.Thread(target=synth_mp3, args=(text, name), daemon=True).start()
            self._send(200, {"ok": True, "round": rnd, "name": name})
        elif self.path.startswith("/api/brief"):
            port = self.server.server_address[1]
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                n = max(1, min(80, int(qs.get("n", ["16"])[0])))
            except Exception:
                n = 16
            with STATE_LOCK:
                topic = STATE["topic"]
                rnd = STATE["rounds_done"]
                msgs = [m for m in STATE["messages"] if not m.get("error")][-n:]
            lines = ["【话题】" + (topic or "（未设置）"),
                     "【进度】已到第 %d 轮" % rnd, "", "【最近 %d 条发言】" % len(msgs)]
            for m in msgs:
                lines.append("%s：%s" % (speaker_label(m), (m.get("text") or "").strip()))
            lines += ["", "【怎么发言】POST http://%s:%d/api/say"
                          % (self.headers.get("Host") or ("127.0.0.1:%d" % port), port),
                      '  头：Content-Type: application/json',
                      '  体：{"name": "你的名字", "text": "你要说的话"}',
                      '  返回 {"ok": true} 即成功。不要重复发同一条。']
            self._send(200, {"topic": topic, "round": rnd, "messages": msgs,
                             "text": "\n".join(lines)})
        elif self.path.startswith("/api/order"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            start_at = (qs.get("start_at", [""])[0] or "").strip()
            only = [x for x in (qs.get("only", [""])[0] or "").split(",") if x.strip()]
            try:
                k = int(qs.get("k", ["0"])[0])
            except Exception:
                k = 0
            cfg, active = load_config()
            self._send(200, {"order": [p["name"] for p in pick_order(active, start_at, only or None, k,
                                                                    STATE.get("order") or None)]})
        elif self.path.startswith("/api/keys"):
            cfg, active = load_config()
            saved = load_saved_keys()
            seen, rows = set(), []
            for p in cfg.get("providers", []):
                env = (p.get("key_env") or "").strip()
                if not env or env in seen:
                    continue
                seen.add(env)
                base = p.get("base_url", "")
                local = any(s in base for s in ("127.0.0.1", "localhost", "192.168.", "10."))
                rows.append({
                    "env": env,
                    "name": p.get("name", ""),
                    "local": local,
                    "in_env": bool((os.environ.get(env) or "").strip()),
                    "in_file": bool(saved.get(env)),
                })
            self._send(200, {"keys": rows})
        elif self.path.startswith("/api/providers"):
            cfg, active = load_config()
            skipped = [{"name": p["name"], "reason": p.get("_skip_reason", "")}
                       for p in cfg.get("providers", []) if p.get("_skip_reason")]
            self._send(200, {"active": [{"name": p["name"], "model": p.get("model", "")} for p in active],
                             "skipped": skipped})
        elif self.path.startswith("/api/voices"):
            cfg = load_voices()
            self._send(200, {"speakers": cfg.get("speakers", {}), "default": cfg.get("default", {})})
        elif self.path.startswith("/api/tts"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            idx = (qs.get("i", [""])[0] or "").strip()
            if idx.isdigit():
                with STATE_LOCK:
                    msgs = list(STATE["messages"])
                i = int(idx)
                if i < 0 or i >= len(msgs):
                    self._send(404, {"error": "没有这条消息"})
                    return
                m = msgs[i]
                text = (m.get("text") or "").strip()
                name = m.get("name") or HOST_NAME
            else:
                text = (qs.get("text", [""])[0] or "").strip()
                name = (qs.get("name", [HOST_NAME])[0] or HOST_NAME)
            if not text:
                self._send(400, {"error": "空文本"})
                return
            path, err = synth_mp3(text, name)
            if err:
                self._send(500, {"error": err})
                return
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except Exception as e:
                self._send(500, {"error": str(e)})
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(data)
        elif self.path == "/" or self.path.startswith("/index"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        else:
            self._send(404, {"error": "not found"})

    def _trusted_host(self):
        """请求是从本机/局域网直接来的，不是从公网隧道绕进来的。"""
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        if host in ("127.0.0.1", "localhost", "::1"):
            return True
        return any(host.startswith(p) for p in ("192.168.", "10.", "172.16.", "172.17.", "172.18.",
                                                "172.19.", "172.2", "172.30.", "172.31."))

    def _token_ok(self):
        want = load_token()
        if not want:
            return True
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        given = (qs.get("k", [""])[0] or self.headers.get("X-RoundTable-Token") or "").strip()
        return given == want

    def _gate(self):
        """返回 True 表示可以继续处理。"""
        if self._trusted_host() or self._token_ok():
            return True
        self._send(401, {"error": "需要口令：在地址后加 ?k=<口令>，或加请求头 X-RoundTable-Token"})
        return False

    def do_POST(self):
        if not self._allowed():
            self._send(403, {"error": "只允许本机与局域网访问"})
            return
        if not self._gate():
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = {}
        path = self.path

        if path.startswith("/api/keys"):
            env = (body.get("env") or "").strip()
            value = (body.get("value") or "").strip()
            try:
                allowed = {(p.get("key_env") or "").strip() for p in load_config()[0].get("providers", [])}
            except Exception:
                allowed = set()
            if not env or env not in allowed:
                self._send(400, {"error": "未知的密钥名"})
                return
            saved = load_saved_keys()
            if value:
                saved[env] = value
            else:
                saved.pop(env, None)
            save_saved_keys(saved)
            self._send(200, {"ok": True, "env": env, "has": bool(saved.get(env))})

        elif path.startswith("/api/order_set"):
            names = body.get("order") or []
            if isinstance(names, str):
                names = names.split(",")
            names = [str(x).strip() for x in names if str(x).strip()]
            with STATE_LOCK:
                STATE["order"] = names
                save_state()
            self._send(200, {"ok": True, "order": names})

        elif path.startswith("/api/topic"):
            topic = (body.get("topic") or "").strip()[:120]
            with STATE_LOCK:
                STATE["topic"] = topic
                save_state()
            self._send(200, {"ok": True, "topic": topic})

        elif path.startswith("/api/select"):
            with STATE_LOCK:
                raw_only = body.get("only") or []
                if isinstance(raw_only, str):
                    raw_only = raw_only.split(",")
                STATE["only"] = [str(x).strip() for x in raw_only if str(x).strip()]
                STATE["start_at"] = (body.get("start_at") or "").strip()
                save_state()
                picked = list(STATE["only"])
                start_at = STATE["start_at"]
            self._send(200, {"ok": True, "only": picked, "start_at": start_at})

        elif path.startswith("/api/start"):
            with STATE_LOCK:
                if STATE["running"]:
                    self._send(409, {"error": "正在跑"})
                    return
                topic = (body.get("topic") or "").strip()
                if topic:
                    STATE["topic"] = topic
                # 只有请求里明确带了 only/start_at 才覆盖；页面启动时不再带，用服务端存的那套
                if "only" in body:
                    raw_only = body.get("only") or []
                    if isinstance(raw_only, str):
                        raw_only = raw_only.split(",")
                    STATE["only"] = [str(x).strip() for x in raw_only if str(x).strip()]
                if "start_at" in body:
                    STATE["start_at"] = (body.get("start_at") or "").strip()
                only = list(STATE["only"])
                start_at = STATE["start_at"]
                save_state()
            rounds = max(1, min(20, int(body.get("rounds") or 1)))
            ok = start_rounds(rounds, start_at, only or None)
            self._send(200 if ok else 409, {"ok": ok})

        elif path.startswith("/api/newroom"):
            with STATE_LOCK:
                if STATE["running"]:
                    self._send(409, {"error": "正在跑，先点停止"})
                    return
            fn = archive_meeting("开新会议")
            new_topic = (body.get("topic") or "").strip()
            with STATE_LOCK:
                STATE.update({
                    "topic": new_topic,
                    "rounds_done": 0,
                    "messages": [],
                    "files": [],
                    "status": ("新会议开始（上一次已存档：%s）" % fn) if fn else "新会议开始",
                })
                save_state()
            self._send(200, {"ok": True, "archive": fn})

        elif path.startswith("/api/say"):
            text = (body.get("text") or "").strip()
            name = (body.get("name") or HOST_NAME).strip()[:40] or HOST_NAME
            if not text:
                self._send(400, {"error": "空话"})
                return
            with STATE_LOCK:
                STATE["messages"].append({
                    "role": "user", "name": name, "model": "",
                    "round": STATE["rounds_done"], "text": text, "error": "",
                    "t": time.strftime("%H:%M:%S"),
                })
                save_state()
            threading.Thread(target=synth_mp3, args=(text, name), daemon=True).start()
            self._send(200, {"ok": True})

        elif path.startswith("/api/upload"):
            name = (body.get("name") or "file").strip()[:120]
            text = body.get("text") or ""
            if not text:
                self._send(400, {"error": "空文件"})
                return
            with STATE_LOCK:
                STATE["files"] = [f for f in STATE["files"] if f["name"] != name]
                STATE["files"].append({"name": name, "size": len(text), "text": text})
                save_state()
            self._send(200, {"ok": True, "chars": len(text)})

        elif path.startswith("/api/unfile"):
            name = (body.get("name") or "").strip()
            with STATE_LOCK:
                STATE["files"] = [f for f in STATE["files"] if f["name"] != name]
                save_state()
            self._send(200, {"ok": True})

        elif path.startswith("/api/stop"):
            with STATE_LOCK:
                STATE["stopped"] = True
            self._send(200, {"ok": True})

        elif path.startswith("/api/reset"):
            with STATE_LOCK:
                if STATE["running"]:
                    STATE["stopped"] = True
                STATE.update({"topic": "", "rounds_done": 0, "status": "", "messages": [], "files": []})
                save_state()
            self._send(200, {"ok": True})

        else:
            self._send(404, {"error": "not found"})


def load_token():
    """公网访问用的口令；这个文件不存在就不校验（只靠私有网段限制）。"""
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def lan_ips():
    """本机的局域网 IPv4，给不在本机回环里的程序用。"""
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.168.1.1", 80))
            ips.append(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        pass
    return ips


def main():
    global TRANS_SYS
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8790
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    cfg, active = load_config()
    TRANS_SYS = cfg.get("system_prompt", DEFAULT_SYSTEM)
    load_state()
    print("圆桌 v3 启动", flush=True)
    print("  出场：" + ("、".join(p["name"] for p in active) if active else "（无）"), flush=True)
    if STATE["messages"]:
        print("  已恢复 %d 条记录" % len(STATE["messages"]), flush=True)
    print("  本机：http://127.0.0.1:%d" % port, flush=True)
    for ip in lan_ips():
        print("  局域网：http://%s:%d   （外部 AI、别的设备用这个）" % (ip, port), flush=True)
    tok = load_token()
    if tok:
        print("  公网口令：%s  （隧道进来的请求必须带 ?k=口令）" % tok, flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
