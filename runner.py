# -*- coding: utf-8 -*-
"""
单账号执行器：run_account(account_id) 跑完整每日流程，并写入 DB 日志/每日状态。
流程：签到(AMS) → 任务列表 → 完成任务+领奖 → 福利包(只领免费) → 活跃度档位(最后领)
      → 活跃度积分抽奖(情报积分满 100 且今日未抽时抽一次)。
活跃度档位必须在任务全做完之后重新拉取积分再领，且每个档位连领两遍兜底。
登录失效会明确标记 login_invalid，绝不误报成功；每步幂等安全。
"""
import json
import re
import time

import requests

import checkin
import proxy_pool
import config_store
import db
from crypto_util import mask
from checkin import (HyrzClient, AUTO_TASKS, TASKDONE_TASKS, CONTENT_TASKS, MANUAL_TASKS,
                     gift_name, is_login_expired, _ams_ok, _ulink_ok, _short)


def _log(account_id, remark, action, result, detail):
    db.add_log(account_id, remark, action, result, detail)


def _reward(account_id, kind, name, package_id="", count=1, source="", detail=""):
    """写奖励台账；台账失败绝不影响主流程。"""
    try:
        db.add_reward(account_id, kind, name, package_id=package_id,
                      count=count, source=source, detail=detail)
    except Exception:
        pass


def _is_net_error(e):
    """网络类异常（超时/连接失败）。ULink 不可达时用于降级，签到仍算成功。"""
    return isinstance(e, (proxy_pool.ProxyTransportError,
                          requests.exceptions.Timeout,
                          requests.exceptions.ConnectionError))


def _pkg_ids(gift_list):
    """从签到返回的 gift_list 提取礼包 ID。
    实测 gift_list 可能是 {iPackageId: "5753969,2758804", sPackageName: [...]} 字典，
    也可能是纯逗号串或列表，统一用正则抽 6-9 位数字并去重。"""
    if not gift_list:
        return []
    if isinstance(gift_list, dict):
        raw = " ".join(str(v) for v in gift_list.values())
    elif isinstance(gift_list, (list, tuple)):
        raw = " ".join(str(v) for v in gift_list)
    else:
        raw = str(gift_list)
    ids = []
    for x in re.findall(r"\d{6,9}", raw):
        if x not in ids:
            ids.append(x)
    return ids


_ALREADY_CLAIMED = ("已领取", "已经领取", "重复领取", "已领", "重复")
_ALREADY_DONE = _ALREADY_CLAIMED + ("已完成", "已经完成")
_ALREADY_DRAWN = _ALREADY_CLAIMED + ("明日再来", "已抽", "已抽奖", "次数已用完", "机会已用完")
DRAW_COST = 100          # 情报积分抽奖每次消耗 100 icoIntegral


def _msg_has(j, words):
    text = str((j or {}).get("sMsg") or "")
    return any(k in text for k in words)


