"""跨机构调换与名额协调的测试：互换、冲突、版本、到期、并发与持久化。

运行：
    cd case_export_service && python3 -m unittest discover -s tests -v
"""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from case_export.api import Api
from case_export.placement import PlacementService
from case_export.server import make_handler

OWNER = "owner"
MANAGER = "manager"
RECIPIENT = "recipient"

ORG_A = "org-a"
ORG_B = "org-b"
ORG_C = "org-c"
ORG_D = "org-d"


class ManualClock:
    """可手动推进的时钟，让截止时刻/到期的测试完全确定。"""

    def __init__(self, start=datetime(2026, 6, 1, 9, 0, 0, tzinfo=timezone.utc)):
        self._t = start

    def __call__(self):
        return self._t

    def advance(self, **kwargs):
        self._t = self._t + timedelta(**kwargs)

    def iso_after(self, **kwargs):
        return (self._t + timedelta(**kwargs)).isoformat()


def item(case_id, from_org, to_org):
    return {"case_id": case_id, "from_org_id": from_org, "to_org_id": to_org}


class PlacementTest(unittest.TestCase):
    def setUp(self):
        self.clock = ManualClock()
        self.service = PlacementService(now_fn=self.clock)
        self.api = Api(placement_service=self.service)

    # ------------------------------------------------------------- 基础调用
    def call(self, method, path, role, org=None, body=None, query=None, actor=None):
        headers = {"X-Actor-Role": role, "X-Actor-Id": actor or f"{role}-1"}
        if org is not None:
            headers["X-Org-Id"] = org
        return self.api.handle(method, path, body=body, headers=headers, query=query)

    # ------------------------------------------------------------- 编排助手
    def set_capacity(self, org, capacity, expect=200):
        status, payload = self.call("PUT", f"/orgs/{org}/capacity", MANAGER,
                                    body={"capacity": capacity})
        self.assertEqual(status, expect, payload)
        return payload

    def setup_orgs(self, caps):
        for org, cap in caps.items():
            self.set_capacity(org, cap)

    def place(self, case_id, org, expect=201):
        status, payload = self.call("POST", "/placements", MANAGER,
                                    body={"case_id": case_id, "org_id": org})
        self.assertEqual(status, expect, payload)
        return payload

    def transfer(self, case_id, to_org, expect=200):
        status, payload = self.call("POST", "/transfers", MANAGER,
                                    body={"case_id": case_id, "to_org_id": to_org})
        self.assertEqual(status, expect, payload)
        return payload

    def end_service(self, case_id, expect=200):
        status, payload = self.call("DELETE", f"/placements/{case_id}", MANAGER)
        self.assertEqual(status, expect, payload)
        return payload

    def create_swap(self, swap_id, items, deadline=None, expect=201):
        body = {"swap_id": swap_id,
                "deadline": deadline or self.clock.iso_after(hours=1),
                "items": items}
        status, payload = self.call("POST", "/swaps", MANAGER, body=body)
        self.assertEqual(status, expect, payload)
        return payload

    def revise(self, swap_id, version, items, deadline=None, expect=200):
        body = {"version": version,
                "deadline": deadline or self.clock.iso_after(hours=2),
                "items": items}
        status, payload = self.call("POST", f"/swaps/{swap_id}/revise", MANAGER,
                                    body=body)
        self.assertEqual(status, expect, payload)
        return payload

    def withdraw(self, swap_id, version, expect=200):
        status, payload = self.call("POST", f"/swaps/{swap_id}/withdraw", MANAGER,
                                    body={"version": version})
        self.assertEqual(status, expect, payload)
        return payload

    def decide(self, swap_id, org, version, decision="approve", expect=200):
        status, payload = self.call("POST", f"/swaps/{swap_id}/decisions", RECIPIENT,
                                    org=org,
                                    body={"version": version, "decision": decision})
        self.assertEqual(status, expect, payload)
        return payload

    def capacity(self, org):
        status, payload = self.call("GET", f"/orgs/{org}/capacity", MANAGER)
        self.assertEqual(status, 200, payload)
        return payload

    def placement_of(self, case_id):
        status, payload = self.call("GET", f"/placements/{case_id}", MANAGER)
        self.assertEqual(status, 200, payload)
        return payload

    def swap(self, swap_id):
        status, payload = self.call("GET", f"/swaps/{swap_id}", MANAGER)
        self.assertEqual(status, 200, payload)
        return payload

    # =================================================================
    # 核心场景：两家机构都满员，普通转介办不了，互换个案可以完成
    # =================================================================
    def test_full_orgs_swap_completes_referral(self):
        self.setup_orgs({ORG_A: 1, ORG_B: 1})
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)

        # 两家都满员：普通转介没有名额
        payload = self.transfer("case-1", ORG_B, expect=409)
        self.assertEqual(payload["error"]["code"], "capacity_exceeded")

        # 互换个案：双方净增都是 0，不需要额外名额
        created = self.create_swap(
            "sw-1", [item("case-1", ORG_A, ORG_B), item("case-2", ORG_B, ORG_A)])
        self.assertEqual(created["status"], "pending")
        self.assertEqual(created["current_version"], 1)
        self.assertEqual(created["required_orgs"], [ORG_A, ORG_B])
        self.assertEqual(self.capacity(ORG_A)["reserved"], 0)
        self.assertEqual(self.capacity(ORG_B)["reserved"], 0)

        # 待批期间原安置继续占额
        self.assertEqual(self.placement_of("case-1")["org_id"], ORG_A)
        self.assertEqual(self.placement_of("case-1")["locked_by"], "sw-1")

        # 一方核准后仍未交割
        self.decide("sw-1", ORG_A, 1)
        self.assertEqual(self.swap("sw-1")["status"], "pending")
        self.assertEqual(self.placement_of("case-1")["org_id"], ORG_A)

        # 最后一份同意到达：安置、占用与调换结果一起生效
        done = self.decide("sw-1", ORG_B, 1)
        self.assertEqual(done["status"], "executed")
        self.assertEqual(self.placement_of("case-1")["org_id"], ORG_B)
        self.assertEqual(self.placement_of("case-2")["org_id"], ORG_A)
        for org in (ORG_A, ORG_B):
            cap = self.capacity(org)
            self.assertEqual((cap["occupancy"], cap["reserved"], cap["available"]),
                             (1, 0, 0))

    # =================================================================
    # 提交校验：当前安置、单内唯一、机构存在、截止时刻、编号唯一
    # =================================================================
    def test_swap_submission_validation(self):
        self.setup_orgs({ORG_A: 2, ORG_B: 1})
        self.place("case-1", ORG_A)

        # 目标机构未登记名额
        payload = self.create_swap("sw-x", [item("case-1", ORG_A, "org-nowhere")],
                                   expect=404)
        self.assertEqual(payload["error"]["code"], "unknown_org")
        # 个案没有当前安置
        payload = self.create_swap("sw-x", [item("case-2", ORG_A, ORG_B)], expect=409)
        self.assertEqual(payload["error"]["code"], "placement_mismatch")
        # 声明的当前机构与实际安置不符
        payload = self.create_swap("sw-x", [item("case-1", ORG_B, ORG_A)], expect=409)
        self.assertEqual(payload["error"]["code"], "placement_mismatch")
        # 同一家机构之内不算调换
        payload = self.create_swap("sw-x", [item("case-1", ORG_A, ORG_A)], expect=400)
        self.assertEqual(payload["error"]["code"], "same_org")
        # 同一个案在单内出现两次
        payload = self.create_swap(
            "sw-x", [item("case-1", ORG_A, ORG_B), item("case-1", ORG_A, ORG_B)],
            expect=400)
        self.assertEqual(payload["error"]["code"], "duplicate_case")
        # 空单
        self.create_swap("sw-x", [], expect=400)
        # 截止时刻不在未来
        payload = self.create_swap("sw-x", [item("case-1", ORG_A, ORG_B)],
                                   deadline=self.clock.iso_after(hours=-1),
                                   expect=400)
        self.assertEqual(payload["error"]["code"], "deadline_not_future")
        # 编号唯一
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B)])
        payload = self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B)], expect=409)
        self.assertEqual(payload["error"]["code"], "swap_exists")

    # =================================================================
    # 预留规则：只预留净增名额；预期净转出在交割前不供他人使用
    # =================================================================
    def test_net_outflow_not_available_before_settlement(self):
        self.setup_orgs({ORG_A: 2, ORG_B: 1})
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)  # B 满员

        # sw-1：case-2 从 B 转到 A。A 净增 1（预留 1）；B 预期净转出 1
        self.create_swap("sw-1", [item("case-2", ORG_B, ORG_A)])
        cap_a = self.capacity(ORG_A)
        self.assertEqual((cap_a["occupancy"], cap_a["reserved"], cap_a["available"]),
                         (1, 1, 0))
        self.assertEqual(cap_a["reservations"],
                         [{"swap_id": "sw-1", "version": 1, "net": 1, "reserved": 1}])
        cap_b = self.capacity(ORG_B)
        self.assertEqual((cap_b["occupancy"], cap_b["reserved"], cap_b["available"]),
                         (1, 0, 0))

        # B 预期空出的名额在交割前别人用不了：安置 / 调换单 / 普通转介都被拒
        self.place("case-9", ORG_B, expect=409)
        payload = self.create_swap("sw-2", [item("case-1", ORG_A, ORG_B)], expect=409)
        self.assertEqual(payload["error"]["code"], "capacity_exceeded")
        self.transfer("case-1", ORG_B, expect=409)
        # A 的预留同样挡住别人进 A
        self.place("case-8", ORG_A, expect=409)

        # 交割后 B 的名额真正空出
        self.decide("sw-1", ORG_A, 1)
        self.decide("sw-1", ORG_B, 1)
        cap_b = self.capacity(ORG_B)
        self.assertEqual((cap_b["occupancy"], cap_b["available"]), (0, 1))
        self.place("case-9", ORG_B)

    # =================================================================
    # 同单转出与转入相抵：链式调换只在净增端预留
    # =================================================================
    def test_same_order_inflow_outflow_offset(self):
        self.setup_orgs({ORG_A: 1, ORG_B: 1, ORG_C: 1})
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)

        # case-1 A->B、case-2 B->C：A 净 -1，B 净 0，C 净 +1
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B),
                                  item("case-2", ORG_B, ORG_C)])
        self.assertEqual(self.capacity(ORG_A)["reserved"], 0)
        self.assertEqual(self.capacity(ORG_B)["reserved"], 0)  # 转入转出相抵
        self.assertEqual(self.capacity(ORG_C)["reserved"], 1)
        # C 的预留挡住普通安置
        self.place("case-9", ORG_C, expect=409)

        # 三家机构都涉及，须全体核准才交割
        self.decide("sw-1", ORG_A, 1)
        self.decide("sw-1", ORG_C, 1)
        self.assertEqual(self.swap("sw-1")["status"], "pending")
        self.assertEqual(self.placement_of("case-1")["org_id"], ORG_A)
        self.decide("sw-1", ORG_B, 1)
        self.assertEqual(self.placement_of("case-1")["org_id"], ORG_B)
        self.assertEqual(self.placement_of("case-2")["org_id"], ORG_C)

    # =================================================================
    # 个案同一时间只能参与一张待批单；安置唯一
    # =================================================================
    def test_case_locked_in_single_pending_order(self):
        self.setup_orgs({ORG_A: 2, ORG_B: 1, ORG_C: 1})
        self.place("case-1", ORG_A)
        # 一个个案最多一处当前安置
        payload = self.place("case-1", ORG_A, expect=409)
        self.assertEqual(payload["error"]["code"], "case_already_placed")

        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B)])
        # 待批期间不能再进别的调换单
        payload = self.create_swap("sw-2", [item("case-1", ORG_A, ORG_C)], expect=409)
        self.assertEqual(payload["error"]["code"], "case_locked")
        # 被拒后个案解锁，可以进新单
        self.decide("sw-1", ORG_B, 1, decision="reject")
        self.assertEqual(self.placement_of("case-1")["locked_by"], None)
        self.create_swap("sw-2", [item("case-1", ORG_A, ORG_C)])

    # =================================================================
    # 拒绝：立即解除预留与个案占用，原安置照常
    # =================================================================
    def test_reject_releases_reservation(self):
        self.setup_orgs({ORG_A: 2, ORG_B: 1})
        self.place("case-1", ORG_A)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B)])
        self.assertEqual(self.capacity(ORG_B)["reserved"], 1)

        self.decide("sw-1", ORG_A, 1)
        payload = self.decide("sw-1", ORG_B, 1, decision="reject")
        self.assertEqual(payload["status"], "rejected")
        # 预留解除、个案解锁、原安置照常
        self.assertEqual(self.capacity(ORG_B)["reserved"], 0)
        self.assertEqual(self.placement_of("case-1")["org_id"], ORG_A)
        self.assertEqual(self.placement_of("case-1")["locked_by"], None)
        # 终态单据不再接受决定
        payload = self.decide("sw-1", ORG_A, 1, expect=409)
        self.assertEqual(payload["error"]["code"], "order_not_pending")

    # =================================================================
    # 撤回：须指明版本；立即解除预留
    # =================================================================
    def test_withdraw_releases_reservation(self):
        self.setup_orgs({ORG_A: 2, ORG_B: 1})
        self.place("case-1", ORG_A)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B)])

        payload = self.withdraw("sw-1", 9, expect=409)
        self.assertEqual(payload["error"]["code"], "stale_version")
        payload = self.withdraw("sw-1", 1)
        self.assertEqual(payload["status"], "withdrawn")
        self.assertEqual(self.capacity(ORG_B)["reserved"], 0)
        self.assertEqual(self.placement_of("case-1")["org_id"], ORG_A)
        self.assertEqual(self.placement_of("case-1")["locked_by"], None)
        self.decide("sw-1", ORG_A, 1, expect=409)

    # =================================================================
    # 截止时刻：到期立即解除预留；过期的决定不能生效
    # =================================================================
    def test_deadline_expires_order(self):
        self.setup_orgs({ORG_A: 2, ORG_B: 1})
        self.place("case-1", ORG_A)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B)],
                         deadline=self.clock.iso_after(minutes=30))
        self.decide("sw-1", ORG_A, 1)

        self.clock.advance(minutes=31)
        # B 的决定来晚了：单据已到期
        payload = self.decide("sw-1", ORG_B, 1, expect=409)
        self.assertEqual(payload["error"]["code"], "order_not_pending")
        order = self.swap("sw-1")
        self.assertEqual(order["status"], "expired")
        # 预留与个案占用解除，原安置照常
        self.assertEqual(self.capacity(ORG_B)["reserved"], 0)
        self.assertEqual(self.placement_of("case-1")["org_id"], ORG_A)
        self.assertEqual(self.placement_of("case-1")["locked_by"], None)
        # 个案可以进新单
        self.create_swap("sw-2", [item("case-1", ORG_A, ORG_B)])

    # =================================================================
    # 修订：新版重新审批、按新版重新预留；过时决定不能生效
    # =================================================================
    def test_revision_replaces_and_reapproves(self):
        self.setup_orgs({ORG_A: 1, ORG_B: 2, ORG_C: 1})
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)  # B 还剩 1 个名额
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B)])
        self.decide("sw-1", ORG_A, 1)  # A 已核准 v1

        # 修订须指明所针对的版本
        payload = self.revise("sw-1", 9, [item("case-1", ORG_A, ORG_C)], expect=409)
        self.assertEqual(payload["error"]["code"], "stale_version")

        revised = self.revise("sw-1", 1, [item("case-1", ORG_A, ORG_C)])
        self.assertEqual(revised["current_version"], 2)
        self.assertEqual(revised["decisions"], {})                # 重新审批
        self.assertEqual(revised["required_orgs"], [ORG_A, ORG_C])
        self.assertEqual(len(revised["versions"]), 2)
        # 预留从 B 挪到 C
        self.assertEqual(self.capacity(ORG_B)["reserved"], 0)
        self.assertEqual(self.capacity(ORG_C)["reserved"], 1)

        # 过时决定不能生效：针对 v1 的决定被拒
        payload = self.decide("sw-1", ORG_B, 1, expect=409)
        self.assertEqual(payload["error"]["code"], "stale_version")
        # B 已不参与新版
        payload = self.decide("sw-1", ORG_B, 2, expect=403)
        self.assertEqual(payload["error"]["code"], "not_involved")

        # 新版重新审批后交割
        self.decide("sw-1", ORG_A, 2)
        payload = self.decide("sw-1", ORG_C, 2)
        self.assertEqual(payload["status"], "executed")
        self.assertEqual(self.placement_of("case-1")["org_id"], ORG_C)

    # =================================================================
    # 修订失败：原版的预留与核准原封不动
    # =================================================================
    def test_failed_revision_keeps_original(self):
        self.setup_orgs({ORG_A: 2, ORG_B: 2, ORG_C: 1})
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)  # B 还剩 1 个名额
        self.place("case-3", ORG_C)  # C 满员
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B)])
        self.decide("sw-1", ORG_A, 1)

        # 修订到 C：C 没有名额 -> 失败
        payload = self.revise("sw-1", 1, [item("case-1", ORG_A, ORG_C)], expect=409)
        self.assertEqual(payload["error"]["code"], "capacity_exceeded")
        # 原版不动：版本、核准、预留都保持
        order = self.swap("sw-1")
        self.assertEqual(order["current_version"], 1)
        self.assertEqual(order["decisions"], {ORG_A: "approve"})
        self.assertEqual(self.capacity(ORG_B)["reserved"], 1)
        # 修订到不存在的个案同样失败且不伤原版
        self.revise("sw-1", 1, [item("case-9", ORG_A, ORG_C)], expect=409)
        self.assertEqual(self.swap("sw-1")["current_version"], 1)

        # 原版继续走完
        payload = self.decide("sw-1", ORG_B, 1)
        self.assertEqual(payload["status"], "executed")
        self.assertEqual(self.placement_of("case-1")["org_id"], ORG_B)

    # =================================================================
    # 修订后被移出单据的个案立即解锁
    # =================================================================
    def test_revision_unlocks_removed_cases(self):
        self.setup_orgs({ORG_A: 2, ORG_B: 2})
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_A)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B),
                                  item("case-2", ORG_A, ORG_B)])
        self.assertEqual(self.capacity(ORG_B)["reserved"], 2)

        # 修订为只转 case-1：case-2 解锁，预留降为 1
        self.revise("sw-1", 1, [item("case-1", ORG_A, ORG_B)])
        self.assertEqual(self.capacity(ORG_B)["reserved"], 1)
        self.assertEqual(self.placement_of("case-2")["locked_by"], None)
        # case-2 可以进新单
        self.create_swap("sw-2", [item("case-2", ORG_A, ORG_B)])

    # =================================================================
    # 紧急普通转介：按解除本单预留后的容量判断；成功则作废待批单
    # =================================================================
    def test_urgent_transfer_voids_pending_order(self):
        self.setup_orgs({ORG_A: 2, ORG_B: 1})
        self.place("case-1", ORG_A)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B)])
        # B 的名额已被本单预留，普通视角看是满的
        self.assertEqual(self.capacity(ORG_B)["available"], 0)

        # 紧急转介 case-1 -> B：解除本单预留后容量够 -> 办理成功，本单作废
        payload = self.transfer("case-1", ORG_B)
        self.assertEqual(payload["org_id"], ORG_B)
        self.assertEqual(payload["voided_swap_id"], "sw-1")
        order = self.swap("sw-1")
        self.assertEqual(order["status"], "voided")
        self.assertEqual(order["outcome_reason"], "case_referred")
        self.assertEqual(self.capacity(ORG_B)["reserved"], 0)
        self.assertEqual(self.placement_of("case-1")["locked_by"], None)

    def test_urgent_transfer_voids_order_but_keeps_other_cases(self):
        self.setup_orgs({ORG_A: 1, ORG_B: 1, ORG_C: 2})
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B),
                                  item("case-2", ORG_B, ORG_A)])

        # 紧急把 case-1 转到第三家机构：整单作废，case-2 留在原处并解锁
        payload = self.transfer("case-1", ORG_C)
        self.assertEqual(payload["voided_swap_id"], "sw-1")
        self.assertEqual(self.swap("sw-1")["status"], "voided")
        self.assertEqual(self.placement_of("case-2")["org_id"], ORG_B)
        self.assertEqual(self.placement_of("case-2")["locked_by"], None)
        # case-2 可以参与新调换单
        self.create_swap("sw-2", [item("case-2", ORG_B, ORG_A)])

    # =================================================================
    # 紧急普通转介失败：待批单仍然有效
    # =================================================================
    def test_urgent_transfer_failure_keeps_order(self):
        self.setup_orgs({ORG_A: 2, ORG_B: 1, ORG_C: 1})
        self.place("case-1", ORG_A)
        self.place("case-9", ORG_C)  # C 满员
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B)])

        # 紧急转介到满员的 C：失败，待批单不受影响
        self.transfer("case-1", ORG_C, expect=409)
        order = self.swap("sw-1")
        self.assertEqual(order["status"], "pending")
        self.assertEqual(self.capacity(ORG_B)["reserved"], 1)
        self.assertEqual(self.placement_of("case-1")["org_id"], ORG_A)
        self.assertEqual(self.placement_of("case-1")["locked_by"], "sw-1")

        # 单据照常审批交割
        self.decide("sw-1", ORG_A, 1)
        self.decide("sw-1", ORG_B, 1)
        self.assertEqual(self.placement_of("case-1")["org_id"], ORG_B)

    # =================================================================
    # 结束服务：释放名额，并作废涉及该个案的待批单
    # =================================================================
    def test_end_service_voids_pending_order(self):
        self.setup_orgs({ORG_A: 2, ORG_B: 1})
        self.place("case-1", ORG_A)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B)])

        payload = self.end_service("case-1")
        self.assertEqual(payload["voided_swap_id"], "sw-1")
        self.assertEqual(self.swap("sw-1")["status"], "voided")
        self.assertEqual(self.swap("sw-1")["outcome_reason"], "case_ended")
        status, _ = self.call("GET", "/placements/case-1", MANAGER)
        self.assertEqual(status, 404)
        self.assertEqual(self.capacity(ORG_A)["occupancy"], 0)
        self.assertEqual(self.capacity(ORG_B)["reserved"], 0)
        self.end_service("case-1", expect=404)

    # =================================================================
    # 同一决定重送不能重复交割
    # =================================================================
    def test_duplicate_decision_cannot_settle_twice(self):
        self.setup_orgs({ORG_A: 1, ORG_B: 1})
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B),
                                  item("case-2", ORG_B, ORG_A)])

        self.decide("sw-1", ORG_A, 1)
        payload = self.decide("sw-1", ORG_A, 1, expect=409)  # 重送
        self.assertEqual(payload["error"]["code"], "duplicate_decision")
        payload = self.decide("sw-1", ORG_B, 1)
        self.assertEqual(payload["status"], "executed")
        # 交割后再送任何决定都无效，安置不会被搬第二次
        self.decide("sw-1", ORG_A, 1, expect=409)
        self.decide("sw-1", ORG_B, 1, expect=409)
        self.assertEqual(self.placement_of("case-1")["org_id"], ORG_B)
        self.assertEqual(self.placement_of("case-2")["org_id"], ORG_A)
        self.assertEqual(self.capacity(ORG_A)["occupancy"], 1)
        self.assertEqual(self.capacity(ORG_B)["occupancy"], 1)

    # =================================================================
    # 决定的身份与版本约束
    # =================================================================
    def test_decision_requires_involvement_and_current_version(self):
        self.setup_orgs({ORG_A: 2, ORG_B: 1, ORG_C: 1})
        self.place("case-1", ORG_A)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B)])

        # 未参与的机构不能决定
        payload = self.decide("sw-1", ORG_C, 1, expect=403)
        self.assertEqual(payload["error"]["code"], "not_involved")
        # 版本不符
        payload = self.decide("sw-1", ORG_A, 7, expect=409)
        self.assertEqual(payload["error"]["code"], "stale_version")
        # 非法决定
        payload = self.decide("sw-1", ORG_A, 1, decision="maybe", expect=400)
        self.assertEqual(payload["error"]["code"], "bad_decision")
        # 不存在的单据
        self.decide("sw-9", ORG_A, 1, expect=404)

    # =================================================================
    # 设置容量：不得低于现有占用 + 有效预留
    # =================================================================
    def test_capacity_setting_respects_commitments(self):
        self.setup_orgs({ORG_A: 2, ORG_B: 1})
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_A)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B)])  # 预留 B 1

        payload = self.set_capacity(ORG_B, 0, expect=409)  # 低于 占用0+预留1
        self.assertEqual(payload["error"]["code"], "capacity_below_commitments")
        self.set_capacity(ORG_A, 1, expect=409)            # 低于占用 2
        self.set_capacity(ORG_A, 2)                        # 等于占用，可以
        self.set_capacity(ORG_B, 1)                        # 等于占用+预留，可以
        self.set_capacity(ORG_A, -1, expect=400)
        self.set_capacity(ORG_A, "many", expect=400)

    # =================================================================
    # 普通安置/转介与名额占用
    # =================================================================
    def test_normal_transfer_and_placement_rules(self):
        self.setup_orgs({ORG_A: 1, ORG_B: 1})
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_A, expect=409)  # A 满员

        payload = self.transfer("case-1", ORG_B)
        self.assertEqual((payload["from_org_id"], payload["org_id"]), (ORG_A, ORG_B))
        self.assertEqual(payload["voided_swap_id"], None)
        self.assertEqual(self.capacity(ORG_A)["occupancy"], 0)
        self.assertEqual(self.capacity(ORG_B)["occupancy"], 1)

        self.transfer("case-1", ORG_B, expect=409)          # 已在目标机构
        self.transfer("case-2", ORG_B, expect=404)          # 个案未安置
        self.transfer("case-1", "org-nowhere", expect=404)  # 机构未登记
        self.place("case-3", "org-nowhere", expect=404)

        # 结束服务释放名额
        self.end_service("case-1")
        self.assertEqual(self.capacity(ORG_B)["occupancy"], 0)
        self.place("case-3", ORG_B)

    # =================================================================
    # 机构视角：只能看到本机构涉及的调换项与本机构的名额/安置
    # =================================================================
    def test_org_scoped_views(self):
        self.setup_orgs({ORG_A: 1, ORG_B: 2, ORG_C: 1, ORG_D: 1})
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_C)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B),
                                  item("case-2", ORG_C, ORG_B)])

        # org-a 只能看到涉及自己的那条
        status, payload = self.call("GET", "/swaps/sw-1", RECIPIENT, org=ORG_A)
        self.assertEqual(status, 200, payload)
        self.assertEqual([i["case_id"] for i in payload["items"]], ["case-1"])
        self.assertEqual(payload["awaiting_my_decision"], True)
        # org-b 两条都涉及
        status, payload = self.call("GET", "/swaps/sw-1", RECIPIENT, org=ORG_B)
        self.assertEqual(len(payload["items"]), 2)
        # 未参与的机构看不到这张单
        status, _ = self.call("GET", "/swaps/sw-1", RECIPIENT, org=ORG_D)
        self.assertEqual(status, 403)
        # 列表同样过滤
        status, payload = self.call("GET", "/swaps", RECIPIENT, org=ORG_C)
        self.assertEqual([s["swap_id"] for s in payload["swaps"]], ["sw-1"])
        status, payload = self.call("GET", "/swaps", RECIPIENT, org=ORG_D)
        self.assertEqual(payload["swaps"], [])
        # 机构只能看本机构的名额与安置
        status, _ = self.call("GET", f"/orgs/{ORG_B}/capacity", RECIPIENT, org=ORG_A)
        self.assertEqual(status, 403)
        status, _ = self.call("GET", "/placements/case-2", RECIPIENT, org=ORG_A)
        self.assertEqual(status, 403)
        status, payload = self.call("GET", "/placements", RECIPIENT, org=ORG_A)
        self.assertEqual([p["case_id"] for p in payload["placements"]], ["case-1"])
        # 经理/拥有者看得到全部
        status, payload = self.call("GET", "/swaps/sw-1", MANAGER)
        self.assertEqual(len(payload["items"]), 2)
        status, payload = self.call("GET", "/orgs", OWNER)
        self.assertEqual(len(payload["orgs"]), 4)

    # =================================================================
    # 角色分离
    # =================================================================
    def test_role_separation(self):
        self.setup_orgs({ORG_A: 1, ORG_B: 1})
        self.place("case-1", ORG_A)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B)])

        # 接收方不能设容量/登记安置/建单/修订/撤回
        status, _ = self.call("PUT", f"/orgs/{ORG_A}/capacity", RECIPIENT,
                              org=ORG_A, body={"capacity": 5})
        self.assertEqual(status, 403)
        status, _ = self.call("POST", "/placements", RECIPIENT, org=ORG_A,
                              body={"case_id": "case-2", "org_id": ORG_A})
        self.assertEqual(status, 403)
        status, _ = self.call("POST", "/swaps", RECIPIENT, org=ORG_A, body={})
        self.assertEqual(status, 403)
        # 经理不能替机构作决定
        status, _ = self.call("POST", "/swaps/sw-1/decisions", MANAGER,
                              body={"version": 1, "decision": "approve"})
        self.assertEqual(status, 403)
        # 拥有者不能办理名额与调换业务
        status, _ = self.call("POST", "/swaps", OWNER, body={})
        self.assertEqual(status, 403)
        status, _ = self.call("POST", "/transfers", OWNER,
                              body={"case_id": "case-1", "to_org_id": ORG_B})
        self.assertEqual(status, 403)
        # 机构决定必须带 X-Org-Id
        status, _ = self.call("POST", "/swaps/sw-1/decisions", RECIPIENT,
                              body={"version": 1, "decision": "approve"})
        self.assertEqual(status, 403)

    # =================================================================
    # 持久化：调换与安置状态在服务重启后仍可用
    # =================================================================
    def test_persistence_across_restart(self):
        with tempfile.TemporaryDirectory() as data_dir:
            clock = ManualClock()
            svc1 = PlacementService(data_dir=data_dir, now_fn=clock)
            svc1.set_capacity(ORG_A, 1)
            svc1.set_capacity(ORG_B, 1)
            svc1.register_placement("case-1", ORG_A)
            svc1.register_placement("case-2", ORG_B)
            svc1.create_swap("sw-1",
                             deadline=clock.iso_after(hours=1),
                             items=[item("case-1", ORG_A, ORG_B),
                                    item("case-2", ORG_B, ORG_A)])
            svc1.decide("sw-1", ORG_A, 1, "approve")
            state_file = os.path.join(data_dir, "placement_state.json")
            self.assertTrue(os.path.exists(state_file))

            # 模拟重启：新实例从同一目录恢复
            svc2 = PlacementService(data_dir=data_dir, now_fn=clock)
            self.assertEqual(svc2.get_placement("case-1")["org_id"], ORG_A)
            self.assertEqual(svc2.get_placement("case-1")["locked_by"], "sw-1")
            self.assertEqual(svc2.get_org_capacity(ORG_A)["occupancy"], 1)
            order = svc2.get_swap("sw-1")
            self.assertEqual(order["status"], "pending")
            self.assertEqual(order["decisions"], {ORG_A: "approve"})
            # 个案在重启后仍然锁定
            with self.assertRaises(Exception) as cm:
                svc2.create_swap("sw-3",
                                 deadline=clock.iso_after(hours=1),
                                 items=[item("case-1", ORG_A, ORG_B)])
            self.assertEqual(cm.exception.code, "case_locked")

            # 重启后继续审批直至交割
            svc2.decide("sw-1", ORG_B, 1, "approve")
            self.assertEqual(svc2.get_placement("case-1")["org_id"], ORG_B)
            self.assertEqual(svc2.get_placement("case-2")["org_id"], ORG_A)

            # 再重启一次：交割结果仍然可用
            svc3 = PlacementService(data_dir=data_dir, now_fn=clock)
            self.assertEqual(svc3.get_swap("sw-1")["status"], "executed")
            self.assertEqual(svc3.get_placement("case-1")["org_id"], ORG_B)

    # =================================================================
    # 并发：多线程重复核准，单据只交割一次
    # =================================================================
    def test_concurrent_approvals_settle_exactly_once(self):
        self.setup_orgs({ORG_A: 1, ORG_B: 1})
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B),
                                  item("case-2", ORG_B, ORG_A)])

        results = []
        barrier = threading.Barrier(17)

        def approve(org):
            barrier.wait()
            results.append((org, self.call(
                "POST", "/swaps/sw-1/decisions", RECIPIENT, org=org,
                body={"version": 1, "decision": "approve"})))

        threads = [threading.Thread(target=approve, args=(org,))
                   for org in (ORG_A, ORG_B) for _ in range(8)]
        for t in threads:
            t.start()
        barrier.wait()  # 一起放行
        for t in threads:
            t.join()

        # 每家机构只有一份决定被接受，其余都是冲突
        for org in (ORG_A, ORG_B):
            oks = [r for r in results if r[0] == org and r[1][0] == 200]
            conflicts = [r for r in results if r[0] == org and r[1][0] == 409]
            self.assertEqual(len(oks), 1, results)
            self.assertEqual(len(conflicts), 7, results)
        # 只交割一次：安置恰好互换，占用不变
        self.assertEqual(self.swap("sw-1")["status"], "executed")
        self.assertEqual(self.placement_of("case-1")["org_id"], ORG_B)
        self.assertEqual(self.placement_of("case-2")["org_id"], ORG_A)
        self.assertEqual(self.capacity(ORG_A)["occupancy"], 1)
        self.assertEqual(self.capacity(ORG_B)["occupancy"], 1)

    # =================================================================
    # 并发：最后一份核准与撤回竞争，结果必居其一且自洽
    # =================================================================
    def test_concurrent_last_approval_vs_withdraw_is_linearizable(self):
        self.setup_orgs({ORG_A: 1, ORG_B: 1})
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B),
                                  item("case-2", ORG_B, ORG_A)])
        self.decide("sw-1", ORG_A, 1)  # 只差 B

        outcomes = []
        barrier = threading.Barrier(11)

        def approve():
            barrier.wait()
            outcomes.append(("approve", self.call(
                "POST", "/swaps/sw-1/decisions", RECIPIENT, org=ORG_B,
                body={"version": 1, "decision": "approve"})))

        def withdraw():
            barrier.wait()
            outcomes.append(("withdraw", self.call(
                "POST", "/swaps/sw-1/withdraw", MANAGER, body={"version": 1})))

        threads = ([threading.Thread(target=approve) for _ in range(5)]
                   + [threading.Thread(target=withdraw) for _ in range(5)])
        for t in threads:
            t.start()
        barrier.wait()
        for t in threads:
            t.join()

        # 全部请求里恰好只有一个成功：要么某份核准先生效，要么某次撤回先生效
        winners = [kind for kind, (status, _) in outcomes if status == 200]
        self.assertEqual(len(winners), 1, outcomes)
        status = self.swap("sw-1")["status"]
        if winners[0] == "approve":
            self.assertEqual(status, "executed")
            self.assertEqual(self.placement_of("case-1")["org_id"], ORG_B)
            self.assertEqual(self.placement_of("case-2")["org_id"], ORG_A)
        else:
            self.assertEqual(status, "withdrawn")
            self.assertEqual(self.placement_of("case-1")["org_id"], ORG_A)
            self.assertEqual(self.placement_of("case-2")["org_id"], ORG_B)
        self.assertEqual(self.capacity(ORG_A)["reserved"], 0)
        self.assertEqual(self.capacity(ORG_B)["reserved"], 0)

    # =================================================================
    # 并发：交割期间并行查询，不能看到只转完一半的调换
    # =================================================================
    def test_concurrent_queries_never_see_half_swapped(self):
        pairs = 10
        self.setup_orgs({ORG_A: pairs, ORG_B: pairs})
        items = []
        for i in range(pairs):
            self.place(f"a-{i}", ORG_A)
            self.place(f"b-{i}", ORG_B)
            items.append(item(f"a-{i}", ORG_A, ORG_B))
            items.append(item(f"b-{i}", ORG_B, ORG_A))
        self.create_swap("sw-big", items)
        self.decide("sw-big", ORG_A, 1)  # 只差 B

        inconsistencies = []
        stop = threading.Event()

        def watcher():
            while not stop.is_set():
                status, payload = self.call("GET", "/placements", MANAGER,
                                            query={"org_id": ORG_A})
                self.assertEqual(status, 200, payload)
                at_a = {p["case_id"] for p in payload["placements"]}
                # 每一对互换个案，在 A 处必须恰好看到一个：
                # 交割前是 a-i，交割后是 b-i；两个都在/都不在 = 看到半张单
                for i in range(pairs):
                    seen = (f"a-{i}" in at_a) + (f"b-{i}" in at_a)
                    if seen != 1:
                        inconsistencies.append((i, dict(payload)))
                # 占用与预留的合计也永远不能越界
                status, cap = self.call("GET", f"/orgs/{ORG_A}/capacity", MANAGER)
                if cap["occupancy"] + cap["reserved"] > cap["capacity"]:
                    inconsistencies.append(("capacity", dict(cap)))

        def finisher():
            for _ in range(3):  # 重复决定也要安全
                self.call("POST", "/swaps/sw-big/decisions", RECIPIENT, org=ORG_B,
                          body={"version": 1, "decision": "approve"})

        watchers = [threading.Thread(target=watcher) for _ in range(4)]
        for t in watchers:
            t.start()
        finisher_thread = threading.Thread(target=finisher)
        finisher_thread.start()
        finisher_thread.join()
        stop.set()
        for t in watchers:
            t.join()

        self.assertEqual(inconsistencies, [])
        self.assertEqual(self.swap("sw-big")["status"], "executed")
        for i in range(pairs):
            self.assertEqual(self.placement_of(f"a-{i}")["org_id"], ORG_B)
            self.assertEqual(self.placement_of(f"b-{i}")["org_id"], ORG_A)

    # =================================================================
    # 查询接口：调换单结果与历史
    # =================================================================
    def test_swap_result_query(self):
        self.setup_orgs({ORG_A: 1, ORG_B: 1})
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)
        self.create_swap("sw-1", [item("case-1", ORG_A, ORG_B),
                                  item("case-2", ORG_B, ORG_A)])
        self.decide("sw-1", ORG_A, 1)
        self.decide("sw-1", ORG_B, 1)

        order = self.swap("sw-1")
        self.assertEqual(order["status"], "executed")
        self.assertEqual(order["outcome_reason"], "all_approved")
        self.assertIsNotNone(order["settled_at"])
        events = [h["event"] for h in order["history"]]
        self.assertEqual(events, ["created", "decision", "decision", "executed"])

        status, payload = self.call("GET", "/swaps", MANAGER,
                                    query={"status": "executed"})
        self.assertEqual([s["swap_id"] for s in payload["swaps"]], ["sw-1"])
        status, payload = self.call("GET", "/swaps", MANAGER,
                                    query={"status": "pending"})
        self.assertEqual(payload["swaps"], [])


