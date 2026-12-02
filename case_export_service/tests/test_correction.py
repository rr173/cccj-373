"""个案身份纠错测试：重复档案合并、旧编号识别、同单重复个案拒绝、
合并/拆回的服务分配与名额核对、链式合并反向拆回、作废待批调换单、
失败原子性、角色隔离、并发线性化、真实 socket 与重启恢复。

运行：
    cd case_export_service && python3 -m unittest tests.test_correction -v
    # 或全部测试：
    python3 -m unittest discover -s tests -v
"""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from case_export.api import Api
from case_export.placement import PlacementService
from case_export.server import make_handler
from case_export.settlement import SettlementService

MANAGER = "manager"
OWNER = "owner"
RECIPIENT = "recipient"

ORG_A = "org-a"
ORG_B = "org-b"
ORG_C = "org-c"

FUTURE = "2099-01-01T00:00:00Z"


class CorrectionTest(unittest.TestCase):
    def setUp(self):
        self.api = Api()

    # ------------------------------------------------------------- 基础调用
    def call(self, method, path, role=MANAGER, org=None, body=None, query=None):
        headers = {"X-Actor-Role": role, "X-Actor-Id": f"{role}-tester"}
        if org is not None:
            headers["X-Org-Id"] = org
        return self.api.handle(method, path, body=body, headers=headers,
                               query=query)

    # ------------------------------------------------------------- 编排助手
    def set_capacity(self, org, capacity=10, expect=200):
        st, p = self.call("PUT", f"/orgs/{org}/capacity",
                          body={"capacity": capacity})
        self.assertEqual(st, expect, p)
        return p

    def place(self, case_id, org=ORG_A, expect=201):
        st, p = self.call("POST", "/placements",
                          body={"case_id": case_id, "org_id": org})
        self.assertEqual(st, expect, p)
        return p

    def end(self, case_id, expect=200):
        st, p = self.call("DELETE", f"/placements/{case_id}")
        self.assertEqual(st, expect, p)
        return p

    def service(self, service_id, case_id, org=ORG_A, expect=201):
        st, p = self.call("POST", "/services",
                          body={"service_id": service_id, "case_id": case_id,
                                "org_id": org})
        self.assertEqual(st, expect, p)
        return p

    def swap(self, swap_id, items, deadline=FUTURE, expect=201, role=MANAGER,
             org=None):
        st, p = self.call("POST", "/swaps", role=role, org=org,
                          body={"swap_id": swap_id, "deadline": deadline,
                                "items": items})
        self.assertEqual(st, expect, p)
        return p

    def item(self, case_id, from_org, to_org):
        return {"case_id": case_id, "from_org_id": from_org,
                "to_org_id": to_org}

    def decide(self, swap_id, org, version=1, decision="approve", expect=200):
        st, p = self.call("POST", f"/swaps/{swap_id}/decisions",
                          role=RECIPIENT, org=org,
                          body={"version": version, "decision": decision})
        self.assertEqual(st, expect, p)
        return p

    def merge(self, merge_id="mg-1", a="case-1", b="case-2", kept="case-1",
              retained=ORG_A, expect=201, body_extra=None):
        body = {"merge_id": merge_id, "case_id_a": a, "case_id_b": b,
                "kept_master": kept}
        if retained is not _UNSET:
            body["retained_org_id"] = retained
        if body_extra:
            body.update(body_extra)
        st, p = self.call("POST", "/corrections/merges", body=body)
        self.assertEqual(st, expect, p)
        return p

    def split(self, merge_id="mg-1", assignments=None, placements=None,
              expect=200):
        body = {"assignments": assignments or [],
                "placements": placements if placements is not None else {
                    "case-1": {"keep": True, "org_id": ORG_A},
                    "case-2": {"keep": True, "org_id": ORG_B}}}
        st, p = self.call("POST", f"/corrections/merges/{merge_id}/split",
                          body=body)
        self.assertEqual(st, expect, p)
        return p

    def merge_detail(self, merge_id="mg-1"):
        st, p = self.call("GET", f"/corrections/merges/{merge_id}")
        self.assertEqual(st, 200, p)
        return p

    def archive(self, case_id):
        st, p = self.call("GET", f"/cases/{case_id}")
        self.assertEqual(st, 200, p)
        return p

    def placement(self, case_id):
        st, p = self.call("GET", f"/placements/{case_id}")
        return st, p

    def capacity(self, org):
        st, p = self.call("GET", f"/orgs/{org}/capacity", role=MANAGER)
        self.assertEqual(st, 200, p)
        return p


_UNSET = object()