def _claim_tiers(account_id, remark, c, fallback_integral=0, report=None):
    """活跃度档位奖励：所有任务做完之后再领，每个满足条件的档位连领两遍（幂等兜底）。
    返回最终活跃积分（保持旧返回契约）；可选 report 汇总最终未成功项与登录失效。"""
    if report is None:
        report = {}
    integral = int(fallback_integral or 0)
    tiers = []
    try:
        time.sleep(1.0)
        _, j = c.today_act_info()  # 关键：重新拉取，拿到任务完成后的最新 actIntegral
        if is_login_expired(j):
            report["login_invalid"] = True
            _log(account_id, remark, "活跃度", "fail",
                 "登录失效：%s" % (j.get("modRet") or j).get("sMsg", ""))
            return integral
        if not _ulink_ok(j):
            report["failures"] = int(report.get("failures") or 0) + 1
            _log(account_id, remark, "活跃度", "fail", "拉取档位失败: %s" % _short(j))
            return integral
        jd = j.get("jData", {}) or {}
        integral = int(jd.get("actIntegral") or integral)
        tiers = list(jd.get("task") or [])
        _log(account_id, remark, "活跃度", "info",
             "任务完成后重查：活跃积分=%s，档位=%s 个" % (integral, len(tiers)))
    except Exception as e:
        report["failures"] = int(report.get("failures") or 0) + 1
        _log(account_id, remark, "活跃度", "fail", "拉取档位异常: %s" % proxy_pool.safe_exc(e))
        return integral

    # 积分可能还没结算到位：一个档位都够不着时，等 2 秒重查一次再开始领
    max_target = max([int(t.get("target") or 0) for t in tiers] or [0])
    if tiers and integral < max_target:
        try:
            time.sleep(2.0)
            _, j2 = c.today_act_info()
            if is_login_expired(j2):
                report["login_invalid"] = True
                _log(account_id, remark, "活跃度", "fail", "登录失效：%s" % j2.get("sMsg"))
                return integral
            if _ulink_ok(j2):
                jd2 = j2.get("jData", {}) or {}
                new_integral = int(jd2.get("actIntegral") or 0)
                if new_integral > integral:
                    _log(account_id, remark, "活跃度", "info",
                         "积分结算延迟，重查：%s → %s" % (integral, new_integral))
                    integral = new_integral
                tiers = list(jd2.get("task") or tiers)
        except Exception as e:
            _log(account_id, remark, "活跃度", "info", "重查积分异常: %s" % proxy_pool.safe_exc(e))

    claimed_any = False
    satisfied = set()
    unresolved = set()
    for rnd in (1, 2):
        for pos, tier in enumerate(tiers):
            key = tier.get("index")
            if key is None:
                key = "pos:%s" % pos
            try:
                idx = tier.get("index")
                name = tier.get("name") or idx
                target = int(tier.get("target") or 0)
                if integral < target:
                    if rnd == 1:
                        _log(account_id, remark, "活跃度", "info",
                             "档位[%s]需%d积分，当前%d，未达成" % (name, target, integral))
                    continue
                time.sleep(0.8)
                _, jj = c.claim_act_tier(idx)
                if is_login_expired(jj):
                    report["login_invalid"] = True
                    _log(account_id, remark, "活跃度", "fail",
                         "登录失效：%s" % jj.get("sMsg"))
                    return integral
                if _ulink_ok(jj):
                    tier["leftQual"] = 0
                    claimed_any = True
                    satisfied.add(key)
                    unresolved.discard(key)
                    _log(account_id, remark, "活跃度", "success",
                         "[第%d遍]档位[%s, 需%d积分] 领取成功 jData=%s"
                         % (rnd, name, target, jj.get("jData")))
                    if not tier.get("_rewarded"):
                        tier["_rewarded"] = True
                        _reward(account_id, "tier", "活跃度档位·%s" % name,
                                source="活跃度", detail="jData=%s" % jj.get("jData"))
                elif any(k in str(jj.get("sMsg") or "") for k in _ALREADY_CLAIMED):
                    claimed_any = True
                    satisfied.add(key)
                    unresolved.discard(key)
                    _log(account_id, remark, "活跃度", "info",
                         "[第%d遍]档位[%s] 今日已领取（%s）"
                         % (rnd, name, jj.get("sMsg")))
                else:
                    if key not in satisfied:
                        unresolved.add(key)
                    _log(account_id, remark, "活跃度", "fail",
                         "[第%d遍]档位[%s] 领取失败: %s" % (rnd, name, _short(jj)))
            except Exception as e:
                if key not in satisfied:
                    unresolved.add(key)
                _log(account_id, remark, "活跃度", "fail", "档位异常: %s" % proxy_pool.safe_exc(e))
        time.sleep(1.0)
    report["failures"] = int(report.get("failures") or 0) + len(unresolved)
    return integral


