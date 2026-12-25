# -*- coding: utf-8 -*-
"""离线回归：活跃度任务补齐（阅读帖子 / 点赞）、活跃度积分抽奖、任务计数。
不联网：HyrzClient 的 ULink 方法替换为记录桩，runner 日志/台账/网络全部打桩，临时 DB 都不用。

运行：python tools/test_activity_tasks.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "vendor"))

import checkin  # noqa: E402
import config_store  # noqa: E402
import runner  # noqa: E402


def ok(msg):
    print("PASS", msg)


# ---------- 1) 任务清单与配置默认值 ----------
assert checkin.TASKDONE_TASKS == ["dynamicArticle", "goldHelper", "scrollRecord",
                                  "actCalendar", "wallpaper", "ninja", "guestInfo"]
assert checkin.CONTENT_TASKS == ["readArticle", "like"]
assert checkin.AUTO_TASKS == checkin.TASKDONE_TASKS + checkin.CONTENT_TASKS
assert checkin.AUTO_TASKS[0] == "dynamicArticle"   # 兼容旧测试/旧逻辑取第一个任务
assert "readArticle" not in checkin.MANUAL_TASKS and "like" not in checkin.MANUAL_TASKS
assert set(checkin.MANUAL_TASKS) == {"duel", "active", "phone"}
assert config_store.AUTO_TASK_KEYS == checkin.AUTO_TASKS

cfg = config_store.normalize({"modules": {"sign": True, "tasks": True, "welfare": True}})
assert cfg["modules"]["draw"] is True, cfg["modules"]
assert cfg["modules"]["task_types"]["readArticle"] is True
assert cfg["modules"]["task_types"]["like"] is True
assert all(v is True for v in cfg["modules"]["task_types"].values())
assert len(cfg["modules"]["task_types"]) == len(checkin.AUTO_TASKS)
cfg = config_store.normalize({"modules": {"draw": False, "task_types": {"like": False}}})
assert cfg["modules"]["draw"] is False and cfg["modules"]["task_types"]["like"] is False
assert cfg["modules"]["task_types"]["readArticle"] is True
ok("任务清单：readArticle/like 进入自动任务，draw 模块默认开启且可关闭")


# ---------- 2) HyrzClient 新接口的请求构造 ----------
class CaptureClient(checkin.HyrzClient):
    def __init__(self):
        self.cfg = {"g_tk": 1842395457, "area": "2", "platId": "1", "partition": "1246",
                    "roleId": "90000000001", "openid": "o", "access_token": "t",
                    "acctype": "wxmini", "appid": "a"}
        self.sent = []

    def _ulink(self, route, body):
        self.sent.append((route, body))
        return 200, {"iRet": 0, "sMsg": "ok", "jData": {}}


cc = CaptureClient()
cc.article_list(2, 5)
cc.article_detail("abc123")
cc.do_like("abc123")
cc.user_lucky_draw()
routes = [r for r, _ in cc.sent]
assert routes == ["Ugc/articleList", "Ugc/articleDetail", "User/doLike", "Welfare/userLuckyDraw"], routes
b0, b1, b2, b3 = [b for _, b in cc.sent]
role = "area=2&platId=1&partition=1246&roleId=90000000001"
tail = "iActId=8265&sAppId=ULINK-AKKJ-784060&g_tk=1842395457"
assert b0 == "page=2&pageSize=5&format=1,2,3,4,5&%s&%s" % (role, tail), b0
assert b1 == "contentId=abc123&%s&%s" % (role, tail), b1
assert b2 == "contentId=abc123&op=1&contentType=ugc_article&%s&%s" % (role, tail), b2
assert b3 == "%s&%s" % (role, tail), b3
ok("HyrzClient：articleList / articleDetail / doLike / userLuckyDraw 请求体正确")


# ---------- 3) runner：阅读/点赞/抽奖 ----------
LOGS, REWARDS = [], []
runner._log = lambda aid, remark, action, result, detail: LOGS.append((action, result, detail))
runner._reward = lambda *a, **k: REWARDS.append((a, k))
runner.time.sleep = lambda _s: None
runner.HyrzClient = None  # 在 FakeClient 定义后替换


def ulink(jdata, msg="ok"):
    return {"iRet": 0, "sMsg": msg, "jData": jdata}


class FakeClient:
    handlers = {}
    last = None

    def __init__(self, cred=None, account_id=None):
        self.counts = {}
        FakeClient.last = self

    def _invoke(self, name, *args, **kw):
        self.counts[name] = self.counts.get(name, 0) + 1
        h = FakeClient.handlers.get(name)
        if h is None:
            raise AssertionError("unexpected client call: %s%s%s" % (name, args, kw))
        return 0, h(self.counts[name], *args, **kw)


for _n in ("sign", "today_act_info", "task_done", "claim_task_reward",
           "welfare_status", "welfare_gift", "claim_act_tier",
           "article_list", "article_detail", "do_like", "user_lucky_draw"):
    setattr(FakeClient, _n, (lambda n: lambda self, *a, **k: self._invoke(n, *a, **k))(_n))

runner.HyrzClient = FakeClient


def ams(ret=0, msg="签到成功"):
    return {"modRet": {"ret": ret, "sMsg": msg, "jData": {"gift_list": []}}}


def run_do(handlers, modules=None):
    mods = {"sign": True, "tasks": True, "task_types": {}, "welfare": True, "tier": True}
    if modules:
        mods.update(modules)
    runner.config_store.load = lambda: {"modules": mods}
    FakeClient.handlers = handlers
    stats = {}
    status, detail = runner._do_run(1, "测试角色", {}, stats)
    return status, detail, stats, FakeClient.last


# 3.1 全流程：阅读 1 帖 + 点赞 3 帖 + 抽奖一次
def today(cnt):
    if cnt == 1:
        return ulink({"actIntegral": 0, "icoIntegral": 300, "drawLotteryStatus": 1,
                      "integralTaskList": [
                          {"index": "readArticle", "name": "今日浏览1个帖子", "curDone": 0, "leftQual": 1, "target": 1},
                          {"index": "like", "name": "今日进行3次点赞", "curDone": 0, "leftQual": 1, "target": 3},
                      ], "task": []})
    return ulink({"actIntegral": 30, "icoIntegral": 300, "drawLotteryStatus": 1,
                  "integralTaskList": [
                      {"index": "readArticle", "name": "今日浏览1个帖子", "curDone": 1, "leftQual": 1, "target": 1},
                      {"index": "like", "name": "今日进行3次点赞", "curDone": 3, "leftQual": 1, "target": 3},
                  ], "task": []})


liked = []


def do_like(cnt, cid, op=1, ctype="ugc_article"):
    liked.append((cid, op, ctype))
    return ulink({})


status, detail, stats, client = run_do({
    "sign": lambda cnt: ams(),
    "today_act_info": today,
    "article_list": lambda cnt, page=1, size=10: ulink(
        [{"articleInfo": {"id": "p%d%d" % (page, i), "likeStatus": 0}} for i in range(3)]),
    "article_detail": lambda cnt, cid: ulink({"articleInfo": {"id": cid}}),
    "do_like": do_like,
    "claim_task_reward": lambda cnt, idx: ulink({}, "领取成功"),
    "welfare_status": lambda cnt: ulink([]),
    "user_lucky_draw": lambda cnt: ulink({"iPackageId": 999, "sPackageName": "随机忍玉", "incId": 7}),
})
assert status == "success", (status, detail, stats)
assert client.counts["article_detail"] == 1 and client.counts["do_like"] == 3, client.counts
assert client.counts.get("task_done", 0) == 0, client.counts
assert client.counts["claim_task_reward"] == 2, client.counts
assert client.counts["user_lucky_draw"] == 1, client.counts
assert stats["tasks_done"] == 2, stats
assert [c[0] for c in liked] == ["p10", "p11", "p12"], liked
assert all(c[1] == 1 and c[2] == "ugc_article" for c in liked)
assert any(a[1] == "draw" and k.get("package_id") == "999" for a, k in REWARDS), REWARDS
ok("全流程：阅读+点赞+领奖+抽奖；内容任务不走 taskDone，抽奖记入台账 kind=draw")

# 3.2 点赞跨页补足（跳过已点赞帖子）
liked[:] = []


def today_like(cnt):
    cur = 1 if cnt == 1 else 3
    return ulink({"actIntegral": 20, "integralTaskList": [
        {"index": "like", "name": "今日进行3次点赞", "curDone": cur, "leftQual": 1, "target": 3}], "task": []})


def art_mixed(cnt, page=1, size=10):
    if page == 1:
        return ulink([{"articleInfo": {"id": "x1", "likeStatus": 1}},
                      {"articleInfo": {"id": "x2", "likeStatus": 0}}])
    return ulink([{"articleInfo": {"id": "x3", "likeStatus": 0}},
                  {"articleInfo": {"id": "x4", "likeStatus": 0}}])


status, detail, stats, client = run_do({
    "sign": lambda cnt: ams(), "today_act_info": today_like, "article_list": art_mixed,
    "do_like": do_like, "claim_task_reward": lambda cnt, idx: ulink({}, "领取成功"),
    "welfare_status": lambda cnt: ulink([]),
})
assert status == "success" and stats["tasks_done"] == 1, (status, detail, stats)
assert [c[0] for c in liked] == ["x2", "x3"], liked
ok("点赞：已点赞的帖子跳过，跨页补足剩余次数")

# 3.3 抽奖状态：已抽/积分不足/字段缺失不抽；抽奖失败计失败项；已抽过幂等
def draw_case(payload, draw_handler=None, modules=None):
    status, detail, stats, client = run_do({
        "sign": lambda cnt: ams(),
        "today_act_info": lambda cnt: ulink(dict(payload, integralTaskList=[], task=[])),
        "welfare_status": lambda cnt: ulink([]),
        "user_lucky_draw": draw_handler or (lambda cnt: ulink({})),
    }, modules)
    return status, detail, stats, client


st, d, _, c = draw_case({"icoIntegral": 500, "drawLotteryStatus": 0})
assert st == "success" and c.counts.get("user_lucky_draw", 0) == 0, (st, d, c.counts)
st, d, _, c = draw_case({"icoIntegral": 99, "drawLotteryStatus": 1})
assert st == "success" and c.counts.get("user_lucky_draw", 0) == 0, (st, d, c.counts)
st, d, _, c = draw_case({"actIntegral": 0})
assert st == "success" and c.counts.get("user_lucky_draw", 0) == 0, (st, d, c.counts)
st, d, _, c = draw_case({"icoIntegral": 100, "drawLotteryStatus": 1},
                        lambda cnt: {"iRet": -1, "sMsg": "系统繁忙"})
assert st == "fail" and "失败项=1" in d and c.counts["user_lucky_draw"] == 1, (st, d)
st, d, _, c = draw_case({"icoIntegral": 100, "drawLotteryStatus": 1},
                        lambda cnt: {"iRet": -1, "sMsg": "今日已抽奖，明日再来"})
assert st == "success" and c.counts["user_lucky_draw"] == 1, (st, d)
st, d, _, c = draw_case({"icoIntegral": 100, "drawLotteryStatus": 1}, modules={"draw": False})
assert st == "success" and c.counts.get("user_lucky_draw", 0) == 0, (st, d, c.counts)
st, d, _, c = draw_case({"icoIntegral": 100, "drawLotteryStatus": 1}, modules={"tier": False})
assert st == "success" and c.counts.get("user_lucky_draw", 0) == 0, (st, d, c.counts)  # 旧配置无 draw 键跟随 tier
st, d, _, c = draw_case({"icoIntegral": 100, "drawLotteryStatus": 1},
                        lambda cnt: {"iRet": 101, "sMsg": "登录失效"})
assert st == "login_invalid", (st, d)
ok("抽奖：已抽/积分不足/字段缺失不抽；失败计失败项；已抽过幂等；draw 开关与旧配置兼容；登录失效传播")

# 3.4 重跑：taskDone 类任务已完成 -> 计入 tasks_done 且不重复调用
done_list = [{"index": k, "name": k, "curDone": 1, "leftQual": 0} for k in checkin.TASKDONE_TASKS]
status, detail, stats, client = run_do({
    "sign": lambda cnt: ams(100012, "今日已签到"),
    "today_act_info": lambda cnt: ulink({"actIntegral": 100, "integralTaskList": done_list, "task": []}),
    "welfare_status": lambda cnt: ulink([]),
})
assert status == "success" and stats["tasks_done"] == len(checkin.TASKDONE_TASKS), (status, detail, stats)
assert client.counts.get("task_done", 0) == 0
ok("重跑：已完成任务计入 tasks_done 并留痕，不再重复 taskDone")

print("\nALL PASS — test_activity_tasks")