# =========================================================================== #
# 合并：身份归并、安置收敛、名额释放、旧编号查询
# =========================================================================== #
class MergeCorrectionTest(CorrectionTest):
    def test_merge_consolidates_two_duplicate_cases(self):
        self.set_capacity(ORG_A, 1)
        self.set_capacity(ORG_B, 1)
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)
        self.service("svc-1", "case-1", ORG_A)
        self.service("svc-2", "case-2", ORG_B)

        m = self.merge()
        self.assertEqual(m["status"], "active")
        self.assertEqual(m["root_id"], "case-1")
        self.assertEqual(m["kept_master"], "case-1")
        self.assertEqual(m["retained_org_id"], ORG_A)
        self.assertEqual([s["master_id"] for s in m["sides"]],
                         ["case-1", "case-2"])
        self.assertEqual(m["sides"][0]["numbers"], ["case-1"])
        self.assertEqual(m["sides"][1]["numbers"], ["case-2"])
        self.assertEqual(m["sides"][0]["pre_merge_service_ids"], ["svc-1"])
        self.assertEqual(m["sides"][1]["pre_merge_service_ids"], ["svc-2"])
        self.assertEqual(m["pending_service_ids"], [])
        self.assertTrue(m["splittable"])
        self.assertEqual(m["blocking_merge_ids"], [])

        # 旧编号与主编号都查到同一个案的安置
        st, p1 = self.placement("case-1")
        self.assertEqual(st, 200)
        self.assertEqual(p1["org_id"], ORG_A)
        st, p2 = self.placement("case-2")
        self.assertEqual(st, 200, p2)
        self.assertEqual(p2["case_id"], "case-1")
        self.assertEqual(p2["requested_case_id"], "case-2")
        self.assertEqual(p2["case_numbers"], ["case-1", "case-2"])

        # 重复占用消除：B 机构名额释放，A 仍占 1
        cap_a = self.capacity(ORG_A)
        cap_b = self.capacity(ORG_B)
        self.assertEqual((cap_a["occupancy"], cap_a["reserved"]), (1, 0))
        self.assertEqual((cap_b["occupancy"], cap_b["reserved"]), (0, 0))

        # 安置列表按机构过滤也识别归并结果
        st, lst_a = self.call("GET", "/placements", query={"org_id": ORG_A})
        self.assertEqual([p["case_id"] for p in lst_a["placements"]], ["case-1"])
        st, lst_b = self.call("GET", "/placements", query={"org_id": ORG_B})
        self.assertEqual(lst_b["placements"], [])

        # 经理档案视图：旧编号进入同一档案，服务按原记录列出且保留登记个案号
        arc = self.archive("case-2")
        self.assertEqual(arc["master_id"], "case-1")
        self.assertFalse(arc["is_current_master"])
        self.assertEqual(arc["numbers"], ["case-1", "case-2"])
        self.assertEqual(arc["current_placement"]["org_id"], ORG_A)
        self.assertEqual({s["service_id"] for s in arc["services"]},
                         {"svc-1", "svc-2"})
        by_id = {s["service_id"]: s for s in arc["services"]}
        self.assertEqual(by_id["svc-1"]["case_id"], "case-1")
        self.assertEqual(by_id["svc-2"]["case_id"], "case-2")  # 原号不改写
        self.assertEqual(by_id["svc-2"]["org_id"], ORG_B)       # 服务机构冻结

        # 服务原记录查询与机构可见范围照旧
        st, svc2 = self.call("GET", "/services/svc-2", role=MANAGER)
        self.assertEqual(st, 200)
        self.assertEqual(svc2["case_id"], "case-2")
        self.assertEqual(svc2["org_id"], ORG_B)
        st, denied = self.call("GET", "/services/svc-2", role=RECIPIENT,
                               org=ORG_A)
        self.assertEqual(st, 403)
        st, own = self.call("GET", "/services", role=RECIPIENT, org=ORG_B)
        self.assertEqual([s["service_id"] for s in own["services"]], ["svc-2"])

        # 合并编号唯一；旧编号不能再作为当前主编号提交合并
        st, dup = self.call("POST", "/corrections/merges",
                            body={"merge_id": "mg-1", "case_id_a": "case-1",
                                  "case_id_b": "case-2", "kept_master": "case-1",
                                  "retained_org_id": ORG_A})
        self.assertEqual(st, 409)
        self.assertEqual(dup["error"]["code"], "merge_exists")
        st, old_master = self.call("POST", "/corrections/merges",
                                   body={"merge_id": "mg-2",
                                         "case_id_a": "case-2",
                                         "case_id_b": "case-1",
                                         "kept_master": "case-2",
                                         "retained_org_id": ORG_A})
        self.assertEqual(st, 409)
        self.assertEqual(old_master["error"]["code"], "not_current_master")
        self.assertEqual(old_master["error"]["details"]["current_master"],
                         "case-1")

    def test_merge_retained_org_must_come_from_original_placements(self):
        self.set_capacity(ORG_A, 5)
        self.set_capacity(ORG_B, 5)
        self.set_capacity(ORG_C, 5)
        self.place("c1", ORG_A)
        self.place("c2", ORG_B)

        # 两边在不同机构：不指定保留机构 -> 拒绝并给出候选
        st, p = self.call("POST", "/corrections/merges",
                          body={"merge_id": "mg-x", "case_id_a": "c1",
                                "case_id_b": "c2", "kept_master": "c1"})
        self.assertEqual(st, 409)
        self.assertEqual(p["error"]["code"], "retained_org_required")
        self.assertEqual(p["error"]["details"]["candidate_orgs"],
                         [ORG_A, ORG_B])

        # 保留机构不在原有安置机构中 -> 拒绝
        p = self.merge("mg-x", a="c1", b="c2", kept="c1", retained=ORG_C,
                       expect=409)
        self.assertEqual(p["error"]["code"], "retained_org_invalid")
        self.assertEqual(p["error"]["details"]["candidate_orgs"],
                         [ORG_A, ORG_B])

        # 失败不留合并记录、不动安置
        st, lst = self.call("GET", "/corrections/merges")
        self.assertEqual(lst["merges"], [])
        self.assertEqual(self.placement("c1")[1]["org_id"], ORG_A)
        self.assertEqual(self.placement("c2")[1]["org_id"], ORG_B)

        # 显式选定 B 作为唯一保留机构（保留主编号却是 c1）：安置挂 c1@B
        m = self.merge("mg-1", a="c1", b="c2", kept="c1", retained=ORG_B)
        self.assertEqual(m["retained_org_id"], ORG_B)
        st, p = self.placement("c1")
        self.assertEqual(p["org_id"], ORG_B)
        self.assertEqual(self.capacity(ORG_A)["occupancy"], 0)
        self.assertEqual(self.capacity(ORG_B)["occupancy"], 1)

    def test_merge_one_side_unplaced_and_neither_placed(self):
        self.set_capacity(ORG_A, 5)
        self.set_capacity(ORG_B, 5)
        # c2 曾在 B 有服务与安置，随后结案 -> 无当前安置但记录仍在
        self.place("c2", ORG_B)
        self.service("svc-c2", "c2", ORG_B)
        self.end("c2")
        self.place("c1", ORG_A)

        # 仅一边有安置：省略保留机构时自然取唯一候选 A；c2 结案时安置已删除
        m = self.merge("mg-one", a="c1", b="c2", kept="c1", retained=_UNSET)
        self.assertEqual(m["retained_org_id"], ORG_A)
        self.assertEqual(m["sides"][0]["placement_org_at_merge"], ORG_A)
        self.assertIsNone(m["sides"][1]["placement_org_at_merge"])
        self.assertEqual(self.placement("c1")[1]["org_id"], ORG_A)
        # 已结案个案的服务仍在档案视图中
        arc = self.archive("c2")
        self.assertEqual({s["service_id"] for s in arc["services"]},
                         {"svc-c2"})

        # 两边都没有安置（都只有历史服务记录）：合并后仍无安置；
        # 若硬给保留机构则拒绝
        # c3/c4 经"登记安置->登记服务->结束"留下服务记录后无安置
        self.place("c3", ORG_A)
        self.service("svc-c3", "c3", ORG_A)
        self.end("c3")
        self.place("c4", ORG_B)
        self.service("svc-c4", "c4", ORG_B)
        self.end("c4")
        st, p = self.call("POST", "/corrections/merges",
                          body={"merge_id": "mg-none", "case_id_a": "c3",
                                "case_id_b": "c4", "kept_master": "c3",
                                "retained_org_id": ORG_A})
        self.assertEqual(st, 409)
        self.assertEqual(p["error"]["code"], "retained_org_invalid")
        m2 = self.merge("mg-none", a="c3", b="c4", kept="c3",
                        retained=None)
        self.assertIsNone(m2["retained_org_id"])
        st, p = self.placement("c3")
        self.assertEqual(st, 404)
        self.assertEqual(p["error"]["code"], "unknown_case")
        self.assertEqual(self.archive("c4")["current_placement"], None)

    def test_unknown_and_identical_ids_rejected(self):
        self.set_capacity(ORG_A, 5)
        self.place("c1", ORG_A)
        p = self.merge("mg-x", a="c1", b="ghost", kept="c1",
                       retained=ORG_A, expect=404)
        self.assertEqual(p["error"]["code"], "unknown_case_number")
        st, p = self.call("POST", "/corrections/merges",
                          body={"merge_id": "mg-same", "case_id_a": "c1",
                                "case_id_b": "c1", "kept_master": "c1"})
        self.assertEqual(st, 400)
        self.assertEqual(p["error"]["code"], "same_case")
        st, p = self.call("POST", "/corrections/merges",
                          body={"merge_id": "mg-badkept", "case_id_a": "c1",
                                "case_id_b": "c2", "kept_master": "c2x"})
        self.assertEqual(st, 400)
        self.assertEqual(p["error"]["code"], "bad_kept_master")

    def test_unknown_archive_and_merge_queries_return_404(self):
        st, p = self.call("GET", "/cases/no-such-case")
        self.assertEqual(st, 404)
        self.assertEqual(p["error"]["code"], "unknown_case_number")
        st, p = self.call("GET", "/corrections/merges/no-such-merge")
        self.assertEqual(st, 404)
        self.assertEqual(p["error"]["code"], "unknown_merge")