def _article_items(j):
    """解析 Ugc/articleList 的 jData（列表或含 list 的字典），返回 [(id, likeStatus)]。"""
    jd = (j or {}).get("jData")
    if isinstance(jd, dict):
        jd = jd.get("list") or jd.get("articleList") or []
    out = []
    for it in (jd if isinstance(jd, list) else []):
        ai = (it or {}).get("articleInfo") if isinstance(it, dict) else None
        if not isinstance(ai, dict):
            continue
        cid = ai.get("id")
        if cid in (None, ""):
            continue
        out.append((cid, ai.get("likeStatus")))
    return out


def _do_content_task(account_id, remark, idx, c, t):
    """readArticle / like：用真实接口行为完成任务（不再依赖 Index/taskDone）。
    返回 (status, detail)：status ∈ ok / fail / login_invalid。"""
    target = int(t.get("target") or 1)
    need = max(1, target - int(t.get("curDone") or 0))
    if idx == "readArticle":
        time.sleep(1.0)
        _, jl = c.article_list(1, 10)
        if is_login_expired(jl):
            return "login_invalid", "登录失效：%s" % jl.get("sMsg")
        items = _article_items(jl)
        if not _ulink_ok(jl) or not items:
            _log(account_id, remark, "任务", "fail",
                 "完成[%s]失败：获取帖子列表异常 %s" % (idx, _short(jl)))
            return "fail", "获取帖子列表失败"
        cid = items[0][0]
        time.sleep(1.0)
        _, jj = c.article_detail(cid)
        if is_login_expired(jj):
            return "login_invalid", "登录失效：%s" % jj.get("sMsg")
        if _ulink_ok(jj):
            _log(account_id, remark, "任务", "success",
                 "完成[%s %s] 已阅读帖子 contentId=%s" % (idx, t.get("name"), cid))
            return "ok", "已阅读帖子 contentId=%s" % cid
        _log(account_id, remark, "任务", "fail",
             "完成[%s]失败：阅读帖子 contentId=%s 返回 %s" % (idx, cid, _short(jj)))
        return "fail", "阅读帖子失败"

    if idx == "like":
        liked = []
        page = 1
        while len(liked) < need and page <= 3:
            if liked:
                time.sleep(1.0)
            _, jl = c.article_list(page, 10)
            if is_login_expired(jl):
                return "login_invalid", "登录失效：%s" % jl.get("sMsg")
            items = _article_items(jl)
            if not _ulink_ok(jl):
                _log(account_id, remark, "任务", "fail",
                     "完成[%s]失败：获取帖子列表异常 %s" % (idx, _short(jl)))
                return "fail", "获取帖子列表失败"
            if not items:
                break
            fresh = [cid for cid, st in items if not st and cid not in liked]
            if not fresh:
                page += 1
                continue
            for cid in fresh:
                if len(liked) >= need:
                    break
                time.sleep(1.0)
                _, jj = c.do_like(cid, 1, "ugc_article")
                if is_login_expired(jj):
                    return "login_invalid", "登录失效：%s" % jj.get("sMsg")
                if _ulink_ok(jj):
                    liked.append(cid)
                    _log(account_id, remark, "任务", "success",
                         "完成[%s %s] 已点赞帖子 contentId=%s" % (idx, t.get("name"), cid))
                else:
                    _log(account_id, remark, "任务", "fail",
                         "完成[%s]失败：点赞 contentId=%s 返回 %s" % (idx, cid, _short(jj)))
            page += 1
        if len(liked) >= need:
            return "ok", "已点赞 %d 个帖子" % len(liked)
        if not liked:
            _log(account_id, remark, "任务", "fail",
                 "完成[%s]失败：没有找到可点赞的帖子（需要 %d 个）" % (idx, need))
        else:
            _log(account_id, remark, "任务", "fail",
                 "完成[%s]未达标：成功点赞 %d/%d 个" % (idx, len(liked), need))
        return "fail", "点赞未达标 %d/%d" % (len(liked), need)
    return "fail", "未知任务类型"


