#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端薅羊毛雷达（GitHub Actions，每 30 分钟）。

来源（对应推文 10 个）：
  zhao-yang-mao  -> 直接运行其纯标准库 smzdm / v2ex / iqnew 采集脚本（MIT）
  freebie-radar  -> 采用其开源采集源清单的免登录公开源（GamerPower / V2EX free / 福利吧 RSS / Steam 100%）
  xianbao        -> 线报酷公开 MCP（/api/mcp，daily_digest + latest_deals）
  changedetection-> 自托管变化检测，Actions 无常驻：记录原因，本雷达以轮询+hash 替代
  price-monitor  -> 自托管价格监控，需关注清单+买手邀请码：未配置，记录原因
  valusee        -> 自托管比价/保价，需商品需求：未配置，记录原因
  linuxdo        -> LINUX DO 福利区 RSS（Cloudflare，用 curl 抓）
  free-for-dev   -> README 解析 + 每日 diff
  openrouter     -> 官方 models API 筛零价模型 + diff
  epic           -> 官方 freeGamesPromotions API 解析当前/即将免费

输出（仓库根目录）：
  data/latest.json            本次完整快照
  data/YYYY-MM-DD.json        当日累积（new_items / alerts / runs）
  alerts/latest.json          最近 72h 未过期的提醒（手机端拉取后推送）
  alerts/YYYY-MM-DD.json      当日新增提醒
  state/seen.json             跨轮去重
  state/free_for_dev.json     免费服务清单基线
  state/openrouter.json       免费模型基线
  state/repos.json            工具仓库 release 缓存（每天最多查 1 次 GitHub API）

