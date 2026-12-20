#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""豆包 / WorkBuddy 每日签到 · v2「低特征版」

v1 → v2 改了什么，以及为什么（全部围绕一件事：别被当成自动化）

1. TLS / HTTP2 指纹
   v1 用 urllib，TLS 握手是 Python 的 OpenSSL，JA3/JA4 与 Chrome 完全不同；
   UA 却写着 Chrome。UA 与指纹对不上是静态规则一票命中的特征。
   v2 优先用 curl_cffi（impersonate=chrome）复刻真实 Chromium 的指纹与头顺序，
   没装则自动退回标准库，不影响可用性。

2. 预热
   真人是「打开活动页 → 看一会儿 → 点签到」。v1 直接 POST，零页面上下文。
   v2 签到前先按 Referer GET 一次页面（带同一份 Cookie）。

3. 请求头完整度
   补齐 sec-ch-ua / sec-ch-ua-platform / sec-fetch-* / Origin / Priority，
   并且版本号从 UA 里推出来，保证自洽。
   注意：WorkBuddy 国际版是 App 客户端 UA（WorkBuddyAI/5.12.5），
   这种 UA 本来就不该带 sec-fetch 系列，v2 会自动跳过。

4. 节奏随机化
   启动随机等待 START_JITTER_MAX 秒 + 请求间随机抖动。

5. 失败不硬刚
   风控 / 掉登录直接停，不重试（重试是最明显的机器行为）。

6. 未识别响应不再当成功
   v1 的 `200 <= status < 300 → 成功` 会把「200 + 请完成验证」记成签到成功。
   v2 改成记为失败并告警，除非显式设置 LENIENT_2XX=1。

用法
    python checkin.py            正常签到
    python checkin.py --dry-run  只打印将要发出的请求，不发出去
    python checkin.py --check    只检查环境变量配齐了没有
    python checkin.py --json     以 JSON 输出结果
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

VERSION = "2.0.0"
BEIJING = timezone(timedelta(hours=8))

# ---------------------------------------------------------------- 传输层
# 优先 curl_cffi：它能真正复刻 Chrome 的 JA3/JA4 与 HTTP/2 帧，这是降险最大的一步。
# Actions 里 `pip install curl_cffi` 失败也不影响脚本运行（自动退回标准库）。
try:  # pragma: no cover
    from curl_cffi import requests as _cffi  # type: ignore
    _HAVE_CFFI = True
except Exception:  # pragma: no cover
    _cffi = None
    _HAVE_CFFI = False

# curl_cffi 的 impersonate 目标；想更贴近你抓 Cookie 的浏览器可改成 chrome124 / edge101 等
IMPERSONATE = (os.getenv("IMPERSONATE") or "chrome").strip()

# 注意：WorkBuddy 的登录态会和浏览器的 User-Agent 绑定，
# 换了 UA 就会被判成 invalid_token。抓 Cookie 时用的哪个浏览器，
# 就把那个浏览器的 UA 填到 WORKBUDDY_UA（可选），不填用下面这个默认值。
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)
DEFAULT_UA = UA

DEFAULT_DOUBAO_URL = "https://www.doubao.com/alice/ug/campaign/landing/checkin"
DEFAULT_BUDDY_BASE = "https://www.workbuddy.cn"
DEFAULT_BUDDY_AI_BASE = "https://www.workbuddy.ai"
# 国际版客户端自带的 UA（国际版签到接口认这个）
DEFAULT_BUDDY_AI_UA = "WorkBuddyAI/5.12.5 workbuddy-ai/5.12.5"

OK = "ok"
ALREADY = "already"
AUTH = "auth"
RISK = "risk"
NO_TASK = "no_task"
FAIL = "fail"

LABEL = {
    OK: "签到成功",
    ALREADY: "今天已签到",
    AUTH: "登录已失效，需要更新凭据（Cookie / Token）",
    RISK: "疑似触发风控",
    NO_TASK: "这个账号没有该签到活动",
    FAIL: "签到失败",
    "dry_run": "试跑，未发出请求",
}

# 接口返回里代表「今天已经签过」的 code
ALREADY_CODES = {10001, 1001}
SUCCESS_CODES = {0, 200}
AUTH_CODES = {401, 403}
# 710010702 = 豆包工作版/企业号没有签到活动；1002/1003 = WorkBuddy 账号不能参与 / 活动结束
NO_TASK_CODES = {710010702, 1002, 1003}