def _lucky_draw(account_id, remark, c, report=None):
    """活跃度积分抽奖（Welfare/userLuckyDraw）：今日可抽（drawLotteryStatus==1）
    且情报积分 icoIntegral 足够时抽一次。字段缺失（旧数据/测试假数据）时不做任何事。"""
    if report is None:
        report = {}

    def failed():
        report["failures"] = int(report.get("failures") or 0) + 1

    try:
        time.sleep(1.0)
        _, j = c.today_act_info()
    except Exception as e:
        if _is_net_error(e):
            failed()
            _log(account_id, remark, "活跃度抽奖", "fail",
                 "ULink不可达，活跃度抽奖未完成: %s" % proxy_pool.safe_exc(e))
            return
        raise
    if is_login_expired(j):
        report["login_invalid"] = True
        _log(account_id, remark, "活跃度抽奖", "fail", "登录失效：%s" % j.get("sMsg"))
        return
    if not _ulink_ok(j):
        failed()
        _log(account_id, remark, "活跃度抽奖", "fail", "查询抽奖状态失败: %s" % _short(j))
        return
    jd = j.get("jData", {}) or {}
    if "icoIntegral" not in jd and "drawLotteryStatus" not in jd:
        return  # 旧数据/假数据无抽奖字段：跳过，不算失败
    try:
        ico = int(jd.get("icoIntegral") or 0)
    except (TypeError, ValueError):
        ico = 0
    status = jd.get("drawLotteryStatus")
    if status is not None and str(status) != "1":
        _log(account_id, remark, "活跃度抽奖", "info",
             "今日已抽过（drawLotteryStatus=%s，明日再来），情报积分=%s" % (status, ico))
        return
    if ico < DRAW_COST:
        _log(account_id, remark, "活跃度抽奖", "info",
             "情报积分不足（%s/%s），暂不抽奖" % (ico, DRAW_COST))
        return
    try:
        time.sleep(1.0)
        _, jj = c.user_lucky_draw()
        if is_login_expired(jj):
            report["login_invalid"] = True
            _log(account_id, remark, "活跃度抽奖", "fail", "登录失效：%s" % jj.get("sMsg"))
            return
        if _ulink_ok(jj):
            jd2 = jj.get("jData", {}) if isinstance(jj.get("jData"), dict) else {}
            name = jd2.get("sPackageName") or ("礼包%s" % jd2.get("iPackageId") if jd2.get("iPackageId") else "抽奖奖励")
            _log(account_id, remark, "活跃度抽奖", "success",
                 "抽奖成功（消耗%d积分，剩余约%d）：%s jData=%s"
                 % (DRAW_COST, ico - DRAW_COST, name, _short(jj.get("jData"))))
            _reward(account_id, "draw", "活跃度抽奖·%s" % name,
                    package_id=str(jd2.get("iPackageId") or ""), source="活跃度抽奖",
                    detail="jData=%s" % jj.get("jData"))
        elif _msg_has(jj, _ALREADY_DRAWN):
            _log(account_id, remark, "活跃度抽奖", "info",
                 "今日已抽过（幂等）：%s" % _short(jj))
        else:
            failed()
            _log(account_id, remark, "活跃度抽奖", "fail", "抽奖失败: %s" % _short(jj))
    except Exception as e:
        failed()
        _log(account_id, remark, "活跃度抽奖", "fail", "抽奖异常: %s" % proxy_pool.safe_exc(e))


def run_account(account_id, run_date=None):
    """执行单个账号每日任务；返回 status: success/fail/login_invalid/skip。

    run_date 在任务认领时固定：定时任务=调度日，手动任务=首次认领的北京日期；
    一旦开始，跨午夜后的所有状态仍写回同一天，避免拆成两天或覆盖次日成功。
    """
    day = run_date or db._today()
    acct = db.get_account(account_id)
    if not acct:
        return "skip"
    remark = acct.get("remark") or ""
    if not acct.get("enabled"):
        return "skip"

    cred = db.get_account_credential(account_id)
    if not cred:
        db.upsert_daily_status(account_id, "fail", detail="未配置凭证", run_date=day)
        _log(account_id, remark, "执行", "fail", "未配置凭证（请在前端补录/更新凭证）")
        db.set_account_run_result(account_id, "fail")
        return "fail"

    try:
        with proxy_pool.lease(account_id):
            return _run_with_lease(account_id, remark, cred, day)
    except proxy_pool.ProxyError as e:
        detail = "代理不可用，拒绝执行：%s" % type(e).__name__
        db.upsert_daily_status(account_id, "fail", detail=detail, run_date=day)
        db.set_account_run_result(account_id, "fail")
        _log(account_id, remark, "执行", "fail", detail)
        return "fail"