# =========================================================================== #
# 旧编号在既有业务入口中的识别
# =========================================================================== #
class AliasRecognitionTest(CorrectionTest):
    def _merged_pair(self):
        self.set_capacity(ORG_A, 5)
        self.set_capacity(ORG_B, 5)
        self.set_capacity(ORG_C, 5)
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)
        self.merge()
        return self.merge_detail()

    def test_transfer_and_placement_change_recognize_old_number(self):
        self._merged_pair()
        # 用旧编号 case-2 发起普通转介 -> 实际挪动主编号 case-1 的安置
        st, p = self.call("POST", "/transfers",
                          body={"case_id": "case-2", "to_org_id": ORG_C})
        self.assertEqual(st, 200, p)
        self.assertEqual(p["case_id"], "case-1")
        self.assertEqual(p["requested_case_id"], "case-2")
        self.assertEqual(p["from_org_id"], ORG_A)
        self.assertEqual(self.placement("case-1")[1]["org_id"], ORG_C)
        # 旧编号查询同样看到新机构
        self.assertEqual(self.placement("case-2")[1]["org_id"], ORG_C)
        # 同机构转介仍按主编号判定
        st, p = self.call("POST", "/transfers",
                          body={"case_id": "case-1", "to_org_id": ORG_C})
        self.assertEqual(st, 409)
        self.assertEqual(p["error"]["code"], "same_org")

    def test_swap_accepts_old_number_but_rejects_same_case_under_two_ids(self):
        self._merged_pair()
        # 同一个案经两个编号出现在同一张单 -> 重复个案拒绝（先于任何待批锁定）
        st, p = self.call("POST", "/swaps", body={
            "swap_id": "sw-dup", "deadline": FUTURE,
            "items": [self.item("case-1", ORG_A, ORG_C),
                      self.item("case-2", ORG_A, ORG_C)]})
        self.assertEqual(st, 400)
        self.assertEqual(p["error"]["code"], "duplicate_case")
        self.assertIn("case-1", p["error"]["message"])
        # 旧编号可以进调换单：声明机构按解析后的当前安置核对，原号留痕
        sw = self.swap("sw-alias", [self.item("case-2", ORG_A, ORG_C)])
        item = sw["items"][0]
        self.assertEqual(item["case_id"], "case-2")          # 原编号留痕
        self.assertEqual(item["canonical_case_id"], "case-1")
        # 修订同样识别：把单改成两个编号各一条也被拒，原版不动
        st, p = self.call("POST", "/swaps/sw-alias/revise", body={
            "version": 1, "deadline": FUTURE,
            "items": [self.item("case-1", ORG_A, ORG_C),
                      self.item("case-2", ORG_A, ORG_C)]})
        self.assertEqual(st, 400)
        self.assertEqual(p["error"]["code"], "duplicate_case")
        self.assertEqual(self.call("GET", "/swaps/sw-alias")[1]["status"],
                         "pending")

    def test_service_registration_via_old_id_checks_current_placement(self):
        self.set_capacity(ORG_A, 5)
        self.set_capacity(ORG_B, 5)
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_A)  # 同一机构两个重复档案
        self.merge(retained=ORG_A)
        # 合并后唯一安置在 A；用旧号 + 当前机构登记服务成功，原个案号保留
        svc = self.service("svc-new", "case-2", ORG_A)
        self.assertEqual(svc["case_id"], "case-2")
        # 用合并前的另一机构（这里相同）或错误机构 -> placement_mismatch
        st, p = self.call("POST", "/services",
                          body={"service_id": "svc-bad", "case_id": "case-2",
                                "org_id": ORG_B})
        self.assertEqual(st, 409)
        self.assertEqual(p["error"]["code"], "placement_mismatch")
        # 机构请款/查询链路按原服务记录与冻结机构走，不受身份合并影响
        st, claim = self.call("POST", "/claims", role=RECIPIENT, org=ORG_A,
                              body={"claim_id": "clm-1", "service_id": "svc-new",
                                    "amount": 12345})
        self.assertEqual(st, 201, claim)
        self.assertEqual(claim["case_id"], "case-2")
        st, got = self.call("GET", "/claims/clm-1", role=RECIPIENT, org=ORG_A)
        self.assertEqual(st, 200)
        self.assertEqual(got["service_id"], "svc-new")
        # B 机构看不到 A 的服务/请款
        self.assertEqual(self.call("GET", "/claims", role=RECIPIENT, org=ORG_B)[0],
                         200)
        st, claims_b = self.call("GET", "/claims", role=RECIPIENT, org=ORG_B)
        self.assertEqual(claims_b["claims"], [])

    def test_closed_case_with_swap_history_can_merge(self):
        # c1 已结案（无安置），但在已结束调换记录与服务记录中出现
        self.set_capacity(ORG_A, 2)
        self.set_capacity(ORG_B, 2)
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)
        self.service("svc-1", "case-1", ORG_A)
        self.swap("sw-done", [self.item("case-1", ORG_A, ORG_B),
                              self.item("case-2", ORG_B, ORG_A)])
        self.decide("sw-done", ORG_A)
        self.decide("sw-done", ORG_B)
        self.end("case-1")  # 结案：删除安置（调换已交割，记录保留）
        # c1 现在无安置；c2 经交割在 A
        self.assertEqual(self.placement("case-1")[0], 404)
        # 合并 c1（仅历史记录）与 c2（当前在 A）；候选机构只有 A
        m = self.merge("mg-closed", a="case-1", b="case-2", kept="case-1",
                       retained=_UNSET)
        self.assertEqual(m["retained_org_id"], ORG_A)
        self.assertEqual(self.placement("case-1")[1]["org_id"], ORG_A)
        # 已交割调换原样保留
        sw = self.call("GET", "/swaps/sw-done")[1]
        self.assertEqual(sw["status"], "executed")
        self.assertEqual([i["case_id"] for i in sw["items"]],
                         ["case-1", "case-2"])