所有数据均为公开信息，不含任何凭据。仅使用标准库 + curl。
"""
import glob
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

CST = timezone(timedelta(hours=8))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
STATE = os.path.join(ROOT, "state")
ALERTS = os.path.join(ROOT, "alerts")
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 wool-radar/1.0")
GH_API = "https://api.github.com"
XIANBAO_MCP = "https://new.xianbao.fun/api/mcp"
MAX_ITEMS = 450
MAX_ALERTS_PER_RUN = 8
BAD_WORDS = ("已结束", "已失效", "已抢光", "已下架", "活动结束", "已过期", "领完即止",
             "已无", "过期", "已领完")
STRONG_WORDS = ("免费领", "免费送", "0元", "0.01", "零元", "抽奖", "兑换码", "立减金",
                "红包", "限时", "限量", "秒杀", "白嫖", "免单", "一分钱", "学生认证",
                "免费试用", "免费额度", "会员", "年卡", "月卡", "免费")
TRUST_ORDER = {"epic": 0, "xianbao": 1, "zym": 2, "freebie-radar": 3, "linuxdo": 4,
               "openrouter": 5, "free_for_dev": 6}

TOOL_REPOS = {
    "changedetection": {
        "repo": "dgtlmoon/changedetection.io",
        "name": "ChangeDetection.io",
        "url": "https://github.com/dgtlmoon/changedetection.io",
        "note": ("自托管网页变化监控（需持久 DB + 浏览器，部分源需 FlareSolverr）；"
                 "Actions 无常驻不部署。本雷达每 30 分钟轮询 + seen 去重即为轻量替代。"),
    },
    "price-monitor": {
        "repo": "Kumagt/price-monitor",
        "name": "Price Monitor 电商价格监控",
        "url": "https://github.com/Kumagt/price-monitor",
        "note": ("自托管价格监控，需商品关注清单与买手 API 邀请码（MAISHOU_INVITE_CODE）；"
                 "当前未配置关注清单/邀请码，未部署。"),
    },
    "valusee": {
        "repo": "biheto/ValuSee",
        "name": "ValuSee 见值",
        "url": "https://github.com/biheto/ValuSee",
        "note": ("FastAPI + React + 浏览器扩展的自托管比价/保价工具，需要具体商品链接/截图/需求；"
                 "当前未配置商品，未部署（在线体验 valusee.com）。"),
    },
}


# ---------------------------------------------------------------- utilities
def now_cst():
    return datetime.now(CST)


def iso(dt):
    if dt is None:
        return None
    if isinstance(dt, str):
        dt = parse_iso(dt)
        if dt is None:
            return None
    if isinstance(dt, (int, float)):
        return datetime.fromtimestamp(dt, CST).isoformat(timespec="seconds")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CST)
    return dt.astimezone(CST).isoformat(timespec="seconds")


def parse_iso(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CST)
        return dt
    except Exception:
        return None


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1, sort_keys=False)
        fh.write("\n")
    os.replace(tmp, path)


def curl_text(url, timeout=40, data=None, headers=None):
    cmd = ["curl", "-fsSL", "--compressed", "-m", str(timeout), "-A", UA]
    for k, v in (headers or {}).items():
        cmd += ["-H", "%s: %s" % (k, v)]
    if data is not None:
        cmd += ["-X", "POST", "-H", "Content-Type: application/json", "--data-binary", data]
    cmd.append(url)
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 15)
    if p.returncode != 0:
        raise RuntimeError("curl rc=%s %s" % (p.returncode, (p.stderr or "").strip()[:160]))
    return p.stdout


def curl_json(url, timeout=40, headers=None):
    return json.loads(curl_text(url, timeout=timeout, headers=headers))


def gh_get(path, timeout=30):
    req = urllib.request.Request(GH_API + path, headers={
        "User-Agent": "wool-radar/1.0", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def mcp_call(name, arguments):
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": name, "arguments": arguments}}).encode()
    last = None
    for _ in range(3):
        try:
            req = urllib.request.Request(XIANBAO_MCP, data=payload, headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "User-Agent": "wool-radar/1.0"})
            with urllib.request.urlopen(req, timeout=45) as resp:
                body = json.loads(resp.read())
            if body.get("error"):
                raise RuntimeError("MCP error: %s" % str(body["error"])[:160])
            res = body.get("result") or {}
            if res.get("isError"):
                txt = " ".join(c.get("text", "") for c in res.get("content", []))
                raise RuntimeError("MCP tool error: %s" % txt[:160])
            if res.get("structuredContent") is not None:
                return res["structuredContent"]
            for c in res.get("content", []):
                if c.get("type") == "text":
                    try:
                        return json.loads(c["text"])
                    except Exception:
                        return {"text": c["text"]}
            return {}
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(2)
    raise last


def canon_url(url):
    if not url:
        return ""
    try:
        u = urllib.parse.urlsplit(url.strip())
        q = [(k, v) for k, v in urllib.parse.parse_qsl(u.query)
             if not k.lower().startswith("utm_") and k.lower() not in ("spm", "ref", "share_token")]
        return urllib.parse.urlunsplit((u.scheme, u.netloc.lower(), u.path.rstrip("/"),
                                        urllib.parse.urlencode(q), ""))
    except Exception:
        return url


def title_key(title):
    t = (title or "").lower()
    t = re.sub(r"[\s\W_]+", "", t, flags=re.UNICODE)
    return t[:60]


def strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def epoch(v):
    try:
        n = float(v)
        if n > 1e12:
            n /= 1000.0
        return n
    except Exception:
        return None


def make_item(source, title, url, uid=None, summary="", price=None, published=None,
              expires=None, tags=None, notify=False, reason="", confidence="high"):
    title = strip_html(title)[:200]
    url = (url or "").strip()
    if uid is None:
        uid = source + ":" + hashlib.sha1((canon_url(url) or title_key(title)).encode()).hexdigest()[:16]
    return {
        "uid": uid, "source": source, "title": title, "url": url,
        "summary": strip_html(summary)[:240], "price": price,
        "published_at": iso(published) if published else None,
        "expires_at": iso(expires) if expires else None,
        "tags": tags or [], "notify": bool(notify), "reason": reason,
        "confidence": confidence,
    }


def is_bad(title):
    t = title or ""
    return any(w in t for w in BAD_WORDS)


def strong_keyword(title):
    t = title or ""
    return [w for w in STRONG_WORDS if w in t]


def source_result(sid, name, kind, url, items=None, ok=True, status="ok", note="", meta=None):
    return {"id": sid, "name": name, "kind": kind, "url": url, "ok": ok, "status": status,
            "note": note, "items": items or [], "meta": meta or {},
            "fetched_at": iso(now_cst())}


# ---------------------------------------------------------------- sources
def fetch_zhao_yang_mao(now):
    """找羊毛 Skill：直接运行其 MIT 许可的纯标准库采集脚本。"""
    items, errors, submeta = [], [], {}
    tmp = tempfile.mkdtemp(prefix="zym-")
    try:
        tgz = os.path.join(tmp, "repo.tgz")
        cmd = ["curl", "-fsSL", "-m", "60", "-o", tgz,
               "https://codeload.github.com/gyf2026/zhao-yang-mao/tar.gz/refs/heads/main"]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=80)
        if p.returncode != 0:
            raise RuntimeError("下载 zhao-yang-mao 失败: %s" % (p.stderr or "").strip()[:120])
        subprocess.run(["tar", "xzf", tgz, "-C", tmp], check=True, timeout=60)
        roots = glob.glob(os.path.join(tmp, "zhao-yang-mao-*"))
        if not roots:
            raise RuntimeError("解压后未找到源码目录")
        root = roots[0]
        subs = [
            ("smzdm", ["python3", "scripts/smzdm_feed.py", "--channel", "all", "--page", "1"], 72),
            ("v2ex", ["python3", "scripts/v2ex_feed.py"], 48),
            ("iqnew", ["python3", "scripts/iqnew_feed.py"], 48),
        ]
        for sub, argv, max_age in subs:
            try:
                p = subprocess.run(argv, cwd=root, capture_output=True, text=True, timeout=90)
                if p.returncode != 0:
                    raise RuntimeError("rc=%s %s" % (p.returncode, (p.stderr or "").strip()[:120]))
                raw = p.stdout.strip()
                start = raw.find("[")
                if start < 0:
                    raise RuntimeError("输出非 JSON: %s" % raw[:100])
                arr = json.loads(raw[start:])
                if not isinstance(arr, list):
                    raise RuntimeError("输出不是列表")
                kept = 0
                for r in arr[:60]:
                    age = r.get("age_hours")
                    if isinstance(age, (int, float)) and age > max_age:
                        continue
                    title = r.get("title") or ""
                    if not title or is_bad(title):
                        continue
                    if sub == "smzdm":
                        it = make_item("zym", title, r.get("link") or r.get("url"),
                                       uid="zym:smzdm:%s" % r.get("id"), summary=r.get("desc", ""),
                                       price=r.get("price"), tags=["smzdm", r.get("mall", "")],
                                       published=None, notify=True,
                                       reason="值得买好价")
                    elif sub == "v2ex":
                        it = make_item("zym", title, r.get("url"),
                                       uid="zym:v2ex:%s" % r.get("id"), summary=r.get("content", ""),
                                       tags=["v2ex", r.get("node", "")], published=r.get("created"),
                                       notify=True, reason="V2EX 优惠节点")
                    else:
                        it = make_item("zym", title, r.get("url"),
                                       uid="zym:iqnew:%s" % r.get("id"),
                                       tags=["iqnew"] + list(r.get("hints") or []),
                                       published=r.get("date"), notify=True,
                                       reason="爱Q生活网")
                    if it["url"]:
                        items.append(it)
                        kept += 1
                submeta[sub] = {"count": len(arr), "kept": kept}
            except Exception as exc:  # noqa: BLE001
                errors.append("%s: %s" % (sub, str(exc)[:120]))
                submeta[sub] = {"error": str(exc)[:160]}
    except Exception as exc:  # noqa: BLE001
        errors.insert(0, str(exc)[:160])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if errors:
        note = "子源错误: " + "; ".join(errors)
    else:
        note = "smzdm/v2ex/iqnew 三个脚本正常"
    return source_result(
        "zhao-yang-mao", "找羊毛 Skill（smzdm/V2EX/爱Q）", "feed",
        "https://github.com/gyf2026/zhao-yang-mao", items,
        ok=len(items) > 0, status="ok" if items else "error",
        note=note, meta={"subs": submeta, "license": "MIT"})


def fetch_xianbao(now):
    """线报酷公开 MCP：daily_digest + latest_deals。"""
    items, errs = [], []
    meta = {}
    try:
        digest = mcp_call("xianbao_daily_digest", {"top_n": 12})
        meta["low_scanned"] = digest.get("low_scanned")
        for r in digest.get("low") or []:
            title = r.get("title") or ""
            if not title or is_bad(title):
                continue
            items.append(make_item(
                "xianbao", title, r.get("url"), uid="xianbao:%s" % r.get("id"),
                price=r.get("price"), published=r.get("published_at"),
                tags=["低位", str(r.get("verdict") or "")], notify=True,
                reason="线报酷低位(%s)" % r.get("verdict")))
        for r in digest.get("hot") or []:
            title = r.get("title") or ""
            if not title or is_bad(title):
                continue
            cat = (r.get("category") or {}).get("name", "")
            items.append(make_item(
                "xianbao", title, r.get("url"), uid="xianbao:%s" % r.get("id"),
                summary="评论 %s" % r.get("comments", 0), published=r.get("published_at"),
                tags=["热榜", cat], notify=True, reason="线报酷热榜"))
        for r in digest.get("latest") or []:
            title = r.get("title") or ""
            if not title or is_bad(title):
                continue
            cat = (r.get("category") or {}).get("name", "")
            items.append(make_item(
                "xianbao", title, r.get("url"), uid="xianbao:%s" % r.get("id"),
                summary=r.get("content", ""), price=r.get("price"),
                published=r.get("published_at"), tags=["最新", cat],
                notify=True, reason="线报酷最新"))
        meta["digest_counts"] = {k: len(digest.get(k) or []) for k in ("low", "hot", "latest")}
    except Exception as exc:  # noqa: BLE001
        errs.append("digest: %s" % str(exc)[:120])
    try:
        deals = mcp_call("xianbao_latest_deals", {"size": 20})
        for r in deals.get("items") or []:
            title = r.get("title") or ""
            if not title or is_bad(title):
                continue
            items.append(make_item(
                "xianbao", title, r.get("url"), uid="xianbao:%s" % r.get("id"),
                summary=r.get("content", ""), price=r.get("price"),
                published=r.get("shijianchuo") or r.get("published_at"),
                tags=["最新", r.get("catename", "")], notify=True,
                reason="线报酷最新线报"))
        meta["latest_deals"] = len(deals.get("items") or [])
    except Exception as exc:  # noqa: BLE001
        errs.append("latest_deals: %s" % str(exc)[:120])
    # 同源去重
    seen_uid = set()
    uniq = []
    for it in items:
        if it["uid"] in seen_uid:
            continue
        seen_uid.add(it["uid"])
        uniq.append(it)
    return source_result(
        "xianbao", "线报酷 MCP", "feed", "https://new.xianbao.fun/agent.html", uniq,
        ok=len(uniq) > 0, status="ok" if uniq else "error",
        note="; ".join(errs) if errs else "MCP /api/mcp（公开只读，120 次/分）",
        meta=meta)


def fetch_linuxdo(now):
    url = "https://linux.do/c/welfare/36.rss"
    try:
        raw = curl_text(url, timeout=35)
        items = []
        for block in re.findall(r"<item>(.*?)</item>", raw, re.S):
            t = re.search(r"<title>(.*?)</title>", block, re.S)
            l = re.search(r"<link>(.*?)</link>", block, re.S)
            d = re.search(r"<pubDate>(.*?)</pubDate>", block, re.S)
            desc = re.search(r"<description>(.*?)</description>", block, re.S)
            title = html.unescape(t.group(1).strip()) if t else ""
            link = l.group(1).strip() if l else ""
            if not title or not link or is_bad(title):
                continue
            pub = None
            if d:
                try:
                    pub = parsedate_to_datetime(d.group(1).strip())
                except Exception:
                    pub = None
            if pub and (now - pub).total_seconds() > 72 * 3600:
                continue
            items.append(make_item(
                "linuxdo", title, link, summary=strip_html(desc.group(1)) if desc else "",
                published=pub, tags=["linux.do", "福利"], notify=True,
                reason="LINUX DO 福利区"))
        return source_result(
            "linuxdo", "LINUX DO 福利区", "feed", "https://linux.do/c/welfare/36",
            items[:30], ok=len(items) > 0, status="ok" if items else "error",
            note="RSS（Cloudflare，curl 抓取）", meta={"rss_items": len(items)})
    except Exception as exc:  # noqa: BLE001
        return source_result("linuxdo", "LINUX DO 福利区", "feed", "https://linux.do/c/welfare/36",
                             [], ok=False, status="error", note=str(exc)[:160])


def fetch_free_for_dev(now, state):
    url = "https://raw.githubusercontent.com/ripienaar/free-for-dev/master/README.md"
    try:
        md = curl_text(url, timeout=35)
        entries = []
        section = ""
        for line in md.splitlines():
            if line.startswith("## "):
                section = line[3:].strip()
                continue
            m = re.match(r"^\s*[-*]\s+\[([^\]]+)\]\(([^)]+)\)\s*[-–—:]\s*(.+)$", line)
            if not m:
                continue
            title, link, desc = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
            if not title or not link.startswith("http"):
                continue
            entries.append({"title": title, "url": link, "desc": strip_html(desc)[:200],
                            "section": section})
        keys = sorted({title_key(e["title"]) + "|" + canon_url(e["url"]) for e in entries})
        prev = set(state.get("keys") or [])
        baseline = not prev
        new_entries = [] if baseline else [e for e in entries
                                          if (title_key(e["title"]) + "|" + canon_url(e["url"])) not in prev]
        state.clear()
        state.update({"keys": keys, "updated_at": iso(now), "total": len(entries)})
        items = [make_item("free_for_dev", e["title"], e["url"], summary=e["desc"],
                           tags=["free-for-dev", e["section"]], notify=False,
                           reason="免费服务清单新增", confidence="high")
                 for e in new_entries[:40]]
        secs = {}
        for e in entries:
            secs[e["section"]] = secs.get(e["section"], 0) + 1
        top = sorted(secs.items(), key=lambda kv: -kv[1])[:10]
        return source_result(
            "free-for-dev", "Free for Dev", "list", "https://github.com/ripienaar/free-for-dev",
            items, ok=True, status="ok",
            note="README 解析，%s" % ("首次建立基线" if baseline else "新增 %d 条" % len(new_entries)),
            meta={"total": len(entries), "sections": len(secs), "top_sections": top,
                  "new": len(new_entries), "baseline": baseline})
    except Exception as exc:  # noqa: BLE001
        return source_result("free-for-dev", "Free for Dev", "list",
                             "https://github.com/ripienaar/free-for-dev", [], ok=False,
                             status="error", note=str(exc)[:160])


def fetch_openrouter(now, state):
    url = "https://openrouter.ai/api/v1/models"
    try:
        d = curl_json(url, timeout=40)
        models = d.get("data") or []
        free = []
        for m in models:
            p = m.get("pricing") or {}
            try:
                prompt = float(p.get("prompt") or 0)
                completion = float(p.get("completion") or 0)
                request = float(p.get("request") or 0)
            except Exception:
                continue
            if prompt == 0 and completion == 0 and request == 0:
                free.append(m)
        cur = sorted(m["id"] for m in free)
        prev = set(state.get("ids") or [])
        baseline = not prev
        added = [] if baseline else [i for i in cur if i not in prev]
        removed = [] if baseline else sorted(i for i in prev if i not in cur)
        state.clear()
        state.update({"ids": cur, "updated_at": iso(now)})
        items = []
        for m in free:
            mid = m["id"]
            created = m.get("created")
            if created:
                try:
                    created = datetime.fromtimestamp(int(created), CST)
                except Exception:
                    created = None
            is_new = mid in added
            items.append(make_item(
                "openrouter", m.get("name") or mid,
                "https://openrouter.ai/%s" % mid, uid="openrouter:%s" % mid,
                summary="context %s" % m.get("context_length", "?"),
                published=created, tags=["免费模型"] + (["新增"] if is_new else []),
                notify=is_new, reason="OpenRouter 新增免费模型"))
        return source_result(
            "openrouter", "OpenRouter 免费模型", "list",
            "https://openrouter.ai/collections/free-models", items, ok=True, status="ok",
            note="API 零价筛选，共 %d 个免费模型%s" % (
                len(free), "（首次基线）" if baseline else "，新增 %d" % len(added)),
            meta={"total_models": len(models), "free": len(free), "added": added,
                  "removed": removed, "baseline": baseline})
    except Exception as exc:  # noqa: BLE001
        return source_result("openrouter", "OpenRouter 免费模型", "list",
                             "https://openrouter.ai/collections/free-models", [], ok=False,
                             status="error", note=str(exc)[:160])


def fetch_epic(now):
    url = ("https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
           "?locale=zh-CN&country=CN&allowCountries=CN")
    try:
        d = curl_json(url, timeout=35)
        els = d["data"]["Catalog"]["searchStore"]["elements"]
        items = []
        for e in els:
            title = e.get("title") or ""
            slug = e.get("urlSlug") or ""
            if not title or not slug:
                continue
            promos = e.get("promotions") or {}
            cur, up = [], []
            for group in promos.get("promotionalOffers") or []:
                cur.extend(group.get("promotionalOffers") or [])
            for group in promos.get("upcomingPromotionalOffers") or []:
                up.extend(group.get("promotionalOffers") or [])
            now_ts = now.timestamp()
            link = "https://store.epicgames.com/zh-CN/p/%s" % slug
            active = None
            for o in cur:
                s, en = parse_iso(o.get("startDate")), parse_iso(o.get("endDate"))
                if s and en and s.timestamp() <= now_ts <= en.timestamp():
                    active = (s, en)
                    break
            if active:
                start, end = active
                items.append(make_item(
                    "epic", title, link, uid="epic:%s" % slug,
                    summary=e.get("description", ""), published=start, expires=end,
                    tags=["Epic", "当前免费"], notify=True,
                    reason="Epic 限时免费（至 %s）" % end.astimezone(CST).strftime("%m-%d %H:%M")))
                continue
            for o in up:
                s, en = parse_iso(o.get("startDate")), parse_iso(o.get("endDate"))
                if not s or not en or en.timestamp() < now_ts:
                    continue
                soon = (s.timestamp() - now_ts) <= 36 * 3600
                items.append(make_item(
                    "epic", title, link, uid="epic:%s" % slug,
                    summary=e.get("description", ""), published=s, expires=en,
                    tags=["Epic", "即将免费"], notify=soon,
                    reason="Epic 即将免费（%s 开始）" % s.astimezone(CST).strftime("%m-%d %H:%M")))
                break
        return source_result(
            "epic", "Epic 免费游戏", "feed",
            "https://store.epicgames.com/zh-CN/free-games", items, ok=True, status="ok",
            note="官方 freeGamesPromotions API：当前/即将免费",
            meta={"elements": len(els)})
    except Exception as exc:  # noqa: BLE001
        return source_result("epic", "Epic 免费游戏", "feed",
                             "https://store.epicgames.com/zh-CN/free-games", [], ok=False,
                             status="error", note=str(exc)[:160])


def fetch_freebie_radar(now):
    """Freebie Radar 开源采集源（免登录公开源）：GamerPower / V2EX free / 福利吧 RSS / Steam 100%。"""
    items, errors, submeta = [], [], {}

    def gamer_dt(s):
        if not s:
            return None
        try:
            return parse_iso(str(s).strip().replace(" ", "T") + "+00:00")
        except Exception:
            return None

    # 1) GamerPower：当前有效 PC 游戏赠送
    try:
        arr = curl_json("https://www.gamerpower.com/api/giveaways?platform=pc&type=game", timeout=35)
        arr = arr if isinstance(arr, list) else []
        kept = 0
        for g in arr:
            title = g.get("title") or ""
            if not title or is_bad(title):
                continue
            if (g.get("status") or "").lower() != "active":
                continue
            end = gamer_dt(g.get("end_date"))
            if end and end < now:
                continue
            link = g.get("open_giveaway_url") or g.get("gamerpower_url") or ""
            if not link:
                continue
            # 去掉 GamerPower 的平台后缀，便于与 Epic 等官方源按标题去重
            title = re.sub(r"\s*\([^)]*\)\s*Giveaway$", "", title).strip() or title
            items.append(make_item(
                "freebie-radar", title, link, uid="freebie:gamerpower:%s" % g.get("id"),
                summary=g.get("description", ""), price=g.get("worth"),
                published=gamer_dt(g.get("published_date")), expires=end,
                tags=["GamerPower", (g.get("platforms") or "PC").split(",")[0].strip()],
                notify=True, reason="GamerPower 限时免费"))
            kept += 1
        submeta["gamerpower"] = {"count": len(arr), "kept": kept}
    except Exception as exc:  # noqa: BLE001
        errors.append("gamerpower: %s" % str(exc)[:100])
        submeta["gamerpower"] = {"error": str(exc)[:140]}

    # 2) V2EX 免费赠送节点（与 zhao-yang-mao 的 deals 节点不同）
    try:
        arr = curl_json("https://www.v2ex.com/api/topics/show.json?node_name=free", timeout=35)
        arr = arr if isinstance(arr, list) else []
        kept = 0
        for t in arr:
            title = t.get("title") or ""
            if not title or is_bad(title):
                continue
            created = epoch(t.get("created"))
            if created and (now.timestamp() - created) > 30 * 86400:
                continue
            items.append(make_item(
                "freebie-radar", title, t.get("url"), uid="freebie:v2ex:%s" % t.get("id"),
                summary=t.get("content", ""), published=created,
                tags=["V2EX", "free"], notify=bool(strong_keyword(title)),
                reason="V2EX 免费赠送"))
            kept += 1
        submeta["v2ex_free"] = {"count": len(arr), "kept": kept}
    except Exception as exc:  # noqa: BLE001
        errors.append("v2ex_free: %s" % str(exc)[:100])
        submeta["v2ex_free"] = {"error": str(exc)[:140]}

    # 3) 福利吧 RSS：只保留优惠/福利关键词条目
    try:
        raw = curl_text("https://fuliba.net/feed", timeout=35)
        kw = ("免费", "福利", "会员", "优惠", "券", "红包", "领", "0元", "折扣",
              "限时", "抽奖", "降价", "好价", "特价", "秒杀")
        total, kept = 0, 0
        for block in re.findall(r"<item[^>]*>(.*?)</item>", raw, re.S):
            total += 1
            t = re.search(r"<title>(.*?)</title>", block, re.S)
            l = re.search(r"<link>(.*?)</link>", block, re.S)
            d = re.search(r"<pubDate>(.*?)</pubDate>", block, re.S)
            desc = re.search(r"<description>(.*?)</description>", block, re.S)
            title = html.unescape((t.group(1) if t else "").strip())
            title = re.sub(r"^<!\[CDATA\[|\]\]>$", "", title).strip()
            link = (l.group(1).strip() if l else "")
            if not title or not link or is_bad(title):
                continue
            if not any(k in title for k in kw):
                continue
            pub = None
            if d:
                try:
                    pub = parsedate_to_datetime(d.group(1).strip())
                except Exception:
                    pub = None
            if pub and (now - pub).total_seconds() > 7 * 86400:
                continue
            items.append(make_item(
                "freebie-radar", title, link,
                uid="freebie:fuliba:%s" % hashlib.sha1(link.encode()).hexdigest()[:12],
                summary=strip_html(desc.group(1)) if desc else "", published=pub,
                tags=["福利吧"], notify=True, reason="福利吧优惠"))
            kept += 1
        submeta["fuliba"] = {"count": total, "kept": kept}
    except Exception as exc:  # noqa: BLE001
        errors.append("fuliba: %s" % str(exc)[:100])
        submeta["fuliba"] = {"error": str(exc)[:140]}

    # 4) Steam 商店 100% 折扣（限时免费入库）
    try:
        d = curl_json("https://store.steampowered.com/api/featuredcategories?cc=cn&l=schinese",
                      timeout=35)
        specs = ((d.get("specials") or {}).get("items") or [])
        kept = 0
        for g in specs:
            if g.get("discount_percent") != 100:
                continue
            name = g.get("name") or ""
            if not name or is_bad(name):
                continue
            link = "https://store.steampowered.com/app/%s/" % g.get("id")
            items.append(make_item(
                "freebie-radar", name + "（Steam 限免）", link,
                uid="freebie:steam:%s" % g.get("id"), tags=["Steam", "100% off"],
                notify=True, reason="Steam 限时免费"))
            kept += 1
        submeta["steam"] = {"count": len(specs), "kept": kept}
    except Exception as exc:  # noqa: BLE001
        errors.append("steam: %s" % str(exc)[:100])
        submeta["steam"] = {"error": str(exc)[:140]}

    ok = len(errors) < 4
    note = ("GamerPower / V2EX free / 福利吧 / Steam 公开源" if not errors
            else "子源错误: " + "; ".join(errors))
    return source_result(
        "freebie-radar", "Freebie Radar 开源采集源", "feed",
        "https://github.com/ZiChuanLan/freebie-radar", items,
        ok=ok, status="ok" if ok else "error", note=note,
        meta={"subs": submeta})


def fetch_tool_repos(now, state):
    """自托管工具类来源：Actions 不部署，记录原因；每天最多查一次 release。"""
    out = []
    day = now.astimezone(CST).strftime("%Y-%m-%d")
    for sid, meta in TOOL_REPOS.items():
        cached = state.get(sid) or {}
        if cached.get("checked_date") != day:
            try:
                rel = gh_get("/repos/%s/releases/latest" % meta["repo"])
                cached = {"checked_date": day, "tag": rel.get("tag_name"),
                          "published_at": rel.get("published_at"),
                          "html_url": rel.get("html_url")}
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    cached = {"checked_date": day, "tag": None,
                              "note": "no release", "html_url": meta["url"]}
                else:
                    cached = dict(cached, checked_date=day,
                                  error="GitHub API %s" % exc.code)
            except Exception as exc:  # noqa: BLE001
                cached = dict(cached, checked_date=day, error=str(exc)[:100])
            state[sid] = cached
        out.append(source_result(
            sid, meta["name"], "tool", meta["url"], [], ok=True, status="tool_only",
            note=meta["note"] + ("｜最新 release: %s" % cached.get("tag")
                                 if cached.get("tag") else ""),
            meta=cached))
    return out


# ---------------------------------------------------------------- main
def main():
    os.makedirs(DATA, exist_ok=True)
    os.makedirs(STATE, exist_ok=True)
    os.makedirs(ALERTS, exist_ok=True)
    now = now_cst()
    today = now.strftime("%Y-%m-%d")

    seen = load_json(os.path.join(STATE, "seen.json"), {})
    ffd_state = load_json(os.path.join(STATE, "free_for_dev.json"), {})
    or_state = load_json(os.path.join(STATE, "openrouter.json"), {})
    repos_state = load_json(os.path.join(STATE, "repos.json"), {})
    is_baseline = len(seen) == 0

    sources = []
    for fn in (
        lambda: fetch_epic(now),
        lambda: fetch_xianbao(now),
        lambda: fetch_zhao_yang_mao(now),
        lambda: fetch_linuxdo(now),
        lambda: fetch_freebie_radar(now),
        lambda: fetch_openrouter(now, or_state),
        lambda: fetch_free_for_dev(now, ffd_state),
    ):
        try:
            sources.append(fn())
        except Exception as exc:  # noqa: BLE001
            sources.append({"id": "unknown", "name": "unknown", "kind": "feed",
                            "url": "", "ok": False, "status": "error",
                            "note": str(exc)[:160], "items": [], "meta": {},
                            "fetched_at": iso(now)})
    sources.extend(fetch_tool_repos(now, repos_state))

    # ---- 合并、过滤、跨源去重
    all_items, url_seen, title_seen = [], set(), set()
    for src in sorted(sources, key=lambda s: TRUST_ORDER.get(s["id"], 99)):
        kept = []
        for it in src.get("items", []):
            title = it.get("title") or ""
            if not title or is_bad(title):
                continue
            exp = parse_iso(it.get("expires_at"))
            if exp and exp < now:
                continue
            cu = canon_url(it.get("url"))
            tk = title_key(title)
            if cu and cu in url_seen:
                continue
            if tk and tk in title_seen:
                continue
            if cu:
                url_seen.add(cu)
            if tk:
                title_seen.add(tk)
            kept.append(it)
        src["items"] = kept[:50]
        src["count"] = len(src["items"])
        all_items.extend(src["items"])

    # 排序：限时/免费优先，其次发布时间倒序
    def rank(it):
        pub = parse_iso(it.get("published_at"))
        return (0 if "当前免费" in it.get("tags", []) else 1,
                -(pub.timestamp() if pub else 0))
    all_items.sort(key=rank)
    all_items = all_items[:MAX_ITEMS]

    # ---- seen / new / alerts
    new_items, alerts = [], []
    for it in all_items:
        uid = it["uid"]
        prev = seen.get(uid)
        first_seen = prev.get("first_seen") if prev else iso(now)
        is_new = prev is None
        it["first_seen"] = first_seen
        it["is_new"] = is_new
        seen[uid] = {"first_seen": first_seen, "last_seen": iso(now),
                     "source": it["source"], "title": it["title"][:100],
                     "url": it["url"][:200]}
        if is_new:
            new_items.append(it)
        if not it.get("notify"):
            continue
        kw = strong_keyword(it["title"])
        pub = parse_iso(it.get("published_at"))
        fresh = (pub is None) or ((now - pub).total_seconds() <= 24 * 3600)
        is_epic = it["source"] == "epic"
        is_or = it["source"] == "openrouter"
        if not (is_epic or is_or or (kw and fresh)):
            continue
        if is_baseline and not (is_epic or is_or) and len(alerts) >= 3:
            continue
        reason = it.get("reason") or "新发现"
        if kw and not (is_epic or is_or):
            reason = "%s（%s）" % (reason, "/".join(kw[:2]))
        alerts.append({"id": uid, "uid": uid, "source": it["source"],
                       "title": it["title"], "url": it["url"],
                       "reason": reason, "expires_at": it.get("expires_at"),
                       "first_seen": first_seen, "date": today})

    # 提醒排序与限流：Epic > OpenRouter 新增 > 关键词
    prio = {"epic": 0, "xianbao": 1, "zym": 2, "linuxdo": 3, "openrouter": 4}
    alerts.sort(key=lambda a: (prio.get(a["source"], 9), a["first_seen"]))
    alerts = alerts[:MAX_ALERTS_PER_RUN]

    # 累积 alerts/latest.json（72h 内、未过期）
    old_alerts = load_json(os.path.join(ALERTS, "latest.json"), {}).get("alerts", [])
    merged = {a["id"]: a for a in old_alerts}
    for a in alerts:
        merged[a["id"]] = a
    keep = []
    for a in merged.values():
        fs = parse_iso(a.get("first_seen"))
        ex = parse_iso(a.get("expires_at"))
        if ex and ex < now:
            continue
        if fs and (now - fs).total_seconds() > 72 * 3600:
            continue
        keep.append(a)
    keep.sort(key=lambda a: a.get("first_seen", ""), reverse=True)
    keep = keep[:100]
    save_json(os.path.join(ALERTS, "latest.json"),
              {"generated_at": iso(now), "alerts": keep})
    save_json(os.path.join(ALERTS, "%s.json" % today),
              {"date": today, "generated_at": iso(now), "alerts": alerts})

    # 清理 30 天前的按日文件
    cutoff = (now - timedelta(days=30)).strftime("%Y-%m-%d")
    for folder in (DATA, ALERTS):
        for fn in os.listdir(folder):
            m = re.match(r"^(\d{4}-\d{2}-\d{2})\.json$", fn)
            if m and m.group(1) < cutoff:
                try:
                    os.remove(os.path.join(folder, fn))
                except OSError:
                    pass

    # seen 清理 30 天未见
    for uid in list(seen.keys()):
        ls = parse_iso(seen[uid].get("last_seen"))
        if ls and (now - ls).total_seconds() > 30 * 86400:
            del seen[uid]
    save_json(os.path.join(STATE, "seen.json"), seen)
    save_json(os.path.join(STATE, "free_for_dev.json"), ffd_state)
    save_json(os.path.join(STATE, "openrouter.json"), or_state)
    save_json(os.path.join(STATE, "repos.json"), repos_state)

    # 本次快照
    stats = {
        "total": len(all_items),
        "new": len(new_items),
        "alerts": len(alerts),
        "ok_sources": sum(1 for s in sources if s["ok"]),
        "sources": len(sources),
        "by_source": {s["id"]: s.get("count", 0) for s in sources},
    }
    snap = {
        "date": today,
        "generated_at": iso(now),
        "timezone": "Asia/Shanghai",
        "baseline": is_baseline,
        "sources": sources,
        "items": all_items,
        "new_items": new_items,
        "alerts": alerts,
        "stats": stats,
    }
    save_json(os.path.join(DATA, "latest.json"), snap)

    day_path = os.path.join(DATA, "%s.json" % today)
    day = load_json(day_path, {"date": today, "new_items": [], "alerts": [], "runs": []})
    merged_new = {it["uid"]: it for it in (day.get("new_items") or [])}
    for it in new_items:
        merged_new.setdefault(it["uid"], it)
    merged_alerts = {a["id"]: a for a in (day.get("alerts") or [])}
    for a in alerts:
        merged_alerts.setdefault(a["id"], a)
    runs = (day.get("runs") or []) + [{
        "at": iso(now), "new": len(new_items), "alerts": len(alerts),
        "ok_sources": stats["ok_sources"], "total": stats["total"]}]
    day.update({
        "date": today,
        "generated_at": iso(now),
        "sources": sources,
        "items": all_items,
        "new_items": list(merged_new.values())[:500],
        "alerts": list(merged_alerts.values())[:200],
        "runs": runs[-48:],
        "stats": stats,
    })
    save_json(day_path, day)

    print("[wool-radar] %s total=%d new=%d alerts=%d ok=%d/%d" % (
        iso(now), stats["total"], stats["new"], stats["alerts"],
        stats["ok_sources"], stats["sources"]))
    for s in sources:
        print("  %-15s %-9s count=%-3s %s" % (
            s["id"], s["status"], s.get("count", 0), (s.get("note") or "")[:110]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