def _run_with_lease(account_id, remark, cred, run_date=None):
    day = run_date or db._today()
    # 必须在已取得账号固定代理租约的情况下进入本函数。
    try:
        cred, renewed, rerr = checkin.wx_refresh_credential(cred, account_id=account_id)
        if renewed:
            db.update_account(account_id, {"credential": cred})
            _log(account_id, remark, "执行", "info", "微信 token 已自动续期（refresh_token）")
        elif rerr:
            _log(account_id, remark, "执行", "info", "微信 token 续期跳过：%s" % rerr)
    except Exception as e:
        _log(account_id, remark, "执行", "info", "微信 token 续期异常：%s" % proxy_pool.safe_exc(e))

    db.upsert_daily_status(account_id, "running", detail="开始执行", run_date=day)
    who = "%s(区%s/%s)" % (cred.get("roleName", "?"), cred.get("partition"), cred.get("platId"))
    _log(account_id, remark, "执行", "info",
         "开始 | 角色=%s | openid=%s" % (who, mask(cred.get("openid"))))

    try:
        stats = {}
        status, detail = _do_run(account_id, remark, cred, stats)
    except Exception as e:
        # 保留异常前已经写入的签到/任务计数，状态仍为 fail，重试会按幂等语义补齐。
        stats = stats if isinstance(stats, dict) else {}
        status, detail = "fail", "异常: %s" % proxy_pool.safe_exc(e)

    db.upsert_daily_status(account_id, status,
                           signed=int(stats.get("signed") or 0),
                           tasks_done=int(stats.get("tasks_done") or 0),
                           integral=int(stats.get("integral") or 0),
                           detail=detail, run_date=day)
    db.set_account_run_result(account_id, status, login_invalid=(status == "login_invalid"))
    _log(account_id, remark, "执行", status, detail)
    return status