# =========================================================================== #
# 合并/拆回对调换单与名额预留的影响
# =========================================================================== #
class SwapAndQuotaCorrectionTest(CorrectionTest):
    def test_merge_voids_only_affected_pending_swaps_and_releases_reservation(self):
        self.set_capacity(ORG_A, 3)
        self.set_capacity(ORG_B, 3)
        self.place("c1", ORG_A)
        self.place("c2", ORG_B)
        self.place("c3", ORG_A)
        self.place("c4", ORG_B)
        # 受影响对的互换（两家各净 0，仍产生待批锁定）
        self.swap("sw-affected", [self.item("c1", ORG_A, ORG_B),
                                  self.item("c2", ORG_B, ORG_A)])
        # 无关对的互换，应保留
        self.swap("sw-keep", [self.item("c3", ORG_A, ORG_B),
                              self.item("c4", ORG_B, ORG_A)])
        self.assertEqual(self.capacity(ORG_A)["reserved"], 0)  # 两张单都净 0

        m = self.merge("mg-1", a="c1", b="c2", kept="c1", retained=ORG_A)
        self.assertEqual(m["voided_swap_ids"], ["sw-affected"])
        sw_aff = self.call("GET", "/swaps/sw-affected")[1]
        self.assertEqual(sw_aff["status"], "voided")
        self.assertEqual(sw_aff["outcome_reason"], "case_identity_merge")
        sw_keep = self.call("GET", "/swaps/sw-keep")[1]
        self.assertEqual(sw_keep["status"], "pending")

        # 名额：A 现有 c1(合并主) + c3；B 现有 c4（c2 归并移除）
        cap_a = self.capacity(ORG_A)
        cap_b = self.capacity(ORG_B)
        self.assertEqual(cap_a["occupancy"], 2)
        self.assertEqual(cap_b["occupancy"], 1)
        self.assertEqual(cap_a["reserved"], 0)
        self.assertEqual(cap_b["reserved"], 0)
        # 无关单仍锁定 c3/c4
        self.assertEqual(self.placement("c3")[1]["locked_by"], "sw-keep")

    def test_ended_swaps_survive_merge_and_split(self):
        self.set_capacity(ORG_A, 2)
        self.set_capacity(ORG_B, 2)
        self.place("c1", ORG_A)
        self.place("c2", ORG_B)
        self.swap("sw-exec", [self.item("c1", ORG_A, ORG_B),
                              self.item("c2", ORG_B, ORG_A)])
        self.decide("sw-exec", ORG_A)
        self.decide("sw-exec", ORG_B)
        self.assertEqual(self.call("GET", "/swaps/sw-exec")[1]["status"],
                         "executed")
        # 另有一张被拒绝的单（用 c1 再建？c1 交割后在 B；直接用新对）
        self.place("c3", ORG_A)
        self.place("c4", ORG_B)
        self.swap("sw-rej", [self.item("c3", ORG_A, ORG_B),
                             self.item("c4", ORG_B, ORG_A)])
        self.decide("sw-rej", ORG_A, decision="reject")
        self.assertEqual(self.call("GET", "/swaps/sw-rej")[1]["status"],
                         "rejected")

        # 交割后 c1@B、c2@A；合并选 A（c2 所在），保留主 c1
        self.merge("mg-1", a="c1", b="c2", kept="c1", retained=ORG_A)
        for sid, status in (("sw-exec", "executed"), ("sw-rej", "rejected")):
            sw = self.call("GET", f"/swaps/{sid}")[1]
            self.assertEqual(sw["status"], status)
            self.assertIsNotNone(sw["settled_at"])
        # 拆回不触碰已结束记录
        self.split("mg-1", placements={"c1": {"keep": True, "org_id": ORG_B},
                                      "c2": {"keep": True, "org_id": ORG_A}})
        self.assertEqual(self.call("GET", "/swaps/sw-exec")[1]["status"],
                         "executed")
        self.assertEqual(self.call("GET", "/swaps/sw-rej")[1]["status"],
                         "rejected")

    def test_split_voids_affected_pending_swap_and_releases_reservation(self):
        self.set_capacity(ORG_A, 5)
        self.set_capacity(ORG_C, 5)
        self.place("c1", ORG_A)
        self.place("c2", ORG_A)  # 两个重复档案都在 A，合并候选机构只有 A
        # 一个把合并档案个案净转入 C 的待批单（c1 A->C 单条目）
        self.swap("sw-to-c", [self.item("c1", ORG_A, ORG_C)])
        self.assertEqual(self.capacity(ORG_C)["reserved"], 1)
        self.merge("mg-1", a="c1", b="c2", kept="c1", retained=ORG_A)
        # 合并时该单已被作废（涉及 c1）
        self.assertEqual(self.call("GET", "/swaps/sw-to-c")[1]["status"],
                         "voided")
        # 再造一张合并期间的待批单（用旧号 c2，当前安置解析到 c1@A）
        self.swap("sw-during", [self.item("c2", ORG_A, ORG_C)])
        self.assertEqual(self.capacity(ORG_C)["reserved"], 1)
        detail = self.split(
            "mg-1",
            assignments=[],
            placements={"c1": {"keep": True, "org_id": ORG_A},
                        "c2": {"keep": True, "org_id": ORG_A}})
        self.assertIn("sw-during", detail["split_voided_swap_ids"])
        self.assertEqual(self.call("GET", "/swaps/sw-during")[1]["status"],
                         "voided")
        # 预留全部解除
        self.assertEqual(self.capacity(ORG_C)["reserved"], 0)
        # 两个边都保留在 A：占用 2
        self.assertEqual(self.capacity(ORG_A)["occupancy"], 2)


