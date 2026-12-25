# -*- coding: utf-8 -*-
"""离线验证：活跃度档位「最后领 + 每档连领两遍」逻辑，以及 gift_list 解析。
不联网：用 FakeClient 替换 HyrzClient 接口，日志/台账打桩。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import runner  # noqa

CALLS = []
LEDGER = []
LOGS = []


def fake_log(account_id, remark, action, result, detail):
    LOGS.append((action, result, detail))


def fake_reward(account_id, kind, name, package_id="", count=1, source="", detail=""):
    LEDGER.append((kind, name, package_id, source))


runner._log = fake_log
runner._reward = fake_reward


class FakeClient:
    def __init__(self, integral, tiers):
        self.integral = integral
        self.tiers = tiers
        self.claimed = {}

    def today_act_info(self):
        return 200, {"iRet": 0, "sMsg": "ok",
                     "jData": {"actIntegral": self.integral, "task": self.tiers}}

    def claim_act_tier(self, index):
        CALLS.append(index)
        if self.claimed.get(index):
            return 200, {"iRet": 4050, "sMsg": "今日已领取"}
        self.claimed[index] = True
        return 200, {"iRet": 0, "sMsg": "领取成功", "jData": 400}


TIERS = [
    {"index": 0, "name": "声望x400+抽奖券", "target": 40, "leftQual": 1},
    {"index": 1, "name": "情报积分x100", "target": 60, "leftQual": 1},
    {"index": 2, "name": "忍玉x50", "target": 100, "leftQual": 1},
]


def main():
    # 场景1：任务完成后积分 110，三档全部达成 → 每档请求两次（首遍成功、二遍已领取）
    c = FakeClient(110, [dict(t) for t in TIERS])
    out = runner._claim_tiers(1, "测试", c, 0)
    assert out == 110, out
    assert CALLS == [0, 1, 2, 0, 1, 2], CALLS
    assert len(LEDGER) == 3, LEDGER
    ok = [l for l in LOGS if l[1] == "success"]
    already = [l for l in LOGS if "今日已领取" in l[2]]
    print("场景1 积分=110 → 请求序列", CALLS, "| 成功", len(ok), "| 已领取", len(already))

    # 场景2：积分只有 45 → 只领 target=40 的档位，另外两档记未达成
    CALLS.clear(); LEDGER.clear(); LOGS.clear()
    c = FakeClient(45, [dict(t) for t in TIERS])
    out = runner._claim_tiers(1, "测试", c, 0)
    assert out == 45, out
    assert CALLS == [0, 0], CALLS
    assert len(LEDGER) == 1, LEDGER
    print("场景2 积分=45 → 请求序列", CALLS, "| 台账", LEDGER)

    # 场景3：重查失败（ULink 返回异常）→ 不抛异常，返回兜底积分
    CALLS.clear()
    class Bad:
        def today_act_info(self):
            return 200, {"iRet": -1, "sMsg": "登录态失效"}
        def claim_act_tier(self, index):
            CALLS.append(index)
            return 200, {"iRet": 0}
    out = runner._claim_tiers(1, "测试", Bad(), 30)
    assert out == 30 and CALLS == [], (out, CALLS)
    print("场景3 重查登录失效 → 返回兜底积分 30，未发领奖请求")

    # 场景4：gift_list 解析（字典 / 逗号串 / 列表）
    g1 = {"iPackageId": "5753969,2758804", "sPackageName": ["声望×500"]}
    g2 = "5753994,2759065"
    g3 = [{"iPackageId": "2758833"}, "5753969"]
    assert runner._pkg_ids(g1) == ["5753969", "2758804"], runner._pkg_ids(g1)
    assert runner._pkg_ids(g2) == ["5753994", "2759065"]
    assert runner._pkg_ids(g3) == ["2758833", "5753969"], runner._pkg_ids(g3)
    assert runner._pkg_ids("") == []
    print("场景4 gift_list 解析 OK:", runner._pkg_ids(g1), runner._pkg_ids(g3))

    # 场景5：首次重查积分=0（结算延迟），第二遍前重查拿到 110 → 仍能全部领到
    CALLS.clear(); LEDGER.clear(); LOGS.clear()
    class Laggy:
        def __init__(self):
            self.n = 0
            self.claimed = {}
        def today_act_info(self):
            self.n += 1
            val = 0 if self.n == 1 else 110
            return 200, {"iRet": 0, "sMsg": "ok",
                         "jData": {"actIntegral": val, "task": [dict(t) for t in TIERS]}}
        def claim_act_tier(self, index):
            CALLS.append(index)
            if self.claimed.get(index):
                return 200, {"iRet": 4050, "sMsg": "今日已领取该奖励"}
            self.claimed[index] = True
            return 200, {"iRet": 0, "sMsg": "领取成功"}
    out = runner._claim_tiers(1, "测试", Laggy(), 0)
    assert out == 110, out
    assert CALLS == [0, 1, 2, 0, 1, 2], CALLS
    assert len(LEDGER) == 3, LEDGER
    print("场景5 积分延迟结算 0→110 → 请求序列", CALLS, "| 台账", len(LEDGER), "条")
    print("ALL PASS")


if __name__ == "__main__":
    main()