class HttpPlacementSmokeTest(unittest.TestCase):
    """真实 socket：跨机构调换全链路 + 重启后状态仍在。"""

    @staticmethod
    def _request(base, method, path, role=None, org=None, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if role:
            headers["X-Actor-Role"] = role
        if org:
            headers["X-Org-Id"] = org
        req = urllib.request.Request(base + path, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def _serve(self, data_dir=None):
        from http.server import ThreadingHTTPServer
        api = Api(placement_service=PlacementService(data_dir=data_dir))
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(api))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, f"http://127.0.0.1:{server.server_address[1]}"

    def test_swap_over_real_socket_and_restart(self):
        with tempfile.TemporaryDirectory() as data_dir:
            server, base = self._serve(data_dir)
            try:
                # 经理设置名额、登记安置（两家都满员）
                for org in ("org-a", "org-b"):
                    status, _ = self._request(base, "PUT", f"/orgs/{org}/capacity",
                                              role="manager", body={"capacity": 1})
                    self.assertEqual(status, 200)
                self._request(base, "POST", "/placements", role="manager",
                              body={"case_id": "case-1", "org_id": "org-a"})
                self._request(base, "POST", "/placements", role="manager",
                              body={"case_id": "case-2", "org_id": "org-b"})
                # 普通转介办不了
                status, _ = self._request(base, "POST", "/transfers", role="manager",
                                          body={"case_id": "case-1",
                                                "to_org_id": "org-b"})
                self.assertEqual(status, 409)
                # 提交调换单
                deadline = (datetime.now(timezone.utc)
                            + timedelta(hours=1)).isoformat()
                status, payload = self._request(
                    base, "POST", "/swaps", role="manager",
                    body={"swap_id": "sw-1", "deadline": deadline,
                          "items": [{"case_id": "case-1", "from_org_id": "org-a",
                                     "to_org_id": "org-b"},
                                    {"case_id": "case-2", "from_org_id": "org-b",
                                     "to_org_id": "org-a"}]})
                self.assertEqual(status, 201, payload)
                # org-a 核准
                status, _ = self._request(base, "POST", "/swaps/sw-1/decisions",
                                          role="recipient", org="org-a",
                                          body={"version": 1, "decision": "approve"})
                self.assertEqual(status, 200)
            finally:
                server.shutdown()
                server.server_close()

            # 模拟重启：同一数据目录起新服务，状态仍在
            server, base = self._serve(data_dir)
            try:
                status, payload = self._request(base, "GET", "/swaps/sw-1",
                                                role="manager")
                self.assertEqual(status, 200)
                self.assertEqual(payload["status"], "pending")
                self.assertEqual(payload["decisions"], {"org-a": "approve"})
                status, payload = self._request(base, "GET", "/placements/case-1",
                                                role="manager")
                self.assertEqual(payload["org_id"], "org-a")
                # org-b 核准后交割
                status, payload = self._request(base, "POST", "/swaps/sw-1/decisions",
                                                role="recipient", org="org-b",
                                                body={"version": 1,
                                                      "decision": "approve"})
                self.assertEqual(status, 200)
                self.assertEqual(payload["status"], "executed")
                status, payload = self._request(base, "GET", "/placements/case-1",
                                                role="manager")
                self.assertEqual(payload["org_id"], "org-b")
                status, payload = self._request(base, "GET", "/orgs/org-a/capacity",
                                                role="manager")
                self.assertEqual(payload["occupancy"], 1)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