# =========================================================================== #
# 拆回：服务分配、安置规格、名额核对、失败原子性
# =========================================================================== #
class SplitCorrectionTest(CorrectionTest):
    def _setup_merged_with_new_services(self):
        self.set_capacity(ORG_A, 5)
        self.set_capacity(ORG_B, 5)
        self.set_capacity(ORG_C, 5)
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)
        self.service("svc-1", "case-1", ORG_A)   # 合并前归 a
        self.service("svc-2", "case-2", ORG_B)   # 合并前归 b
        self.merge()
        # 合并期间新登记两条：一条用主编号、一条用旧编号，机构都是合并保留 A
        self.service("svc-3", "case-1", ORG_A)
        self.service("svc-4", "case-2", ORG_A)
        return self.merge_detail()

    def test_split_assigns_new_services_and_restores_sides(self):
        detail = self._setup_merged_with_new_services()
        self.assertEqual(detail["pending_service_ids"], ["svc-3", "svc-4"])
        pending = {s["service_id"]: s for s in detail["pending_services"]}
        self.assertEqual(pending["svc-4"]["case_id"], "case-2")

        # 经理逐条指定：svc-3 归 a(case-1)，svc-4 跨边指定归 b(case-2)
        out = self.split(assignments=[
            {"service_id": "svc-3", "side": "case-1"},
            {"service_id": "svc-4", "side": "case-2"},
        ])
        self.assertEqual(out["status"], "split")
        self.assertEqual({a["service_id"]: a["master_id"]
                          for a in out["assignments"]},
                         {"svc-3": "case-1", "svc-4": "case-2"})
        self.assertEqual(out["sides"][0]["split_keep"], True)
        self.assertEqual(out["sides"][0]["split_org_id"], ORG_A)
        self.assertEqual(out["sides"][1]["split_keep"], True)
        self.assertEqual(out["sides"][1]["split_org_id"], ORG_B)

        # 两边主编号与各自旧编号恢复
        self.assertEqual(self.placement("case-1")[1]["org_id"], ORG_A)
        self.assertEqual(self.placement("case-2")[1]["org_id"], ORG_B)
        self.assertEqual(self.archive("case-1")["master_id"], "case-1")
        self.assertEqual(self.archive("case-2")["master_id"], "case-2")

        # 服务原记录不变（svc-4 登记号仍是 case-2，机构仍是 A）
        st, svc4 = self.call("GET", "/services/svc-4")
        self.assertEqual(st, 200)
        self.assertEqual(svc4["case_id"], "case-2")
        self.assertEqual(svc4["org_id"], ORG_A)
        # 拆回记录保留经理的跨边归属决定
        after = self.merge_detail()
        self.assertEqual(after["status"], "split")
        self.assertEqual(after["pending_service_ids"], [])
        self.assertEqual({a["service_id"]: a["side"]
                          for a in after["assignments"]},
                         {"svc-3": "a", "svc-4": "b"})
        # 已拆回的合并不能再拆
        st, p = self.call("POST", "/corrections/merges/mg-1/split",
                          body={"assignments": [],
                                "placements": {"case-1": {"keep": True},
                                               "case-2": {"keep": True}}})
        self.assertEqual(st, 409)
        self.assertEqual(p["error"]["code"], "merge_not_active")

    def test_split_accepts_side_keys_and_omits_placement_for_one_side(self):
        self._setup_merged_with_new_services()
        out = self.split(assignments=[
            {"service_id": "svc-3", "side": "a"},
            {"service_id": "svc-4", "side": "b"},
        ], placements={
            "a": {"keep": True, "org_id": ORG_A},
            "b": {"keep": False},
        })
        self.assertEqual(out["status"], "split")
        self.assertEqual(self.placement("case-1")[1]["org_id"], ORG_A)
        self.assertEqual(self.placement("case-2")[0], 404)  # b 不保留安置
        self.assertEqual(self.capacity(ORG_B)["occupancy"], 0)

    def test_split_can_drop_root_side_and_place_other_side_elsewhere(self):
        # 合并时保留主编号是 c1（原在 A），但唯一保留机构选了 c2 所在的 B：
        # 合并安置挂在根键 c1@B。拆回时经理让根边 c1 不保留安置、
        # 另一边 c2 在 A 重新安置。
        self.set_capacity(ORG_A, 5)
        self.set_capacity(ORG_B, 5)
        self.place("c1", ORG_A)
        self.place("c2", ORG_B)
        m = self.merge("mg-1", a="c1", b="c2", kept="c1", retained=ORG_B)
        self.assertEqual(m["root_id"], "c1")
        self.assertEqual(self.placement("c1")[1]["org_id"], ORG_B)
        self.assertEqual(self.capacity(ORG_A)["occupancy"], 0)
        self.assertEqual(self.capacity(ORG_B)["occupancy"], 1)

        out = self.split("mg-1", assignments=[], placements={
            "c1": {"keep": False},
            "c2": {"keep": True, "org_id": ORG_A}})
        self.assertEqual(out["status"], "split")
        st, p = self.placement("c1")
        self.assertEqual(st, 404)
        self.assertEqual(p["error"]["code"], "unknown_case")
        st, p2 = self.placement("c2")
        self.assertEqual(st, 200)
        self.assertEqual(p2["org_id"], ORG_A)
        self.assertEqual(self.capacity(ORG_A)["occupancy"], 1)
        self.assertEqual(self.capacity(ORG_B)["occupancy"], 0)
        # 身份恢复：两个编号各自为主
        self.assertEqual(self.archive("c1")["master_id"], "c1")
        self.assertEqual(self.archive("c2")["master_id"], "c2")

    def test_split_assignment_missing_extra_duplicate_and_bad_side_rejected(self):
        self._setup_merged_with_new_services()

        # 缺项：只分配 svc-3
        st, p = self.call("POST", "/corrections/merges/mg-1/split", body={
            "assignments": [{"service_id": "svc-3", "side": "case-1"}],
            "placements": {"case-1": {"keep": True, "org_id": ORG_A},
                           "case-2": {"keep": True, "org_id": ORG_B}}})
        self.assertEqual(st, 409)
        self.assertEqual(p["error"]["code"], "assignment_mismatch")
        self.assertEqual(p["error"]["details"]["missing_service_ids"], ["svc-4"])
        self.assertEqual(p["error"]["details"]["extra_service_ids"], [])
        # 原子性：合并仍 active，安置仍是合并态
        self.assertEqual(self.merge_detail()["status"], "active")
        self.assertEqual(self.placement("case-2")[1]["case_id"], "case-1")

        # 多填：给不存在/不在待分配集合的服务编号
        st, p = self.call("POST", "/corrections/merges/mg-1/split", body={
            "assignments": [{"service_id": "svc-3", "side": "a"},
                            {"service_id": "svc-4", "side": "b"},
                            {"service_id": "svc-ghost", "side": "a"}],
            "placements": {"case-1": {"keep": True, "org_id": ORG_A},
                           "case-2": {"keep": True, "org_id": ORG_B}}})
        self.assertEqual(st, 409)
        self.assertEqual(p["error"]["code"], "assignment_mismatch")
        self.assertEqual(p["error"]["details"]["extra_service_ids"],
                         ["svc-ghost"])
        self.assertEqual(p["error"]["details"]["missing_service_ids"], [])

        # 重复指定
        st, p = self.call("POST", "/corrections/merges/mg-1/split", body={
            "assignments": [{"service_id": "svc-3", "side": "a"},
                            {"service_id": "svc-3", "side": "b"},
                            {"service_id": "svc-4", "side": "b"}],
            "placements": {"case-1": {"keep": True, "org_id": ORG_A},
                           "case-2": {"keep": True, "org_id": ORG_B}}})
        self.assertEqual(st, 400)
        self.assertEqual(p["error"]["code"], "assignment_duplicate")

        # 非法边
        st, p = self.call("POST", "/corrections/merges/mg-1/split", body={
            "assignments": [{"service_id": "svc-3", "side": "org-a"},
                            {"service_id": "svc-4", "side": "b"}],
            "placements": {"case-1": {"keep": True, "org_id": ORG_A},
                           "case-2": {"keep": True, "org_id": ORG_B}}})
        self.assertEqual(st, 400)
        self.assertEqual(p["error"]["code"], "bad_assignment_side")

        # 全部失败后，正确请求成功
        ok = self.split(assignments=[
            {"service_id": "svc-3", "side": "case-1"},
            {"service_id": "svc-4", "side": "case-2"}])
        self.assertEqual(ok["status"], "split")

    def test_split_placement_spec_validation(self):
        self.set_capacity(ORG_A, 1)
        self.set_capacity(ORG_B, 1)
        self.place("case-1", ORG_A)
        self.place("case-2", ORG_B)
        self.merge()  # 保留 A；合并后 A 占用 1，B 占用 0

        # 两边都要安置到 A：拆回后 A 需 2 个名额但上限 1 -> 拒绝且无变化
        st, p = self.call("POST", "/corrections/merges/mg-1/split", body={
            "assignments": [],
            "placements": {"case-1": {"keep": True, "org_id": ORG_A},
                           "case-2": {"keep": True, "org_id": ORG_A}}})
        self.assertEqual(st, 409)
        self.assertEqual(p["error"]["code"], "capacity_exceeded")
        self.assertEqual(p["error"]["details"]["org_id"], ORG_A)
        self.assertEqual(self.merge_detail()["status"], "active")
        self.assertEqual(self.placement("case-1")[1]["org_id"], ORG_A)

        # keep=true 缺机构
        st, p = self.call("POST", "/corrections/merges/mg-1/split", body={
            "assignments": [],
            "placements": {"case-1": {"keep": True},
                           "case-2": {"keep": True, "org_id": ORG_B}}})
        self.assertEqual(st, 400)
        self.assertEqual(p["error"]["code"], "bad_split_placement")

        # 机构未登记名额
        st, p = self.call("POST", "/corrections/merges/mg-1/split", body={
            "assignments": [],
            "placements": {"case-1": {"keep": True, "org_id": "org-nowhere"},
                           "case-2": {"keep": True, "org_id": ORG_B}}})
        self.assertEqual(st, 404)
        self.assertEqual(p["error"]["code"], "unknown_org")

        # 缺一边规格
        st, p = self.call("POST", "/corrections/merges/mg-1/split", body={
            "assignments": [],
            "placements": {"case-1": {"keep": True, "org_id": ORG_A}}})
        self.assertEqual(st, 400)
        self.assertEqual(p["error"]["code"], "split_placement_required")

        # keep 非布尔
        st, p = self.call("POST", "/corrections/merges/mg-1/split", body={
            "assignments": [],
            "placements": {"case-1": {"keep": "yes", "org_id": ORG_A},
                           "case-2": {"keep": True, "org_id": ORG_B}}})
        self.assertEqual(st, 400)
        self.assertEqual(p["error"]["code"], "bad_split_placement")

        # 合法拆回成功
        out = self.split()
        self.assertEqual(out["status"], "split")
        self.assertEqual(self.capacity(ORG_A)["occupancy"], 1)
        self.assertEqual(self.capacity(ORG_B)["occupancy"], 1)

    def test_split_capacity_counts_remaining_reservations(self):
        # A 上限 3：c1、c3 占 2；无关待批单 sw-u 把 c4 从 C 净转入 A，预留 1
        self.set_capacity(ORG_A, 3)
        self.set_capacity(ORG_B, 1)
        self.set_capacity(ORG_C, 2)
        self.place("c1", ORG_A)
        self.place("c2", ORG_B)
        self.place("c3", ORG_A)
        self.place("c4", ORG_C)
        self.swap("sw-u", [self.item("c4", ORG_C, ORG_A)])
        self.assertEqual(self.capacity(ORG_A)["reserved"], 1)
        # 合并 c1+c2（保留 A）
        self.merge("mg-1", a="c1", b="c2", kept="c1", retained=ORG_A)
        # 拆回若把 c2 也放回 A：拆回后 A 占用 c1+c3+c2=3，外加无关单预留 1
        # -> 4 > 3，拒绝（剩余有效预留照算）
        st, p = self.call("POST", "/corrections/merges/mg-1/split", body={
            "assignments": [],
            "placements": {"c1": {"keep": True, "org_id": ORG_A},
                           "c2": {"keep": True, "org_id": ORG_A}}})
        self.assertEqual(st, 409)
        self.assertEqual(p["error"]["code"], "capacity_exceeded")
        self.assertEqual(p["error"]["details"]["reserved_after"], 1)
        # 改把 c2 放回 B：A 恢复 c1+c3=2 + 预留 1 = 3 刚好
        out = self.split("mg-1", placements={
            "c1": {"keep": True, "org_id": ORG_A},
            "c2": {"keep": True, "org_id": ORG_B}})
        self.assertEqual(out["status"], "split")
        cap_a = self.capacity(ORG_A)
        self.assertEqual((cap_a["occupancy"], cap_a["reserved"],
                          cap_a["available"]), (2, 1, 0))
        # 无关单及其预留原样有效
        self.assertEqual(self.call("GET", "/swaps/sw-u")[1]["status"],
                         "pending")
        self.assertEqual(self.placement("c4")[1]["locked_by"], "sw-u")