ALREADY_KW = ("今天已签到", "今日已签到", "已经签到", "已签到", "今日已领", "重复签到", "already")
AUTH_KW = ("未登录", "登录已过期", "登录失效", "重新登录", "unauthorized", "invalid token", "token expired")
RISK_KW = ("风控", "验证码", "captcha", "risk", "verify", "操作频繁", "过于频繁")
NO_TASK_KW = ("没有可领", "无此活动", "活动已结束", "not eligible", "no_task")
SUCCESS_KW = ("签到成功", "领取成功", "签到完成", "已领取", "success", "ok")


# ---------------------------------------------------------------- 小工具
def log(msg: str = "") -> None:
    print(msg, flush=True)


def jitter(a: float = 0.6, b: float = 2.2) -> None:
    time.sleep(random.uniform(a, b))


def redact(text: str, secrets) -> str:
    """把日志里的 Cookie / 长凭据打码，避免泄漏到 Actions 日志。"""
    for s in secrets:
        if s and len(s) > 12:
            text = text.replace(s, s[:4] + "***" + s[-2:])
    return text


def now_bj() -> datetime:
    return datetime.now(BEIJING)


def decode_jwt_payload(token: str):
    """不验签，只用来读 exp / 账号标识。失败返回 None。"""
    try:
        seg = token.split(".")[1]
        seg += "=" * (-len(seg) % 4)
        obj = json.loads(base64.urlsafe_b64decode(seg))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def token_exp(token: str):
    """返回 UTC 到期时间；没有 exp 返回 None。"""
    payload = decode_jwt_payload(token)
    if not payload:
        return None
    exp = payload.get("exp")
    if isinstance(exp, (int, float)) and exp > 0:
        return datetime.fromtimestamp(exp, timezone.utc)
    return None


def days_left(token: str):
    exp = token_exp(token)
    if not exp:
        return None
    return round((exp - datetime.now(timezone.utc)).total_seconds() / 86400, 1)


def origin_of(url: str) -> str:
    try:
        p = urllib.parse.urlsplit(url)
        if p.scheme and p.netloc:
            return "%s://%s" % (p.scheme, p.netloc)
    except Exception:
        pass
    return ""


def ua_major(ua: str, token: str) -> str:
    m = re.search(re.escape(token) + r"/(\d+)", ua)
    return m.group(1) if m else ""


def is_browser_ua(ua: str) -> bool:
    return "Mozilla/" in ua


def browser_headers(ua: str, referer: str) -> dict:
    """生成与 UA 自洽的浏览器附加头。App 客户端 UA 直接返回空——它们本来不发这些。"""
    if not is_browser_ua(ua):
        return {}
    major = ua_major(ua, "Chrome") or ua_major(ua, "Edg") or ua_major(ua, "Chromium")
    brand = "Microsoft Edge" if "Edg/" in ua else "Chromium"
    h = {
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "Priority": "u=1, i",
    }
    if major:
        h["sec-ch-ua"] = '"%s";v="%s", "Chromium";v="%s", "Not_A Brand";v="24"' % (brand, major, major)
    h["sec-ch-ua-mobile"] = "?1" if ("Mobile" in ua or "Android" in ua) else "?0"
    if "Windows" in ua:
        h["sec-ch-ua-platform"] = '"Windows"'
    elif "Android" in ua:
        h["sec-ch-ua-platform"] = '"Android"'
    elif "Macintosh" in ua:
        h["sec-ch-ua-platform"] = '"macOS"'
    org = origin_of(referer)
    if org:
        h["Origin"] = org
    return h


def document_headers(ua: str) -> dict:
    """导航请求（预热用）的头。"""
    h = {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Upgrade-Insecure-Requests": "1",
    }
    if is_browser_ua(ua):
        major = ua_major(ua, "Chrome") or ua_major(ua, "Edg")
        h.update({
            "sec-fetch-dest": "document",
            "sec-fetch-mode": "navigate",
            "sec-fetch-site": "none",
            "sec-fetch-user": "?1",
            "sec-ch-ua-mobile": "?0",
        })
        if major:
            h["sec-ch-ua"] = '"Chromium";v="%s", "Not_A Brand";v="24"' % major
    return h


