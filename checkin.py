#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""豆包 / WorkBuddy 每日签到 · 零依赖脚本

跑在 GitHub Actions（或任意常开的机器）上，每天替你把签到点掉。
电脑关不关都无所谓，签到本身只是一次 HTTP 请求。

设计要点
- 只用标准库，Actions 里不需要 pip install
- 幂等：接口回「今天已签到」按成功处理，一天跑几次都没副作用
- 配置全走环境变量：官方接口改版时改 Secret 即可，不用改代码
- 失败会区分「掉登录 / 风控 / 接口变了」，一眼看出该重抓 Cookie 还是该改配置

用法
    python checkin.py            正常签到
    python checkin.py --dry-run  只打印将要发出的请求，不发出去
    python checkin.py --check    只检查环境变量配齐了没有
    python checkin.py --json     以 JSON 输出结果，方便别的程序调用
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

VERSION = "1.1.0"
BEIJING = timezone(timedelta(hours=8))

# 注意：WorkBuddy 的登录态会和浏览器的 User-Agent 绑定，
# 换了 UA 就会被判成 invalid_token。抓 Cookie 时用的哪个浏览器，
# 就把那个浏览器的 UA 填到 WORKBUDDY_UA（可选），不填用下面这个默认值。
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36 Edg/159.0.0.0"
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
        h = {
            "User-Agent": self.ua or DEFAULT_UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        if self.cookie:
            h["Cookie"] = self.cookie
        if self.referer:
            h["Referer"] = self.referer
        if self.body:
            h["Content-Type"] = "application/json;charset=UTF-8"
        h.update(self.extra_headers or {})
        return h


def log(msg: str = "") -> None:
    print(msg, flush=True)


def redact(text: str, secrets) -> str:
    """把日志里的 Cookie / 长凭据打码，避免泄漏到 Actions 日志。"""
    for s in secrets:
        if s and len(s) > 12:
            text = text.replace(s, s[:4] + "***" + s[-2:])
    return text


def now_bj() -> datetime:
    return datetime.now(BEIJING)


def http(method: str, url: str, headers: dict, body: str, timeout: int = 20):
    data = body.encode("utf-8") if body else None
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


def parse_json(text: str):
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def judge(status: int, text: str):
    """按优先级判定：已签到 → 无活动 → 掉登录 → 风控 → 成功 → 未识别。
    「已签到」必须排第一，因为这类响应里往往同时含「签到」二字，
    顺序反了就会把重复签到误报成新领取。"""
    low = text.lower()

    for kw in ALREADY_KW:
        if kw.lower() in low:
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
        if kw.lower() in low:
            return NO_TASK, "命中「%s」" % kw

    if status in (401, 403):
        return AUTH, "HTTP %s" % status
    for kw in AUTH_KW:
        if kw.lower() in low:
            return AUTH, "命中「%s」" % kw

    for kw in RISK_KW:
        if kw.lower() in low:
            return RISK, "命中「%s」" % kw

    for kw in SUCCESS_KW:
        if kw.lower() in low:
            return OK, "命中「%s」" % kw

    if 200 <= status < 300:
        return OK, "HTTP %s（响应未识别，按成功处理）" % status

    return FAIL, "HTTP %s" % status


def env(name: str, default: str = "") -> str:
    """读环境变量。空字符串按「没设置」处理——GitHub 里没配的 vars 会传成空串，
    如果直接 getenv 拿到空串，会把默认地址覆盖成空，最后拼出个相对路径去请求。"""
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip()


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


def run_service(svc: Service, dry_run: bool, timeout: int, retry: int):
    log("")
    log("=== %s ===" % svc.name)
    log("  %s %s" % (svc.method.upper(), svc.url))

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
        log("  Body  : %s" % (svc.body or "(空)"))
        log("  dry-run：只打印，没有发出请求")
        return {"service": svc.key, "name": svc.name, "state": "dry_run", "detail": "未发送", "status": 0, "raw": ""}

    status, text = 0, ""
    for attempt in range(1, max(1, retry) + 1):
        status, text = http(svc.method, svc.url, svc.headers(), svc.body, timeout)
        state, detail = judge(status, text)
        if state in (OK, ALREADY, NO_TASK):
            break
        if attempt < retry:
            log("  第 %d 次失败（%s），2 秒后重试" % (attempt, detail))
            import time as _t

            _t.sleep(2)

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
            from urllib.parse import quote

            url = "%s/%s/%s" % (bark, quote(title), quote(content))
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

    services = build_services()
    secrets = [
        os.getenv(k, "")
        for k in ("DOUBAO_COOKIE", "WORKBUDDY_COOKIE", "WORKBUDDY_AI_TOKEN", "WORKBUDDY_AI_UID")
    ]

    if not services:
        log("[错误] 一个服务都没配。至少要设置 DOUBAO_COOKIE、WORKBUDDY_COOKIE，或 WORKBUDDY_AI_TOKEN + WORKBUDDY_AI_UID")
        log("       抓 Cookie 的步骤见 README.md / 抓Cookie教程.md")
        return 2

    if args.check:
        for svc in services:
            log("[OK] %s 配置齐全：%s" % (svc.name, svc.url))
        return 0

    log("签到开始 · %s（北京时间）" % now_bj().strftime("%Y-%m-%d %H:%M:%S"))

    timeout = int(os.getenv("CHECKIN_TIMEOUT", "20"))
    retry = int(os.getenv("CHECKIN_RETRY", "2"))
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