# =========================================================================== #
# 链式合并：必须先拆覆盖它的外层合并
# =========================================================================== #
class ChainedMergeTest(CorrectionTest):
    def _seed_four_cases(self):
        for org in (ORG_A, ORG_B, ORG_C, "org-d"):
            self.set_capacity(org, 5)
        self.place("c1", ORG_A)
        self.place("c2", ORG_B)
        self.place("c3", ORG_C)
        self.place("c4", "org-d")
        self.service("svc-1", "c1", ORG_A)
        self.service("svc-2", "c2", ORG_B)
        self.service("svc-3", "c3", ORG_C)
        self.service("svc-4", "c4", "org-d")

    def test_chain_must_unwind_outermost_first(self):
        self._seed_four_cases()
        # M1: c1+c2 -> c1
        self.merge("mg-1", a="c1", b="c2", kept="c1", retained=ORG_A)
        # M2: 合并结果 c1 再与 c3 合并 -> c1
        self.merge("mg-2", a="c1", b="c3", kept="c1", retained=ORG_A)
        # M3: 再与 c4 合并 -> c1
        self.merge("mg-3", a="c1", b="c4", kept="c1", retained=ORG_A)

        merges = {m["merge_id"]: m for m in self.call("GET",
                                                       "/corrections/merges")[1]["merges"]}
        self.assertFalse(merges["mg-1"]["splittable"])
        self.assertEqual(merges["mg-1"]["blocking_merge_ids"],
                         ["mg-2", "mg-3"])
        self.assertFalse(merges["mg-2"]["splittable"])
        self.assertEqual(merges["mg-2"]["blocking_merge_ids"], ["mg-3"])
        self.assertTrue(merges["mg-3"]["splittable"])

        # 先拆最内层 mg-1 被拒，提示先拆最外层 mg-3
        st, p = self.call("POST", "/corrections/merges/mg-1/split",
                          body={"assignments": [],
                                "placements": {"c1": {"keep": True, "org_id": ORG_A},
                                               "c2": {"keep": True, "org_id": ORG_B}}})
        self.assertEqual(st, 409)
        self.assertEqual(p["error"]["code"], "merge_covered")
        self.assertEqual(p["error"]["details"]["split_first_merge_id"], "mg-3")
        # 拆 mg-2 同样被 mg-3 挡住
        st, p = self.call("POST", "/corrections/merges/mg-2/split",
                          body={"assignments": [],
                                "placements": {"c1": {"keep": True, "org_id": ORG_A},
                                               "c3": {"keep": True, "org_id": ORG_C}}})
        self.assertEqual(st, 409)
        self.assertEqual(p["error"]["code"], "merge_covered")

        # 按顺序拆 mg-3（两边 c1 档案此时含 c1/c2/c3；其快照服务都在合并前）
        out3 = self.split("mg-3", assignments=[], placements={
            "c1": {"keep": True, "org_id": ORG_A},
            "c4": {"keep": True, "org_id": "org-d"}})
        self.assertEqual(out3["status"], "split")
        # mg-2 现在可拆
        out2 = self.split("mg-2", assignments=[], placements={
            "c1": {"keep": True, "org_id": ORG_A},
            "c3": {"keep": True, "org_id": ORG_C}})
        self.assertEqual(out2["status"], "split")
        # mg-1 最后拆
        out1 = self.split("mg-1", assignments=[], placements={
            "c1": {"keep": True, "org_id": ORG_A},
            "c2": {"keep": True, "org_id": ORG_B}})
        self.assertEqual(out1["status"], "split")

        # 四个主编号全部恢复，安置各就各位
        for cid, org in (("c1", ORG_A), ("c2", ORG_B), ("c3", ORG_C),
                         ("c4", "org-d")):
            st, p = self.placement(cid)
            self.assertEqual(st, 200, (cid, p))
            self.assertEqual(p["org_id"], org)
            self.assertEqual(self.archive(cid)["master_id"], cid)

    def test_outer_split_assignment_scope_independent_of_inner(self):
        """两层链：每层拆回只处理"自该合并创建后新归入本组"的服务；
        外层 M2 先拆并分配 M2 期间的新服务；内层 M1 拆时，M1 期间
        （含经过 M2 外层区间、落在 M1 子组）的新服务仍须对 M1 两边指定。"""
        self.set_capacity(ORG_A, 5)
        self.set_capacity(ORG_B, 5)
        self.set_capacity(ORG_C, 5)
        self.place("c1", ORG_A)
        self.place("c2", ORG_B)
        self.place("c3", ORG_C)
        self.merge("mg-1", a="c1", b="c2", kept="c1", retained=ORG_A)
        # M1 合并后、M2 之前登记的服务（用旧号 c2，当前安置解析到 c1@A）
        self.service("svc-inner", "c2", ORG_A)
        self.merge("mg-2", a="c1", b="c3", kept="c1", retained=ORG_A)
        # M2 合并后新登记的服务（用主号 c1）
        self.service("svc-outer", "c1", ORG_A)

        d2 = self.merge_detail("mg-2")
        # M2 的快照已把 svc-inner 归入其 A 边（M2 合并前服务），
        # 故 M2 待分配只有 svc-outer
        self.assertEqual(d2["pending_service_ids"], ["svc-outer"])
        self.assertIn("svc-inner", d2["sides"][0]["pre_merge_service_ids"])
        # M2 拆回：svc-outer 归 c1 边；恢复 c1 档案（仍含 M1）与 c3
        self.split("mg-2", assignments=[{"service_id": "svc-outer", "side": "c1"}],
                   placements={"c1": {"keep": True, "org_id": ORG_A},
                               "c3": {"keep": True, "org_id": ORG_C}})
        # M1 仍 active：其待分配集合是 M1 创建后新进入 {c1,c2} 组的全部
        # 服务 —— svc-inner 与 svc-outer 都需要在 M1 层面再指定一次
        d1 = self.merge_detail("mg-1")
        self.assertEqual(d1["pending_service_ids"],
                         ["svc-inner", "svc-outer"])
        self.split("mg-1", assignments=[
            {"service_id": "svc-inner", "side": "c2"},
            {"service_id": "svc-outer", "side": "c1"}],
            placements={"c1": {"keep": True, "org_id": ORG_A},
                        "c2": {"keep": True, "org_id": ORG_B}})
        self.assertEqual(self.placement("c2")[1]["org_id"], ORG_B)
        # 两条服务的原登记记录始终未被改写
        self.assertEqual(self.call("GET", "/services/svc-inner")[1]["case_id"],
                         "c2")
        self.assertEqual(self.call("GET", "/services/svc-outer")[1]["case_id"],
                         "c1")