@dataclass
class Service:
    key: str
    name: str
    url: str
    cookie: str
    method: str = "POST"
    body: str = ""
    referer: str = ""
    ua: str = ""
    extra_headers: dict = field(default_factory=dict)

    def headers(self) -> dict:
        ua = self.ua or DEFAULT_UA
        h = {
            "User-Agent": ua,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        if self.cookie:
            h["Cookie"] = self.cookie
        if self.referer:
            h["Referer"] = self.referer
            h.update(browser_headers(ua, self.referer))
        if self.body:
            h["Content-Type"] = "application/json;charset=UTF-8"
        h.update(self.extra_headers or {})
        return h


# ---------------------------------------------------------------- 网络
def http(method: str, url: str, headers: dict, body: str, timeout: int = 20):
    data = body.encode("utf-8") if body else None

    if _HAVE_CFFI:
        try:
            r = _cffi.request(
                method.upper(), url, headers=headers, data=data,
                timeout=timeout, impersonate=IMPERSONATE, allow_redirects=True,
            )
            return r.status_code, r.text
        except Exception as exc:
            return 0, "%s: %s" % (type(exc).__name__, exc)

    req = urllib.request.Request(url, data=data, method=method.upper())
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # 网络错误、超时、DNS 等
        return 0, "%s: %s" % (type(exc).__name__, exc)


def preheat(svc: "Service", timeout: int) -> None:
    """签到前先打开一次页面，模拟「先看活动页再签到」。失败不影响主流程。"""
    if not svc.referer or svc.method.upper() == "GET":
        return
    ua = svc.ua or DEFAULT_UA
    h = document_headers(ua)
    if svc.cookie:
        h["Cookie"] = svc.cookie
    status, _ = http("GET", svc.referer, h, "", timeout)
    log("  预热 GET %s -> %s" % (svc.referer, status))
    jitter(0.8, 2.6)


# ---------------------------------------------------------------- 判定
def parse_json(text: str):
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _hit(kw: str, low: str) -> bool:
    """短关键词（3 字符以内纯字母，如 ok）按整词匹配，避免误命中 token / broken。"""
    if len(kw) <= 3 and kw.isalpha():
        return re.search(r"\b%s\b" % re.escape(kw), low) is not None
    return kw.lower() in low


def judge(status: int, text: str):
    """按优先级判定：已签到 → 无活动 → 掉登录 → 风控 → 成功 → 未识别。
    「已签到」必须排第一，因为这类响应里往往同时含「签到」二字，
    顺序反了就会把重复签到误报成新领取。"""
    low = text.lower()

    for kw in ALREADY_KW:
        if _hit(kw, low):
            return ALREADY, "命中「%s」" % kw

    obj = parse_json(text)
    if obj:
        code = obj.get("code", obj.get("status_code", obj.get("err_no")))
        if isinstance(code, str) and code.strip().lstrip("-").isdigit():
            code = int(code.strip())
        if isinstance(code, int):
            if code in ALREADY_CODES:
                return ALREADY, "code=%s" % code
            if code in SUCCESS_CODES:
                return OK, "code=%s" % code
            if code in NO_TASK_CODES:
                return NO_TASK, "code=%s" % code
            if code in AUTH_CODES:
                return AUTH, "code=%s" % code
            # HTTP 401/403 统一按掉登录处理（国际版 token 失效）
            if status in (401, 403):
                return AUTH, "HTTP %s" % status
            # 明确的非 0 业务码就是失败，别被 HTTP 200 骗过去
            return FAIL, "code=%s（%s）" % (code, str(obj.get("msg") or obj.get("message") or "")[:40])

    for kw in NO_TASK_KW:
        if _hit(kw, low):
            return NO_TASK, "命中「%s」" % kw

    if status in (401, 403):
        return AUTH, "HTTP %s" % status
    for kw in AUTH_KW:
        if _hit(kw, low):
            return AUTH, "命中「%s」" % kw

    for kw in RISK_KW:
        if _hit(kw, low):
            return RISK, "命中「%s」" % kw

    for kw in SUCCESS_KW:
        if _hit(kw, low):
            return OK, "命中「%s」" % kw

    if 200 <= status < 300:
        if os.getenv("LENIENT_2XX", "").strip() in ("1", "true", "yes"):
            return OK, "HTTP %s（响应未识别，按 LENIENT_2XX 记为成功）" % status
        # 这是 v2 的重点改动：不认识就当失败，别自欺欺人
        return FAIL, "HTTP %s 但响应无法识别，需人工确认" % status

    return FAIL, "HTTP %s" % status


# ---------------------------------------------------------------- 配置
def env(name: str, default: str = "") -> str:
    """读环境变量。空字符串按「没设置」处理——GitHub 里没配的 vars 会传成空串，
    如果直接 getenv 拿到空串，会把默认地址覆盖成空，最后拼出个相对路径去请求。"""
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip()


def load_headers(env_name: str) -> dict:
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        log("[警告] %s 不是合法 JSON，已忽略" % env_name)
        return {}


def build_services():
    services = []

    doubao_cookie = env("DOUBAO_COOKIE")
    if doubao_cookie:
        services.append(
            Service(
                key="doubao",
                name="豆包",
                url=env("DOUBAO_CHECKIN_URL", DEFAULT_DOUBAO_URL),
                method=env("DOUBAO_CHECKIN_METHOD", "POST"),
                cookie=doubao_cookie,
                body=env("DOUBAO_CHECKIN_BODY"),
                referer=env("DOUBAO_REFERER", "https://www.doubao.com/"),
                ua=env("DOUBAO_UA"),
                extra_headers=load_headers("DOUBAO_EXTRA_HEADERS"),
            )
        )

    buddy_cookie = env("WORKBUDDY_COOKIE")
    if buddy_cookie:
        base = env("WORKBUDDY_BASE", DEFAULT_BUDDY_BASE).rstrip("/")
        services.append(
            Service(
                key="workbuddy",
                name="WorkBuddy",
                url=env("WORKBUDDY_CHECKIN_URL", base + "/v2/billing/meter/daily-checkin"),
                method=env("WORKBUDDY_CHECKIN_METHOD", "POST"),
                cookie=buddy_cookie,
                body=env("WORKBUDDY_CHECKIN_BODY"),
                referer=env("WORKBUDDY_REFERER", base + "/"),
                ua=env("WORKBUDDY_UA"),
                extra_headers=load_headers("WORKBUDDY_EXTRA_HEADERS"),
            )
        )

    # WorkBuddy 国际版（www.workbuddy.ai）：Bearer Token + X-User-Id，不走 Cookie
    ai_token = env("WORKBUDDY_AI_TOKEN")
    ai_uid = env("WORKBUDDY_AI_UID")
    if ai_token and ai_uid:
        base = env("WORKBUDDY_AI_BASE", DEFAULT_BUDDY_AI_BASE).rstrip("/")
        ai_headers = {
            "Authorization": "Bearer " + ai_token,
            "X-User-Id": ai_uid,
        }
        ai_headers.update(load_headers("WORKBUDDY_AI_EXTRA_HEADERS"))
        services.append(
            Service(
                key="workbuddy_ai",
                name="WorkBuddy 国际版",
                url=env("WORKBUDDY_AI_CHECKIN_URL", base + "/v2/billing/meter/daily-checkin"),
                method=env("WORKBUDDY_AI_CHECKIN_METHOD", "POST"),
                cookie="",
                body=env("WORKBUDDY_AI_CHECKIN_BODY", "{}"),
                referer="",
                ua=env("WORKBUDDY_AI_UA", DEFAULT_BUDDY_AI_UA),
                extra_headers=ai_headers,
            )
        )
    elif ai_token or ai_uid:
        log("[警告] WorkBuddy 国际版要同时填 WORKBUDDY_AI_TOKEN 和 WORKBUDDY_AI_UID，缺一个已跳过")

    return services


def apply_service_filter(services):
    """ENABLED_SERVICES=workbuddy_ai 这类开关：不用删 Secret 就能只跑其中一个。

    可选 key：doubao / workbuddy / workbuddy_ai。留空 = 全跑。
    """
    raw = env("ENABLED_SERVICES")
    if not raw:
        return services
    want = {s.strip().lower() for s in raw.split(",") if s.strip()}
    known = {s.key for s in services}
    for k in sorted(want - known):
        log("[警告] ENABLED_SERVICES 里的「%s」没有对应配置，已忽略（已配置：%s）"
            % (k, ", ".join(sorted(known)) or "无"))
    kept = [s for s in services if s.key in want]
    if not kept:
        log("[错误] ENABLED_SERVICES=%s 与已配置的服务没有交集" % raw)
    return kept


def report_tokens():
    """打印凭据有效期，Token 快过期时提前告警（国际版 Token 约 1 年）。"""
    tok = env("WORKBUDDY_AI_TOKEN")
    if not tok:
        return
    payload = decode_jwt_payload(tok)
    if not payload:
        log("[提示] WORKBUDDY_AI_TOKEN 不是可解析的 JWT，跳过有效期检查")
        return
    exp = token_exp(tok)
    if not exp:
        log("[提示] WORKBUDDY_AI_TOKEN 里没有 exp 字段，跳过有效期检查")
        return
    left = days_left(tok)
    when = exp.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M")
    if left is not None and left <= 0:
        log("[警告] WORKBUDDY_AI_TOKEN 已于 %s（北京时间）过期，需要重新登录国际版客户端重抓" % when)
    elif left is not None and left < 7:
        log("[警告] WORKBUDDY_AI_TOKEN 将于 %s（北京时间）过期，只剩 %s 天" % (when, left))
    else:
        log("[OK] WORKBUDDY_AI_TOKEN 有效期至 %s（北京时间），约 %s 天" % (when, left))
    # Cookie 类凭据没有 exp，只能提示
    for k in ("DOUBAO_COOKIE", "WORKBUDDY_COOKIE"):
        if env(k):
            log("[提示] %s 是 Cookie，没有固定有效期；失效时日志会写「登录已失效」" % k)


# ---------------------------------------------------------------- 执行
def run_service(svc: Service, dry_run: bool, timeout: int, retry: int):
    log("")
    log("=== %s ===" % svc.name)
    log("  %s %s" % (svc.method.upper(), svc.url))
    log("  传输层：%s（impersonate=%s）" % ("curl_cffi" if _HAVE_CFFI else "urllib 标准库", IMPERSONATE))

    sens = [svc.cookie] + [v for v in (svc.extra_headers or {}).values() if isinstance(v, str)]
    redacted_headers = {}
    for k, v in svc.headers().items():
        if k.lower() in ("cookie", "authorization", "x-user-id"):
            redacted_headers[k] = redact(v, sens)
        else:
            redacted_headers[k] = v

    if dry_run:
        log("  Cookie: %s" % redacted_headers.get("Cookie", ""))
        if redacted_headers.get("Authorization"):
            log("  Authorization: %s" % redacted_headers["Authorization"])
        if redacted_headers.get("X-User-Id"):
            log("  X-User-Id: %s" % redacted_headers["X-User-Id"])
        other = {k: v for k, v in redacted_headers.items()
                 if k.lower() not in ("cookie", "authorization", "x-user-id")}
        log("  其他头: %s" % json.dumps(other, ensure_ascii=False))
        log("  Body  : %s" % (svc.body or "(空)"))
        log("  dry-run：只打印，没有发出请求")
        return {"service": svc.key, "name": svc.name, "state": "dry_run", "detail": "未发送", "status": 0, "raw": ""}

    preheat(svc, timeout)

    status, text = 0, ""
    for attempt in range(1, max(1, retry) + 1):
        jitter(0.5, 2.0) if attempt > 1 else None
        status, text = http(svc.method, svc.url, svc.headers(), svc.body, timeout)
        state, detail = judge(status, text)
        # 风控 / 掉登录 / 无活动 都不重试：重试只会让特征更明显
        if state in (OK, ALREADY, NO_TASK, RISK, AUTH):
            break
        if attempt < max(0, retry):
            log("  第 %d 次失败（%s），重试一次" % (attempt, detail))

    state, detail = judge(status, text)
    log("  结果：%s（%s）" % (LABEL[state], detail))
    log("  响应：%s" % redact(text.strip()[:600] or "(空响应)", sens))

    return {
        "service": svc.key,
        "name": svc.name,
        "state": state,
        "detail": detail,
        "status": status,
        "raw": redact(text.strip()[:600], sens),
    }


def notify(results, secrets):
    """可选通知：任配其一即可，不配就静默。"""
    bad = [r for r in results if r["state"] in (AUTH, RISK, FAIL)]
    title = "签到提醒：%s 需要处理" % "、".join(r["name"] for r in bad) if bad else "每日签到已完成"
    lines = ["%s · %s" % (r["name"], LABEL[r["state"]]) for r in results]
    content = "%s（%s）\n\n%s" % (now_bj().strftime("%Y-%m-%d %H:%M"), "北京时间", "\n".join(lines))

    webhook = os.getenv("NOTIFY_WEBHOOK", "").strip()
    if webhook:
        try:
            body = json.dumps({"title": title, "content": content}, ensure_ascii=False)
            http("POST", webhook, {"Content-Type": "application/json"}, body)
            log("\n[通知] 已发到自定义 Webhook")
        except Exception as exc:
            log("\n[通知] Webhook 发送失败：%s" % exc)

    sc = os.getenv("SERVERCHAN_KEY", "").strip()
    if sc:
        try:
            body = json.dumps({"title": title, "desp": content}, ensure_ascii=False)
            url = "https://sctapi.ftqq.com/%s.send" % sc
            http("POST", url, {"Content-Type": "application/json"}, body)
            log("[通知] 已发到 Server 酱")
        except Exception as exc:
            log("[通知] Server 酱发送失败：%s" % exc)

    bark = os.getenv("BARK_URL", "").strip().rstrip("/")
    if bark:
        try:
            url = "%s/%s/%s" % (bark, urllib.parse.quote(title), urllib.parse.quote(content))
            http("GET", url, {}, "")
            log("[通知] 已发到 Bark")
        except Exception as exc:
            log("[通知] Bark 发送失败：%s" % exc)


def write_summary(results):
    path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if not path:
        return
    lines = [
        "## 签到结果 · %s（北京时间）" % now_bj().strftime("%Y-%m-%d %H:%M"),
        "",
        "| 服务 | 结果 | 说明 |",
        "| --- | --- | --- |",
    ]
    for r in results:
        lines.append("| %s | %s | %s |" % (r["name"], LABEL[r["state"]], r["detail"]))
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="豆包 / WorkBuddy 每日签到")
    parser.add_argument("--dry-run", action="store_true", help="只打印请求，不真的发出去")
    parser.add_argument("--check", action="store_true", help="只检查配置是否完整")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    parser.add_argument("--offline", action="store_true", help="等同于 --dry-run")
    parser.add_argument("--version", action="version", version="checkin.py " + VERSION)
    args = parser.parse_args()

    if os.getenv("DRY_RUN", "").strip().lower() in ("1", "true", "yes"):
        args.dry_run = True
    if args.offline:
        args.dry_run = True

    services = apply_service_filter(build_services())
    report_tokens()
    secrets = [
        os.getenv(k, "")
        for k in ("DOUBAO_COOKIE", "WORKBUDDY_COOKIE", "WORKBUDDY_AI_TOKEN", "WORKBUDDY_AI_UID")
    ]

    if not services:
        log("[错误] 一个服务都没配。至少要设置 DOUBAO_COOKIE、WORKBUDDY_COOKIE，或 WORKBUDDY_AI_TOKEN + WORKBUDDY_AI_UID")
        log("       抓 Cookie 的步骤见 README.md")
        return 2

    if args.check:
        for svc in services:
            log("[OK] %s 配置齐全：%s" % (svc.name, svc.url))
        return 0

    # 打散固定时间特征：Actions 的 cron 只能定到分钟，这里再随机推迟一段
    jitter_max = int(os.getenv("START_JITTER_MAX", "0") or 0)
    if jitter_max > 0 and not args.dry_run:
        wait = random.randint(0, jitter_max)
        log("随机等待 %d 秒后开始（打散固定时间特征）" % wait)
        time.sleep(wait)

    log("签到开始 · %s（北京时间）" % now_bj().strftime("%Y-%m-%d %H:%M:%S"))

    timeout = int(os.getenv("CHECKIN_TIMEOUT", "20"))
    retry = int(os.getenv("CHECKIN_RETRY", "0"))
    results = [run_service(svc, args.dry_run, timeout, retry) for svc in services]

    if not args.dry_run:
        notify(results, secrets)
        write_summary(results)

    log("")
    for r in results:
        log("%s：%s" % (r["name"], LABEL[r["state"]]))

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))

    bad = [r for r in results if r["state"] in (FAIL, AUTH)]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