def _do_run(account_id, remark, cred, stats=None):
    c = HyrzClient(cred, account_id=account_id)
    signed = 0
    tasks_done = 0
    report = {"failures": 0, "login_invalid": False}
    stats = stats if stats is not None else {}

    def failed(n=1):
        report["failures"] = int(report.get("failures") or 0) + int(n)

    cfg = config_store.load()
    modules = cfg.get("modules") or {}
    task_types = modules.get("task_types") or {}
    sign_enabled = bool(modules.get("sign", True))
    # 活跃度抽奖独立开关；旧配置缺少 draw 键时跟随 tier（默认开启）
    draw_enabled = bool(modules.get("draw", modules.get("tier", True)))
    ulink_needed = any(bool(modules.get(k, True)) for k in ("tasks", "welfare", "tier")) or draw_enabled

    # 1) 签到（AMS，自动完成 sign 任务 + 发日/周/月奖励）
    if sign_enabled:
        _, j = c.sign()
        if is_login_expired(j):
            return "login_invalid", "登录失效：%s" % (j.get("modRet", {}).get("sMsg"))
        if _ams_ok(j):
            signed = 1
            stats["signed"] = 1
            stats["tasks_done"] = tasks_done
            gl = (j.get("modRet", {}).get("jData") or {}).get("gift_list")
            _log(account_id, remark, "签到", "success",
                 "%s | gift_list=%s" % (j.get("modRet", {}).get("sMsg"), gl or "无"))
            for pid in _pkg_ids(gl):
                _reward(account_id, "sign", gift_name(pid), package_id=pid, source="每日签到")
        else:
            failed()
            _log(account_id, remark, "签到", "fail",
                 j.get("modRet", {}).get("sMsg"))
    else:
        _log(account_id, remark, "签到", "skip", "配置已关闭签到模块")

    # 2) 任务列表（ULink）——网络不可达时降级：签到已完成，任务/福利跳过
    try:
        _, j = c.today_act_info()
    except Exception as e:
        if _is_net_error(e):
            if ulink_needed:
                failed()
                detail = "ULink不可达，任务/福利未完成(签到=%s): %s" % (signed, proxy_pool.safe_exc(e))
                _log(account_id, remark, "任务/福利", "fail", detail)
                return "fail", detail
            detail = "签到=%s（任务/福利/档位均已关闭）" % signed
            if sign_enabled and not signed:
                return "fail", detail + "；签到未成功"
            return "success", detail
        raise
    if is_login_expired(j):
        return "login_invalid", "登录失效：%s" % j.get("sMsg")
    if not _ulink_ok(j):
        return "fail", "任务列表异常: %s" % _short(j)
    jd = j.get("jData", {}) or {}
    integral = jd.get("actIntegral", 0)
    task_list = jd.get("integralTaskList", []) or []
    done_map = {t.get("index"): t for t in task_list}

    # 3) 完成 + 领取可接口化任务（失败不中断其他任务）
    for idx in (AUTO_TASKS if modules.get("tasks", True) else []):
        t = done_map.get(idx)
        if not t:
            continue
        if not task_types.get(idx, True):
            _log(account_id, remark, "任务", "skip", "配置已关闭任务[%s]" % idx)
            continue
        try:
            target = int(t.get("target") or 1)
            content_pending = idx in CONTENT_TASKS and int(t.get("curDone") or 0) < target
            if content_pending:
                # readArticle / like：真实接口行为完成后回查 curDone 确认，未确认不领奖
                st, msg = _do_content_task(account_id, remark, idx, c, t)
                if st == "login_invalid":
                    return "login_invalid", msg
                time.sleep(2.5)
                try:
                    _, jc = c.today_act_info()
                except Exception as e:
                    jc = None
                    _log(account_id, remark, "任务", "info",
                         "回查[%s]进度异常: %s" % (idx, proxy_pool.safe_exc(e)))
                if isinstance(jc, dict) and is_login_expired(jc):
                    return "login_invalid", "登录失效：%s" % jc.get("sMsg")
                cur = t.get("curDone")
                if isinstance(jc, dict) and _ulink_ok(jc):
                    # 只采信服务端重新给出的 curDone；回查缺该任务时不改进度
                    for x in ((jc.get("jData") or {}).get("integralTaskList") or []):
                        if x.get("index") == idx:
                            cur = x.get("curDone")
                            if cur is not None:
                                t["leftQual"] = x.get("leftQual", t.get("leftQual", 0))
                            break
                # 只有服务端回查进度确认达标才算完成，才允许后续领奖
                t["curDone"] = cur if cur else 0
                if st == "ok" and cur:
                    tasks_done += 1
                    stats["tasks_done"] = tasks_done
                    _log(account_id, remark, "任务", "success",
                         "完成[%s %s]（%s，服务端进度=%s）" % (idx, t.get("name"), msg, cur))
                elif st == "ok":
                    failed()
                    _log(account_id, remark, "任务", "fail",
                         "完成[%s]未计入：%s 后服务端进度仍为 0" % (idx, msg))
                else:
                    failed()
            elif t.get("curDone") == 0:
                time.sleep(1.0)
                _, jj = c.task_done(idx)
                if is_login_expired(jj):
                    return "login_invalid", "登录失效：%s" % jj.get("sMsg")
                if _ulink_ok(jj):
                    t["curDone"] = 1
                    tasks_done += 1
                    stats["tasks_done"] = tasks_done
                    _log(account_id, remark, "任务", "success",
                         "完成[%s %s]" % (idx, t.get("name")))
                elif _msg_has(jj, _ALREADY_DONE):
                    t["curDone"] = 1
                    tasks_done += 1
                    stats["tasks_done"] = tasks_done
                    _log(account_id, remark, "任务", "info",
                         "完成[%s %s] 已完成（幂等）: %s" % (idx, t.get("name"), _short(jj)))
                else:
                    failed()
                    _log(account_id, remark, "任务", "fail",
                         "完成[%s]失败: %s" % (idx, _short(jj)))
            else:
                # 重跑/补跑时任务已完成：仍计入完成数并留痕，避免显示「任务完成=0」
                tasks_done += 1
                stats["tasks_done"] = tasks_done
                _log(account_id, remark, "任务", "info",
                     "完成[%s %s] 已完成（跳过），进度=%s" % (idx, t.get("name"), t.get("curDone")))
            if t.get("leftQual", 0) > 0 and t.get("curDone", 0) > 0:
                time.sleep(1.0)
                _, jj = c.claim_task_reward(idx)
                if is_login_expired(jj):
                    return "login_invalid", "登录失效：%s" % jj.get("sMsg")
                if _ulink_ok(jj):
                    _log(account_id, remark, "任务奖励", "success",
                         "领取[%s %s] jData=%s" % (idx, t.get("name"), jj.get("jData")))
                    _reward(account_id, "task", "任务奖励·%s" % (t.get("name") or idx),
                            source="任务奖励", detail="jData=%s" % jj.get("jData"))
                elif _msg_has(jj, _ALREADY_CLAIMED):
                    _log(account_id, remark, "任务奖励", "info",
                         "领取[%s %s] 已领取（幂等）: %s"
                         % (idx, t.get("name"), _short(jj)))
                else:
                    failed()
                    _log(account_id, remark, "任务奖励", "fail",
                         "领取[%s]失败: %s" % (idx, _short(jj)))
        except Exception as e:
            failed()
            _log(account_id, remark, "任务", "fail", "任务[%s]异常: %s" % (idx, proxy_pool.safe_exc(e)))

    # sign 任务由签到自动完成，只领奖
    t = done_map.get("sign")
    if t and t.get("leftQual", 0) > 0 and t.get("curDone", 0) > 0:
        try:
            time.sleep(1.0)
            _, jj = c.claim_task_reward("sign")
            if is_login_expired(jj):
                return "login_invalid", "登录失效：%s" % jj.get("sMsg")
            if _ulink_ok(jj):
                _log(account_id, remark, "任务奖励", "success",
                     "领取[sign 今日签到] jData=%s" % jj.get("jData"))
                _reward(account_id, "task", "任务奖励·今日签到", source="任务奖励",
                        detail="jData=%s" % jj.get("jData"))
            elif _msg_has(jj, _ALREADY_CLAIMED):
                _log(account_id, remark, "任务奖励", "info",
                     "领取[sign 今日签到] 已领取（幂等）: %s" % _short(jj))
            else:
                failed()
                _log(account_id, remark, "任务奖励", "fail",
                     "领取[sign 今日签到]失败: %s" % _short(jj))
        except Exception as e:
            failed()
            _log(account_id, remark, "任务奖励", "fail", "sign 领奖异常: %s" % proxy_pool.safe_exc(e))

    # 4) 福利包（先查状态，只领免费项）
    if modules.get("welfare", True):
        _welfare(account_id, remark, c, report)
        if report.get("login_invalid"):
            return "login_invalid", "登录失效：福利包领取时凭证失效"
    else:
        _log(account_id, remark, "福利包", "skip", "配置已关闭福利包模块")

    # 5) 活跃度档位奖励——放在最后：所有任务做完后重查积分再领，每个档位连领两遍
    if modules.get("tier", True):
        integral = _claim_tiers(account_id, remark, c, integral, report)
    if report.get("login_invalid"):
        return "login_invalid", "登录失效：活跃度领取时凭证失效"

    # 6) 活跃度积分抽奖：情报积分满 100 且今日未抽时抽一次（独立开关，默认开启）
    if draw_enabled:
        _lucky_draw(account_id, remark, c, report)
        if report.get("login_invalid"):
            return "login_invalid", "登录失效：活跃度抽奖时凭证失效"
    else:
        _log(account_id, remark, "活跃度抽奖", "skip", "配置已关闭活跃度抽奖模块")
    stats["integral"] = integral

    stats["signed"] = signed
    stats["tasks_done"] = tasks_done
    base_detail = "签到=%s 任务完成=%s 活跃积分=%s" % (signed, tasks_done, integral)
    sign_missing = sign_enabled and signed != 1
    if sign_missing or report.get("failures"):
        reasons = []
        if sign_missing:
            reasons.append("签到未成功")
        if report.get("failures"):
            reasons.append("失败项=%d" % report["failures"])
        partial = "部分成功；" if (signed or tasks_done or report.get("failures") and not sign_missing) else ""
        return "fail", partial + base_detail + "；" + "，".join(reasons)
    return "success", base_detail