# =========================================================================== #
# 角色隔离
# =========================================================================== #
class CorrectionRoleTest(CorrectionTest):
    def test_correction_endpoints_manager_only(self):
        self.set_capacity(ORG_A, 5)
        self.place("c1", ORG_A)
        self.place("c2", ORG_A)
        for role in (OWNER, RECIPIENT):
            headers_org = ORG_A if role == RECIPIENT else None
            st, p = self.call("GET", "/corrections/merges", role=role,
                              org=headers_org)
            self.assertEqual(st, 403, (role, p))
            st, p = self.call("GET", "/cases/c1", role=role, org=headers_org)
            self.assertEqual(st, 403, (role, p))
            st, p = self.call("POST", "/corrections/merges", role=role,
                              org=headers_org,
                              body={"merge_id": "x", "case_id_a": "c1",
                                    "case_id_b": "c2", "kept_master": "c1"})
            self.assertEqual(st, 403, (role, p))
        # 经理可查
        self.assertEqual(self.call("GET", "/corrections/merges")[0], 200)
        self.assertEqual(self.call("GET", "/cases/c1")[0], 200)


# =========================================================================== #
# 并发：纠错与转介/调换决定/服务登记交错 -> 等价某种完整先后顺序
# =========================================================================== #
class CorrectionConcurrencyTest(CorrectionTest):
    def test_concurrent_merge_vs_last_decision_is_linearizable(self):
        self.set_capacity(ORG_A, 1)
        self.set_capacity(ORG_B, 1)
        self.place("c1", ORG_A)
        self.place("c2", ORG_B)
        # 互换单：org-a 已核准，只差 org-b 最后一份同意
        self.swap("sw-race", [self.item("c1", ORG_A, ORG_B),
                              self.item("c2", ORG_B, ORG_A)])
        self.decide("sw-race", ORG_A)
        barrier = threading.Barrier(2)
        outcomes = {}

        def do_merge():
            barrier.wait()
            outcomes["merge"] = self.call(
                "POST", "/corrections/merges",
                body={"merge_id": "mg-race", "case_id_a": "c1", "case_id_b": "c2",
                      "kept_master": "c1", "retained_org_id": ORG_A})

        def do_decide():
            barrier.wait()
            outcomes["decide"] = self.call(
                "POST", "/swaps/sw-race/decisions", role=RECIPIENT, org=ORG_B,
                body={"version": 1, "decision": "approve"})

        t1 = threading.Thread(target=do_merge)
        t2 = threading.Thread(target=do_decide)
        t1.start(); t2.start(); t1.join(); t2.join()

        mst, mp = outcomes["merge"]
        dst, dp = outcomes["decide"]
        self.assertEqual(mst, 201, outcomes)
        sw = self.call("GET", "/swaps/sw-race")[1]
        if dst == 200:
            # 决定先到：调换交割；合并随后进行（A 仍是候选机构之一）
            self.assertEqual(dp["status"], "executed")
            self.assertEqual(sw["status"], "executed")
        else:
            # 合并先到：待批单被作废，迟到决定不能生效
            self.assertEqual(dst, 409)
            self.assertEqual(dp["error"]["code"], "order_not_pending")
            self.assertEqual(sw["status"], "voided")
        # 无论哪种顺序，合并档案一致、无半状态
        arc = self.archive("c2")
        self.assertEqual(arc["master_id"], "c1")
        self.assertEqual(arc["numbers"], ["c1", "c2"])

    def test_concurrent_merge_vs_service_registration_recovers_and_splits(self):
        self.set_capacity(ORG_A, 5)
        self.place("c1", ORG_A)
        self.place("c2", ORG_A)
        barrier = threading.Barrier(2)
        outcomes = {}

        def do_merge():
            barrier.wait()
            outcomes["merge"] = self.call(
                "POST", "/corrections/merges",
                body={"merge_id": "mg-race", "case_id_a": "c1", "case_id_b": "c2",
                      "kept_master": "c1", "retained_org_id": ORG_A})

        def do_service():
            barrier.wait()
            outcomes["svc"] = self.call(
                "POST", "/services",
                body={"service_id": "svc-race", "case_id": "c1", "org_id": ORG_A})

        t1 = threading.Thread(target=do_merge)
        t2 = threading.Thread(target=do_service)
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(outcomes["merge"][0], 201, outcomes)
        self.assertEqual(outcomes["svc"][0], 201, outcomes)

        # 若服务登记落在合并之后，它会出现在待分配清单；拆回必须恰好覆盖
        detail = self.merge_detail("mg-race")
        pending = detail["pending_service_ids"]
        self.assertIn("svc-race", pending + detail["sides"][0]["pre_merge_service_ids"]
                      + detail["sides"][1]["pre_merge_service_ids"])
        assignments = [{"service_id": sid, "side": "c1"} for sid in pending]
        st, split_p = self.call("POST", "/corrections/merges/mg-race/split",
                                body={"assignments": assignments,
                                      "placements": {"c1": {"keep": True,
                                                            "org_id": ORG_A},
                                                     "c2": {"keep": True,
                                                            "org_id": ORG_A}}})
        self.assertEqual(st, 200, split_p)
        self.assertEqual(self.placement("c1")[1]["org_id"], ORG_A)
        self.assertEqual(self.placement("c2")[1]["org_id"], ORG_A)
        st, svc = self.call("GET", "/services/svc-race")
        self.assertEqual(st, 200)
        self.assertEqual(svc["case_id"], "c1")

    def test_mixed_concurrent_correction_and_business_ops_keep_invariants(self):
        for org in (ORG_A, ORG_B, ORG_C):
            self.set_capacity(org, 10)
        self.place("m1", ORG_A)
        self.place("m2", ORG_B)
        self.place("m3", ORG_B)
        self.place("m4", ORG_C)
        self.place("m5", ORG_C)
        self.place("m6", ORG_A)
        self.place("m7", ORG_C)  # 稳定个案：服务登记并发的目标，不参与转介/合并
        errors = []
        # 4 个线程在栅栏处对齐（两轮纠错 + 服务登记 + 普通转介）；
        # 调换单创建线程自由运行，制造更随机的交错。
        barrier = threading.Barrier(4)

        def cycle_pair(prefix, a, b, org_a, org_b, rounds=4):
            barrier.wait()
            for i in range(rounds):
                mid = f"mg-{prefix}-{i}"
                st, p = self.call("POST", "/corrections/merges", body={
                    "merge_id": mid, "case_id_a": a, "case_id_b": b,
                    "kept_master": a, "retained_org_id": org_a})
                if st != 201:
                    errors.append(("merge", mid, st, p))
                    continue
                st, p = self.call("POST", f"/corrections/merges/{mid}/split",
                                  body={"assignments": [], "placements": {
                                      a: {"keep": True, "org_id": org_a},
                                      b: {"keep": True, "org_id": org_b}}})
                if st != 200:
                    errors.append(("split", mid, st, p))

        def register_services():
            barrier.wait()
            for i in range(12):
                st, p = self.call("POST", "/services",
                                  body={"service_id": f"svw-{i}", "case_id": "m7",
                                        "org_id": ORG_C})
                if st != 201:
                    errors.append(("service", i, st, p))

        def transfer_m5():
            barrier.wait()
            for i in range(12):
                target = ORG_A if i % 2 == 0 else ORG_C
                st, p = self.call("POST", "/transfers",
                                  body={"case_id": "m5", "to_org_id": target})
                if st not in (200, 409, 404):
                    errors.append(("transfer", i, st, p))

        def create_swaps():
            for i in range(12):
                st, p = self.call("POST", "/swaps", body={
                    "swap_id": f"sww-{i}", "deadline": FUTURE,
                    "items": [self.item("m5", ORG_C if i % 2 == 0 else ORG_A,
                                        ORG_A if i % 2 == 0 else ORG_C),
                              self.item("m6", ORG_A if i % 2 == 0 else ORG_C,
                                        ORG_C if i % 2 == 0 else ORG_A)]})
                if st not in (201, 409, 400):
                    errors.append(("swap", i, st, p))

        threads = [
            threading.Thread(target=cycle_pair,
                             args=("p1", "m1", "m2", ORG_A, ORG_B)),
            threading.Thread(target=cycle_pair,
                             args=("p2", "m3", "m4", ORG_B, ORG_C)),
            threading.Thread(target=register_services),
            threading.Thread(target=transfer_m5),
            threading.Thread(target=create_swaps),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive(), "concurrency worker hung")
        self.assertFalse(errors, errors[:5])

        # 不变量 1：所有安置键都是当前主编号
        for cid in self.api.placement.placements:
            self.assertEqual(self.api.correction.resolve(cid), cid, cid)
        # 不变量 2：每家机构 占用 + 有效预留 <= 名额
        for org in (ORG_A, ORG_B, ORG_C):
            cap = self.capacity(org)
            self.assertGreaterEqual(cap["available"], 0, cap)
        # 不变量 3：两轮合并链都已拆回，主编号全部在场
        for cid in ("m1", "m2", "m3", "m4", "m5", "m6", "m7"):
            st, p = self.placement(cid)
            self.assertEqual(st, 200, (cid, p))
        # 不变量 4：并发登记的 12 条服务全部在案，登记时个案号原样保留
        svcs = self.call("GET", "/services")[1]["services"]
        raced = [s for s in svcs if s["service_id"].startswith("svw-")]
        self.assertEqual(len(raced), 12)
        self.assertTrue(all(s["case_id"] == "m7" and s["org_id"] == ORG_C
                            for s in raced))


