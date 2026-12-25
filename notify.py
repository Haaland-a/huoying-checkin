# -*- coding: utf-8 -*-
"""通知通道：Webhook（自定义 JSON）/ Server酱 / Telegram。

设计要点：
- 只从配置中心读参数，代码里没有任何密钥；未启用时静默跳过。
- 所有发送失败只记日志不抛异常——通知永远不能影响签到主流程。
- 请求不走系统代理（服务器直连），超时 8 秒。
"""
import json

import requests

import config_store
import db

TIMEOUT = 8


def _post_json(url, payload, headers=None, params=None):
    r = requests.post(url, json=payload, headers=headers or {}, params=params,
                      timeout=TIMEOUT, proxies={"http": None, "https": None})
    ok = 200 <= r.status_code < 300
    return ok, r.status_code, (r.text or "")[:300]


def _get(url, params=None):
    r = requests.get(url, params=params, timeout=TIMEOUT,
                     proxies={"http": None, "https": None})
    ok = 200 <= r.status_code < 300
    return ok, r.status_code, (r.text or "")[:300]


def channels(cfg=None):
    cfg = cfg or config_store.load()
    n = cfg.get("notify") or {}
    return {
        "enabled": bool(n.get("enabled")),
        "webhook": bool(n.get("webhook_url")),
        "serverchan": bool(n.get("serverchan_key")),
        "telegram": bool(n.get("telegram_token") and n.get("telegram_chat")),
    }


def send(title, text, level="info"):
    """按配置向所有已启用通道推送，返回每个通道的结果列表。"""
    cfg = config_store.load()
    n = cfg.get("notify") or {}
    if not n.get("enabled"):
        return [{"channel": "none", "ok": True, "detail": "通知未启用"}]
    results = []

    url = (n.get("webhook_url") or "").strip()
    if url:
        payload = {"title": title, "text": text, "level": level, "source": "hyrz-checkin"}
        try:
            ok, code, body = _post_json(url, payload)
            results.append({"channel": "webhook", "ok": ok, "status": code, "detail": body})
        except Exception as e:
            results.append({"channel": "webhook", "ok": False, "detail": str(e)[:200]})

    skey = (n.get("serverchan_key") or "").strip()
    if skey:
        try:
            ok, code, body = _post_json("https://sctapi.ftqq.com/%s.send" % skey,
                                        {"title": title, "desp": text})
            results.append({"channel": "serverchan", "ok": ok, "status": code, "detail": body})
        except Exception as e:
            results.append({"channel": "serverchan", "ok": False, "detail": str(e)[:200]})

    tg_token = (n.get("telegram_token") or "").strip()
    tg_chat = (n.get("telegram_chat") or "").strip()
    if tg_token and tg_chat:
        try:
            ok, code, body = _post_json(
                "https://api.telegram.org/bot%s/sendMessage" % tg_token,
                {"chat_id": tg_chat, "text": "%s\n%s" % (title, text)})
            results.append({"channel": "telegram", "ok": ok, "status": code, "detail": body})
        except Exception as e:
            results.append({"channel": "telegram", "ok": False, "detail": str(e)[:200]})

    if not results:
        results.append({"channel": "none", "ok": True, "detail": "没有启用的通道"})
    return results


def test():
    return send("测试通知 · 火影签到", "这是一条来自签到面板的测试消息。", level="test")


def notify_run_summary(ok_count, fail_count, accounts_desc=""):
    """每日跑批结束后的汇总推送（失败数达到阈值才推失败详情）。"""
    cfg = config_store.load()
    n = cfg.get("notify") or {}
    if not n.get("enabled"):
        return
    thr = int(n.get("fail_threshold") or 1)
    if fail_count < thr and fail_count == 0:
        level = "info"
        title = "签到完成：%d 成功" % ok_count
    else:
        level = "warn" if fail_count < thr else "error"
        title = "签到完成：%d 成功 / %d 失败" % (ok_count, fail_count)
    text = "%s\n%s" % (title, accounts_desc or "")
    try:
        send(title, text, level=level)
    except Exception:
        pass
    db.add_log(None, "", "通知", "info", "推送 %s（%s）" % (title, level))
