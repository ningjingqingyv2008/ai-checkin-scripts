#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 每日签到（Buddy 加油站）+ 可选 Buddy 旅行奖励
适用于青龙面板，仅用 Python 标准库。

凭据来源（按优先级）：
  1. 环境变量 WB_CRED_FILE 指定的凭据 JSON 文件
  2. CodeBuddy CLI 登录后写出的凭据文件（Linux 默认路径自动探测）

接口（逆向自桌面端，参考社区公开资料）：
  POST {endpoint}/v2/billing/meter/checkin-activity-status   查询签到状态
  POST {endpoint}/v2/billing/meter/daily-checkin             领取今日积分
  GET  https://www.workbuddy.cn/activity/growth/buddy/travel/status  旅行状态
  POST https://www.workbuddy.cn/activity/growth/buddy/travel/claim   领旅行奖励
  POST https://www.workbuddy.cn/activity/growth/buddy/travel/depart  派出旅行

幂等设计：先查状态，已签/已领直接跳过；服务端状态是唯一权威。
凭据只读不写；输出自动脱敏，token 不会出现在日志里。

退出码：0 = 成功/已签过；1 = 失败（凭据缺失/过期/接口异常）。
"""

import base64
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request

# ---------- 配置（可用环境变量覆盖） ----------
WB_CRED_FILE = os.environ.get("WB_CRED_FILE", "")
WB_TRAVEL = os.environ.get("WB_TRAVEL", "0") not in ("0", "false", "no", "off")  # 旅行接口需桌面端凭据，默认关闭（要开：环境变量 WB_TRAVEL=1）
WB_NOTIFY = os.environ.get("WB_NOTIFY", "1") not in ("0", "false", "no", "off")
REQUEST_TIMEOUT = 30

# 候选端点：依次尝试，取第一个能正常响应业务码的
DEFAULT_CANDIDATES = [
    "https://copilot.tencent.com",
    "https://www.workbuddy.cn",
    "https://www.codebuddy.cn",
]
TRAVEL_ENDPOINT = "https://www.workbuddy.cn"

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# CLI / 桌面端凭据文件的可能位置
CRED_CANDIDATES = [
    WB_CRED_FILE,
    "/ql/data/config/wb_cred.info",
    os.path.expanduser("~/.local/share/CodeBuddyExtension/Data/Public/auth/Tencent-Cloud.coding-copilot.info"),
    os.path.expanduser("~/.workbuddy/auth/workbuddy-desktop.info"),
    os.path.join(os.environ.get("LOCALAPPDATA", "") or "/nonexistent",
                 "CodeBuddyExtension", "Data", "Public", "auth", "workbuddy-desktop.info"),
]

_sensitive = set()


def _redact(text):
    for v in _sensitive:
        if v and len(v) > 12:
            text = text.replace(v, "***")
    return text


def log(msg):
    print(_redact(str(msg)), flush=True)


# ---------- 凭据 ----------
def find_cred_file():
    for p in CRED_CANDIDATES:
        if p and os.path.isfile(p):
            return p
    return None


def load_session():
    path = find_cred_file()
    if not path:
        raise RuntimeError(
            "未找到凭据文件。请在服务器上用 CodeBuddy CLI 登录一次，"
            "或设置环境变量 WB_CRED_FILE 指向凭据 JSON")
    with open(path, "r", encoding="utf-8") as f:
        session = json.load(f)
    auth = session.get("auth") or {}
    token = auth.get("accessToken")
    if isinstance(token, dict):
        raise RuntimeError(
            "凭据文件里的 accessToken 是加密信封格式，服务器端无法解密；"
            "请使用 CLI 明文凭据（重新 codebuddy 登录），或换用明文版凭据文件")
    if not isinstance(token, str) or not token:
        raise RuntimeError("凭据文件缺少 accessToken")
    if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
        raise RuntimeError("accessToken 格式异常")
    _sensitive.add(token)
    rt = auth.get("refreshToken")
    if isinstance(rt, str) and rt:
        _sensitive.add(rt)
    return session, token


def session_endpoint(session):
    auth = session.get("auth") or {}
    domain = (auth.get("domain") or "").casefold()
    mapping = {
        "www.workbuddy.ai": "https://www.workbuddy.ai",
        "www.codebuddy.ai": "https://www.codebuddy.ai",
        "www.workbuddy.cn": "https://www.workbuddy.cn",
        "www.codebuddy.cn": "https://www.codebuddy.cn",
        "copilot.tencent.com": "https://copilot.tencent.com",
    }
    explicit = auth.get("endpoint")
    if isinstance(explicit, str) and explicit.startswith("https://"):
        return [explicit.rstrip("/")]
    if domain in mapping:
        # 凭据域名优先，其余作候选兜底
        rest = [c for c in DEFAULT_CANDIDATES if c != mapping[domain]]
        return [mapping[domain]] + rest
    return list(DEFAULT_CANDIDATES)


# ---------- HTTP ----------
def http_json(url, token, body=None, method=None):
    """返回 (http_status, business_obj_or_None)。HTTPError 也读 body。"""
    data = json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else None)
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data is not None else "GET"))
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", BROWSER_UA)
    req.add_header("Accept", "application/json")
    if url.startswith("https://www.workbuddy.cn"):
        req.add_header("Origin", "https://www.workbuddy.cn")
        req.add_header("Referer", "https://www.workbuddy.cn/")
    raw = None
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as e:
        raw = (e.read() or b"").decode("utf-8", "replace")
        status = e.code
    except Exception as e:
        return -1, {"_net_error": str(e)}
    obj = None
    try:
        obj = json.loads(raw)
    except Exception:
        obj = {"_raw": (raw or "")[:200]}
    return status, obj


def bfs_find(obj, keys):
    """广度优先按候选键名取值（不同接口字段名有别名）。"""
    if not isinstance(obj, dict):
        return None
    queue = [obj]
    while queue:
        cur = queue.pop(0)
        for k in keys:
            if k in cur and cur[k] not in (None, ""):
                return cur[k]
        for v in cur.values():
            if isinstance(v, dict):
                queue.append(v)
            elif isinstance(v, list):
                queue.extend(x for x in v if isinstance(x, dict))
    return None


# ---------- 签到 ----------
def do_checkin(token, endpoints):
    status_keys = ("today_checked_in", "todayCheckin", "checked_in", "todayCheckedIn")
    credit_keys = ("credit", "daily_credit", "today_credit", "score", "points")
    streak_keys = ("streak_days", "continuedays", "streak")
    total_keys = ("total_credits", "totalpoints", "total", "totalCredits")

    last_err = ""
    for ep in endpoints:
        st, obj = http_json(ep + "/v2/billing/meter/checkin-activity-status", token, method="POST")
        if st == -1:
            last_err = obj.get("_net_error", "network")
            continue
        if st in (401, 403):
            return {"result": "AUTH_EXPIRED", "msg": "登录态已失效(HTTP %d)，请重新登录 CLI" % st}
        if isinstance(obj, dict) and obj.get("_raw") and "code" not in obj:
            last_err = "非业务响应 HTTP %d" % st
            continue
        # 这个端点能用，记住它
        log("使用端点: %s" % ep)
        checked = bool(bfs_find(obj, status_keys))
        streak = bfs_find(obj, streak_keys)
        season_end = bfs_find(obj, ("end_time", "endTime", "endDate"))

        if checked:
            return {"result": "already", "msg": "今日已签到", "streak": streak,
                    "season_end": season_end, "ep": ep}

        st2, obj2 = http_json(ep + "/v2/billing/meter/daily-checkin", token, method="POST")
        code = obj2.get("code") if isinstance(obj2, dict) else None
        if st2 in (401, 403):
            return {"result": "AUTH_EXPIRED", "msg": "登录态已失效(HTTP %d)" % st2}
        if code == 0:
            credit = bfs_find(obj2, credit_keys) or 100
            streak2 = bfs_find(obj2, streak_keys) or streak
            return {"result": "success", "msg": "签到成功 +%s" % credit,
                    "credit": credit, "streak": streak2, "season_end": season_end, "ep": ep}
        if code == 10001:
            return {"result": "already", "msg": "今日已签到", "streak": streak,
                    "season_end": season_end, "ep": ep}
        msg = bfs_find(obj2, ("message", "msg", "error")) or ("HTTP %d" % st2)
        return {"result": "fail", "msg": "签到接口返回 code=%s %s" % (code, msg)}
    return {"result": "fail", "msg": "所有端点均不可用，最后错误: %s" % last_err}


# ---------- 余额 ----------
def fetch_balance(token, ep):
    """查询账号剩余积分总额（/billing/meter/get-user-resource-summary → TotalCredits）。"""
    if not ep:
        return None
    try:
        st, obj = http_json(ep + "/billing/meter/get-user-resource-summary",
                            token, method="POST")
        if st in (401, 403):
            return None
        v = bfs_find(obj, ("TotalCredits", "totalCredits", "total_credits"))
        if v not in (None, ""):
            try:
                fv = float(v)
                return int(fv) if fv == int(fv) else round(fv, 2)
            except (TypeError, ValueError):
                return v
    except Exception:
        pass
    return None


# ---------- Buddy 旅行（可选加分项） ----------
def do_travel(token):
    base = TRAVEL_ENDPOINT
    out = []
    st, obj = http_json(base + "/activity/growth/buddy/travel/status", token)
    if st in (401, 403):
        return "旅行: 登录态失效"
    state = bfs_find(obj, ("state", "status", "travel_state"))
    if state is None:
        return "旅行: 无状态(可能未参与该活动)"
    state = str(state)
    if state == "arrived":
        st2, obj2 = http_json(base + "/activity/growth/buddy/travel/claim", token, method="POST")
        code2 = obj2.get("code") if isinstance(obj2, dict) else None
        if code2 == 0 or st2 == 200:
            got = bfs_find(obj2, ("credit", "score", "points", "reward")) or "?"
            out.append("旅行奖励已领 +%s" % got)
        else:
            out.append("旅行奖励领取未成功(code=%s)" % code2)
        # 领完回读状态再决定是否派出
        st, obj = http_json(base + "/activity/growth/buddy/travel/status", token)
        state = str(bfs_find(obj, ("state", "status", "travel_state")) or "")
    if state == "idle":
        limit = bfs_find(obj, ("daily_limit_reached", "dailyLimitReached"))
        if limit:
            out.append("今日旅行名额已用完")
        else:
            loc = bfs_find(obj, ("location_id", "locations", "unlocked_locations"))
            loc_id = 1
            if isinstance(loc, list) and loc:
                pick = random.choice(loc)
                loc_id = pick.get("id") if isinstance(pick, dict) else pick
            elif isinstance(loc, int):
                loc_id = loc
            st3, obj3 = http_json(base + "/activity/growth/buddy/travel/depart", token,
                                  body={"location_id": loc_id}, method="POST")
            code3 = obj3.get("code") if isinstance(obj3, dict) else None
            if code3 == 0 or st3 == 200:
                out.append("已派出 Buddy(地点%s)，回来后下次运行领取" % loc_id)
            else:
                out.append("派出未成功(code=%s)" % code3)
    elif state == "traveling":
        out.append("Buddy 旅行中，等下次运行领取")
    return "旅行: " + ("；".join(out) if out else state)


# ---------- 通知 ----------
def send_notify(title, content):
    if not WB_NOTIFY:
        return
    try:
        # 发件名称独立设置为 WorkBuddy签到助手（notify.py 在 import 时读环境变量，
        # 必须在 import 前覆盖，且不影响 TRAE/豆包脚本的全局 SMTP_NAME）
        os.environ["SMTP_NAME"] = "WorkBuddy签到助手"
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from notify import send  # noqa
        send(title, content)
    except Exception as e:
        log("通知发送失败(不影响签到): %s" % e)


def main():
    lines = []
    code = 0
    try:
        session, token = load_session()
        endpoints = session_endpoint(session)
        r = do_checkin(token, endpoints)
        if r["result"] == "AUTH_EXPIRED":
            lines.append("❌ " + r["msg"])
            code = 1
        elif r["result"] in ("success", "already"):
            icon = "✅" if r["result"] == "success" else "☑️"
            line = "%s %s" % (icon, r["msg"])
            if r.get("streak") not in (None, ""):
                line += "（连续 %s 天）" % r["streak"]
            lines.append(line)
            if r.get("season_end"):
                lines.append("本期活动截止: %s" % r["season_end"])
            bal = fetch_balance(token, r.get("ep"))
            if bal is not None:
                lines.append("💰 当前余额: %s 积分" % bal)
            if WB_TRAVEL:
                try:
                    lines.append(do_travel(token))
                except Exception as e:
                    lines.append("旅行环节异常(不影响签到): %s" % e)
        else:
            lines.append("❌ " + r["msg"])
            code = 1
    except RuntimeError as e:
        lines.append("❌ %s" % e)
        code = 1
    except Exception as e:
        lines.append("❌ 未预期异常: %r" % e)
        code = 1

    report = "\n".join(lines)
    log(report)
    send_notify("WorkBuddy 每日签到", report)
    sys.exit(code)


if __name__ == "__main__":
    main()