# =========================================================================== #
# 真实 socket + 重启恢复（含 active 合并跨重启继续拆回）
# =========================================================================== #
class CorrectionHttpSmokeTest(unittest.TestCase):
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
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def _serve(self, data_dir):
        placement = PlacementService(data_dir=data_dir)
        settlement = SettlementService(placement=placement, data_dir=data_dir)
        api = Api(placement_service=placement, settlement_service=settlement)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(api))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, f"http://127.0.0.1:{server.server_address[1]}"

    def test_merge_split_over_socket_and_restart_continues_correction(self):
        with tempfile.TemporaryDirectory() as data_dir:
            state_file = os.path.join(data_dir, "case_corrections_state.json")
            server, base = self._serve(data_dir)
            try:
                for org in (ORG_A, ORG_B):
                    st, _ = self._request(base, "PUT", f"/orgs/{org}/capacity",
                                          role=MANAGER, body={"capacity": 5})
                    self.assertEqual(st, 200)
                st, _ = self._request(base, "POST", "/placements", role=MANAGER,
                                      body={"case_id": "c1", "org_id": ORG_A})
                self.assertEqual(st, 201)
                st, _ = self._request(base, "POST", "/placements", role=MANAGER,
                                      body={"case_id": "c2", "org_id": ORG_B})
                self.assertEqual(st, 201)
                st, _ = self._request(base, "POST", "/services", role=MANAGER,
                                      body={"service_id": "sv1", "case_id": "c1",
                                            "org_id": ORG_A})
                self.assertEqual(st, 201)
                # HTTP 合并
                st, m = self._request(base, "POST", "/corrections/merges",
                                      role=MANAGER, body={
                                          "merge_id": "mg-http",
                                          "case_id_a": "c1", "case_id_b": "c2",
                                          "kept_master": "c1",
                                          "retained_org_id": ORG_A})
                self.assertEqual(st, 201, m)
                st, p = self._request(base, "GET", "/placements/c2", role=MANAGER)
                self.assertEqual(st, 200)
                self.assertEqual(p["case_id"], "c1")
                st, arc = self._request(base, "GET", "/cases/c1", role=MANAGER)
                self.assertEqual(st, 200)
                self.assertEqual(arc["numbers"], ["c1", "c2"])
                # 合并期间服务经旧号登记
                st, _ = self._request(base, "POST", "/services", role=MANAGER,
                                      body={"service_id": "sv3", "case_id": "c2",
                                            "org_id": ORG_A})
                self.assertEqual(st, 201)
                # HTTP 拆回（逐条分配）
                st, split = self._request(
                    base, "POST", "/corrections/merges/mg-http/split",
                    role=MANAGER, body={"assignments": [
                        {"service_id": "sv3", "side": "c1"}],
                        "placements": {"c1": {"keep": True, "org_id": ORG_A},
                                       "c2": {"keep": True, "org_id": ORG_B}}})
                self.assertEqual(st, 200, split)
                self.assertEqual(split["status"], "split")
                # 机构角色在 HTTP 层同样被拒
                st, denied = self._request(base, "GET", "/corrections/merges",
                                           role=RECIPIENT, org=ORG_A)
                self.assertEqual(st, 403)
                self.assertEqual(denied["error"]["code"], "forbidden")
            finally:
                server.shutdown()
                server.server_close()

            self.assertTrue(os.path.exists(state_file))

            # 第一次重启：拆回记录与服务原号仍在，可查询
            server, base = self._serve(data_dir)
            try:
                st, detail = self._request(base, "GET",
                                           "/corrections/merges/mg-http",
                                           role=MANAGER)
                self.assertEqual(st, 200)
                self.assertEqual(detail["status"], "split")
                self.assertEqual([a["service_id"] for a in detail["assignments"]],
                                 ["sv3"])
                st, svc = self._request(base, "GET", "/services/sv3", role=MANAGER)
                self.assertEqual(st, 200)
                self.assertEqual(svc["case_id"], "c2")
                # 重启后继续纠错：把恢复的两个主编号再次合并（active 跨重启）
                st, m2 = self._request(base, "POST", "/corrections/merges",
                                       role=MANAGER, body={
                                           "merge_id": "mg-http-2",
                                           "case_id_a": "c1", "case_id_b": "c2",
                                           "kept_master": "c2",
                                           "retained_org_id": ORG_B})
                self.assertEqual(st, 201, m2)
                st, p = self._request(base, "GET", "/placements/c1", role=MANAGER)
                self.assertEqual(st, 200)
                self.assertEqual(p["case_id"], "c2")
                self.assertEqual(p["org_id"], ORG_B)
            finally:
                server.shutdown()
                server.server_close()

            # 第二次重启：active 合并的身份索引重建，旧号仍指向主编号；
            # 随后完成拆回，证明重启后可继续纠错
            server, base = self._serve(data_dir)
            try:
                st, p = self._request(base, "GET", "/placements/c1", role=MANAGER)
                self.assertEqual(st, 200)
                self.assertEqual(p["case_id"], "c2")
                st, arc = self._request(base, "GET", "/cases/c1", role=MANAGER)
                self.assertEqual(st, 200)
                self.assertEqual(arc["master_id"], "c2")
                self.assertEqual(sorted(arc["numbers"]), ["c1", "c2"])
                st, split = self._request(
                    base, "POST", "/corrections/merges/mg-http-2/split",
                    role=MANAGER, body={"assignments": [],
                                        "placements": {
                                            "c2": {"keep": True, "org_id": ORG_B},
                                            "c1": {"keep": True, "org_id": ORG_A}}})
                self.assertEqual(st, 200, split)
                self.assertEqual(split["status"], "split")
                st, p2 = self._request(base, "GET", "/placements/c2", role=MANAGER)
                self.assertEqual(st, 200)
                self.assertEqual(p2["org_id"], ORG_B)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
