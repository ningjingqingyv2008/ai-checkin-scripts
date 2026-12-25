#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
豆包每日签到（青龙面板版，纯标准库 + 同目录 abogus.py）

机制（2026-12-15 修正）：
  豆包有两套每日奖励：
  1) 登录幸运积分（80-150）：当日登录自动发，GET /chat/ 即可（本脚本保留此动作）
  2) 活动页「每日签到」+200 额度：必须调 POST /alice/ug/campaign/landing/checkin，
     且请求需带字节安全 SDK 的 msToken + a_bogus 签名（a_bogus 由 abogus.py 纯 Python 计算，
     算法来自 LAVARONG/DoubaoWork2API，2026-12-09 已在线验证服务端认可脚本签名）。
  只发一次领取请求、不重试（失败尝试可能让账号被短暂锁定）；领取报错后回查状态，真签上按成功处理。

凭据：环境变量 DOUBAO_COOKIE（整串）或 DOUBAO_COOKIE_FILE（Cookie 文本文件路径，默认 /ql/data/config/doubao_cookie.txt）
web_id 缓存在 Cookie 同目录 doubao_web_id.txt（设备身份稳定，没有则向 mcs 注册一个）。
退出码：0 = 成功（含今日已签）  1 = 失败（Cookie 失效/领取失败/网络错误）
"""
import gzip
import json
import os
import random
import sys
import time
import uuid
import urllib.request
import urllib.error
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from abogus import ABogus, AID as WEB_AID  # noqa: E402

GROUP = "pc_incentive_task_mvp_v3"
ACTIVITY_URL = "https://www.doubao.com/pc/agent-explore?enter_method=fixed_entry"
BASE = "https://www.doubao.com/alice/ug/campaign/"
DETAIL_URL = BASE + "v3/detail/"
CHECKIN_URL = BASE + "landing/checkin"
MCS_WEBID_URL = "https://mcs.doubao.com/webid"
PROBE_URL = "https://www.doubao.com/samantha/user/preference/get"
TEA_APP_ID = 582478
OK_CODES = ("0", "200")
WEB_VERSION = "5.76.40"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36 SamanthaDoubao/2.37.16")


def log(msg):
    print(msg, flush=True)


def load_cookie():
    c = os.environ.get("DOUBAO_COOKIE", "").strip()
    if c:
        return c
    path = os.environ.get("DOUBAO_COOKIE_FILE", "/ql/data/config/doubao_cookie.txt")
    if not os.path.exists(path):
        raise RuntimeError("找不到 Cookie 文件: " + path)
    cookie = open(path, encoding="utf-8").read().strip()
    if "sessionid" not in cookie:
        raise RuntimeError("Cookie 里没有 sessionid 字段，登录态无效，需重新导出")
    return cookie


def http(method, url, cookie, ua, body=None, referer=ACTIVITY_URL):
    headers = {
        "User-Agent": ua,
        "Cookie": cookie,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": "https://www.doubao.com",
        "Referer": referer,
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "agw-js-conv": "str",
    }
    data = None
    if body is not None:
        data = body.encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        raw, hdrs, status = resp.read(), resp.headers, resp.status
    except urllib.error.HTTPError as e:
        raw, hdrs, status = e.read(), e.headers, e.code
    if hdrs.get("Content-Encoding") == "gzip":
        raw = gzip.decompress(raw)
    return status, hdrs, raw


def post_json(url, cookie, ua, obj):
    body = json.dumps(obj, separators=(",", ":"))
    status, hdrs, raw = http("POST", url, cookie, ua, body)
    try:
        return json.loads(raw.decode("utf-8")), hdrs
    except Exception:
        raise RuntimeError("响应不是 JSON (HTTP %s): %s" % (status, raw[:200]))


def enc(v):  # 同 JS encodeURIComponent；签名与实际发送的查询串必须一字不差
    return quote(v, safe="-_.!~*'()")


def build_query(web_id):
    params = [
        ("version_code", "20800"), ("language", "zh"), ("device_platform", "web"),
        ("doubao_device_platform", "web"), ("aid", str(WEB_AID)), ("os", ""), ("real_aid", str(WEB_AID)),
        ("pkg_type", "release_version"), ("device_id", ""), ("pc_version", "2.38.7"),
        ("doubao_pc_version", WEB_VERSION), ("web_id", web_id), ("tea_uuid", web_id),
        ("region", ""), ("sys_region", ""), ("samantha_web", "1"), ("web_platform", "desktop"),
        ("use-olympus-account", "1"), ("web_tab_id", str(uuid.uuid4())),
        ("runtime_version", WEB_VERSION), ("runtime", "web"),
    ]
    return "&".join("%s=%s" % (k, enc(v)) for k, v in params)


def get_web_id(cookie, ua, cache_path):
    if os.path.exists(cache_path):
        wid = open(cache_path, encoding="utf-8").read().strip()
        if wid:
            return wid
    body = json.dumps({"app_id": TEA_APP_ID, "url": ACTIVITY_URL, "user_agent": ua,
                       "referer": "", "user_unique_id": ""}, separators=(",", ":"))
    _, _, raw = http("POST", MCS_WEBID_URL, cookie, ua, body)
    web_id = str(json.loads(raw.decode("utf-8")).get("web_id") or "")
    if not web_id:
        raise RuntimeError("注册 web_id 失败: %s" % raw[:150])
    try:
        open(cache_path, "w", encoding="utf-8").write(web_id)
    except OSError:
        pass
    log("🆔 已注册并缓存 web_id")
    return web_id


def parse_status(j):
    if str(j.get("code")) not in OK_CODES:
        raise RuntimeError("查询活动状态失败: code=%s msg=%s（Cookie 可能已失效）" % (
            j.get("code"), j.get("msg") or j.get("message")))
    data = j.get("data") or {}
    total = (data.get("progress") or {}).get("total_amount")
    for t in data.get("tasks") or []:
        if t.get("campaign_code") == "daily_signin":
            return t.get("daily_checkin") or {}, total
    raise RuntimeError("活动详情中未找到每日签到任务（活动可能已结束或改版）")


def print_status(st, total):
    amt = (st.get("reward") or {}).get("reward_amount")
    log("📊 今日已签到: %s | 连续: %s 天 | 累计: %s 天 | 上次签到: %s | 每日奖励: %s 额度 | 活动累计: %s 额度" % (
        "是" if st.get("checked_in_today") else "否",
        st.get("continuous_days"), st.get("total_days"), st.get("last_checkin_date"), amt, total))


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def send_notify(title, content):
    """邮件推送简洁报告（与 WorkBuddy/TRA E 脚本同款，不再发原始日志）。"""
    try:
        # notify.py 在 import 时读环境变量，必须在 import 前覆盖全局 SMTP_NAME
        os.environ["SMTP_NAME"] = "豆包签到助手"
        from notify import send  # noqa
        send(title, content)
        log("📧 [邮件] 推送成功")
    except Exception as e:
        log("📧 [邮件] 推送失败(不影响签到): %s" % e)


def fmt_status(st, total):
    amt = (st.get("reward") or {}).get("reward_amount")
    return "连续: %s 天 | 累计: %s 天 | 每日奖励: %s 额度 | 活动累计: %s 额度" % (
        st.get("continuous_days"), st.get("total_days"), amt, total)


def main():
    cookie = load_cookie()
    ua = UA + " SamanExplorer"  # 活动页在客户端里的 UA，签名也用同一个
    cookie_file = os.environ.get("DOUBAO_COOKIE_FILE", "/ql/data/config/doubao_cookie.txt")
    cache = os.path.join(os.path.dirname(cookie_file), "doubao_web_id.txt")

    log("📡 [豆包] 模拟 PC 端访问 doubao.com（登录幸运积分）...")
    try:
        status, _, raw = http("GET", "https://www.doubao.com/chat/", cookie, UA,
                              referer="https://www.doubao.com/chat/")
        log("✅ GET /chat/ => HTTP %s（页面 %d KB）" % (status, len(raw) // 1024))
    except Exception as e:
        log("⚠️ /chat/ 访问异常（不阻断签到）: %s" % e)

    log("🔍 登录态探针 ...")
    try:
        pj, _ = post_json(PROBE_URL, cookie, UA, {})
        pcode = pj.get("code")
        if pcode == 710012001:
            log("❌ code=710012001 豆包登录已过期，Cookie 已失效，今日签到中止！")
            log("🔧 修复方法（约 2 分钟）：① 电脑浏览器打开 doubao.com 并登录豆包")
            log("🔧 ② 按 F12 → 网络/Network → 按 F5 刷新 → 点第一条请求 → 请求标头里找到 Cookie: 一行，复制整串值（必须含 sessionid=）")
            log("🔧 ③ 青龙面板 → 环境变量 → 编辑 DOUBAO_COOKIE，粘贴新值保存 → 手动运行本任务验证")
            send_notify("豆包每日签到", "🕒 时间: %s\n❌ 豆包登录已过期（Cookie 失效），今日签到未执行\n🔧 请更新环境变量 DOUBAO_COOKIE 后手动运行本任务验证" % now())
            return 1
        log("✅ 登录态探针 code=%s" % pcode)
    except Exception as e:
        log("⚠️ 探针异常（不阻断签到）: %s" % e)

    web_id = get_web_id(cookie, ua, cache)
    query = build_query(web_id)

    log("🔍 查询每日签到活动状态 ...")
    j, hdrs = post_json(DETAIL_URL + "?" + query, cookie, ua, {"campaign_group_code": GROUP})
    st, total = parse_status(j)
    print_status(st, total)
    if st.get("checked_in_today"):
        log("✅ 今天已领取过签到额度，无需重复领取")
        send_notify("豆包每日签到", "🕒 时间: %s\n☑️ 今日已签到，无需重复领取\n📊 %s" % (now(), fmt_status(st, total)))
        return 0

    ms_token = hdrs.get("x-ms-token", "")
    if ms_token:
        query += "&msToken=" + enc(ms_token)
    log("✍️ 今日未签到，脚本自算 a_bogus 签名后领取（仅尝试一次）...")
    time.sleep(random.uniform(2.0, 4.0))  # 真人从打开页面到点击总要几秒
    t0 = time.monotonic()
    try:
        j2, hdrs2 = post_json(CHECKIN_URL + "?" + query + "&a_bogus=" + enc(ABogus(ua).get_value(query, body=json.dumps({"scene": GROUP}, separators=(",", ":")))),
                              cookie, ua, {"scene": GROUP})
        cost = int((time.monotonic() - t0) * 1000)
        data = j2.get("data") or {}
        if str(j2.get("code")) in OK_CODES and data.get("checked_in"):
            log("🎉 签到成功！连续 %s 天（reward_status=%s, idempotent=%s）" % (
                data.get("continuous_days"), data.get("reward_status"), data.get("idempotent")))
        else:
            raise RuntimeError("领取失败: %s %dms logid=%s msToken=%s" % (
                json.dumps(j2, ensure_ascii=False)[:200], cost, hdrs2.get("x-tt-logid", ""),
                ("%d位" % len(ms_token)) if ms_token else "无"))
    except Exception as e:
        # 领取报错不代表没成功：回查一次状态，真签上按成功处理
        log("⚠️ %s" % e)
        j3, _ = post_json(DETAIL_URL + "?" + build_query(web_id), cookie, ua, {"campaign_group_code": GROUP})
        st3, total3 = parse_status(j3)
        if st3.get("checked_in_today"):
            log("✅ 领取接口报错，但状态显示今天已签到，按成功处理")
            print_status(st3, total3)
            send_notify("豆包每日签到", "🕒 时间: %s\n🎉 签到成功！（领取接口报错，回查状态已签上）\n📊 %s" % (now(), fmt_status(st3, total3)))
            return 0
        log("❌ 今日签到未成功。请稍后在豆包客户端手动点签到卡片（失败尝试可能使账号短暂锁定，请勿高频重试）")
        send_notify("豆包每日签到", "🕒 时间: %s\n❌ 今日签到未成功（领取接口报错且回查未签上）\n🔧 请稍后在豆包客户端手动点签到卡片，勿高频重试" % now())
        return 1

    j4, _ = post_json(DETAIL_URL + "?" + build_query(web_id), cookie, ua, {"campaign_group_code": GROUP})
    st4, total4 = parse_status(j4)
    print_status(st4, total4)
    send_notify("豆包每日签到", "🕒 时间: %s\n🎉 签到成功！今日额度已入账\n📊 %s" % (now(), fmt_status(st4, total4)))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log("❌ 签到流程失败: %s: %s" % (type(exc).__name__, exc))
        sys.exit(1)