def _welfare(account_id, remark, c, report=None):
    """福利包：先查状态，只领免费项（跳过 jumpUrl/充值类），首次真实领取单独标注验证结果。"""
    if report is None:
        report = {}

    def failed():
        report["failures"] = int(report.get("failures") or 0) + 1

    try:
        _, j = c.welfare_status()
    except Exception as e:
        if _is_net_error(e):
            failed()
            _log(account_id, remark, "福利包", "fail", "ULink不可达，福利包未完成: %s" % proxy_pool.safe_exc(e))
            return
        raise
    if is_login_expired(j):
        report["login_invalid"] = True
        _log(account_id, remark, "福利包", "login_invalid", j.get("sMsg"))
        return
    if not _ulink_ok(j):
        failed()
        _log(account_id, remark, "福利包", "fail", "状态查询失败: %s" % _short(j))
        return
    jd = j.get("jData", {})
    items = jd if isinstance(jd, list) else (jd.get("list") if isinstance(jd, dict) else [])
    claimed = 0
    for it in (items or []):
        idx = it.get("index")
        name = it.get("name") or idx
        # 免费项判定：本层或 otherInfo 内有 jumpUrl（充值/购买跳转）一律跳过；
        # 名称/索引含充值类关键词也跳过（严禁消耗金币/点券/充值）
        other = it.get("otherInfo") if isinstance(it.get("otherInfo"), dict) else {}
        jump = it.get("jumpUrl") or other.get("jumpUrl")
        text = "%s %s %s" % (idx, name, other.get("jumpUrl") or "")
        PAY_KEYWORDS = ("充值", "购买", "首充", "月卡", "pay.qq.com", "buy", "purchase")
        if jump or idx == "play" or any(k.lower() in text.lower() for k in PAY_KEYWORDS):
            _log(account_id, remark, "福利包", "skip", "跳过充值/跳转项[%s]" % name)
            continue
        if not (it.get("leftQual", 0) > 0):
            continue  # 无可领取
        try:
            time.sleep(1.0)
            _, jj = c.welfare_gift(idx)
            if is_login_expired(jj):
                report["login_invalid"] = True
                _log(account_id, remark, "福利包", "login_invalid", jj.get("sMsg"))
                return
            if _ulink_ok(jj):
                claimed += 1
                # 首次真实领取：单独标注验证结果
                _log(account_id, remark, "福利包首次验证", "success",
                     "真实领取[%s] 响应=%s（本次为首次验证，请人工核对到账）" % (name, _short(jj)))
                _reward(account_id, "welfare", "福利包·%s" % name, package_id=idx, source="福利包")
            elif _msg_has(jj, _ALREADY_CLAIMED):
                _log(account_id, remark, "福利包", "info",
                     "领取[%s] 已领取（幂等）: %s" % (name, _short(jj)))
            else:
                failed()
                _log(account_id, remark, "福利包", "fail", "领取[%s]失败: %s" % (name, _short(jj)))
        except Exception as e:
            failed()
            _log(account_id, remark, "福利包", "fail", "领取[%s]异常: %s" % (name, proxy_pool.safe_exc(e)))
    if claimed == 0:
        _log(account_id, remark, "福利包", "info", "当前无免费可领取项")
