"""报销结算接口测试：服务登记、请款、核准核减、批次分摊、银行回执、
核减追缴（向后分摊 + 分次退款）、幂等、机构隔离、并发线性化与持久化重启。

运行：
    cd case_export_service && python3 -m unittest tests.test_settlement -v
    # 或全部测试：
    python3 -m unittest discover -s tests -v

金额一律为整数分。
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
from case_export.settlement import SettlementService
from case_export.server import make_handler

MANAGER = "manager"
RECIPIENT = "recipient"

ORG_A = "org-a"
ORG_B = "org-b"


class SettlementTest(unittest.TestCase):
    def setUp(self):
        self.placement = PlacementService()
        self.settlement = SettlementService(placement=self.placement)
        self.api = Api(placement_service=self.placement,
                       settlement_service=self.settlement)

    # ------------------------------------------------------------- 基础调用
    def call(self, method, path, role=MANAGER, org=None, body=None, query=None):
        headers = {"X-Actor-Role": role, "X-Actor-Id": f"{role}-tester"}
        if org is not None:
            headers["X-Org-Id"] = org
        return self.api.handle(method, path, body=body, headers=headers, query=query)

    # ------------------------------------------------------------- 编排助手
    def set_capacity(self, org, capacity=100):
        status, payload = self.call("PUT", f"/orgs/{org}/capacity",
                                    body={"capacity": capacity})
        self.assertEqual(status, 200, payload)
        return payload

    def place(self, case_id, org=ORG_A):
        status, payload = self.call("POST", "/placements",
                                    body={"case_id": case_id, "org_id": org})
        self.assertEqual(status, 201, payload)
        return payload

    def register_service(self, service_id="svc-1", case_id="case-1",
                         org=ORG_A, expect=201):
        status, payload = self.call("POST", "/services",
                                    body={"service_id": service_id, "case_id": case_id,
                                          "org_id": org})
        self.assertEqual(status, expect, payload)
        return payload

    def submit_claim(self, claim_id="clm-1", service_id="svc-1", amount=10000,
                     org=ORG_A, expect=201):
        status, payload = self.call("POST", "/claims", role=RECIPIENT, org=org,
                                   body={"claim_id": claim_id,
                                         "service_id": service_id, "amount": amount})
        self.assertEqual(status, expect, payload)
        return payload

    def approve(self, claim_id="clm-1", approved=None, expect=200):
        body = {} if approved is None else {"approved_amount": approved}
        status, payload = self.call("POST", f"/claims/{claim_id}/approve", body=body)
        self.assertEqual(status, expect, payload)
        return payload

    def reduce(self, claim_id, target, expect=200):
        status, payload = self.call("POST", f"/claims/{claim_id}/reduce",
                                    body={"approved_amount": target})
        self.assertEqual(status, expect, payload)
        return payload

    def register_fund(self, fund_id="fund-1", cap=10000, orgs=(ORG_A,), expect=201):
        status, payload = self.call("POST", "/funds",
                                   body={"fund_id": fund_id, "cap_amount": cap,
                                         "allowed_orgs": list(orgs)})
        self.assertEqual(status, expect, payload)
        return payload

    def open_batch(self, batch_id, claim_ids, expect=201):
        status, payload = self.call("POST", "/batches",
                                    body={"batch_id": batch_id,
                                          "claim_ids": list(claim_ids)})
        self.assertEqual(status, expect, payload)
        return payload

    def receipt(self, payment_id, serial, result="paid", expect=200,
                path_payment=None):
        pid = path_payment if path_payment is not None else payment_id
        status, payload = self.call(
            "POST", f"/payments/{pid}/receipts",
            body={"bank_serial": serial, "result": result})
        self.assertEqual(status, expect, payload)
        return payload

    def bank_receipt_alias(self, payment_id, serial, result="paid", expect=200):
        status, payload = self.call("POST", "/bank-receipts",
                                    body={"bank_serial": serial,
                                          "payment_id": payment_id, "result": result})
        self.assertEqual(status, expect, payload)
        return payload

    def refund(self, payment_id, serial, amount, expect=200):
        status, payload = self.call(
            "POST", f"/payments/{payment_id}/refunds",
            body={"bank_serial": serial, "amount": amount})
        self.assertEqual(status, expect, payload)
        return payload

    def claim(self, claim_id="clm-1", role=MANAGER, org=None):
        status, payload = self.call("GET", f"/claims/{claim_id}", role=role, org=org)
        self.assertEqual(status, 200, payload)
        return payload

    def fund(self, fund_id="fund-1"):
        status, payload = self.call("GET", f"/funds/{fund_id}")
        self.assertEqual(status, 200, payload)
        return payload

    def batch(self, batch_id):
        status, payload = self.call("GET", f"/batches/{batch_id}")
        self.assertEqual(status, 200, payload)
        return payload

    def payment(self, payment_id, role=MANAGER, org=None):
        status, payload = self.call("GET", f"/payments/{payment_id}",
                                    role=role, org=org)
        self.assertEqual(status, 200, payload)
        return payload

    def setup_basic_claim(self, amount=10000, approved=None, fund_cap=10000,
                          fund_id="fund-1"):
        """一家机构 + 一个个案 + 一条服务 + 一笔已核准请款 + 一笔资助款。"""
        self.set_capacity(ORG_A, 10)
        self.place("case-1", ORG_A)
        self.register_service("svc-1", "case-1", ORG_A)
        self.submit_claim("clm-1", "svc-1", amount)
        self.approve("clm-1", approved if approved is not None else amount)
        self.register_fund(fund_id, fund_cap, (ORG_A,))
        return self.claim("clm-1"), self.fund(fund_id)

    # =================================================================
    # 1. 服务登记：核对当前安置机构，登记后服务机构冻结
    # =================================================================
    def test_service_registration_verifies_current_placement_and_freezes_org(self):
        self.set_capacity(ORG_A, 10)
        self.set_capacity(ORG_B, 10)
        self.place("case-1", ORG_A)

        # 正确：登记时机构正是当前安置机构
        svc = self.register_service("svc-1", "case-1", ORG_A)
        self.assertEqual(svc["org_id"], ORG_A)

        # 机构与当前安置不符 -> 409
        status, payload = self.call("POST", "/services",
                                    body={"service_id": "svc-wrong",
                                          "case_id": "case-1", "org_id": ORG_B})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "placement_mismatch")

        # 个案不存在/已结案无安置 -> 409
        status, payload = self.call("POST", "/services",
                                    body={"service_id": "svc-missing",
                                          "case_id": "case-ghost", "org_id": ORG_A})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "placement_mismatch")

        # 服务编号全局唯一
        status, payload = self.call("POST", "/services",
                                    body={"service_id": "svc-1",
                                          "case_id": "case-1", "org_id": ORG_A})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "service_exists")

        # 个案调走：新登记必须按新安置机构；但旧服务仍归原机构请款
        status, _ = self.call("POST", "/transfers",
                             body={"case_id": "case-1", "to_org_id": ORG_B})
        self.assertEqual(status, 200)
        self.register_service("svc-2", "case-1", ORG_B)
        status, payload = self.call("POST", "/services",
                                    body={"service_id": "svc-3",
                                          "case_id": "case-1", "org_id": ORG_A})
        self.assertEqual(status, 409)

        # 原机构仍可凭旧服务提交请款（服务机构已冻结为 org-a）
        claim = self.submit_claim("clm-1", "svc-1", 5000, org=ORG_A)
        self.assertEqual(claim["org_id"], ORG_A)

        # 个案结案（结束服务、安置移除）后，旧请款与服务仍可查询
        status, _ = self.call("DELETE", "/placements/case-1")
        self.assertEqual(status, 200)
        got = self.claim("clm-1", role=RECIPIENT, org=ORG_A)
        self.assertEqual(got["org_id"], ORG_A)
        svc_got = self.call("GET", "/services/svc-1", role=RECIPIENT, org=ORG_A)[1]
        self.assertEqual(svc_got["case_id"], "case-1")
        self.assertEqual(svc_got["org_id"], ORG_A)

    # =================================================================
    # 2. 请款：每服务一次、机构归属隔离、金额校验
    # =================================================================
    def test_claim_one_per_service_and_org_isolation(self):
        self.set_capacity(ORG_A, 10)
        self.set_capacity(ORG_B, 10)
        self.place("case-a", ORG_A)
        self.place("case-b", ORG_B)
        self.register_service("svc-a", "case-a", ORG_A)
        self.register_service("svc-b", "case-b", ORG_B)

        self.submit_claim("clm-a", "svc-a", 5000, org=ORG_A)
        self.submit_claim("clm-b", "svc-b", 7000, org=ORG_B)

        # 别的机构不能为本机构的服务请款
        status, payload = self.call("POST", "/claims", role=RECIPIENT, org=ORG_B,
                                    body={"claim_id": "clm-steal",
                                          "service_id": "svc-a", "amount": 100})
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "wrong_org")

        # 同一服务第二次请款（换请款编号也不行）
        status, payload = self.call("POST", "/claims", role=RECIPIENT, org=ORG_A,
                                    body={"claim_id": "clm-a-2",
                                          "service_id": "svc-a", "amount": 100})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "service_already_claimed")

        # 请款编号全局唯一
        status, payload = self.call("POST", "/claims", role=RECIPIENT, org=ORG_A,
                                    body={"claim_id": "clm-b",
                                          "service_id": "svc-a", "amount": 100})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "claim_exists")

        # 缺少机构头
        status, payload = self.call("POST", "/claims", role=RECIPIENT,
                                    body={"claim_id": "clm-x",
                                          "service_id": "svc-a", "amount": 100})
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "org_required")

        # 金额必须是正整数分
        for bad in (-1, 0, 1.5, "abc", True):
            status, payload = self.call("POST", "/claims", role=RECIPIENT, org=ORG_A,
                                        body={"claim_id": f"clm-bad-{bad}",
                                              "service_id": "svc-a", "amount": bad})
            self.assertEqual(status, 400, (bad, status, payload))
        status, payload = self.call("POST", "/claims", role=RECIPIENT, org=ORG_A,
                                    body={"claim_id": "clm-n", "service_id": "svc-a"})
        self.assertEqual(status, 400)

        # 机构列表只见本机构请款；越权看详情 403
        status, payload = self.call("GET", "/claims", role=RECIPIENT, org=ORG_B)
        self.assertEqual(status, 200)
        self.assertEqual([c["claim_id"] for c in payload["claims"]], ["clm-b"])
        status, payload = self.call("GET", "/claims/clm-a", role=RECIPIENT, org=ORG_B)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "wrong_org")

        # 经理可见全部
        status, payload = self.call("GET", "/claims", role=MANAGER)
        self.assertEqual({c["claim_id"] for c in payload["claims"]},
                         {"clm-a", "clm-b"})

        # 请款提交仅机构角色；经理角色被角色守卫拒绝
        status, _ = self.call("POST", "/claims", role=MANAGER,
                              body={"claim_id": "clm-m", "service_id": "svc-a",
                                    "amount": 1})
        self.assertEqual(status, 403)

    # =================================================================
    # 3. 核准与核减：核准不超申请；核准后只降不升
    # =================================================================
    def test_approval_bounds_and_reduction_only_down(self):
        self.setup_basic_claim(amount=10000, approved=10000)
        # 上面已全额核准 clm-1；再核准必须走核减
        status, payload = self.call("POST", "/claims/clm-1/approve",
                                    body={"approved_amount": 1000})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "claim_already_approved")

        # 核减只能下调
        status, payload = self.call("POST", "/claims/clm-1/reduce",
                                    body={"approved_amount": 12000})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "approved_amount_increase")

        # 等额核减是幂等无变化
        payload = self.reduce("clm-1", 10000)
        self.assertEqual(payload["approved_amount"], 10000)
        self.assertEqual(payload["reductions"], [])

        # 正式核减到 8000（接受整数字符串），再到 0
        payload = self.reduce("clm-1", "8000")
        self.assertEqual(payload["approved_amount"], 8000)
        self.assertEqual(len(payload["reductions"]), 1)
        self.assertEqual(payload["reductions"][0],
                         {"from_amount": 10000, "to_amount": 8000,
                          "at": payload["reductions"][0]["at"], "by": "manager-tester"})
        payload = self.reduce("clm-1", 0)
        self.assertEqual(payload["approved_amount"], 0)
        self.assertEqual([r["to_amount"] for r in payload["reductions"]], [8000, 0])

        # 核减金额非法 / 缺失
        status, _ = self.call("POST", "/claims/clm-1/reduce",
                              body={"approved_amount": -1})
        self.assertEqual(status, 400)
        status, _ = self.call("POST", "/claims/clm-1/reduce", body={})
        self.assertEqual(status, 400)

        # 另一条未核准请款：核准额不得超过申请额；不传则全额核准
        self.register_service("svc-2", "case-1", ORG_A)
        self.submit_claim("clm-2", "svc-2", 5000)
        status, payload = self.call("POST", "/claims/clm-2/approve",
                                    body={"approved_amount": 5001})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "approved_exceeds_requested")
        payload = self.approve("clm-2")
        self.assertEqual(payload["approved_amount"], 5000)

        # 未核准请款不能核减
        self.register_service("svc-3", "case-1", ORG_A)
        self.submit_claim("clm-3", "svc-3", 100)
        status, payload = self.call("POST", "/claims/clm-3/reduce",
                                    body={"approved_amount": 1})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "claim_not_approved")

    # =================================================================
    # 4. 批次分摊顺序：请款升序 × 资助款升序，可拆分、余数留待下次
    # =================================================================
    def test_batch_allocation_claim_then_fund_order_and_remainder(self):
        self.set_capacity(ORG_A, 10)
        self.place("case-1", ORG_A)
        self.register_service("svc-a", "case-1", ORG_A)
        self.register_service("svc-b", "case-1", ORG_A)
        self.submit_claim("clm-a", "svc-a", 1500)
        self.submit_claim("clm-b", "svc-b", 1000)
        self.approve("clm-a", 1500)
        self.approve("clm-b", 1000)
        self.register_fund("fund-a", 1000, (ORG_A,))
        self.register_fund("fund-b", 1000, (ORG_A,))
        # 仅适用 org-b 的大额资助款：对 org-a 不可用
        self.register_fund("fund-x", 99999, (ORG_B,))

        # 请求顺序故意打乱；处理仍按请款编号升序
        batch = self.open_batch("b1", ["clm-b", "clm-a"])
        self.assertEqual([d["payment_id"] for d in batch["details"]],
                         ["b1-D001", "b1-D002", "b1-D003"])
        self.assertEqual([(d["claim_id"], d["fund_id"], d["amount"])
                         for d in batch["details"]],
                        [("clm-a", "fund-a", 1000),
                         ("clm-a", "fund-b", 500),
                         ("clm-b", "fund-b", 500)])
        self.assertEqual(batch["total_amount"], 2000)

        # 资金占用与可用余额
        fa = self.fund("fund-a")
        fb = self.fund("fund-b")
        fx = self.fund("fund-x")
        self.assertEqual(fa["occupied_amount"], 1000)
        self.assertEqual(fa["available_amount"], 0)
        self.assertEqual(fb["occupied_amount"], 1000)  # 500 + 500
        self.assertEqual(fb["available_amount"], 0)
        self.assertEqual(fx["available_amount"], 99999)  # 名单不含 org-a

        # 请款四量
        ca = self.claim("clm-a")
        cb = self.claim("clm-b")
        self.assertEqual((ca["pending_amount"], ca["net_paid"],
                          ca["payable_amount"], ca["recoverable_amount"]),
                         (1500, 0, 0, 0))
        self.assertEqual((cb["pending_amount"], cb["net_paid"],
                          cb["payable_amount"], cb["recoverable_amount"]),
                         (500, 0, 500, 0))  # 核准 1000 - 待回执 500

        # 后续批次：新增适用资助款 fund-c，clm-b 的待付 500 由它分担
        self.register_fund("fund-c", 1000, (ORG_A,))
        b2 = self.open_batch("b2", ["clm-b"])
        self.assertEqual([(d["payment_id"], d["fund_id"], d["amount"])
                          for d in b2["details"]],
                         [("b2-D001", "fund-c", 500)])
        cb = self.claim("clm-b")
        self.assertEqual(cb["pending_amount"], 1000)
        self.assertEqual(cb["payable_amount"], 0)
        self.assertEqual(self.fund("fund-c")["available_amount"], 500)

        # 已足额请款再开批：生成空批次（不产生明细）
        b3 = self.open_batch("b3", ["clm-a"])
        self.assertEqual(b3["details"], [])
        self.assertEqual(b3["total_amount"], 0)

        # 批次结果可查，明细带齐资助款/请款/收款机构/金额
        got = self.batch("b1")
        d0 = got["details"][0]
        self.assertEqual({k: d0[k] for k in
                          ("payment_id", "fund_id", "claim_id", "org_id",
                           "amount", "status")},
                         {"payment_id": "b1-D001", "fund_id": "fund-a",
                          "claim_id": "clm-a", "org_id": ORG_A,
                          "amount": 1000, "status": "pending"})

    def test_batch_requires_approved_claims_and_validation_is_atomic(self):
        self.setup_basic_claim(amount=1000, approved=1000)
        self.register_service("svc-2", "case-1", ORG_A)
        self.submit_claim("clm-sub", "svc-2", 100)  # 未核准

        # 含未知请款：整批拒绝，且批次号未被占用
        status, payload = self.call("POST", "/batches",
                                    body={"batch_id": "b-bad",
                                          "claim_ids": ["clm-nope"]})
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "unknown_claim")
        b = self.open_batch("b-bad", ["clm-1"])  # 同批次号可随后成功
        self.assertEqual(len(b["details"]), 1)

        # 含未核准请款 -> 409，不产生批次
        status, payload = self.call("POST", "/batches",
                                    body={"batch_id": "b-sub",
                                          "claim_ids": ["clm-1", "clm-sub"]})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "claim_not_approved")
        status, _ = self.call("GET", "/batches/b-sub")
        self.assertEqual(status, 404)

        # 批次内重复请款编号 -> 400
        status, payload = self.call("POST", "/batches",
                                    body={"batch_id": "b-dup",
                                          "claim_ids": ["clm-1", "clm-1"]})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "duplicate_claim_in_batch")

        # 空名单 / 非列表
        status, _ = self.call("POST", "/batches",
                              body={"batch_id": "b-empty", "claim_ids": []})
        self.assertEqual(status, 400)

    # =================================================================
    # 5. 银行回执：成功转实付、失败释放占款、流水号幂等与冲突
    # =================================================================
    def test_bank_receipt_paid_failed_and_serial_idempotency(self):
        self.setup_basic_claim(amount=1000, approved=1000, fund_cap=1000)
        b1 = self.open_batch("b1", ["clm-1"])
        d1 = b1["details"][0]["payment_id"]
        self.assertEqual(self.fund("fund-1")["available_amount"], 0)

        # 成功回执：占款转实付
        r = self.receipt(d1, "SN-OK-1", "paid")
        self.assertEqual(r["status"], "paid")
        self.assertEqual(r["booking_seq"], 1)
        self.assertIsNotNone(r["receipt_at"])
        c = self.claim("clm-1")
        self.assertEqual((c["pending_amount"], c["net_paid"], c["payable_amount"]),
                         (0, 1000, 0))
        f = self.fund("fund-1")
        self.assertEqual((f["occupied_amount"], f["paid_amount"],
                          f["available_amount"]), (1000, 1000, 0))

        # 同流水号同内容重发：只记一次，返回成功且带重放标记
        r2 = self.receipt(d1, "SN-OK-1", "paid")
        self.assertTrue(r2["idempotent_replay"])
        self.assertEqual(self.settlement.overview()["counts"]["bank_serials"], 1)

        # 同流水号不同内容 -> 拒绝
        status, payload = self.call(
            "POST", f"/payments/{d1}/receipts",
            body={"bank_serial": "SN-OK-1", "result": "failed"})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "serial_conflict")

        # 已回执明细不能再用新流水号确认
        status, payload = self.call(
            "POST", f"/payments/{d1}/receipts",
            body={"bank_serial": "SN-OK-2", "result": "paid"})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "payment_already_receipted")

        # 非法结果 / 未知明细
        status, payload = self.call(
            "POST", f"/payments/{d1}/receipts",
            body={"bank_serial": "SN-BAD", "result": "weird"})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "bad_receipt_result")
        status, payload = self.call(
            "POST", "/payments/no-such/receipts",
            body={"bank_serial": "SN-X", "result": "paid"})
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "unknown_payment")

        # 失败回执：释放待回执占款；请款待付恢复，可再次开批
        self.register_service("svc-2", "case-1", ORG_A)
        self.submit_claim("clm-2", "svc-2", 1000)
        self.approve("clm-2", 1000)
        self.register_fund("fund-2", 1000, (ORG_A,))
        b2 = self.open_batch("b2", ["clm-2"])
        d2 = b2["details"][0]["payment_id"]
        r = self.receipt(d2, "SN-FAIL-1", "failed")
        self.assertEqual(r["status"], "failed")
        f2 = self.fund("fund-2")
        self.assertEqual(f2["occupied_amount"], 0)
        self.assertEqual(f2["pending_amount"], 0)
        self.assertEqual(f2["available_amount"], 1000)  # 占款已释放
        c2 = self.claim("clm-2")
        self.assertEqual((c2["pending_amount"], c2["net_paid"],
                          c2["payable_amount"]), (0, 0, 1000))

        # 释放的余额可用于下一批，成功后实付
        b3 = self.open_batch("b3", ["clm-2"])
        d3 = b3["details"][0]["payment_id"]
        self.assertEqual(d3, "b3-D001")
        self.receipt(d3, "SN-OK-3", "success")  # 别名归一为 paid
        c2 = self.claim("clm-2")
        self.assertEqual(c2["net_paid"], 1000)
        self.assertEqual(self.payment(d3)["status"], "paid")

        # 银行回调式入口 + 结果别名
        self.register_service("svc-3", "case-1", ORG_A)
        self.submit_claim("clm-3", "svc-3", 500)
        self.approve("clm-3", 500)
        self.register_fund("fund-3", 500, (ORG_A,))
        b4 = self.open_batch("b4", ["clm-3"])
        d4 = b4["details"][0]["payment_id"]
        r = self.bank_receipt_alias(d4, "SN-ALIAS", "confirmed")
        self.assertEqual(r["status"], "paid")
        self.assertEqual(r["receipt_serial"], "SN-ALIAS")

    # =================================================================
    # 6. 批次号幂等：同内容重放只记一次，内容有变拒绝
    # =================================================================
    def test_batch_idempotency_same_content_replay_conflict_on_change(self):
        self.set_capacity(ORG_A, 10)
        self.place("case-1", ORG_A)
        self.register_service("svc-a", "case-1", ORG_A)
        self.register_service("svc-b", "case-1", ORG_A)
        self.submit_claim("clm-a", "svc-a", 1000)
        self.submit_claim("clm-b", "svc-b", 1000)
        self.approve("clm-a", 1000)
        self.approve("clm-b", 1000)
        self.register_fund("fund-1", 10000, (ORG_A,))

        first = self.open_batch("b-idem", ["clm-a", "clm-b"])
        first_ids = list(first["detail_ids"])
        self.assertEqual(len(first_ids), 2)
        counts_after_first = self.settlement.overview()["counts"]

        # 同顺序重放 -> 200 + 重放标记，明细完全相同
        status, replay = self.call("POST", "/batches",
                                   body={"batch_id": "b-idem",
                                         "claim_ids": ["clm-a", "clm-b"]})
        self.assertEqual(status, 200)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["detail_ids"], first_ids)

        # 顺序不同但业务内容相同（处理本就按编号排序）-> 仍视为重放
        status, replay2 = self.call("POST", "/batches",
                                    body={"batch_id": "b-idem",
                                          "claim_ids": ["clm-b", "clm-a"]})
        self.assertEqual(status, 200)
        self.assertTrue(replay2["idempotent_replay"])
        self.assertEqual(replay2["detail_ids"], first_ids)

        # 没有产生新明细 / 新批次
        counts = self.settlement.overview()["counts"]
        self.assertEqual(counts["batches"], counts_after_first["batches"])
        self.assertEqual(counts["payment_details"],
                         counts_after_first["payment_details"])

        # 内容有变 -> 409
        status, payload = self.call("POST", "/batches",
                                    body={"batch_id": "b-idem",
                                          "claim_ids": ["clm-a"]})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "idempotency_conflict")

        status, payload = self.call("POST", "/batches",
                                    body={"batch_id": "b-idem",
                                          "claim_ids": ["clm-a", "clm-x"]})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "idempotency_conflict")

        # 批次查询返回的仍是原始两条明细
        got = self.batch("b-idem")
        self.assertEqual(got["detail_ids"], first_ids)

    # =================================================================
    # 7. 核减时在途占款不动；晚到成功回执照实记账并触发追缴
    # =================================================================
    def test_reduction_keeps_pending_hold_late_success_then_recovery(self):
        self.setup_basic_claim(amount=10000, approved=10000, fund_cap=10000)
        b = self.open_batch("b1", ["clm-1"])
        d = b["details"][0]["payment_id"]
        self.assertEqual(self.fund("fund-1")["available_amount"], 0)

        # 核减到 6000：待回执款仍占原资助款
        c = self.reduce("clm-1", 6000)
        self.assertEqual(c["approved_amount"], 6000)
        self.assertEqual(c["pending_amount"], 10000)
        self.assertEqual(c["net_paid"], 0)
        self.assertEqual(c["payable_amount"], 0)  # max(0, 6000-0-10000)
        self.assertEqual(c["recoverable_amount"], 0)  # 尚未实付，无超额
        self.assertEqual(self.fund("fund-1")["available_amount"], 0)

        # 晚到的成功回执：照实记为已付
        r = self.receipt(d, "SN-LATE", "paid")
        self.assertEqual(r["status"], "paid")
        c = self.claim("clm-1")
        self.assertEqual(c["net_paid"], 10000)
        self.assertEqual(c["recoverable_amount"], 4000)
        self.assertEqual(len(c["recovery_schedule"]), 1)
        self.assertEqual(c["recovery_schedule"][0]["current_due_refund"], 4000)
        self.assertEqual(self.payment(d)["current_due_refund"], 4000)
        # 成功后占款转实付，余额仍为 0（退款尚未发生）
        self.assertEqual(self.fund("fund-1")["available_amount"], 0)

        # 登记退款 4000：原资助款立即恢复 4000
        r = self.refund(d, "RF-1", 4000)
        self.assertEqual(r["refunded_amount"], 4000)
        self.assertEqual(r["current_due_refund"], 0)
        self.assertEqual(r["fund_available"], 4000)
        f = self.fund("fund-1")
        self.assertEqual((f["refunded_amount"], f["available_amount"]),
                         (4000, 4000))
        c = self.claim("clm-1")
        self.assertEqual((c["net_paid"], c["recoverable_amount"],
                        c["payable_amount"]), (6000, 0, 0))

        # 无应退额时再退 -> 拒绝
        status, payload = self.call(
            "POST", f"/payments/{d}/refunds",
            body={"bank_serial": "RF-2", "amount": 1})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "refund_exceeds_due")

        # 退款流水号重放同内容只记一次；改内容冲突
        r = self.refund(d, "RF-1", 4000)
        self.assertTrue(r["idempotent_replay"])
        self.assertEqual(len(self.payment(d)["refunds"]), 1)
        status, payload = self.call(
            "POST", f"/payments/{d}/refunds",
            body={"bank_serial": "RF-1", "amount": 3999})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "serial_conflict")

    def test_reduction_then_failed_receipt_releases_and_allows_repayment(self):
        self.setup_basic_claim(amount=10000, approved=10000, fund_cap=10000)
        d = self.open_batch("b1", ["clm-1"])["details"][0]["payment_id"]
        self.reduce("clm-1", 6000)

        # 失败回执释放占款
        self.receipt(d, "SN-F", "failed")
        self.assertEqual(self.fund("fund-1")["available_amount"], 10000)
        c = self.claim("clm-1")
        self.assertEqual((c["pending_amount"], c["net_paid"],
                          c["payable_amount"], c["recoverable_amount"]),
                         (0, 0, 6000, 0))

        # 按新待付额 6000 重新开批并成功
        b2 = self.open_batch("b2", ["clm-1"])
        d2 = b2["details"][0]["payment_id"]
        self.assertEqual(b2["details"][0]["amount"], 6000)
        self.assertEqual(self.fund("fund-1")["available_amount"], 4000)
        self.receipt(d2, "SN-P", "paid")
        c = self.claim("clm-1")
        self.assertEqual((c["net_paid"], c["recoverable_amount"],
                          c["payable_amount"]), (6000, 0, 0))

    # =================================================================
    # 8. 超额追缴：按成功入账顺序从最近一笔向前分摊，分次退款限额
    # =================================================================
    def test_backward_allocation_across_two_paid_details_in_installments(self):
        self.set_capacity(ORG_A, 10)
        self.place("case-1", ORG_A)
        self.register_service("svc-1", "case-1", ORG_A)
        self.submit_claim("clm-1", "svc-1", 10000)
        self.approve("clm-1", 10000)
        # fund-a 4000（旧明细 D-old 来源），fund-b 6000（新明细 D-new 来源）
        self.register_fund("fund-a", 4000, (ORG_A,))
        self.register_fund("fund-b", 6000, (ORG_A,))

        b = self.open_batch("b1", ["clm-1"])
        d_old, d_new = [x["payment_id"] for x in b["details"]]
        self.assertEqual([(d_old, b["details"][0]["fund_id"], 4000),
                          (d_new, b["details"][1]["fund_id"], 6000)],
                         [(d_old, "fund-a", 4000), (d_new, "fund-b", 6000)])

        # 先确认旧笔、后确认新笔 -> 成功入账顺序 old=1, new=2
        self.receipt(d_old, "SN-OLD", "paid")
        self.receipt(d_new, "SN-NEW", "paid")
        self.assertEqual(self.payment(d_old)["booking_seq"], 1)
        self.assertEqual(self.payment(d_new)["booking_seq"], 2)

        # 核减到 3000：超额 7000，从最近一笔（new 6000）向前切
        self.reduce("clm-1", 3000)
        c = self.claim("clm-1")
        self.assertEqual(c["recoverable_amount"], 7000)
        self.assertEqual([(s["payment_id"], s["booking_seq"],
                           s["current_due_refund"]) for s in c["recovery_schedule"]],
                         [(d_old, 1, 1000), (d_new, 2, 6000)])
        self.assertEqual(self.payment(d_old)["current_due_refund"], 1000)
        self.assertEqual(self.payment(d_new)["current_due_refund"], 6000)

        # 对新笔分两次退：第一次 3000
        r = self.refund(d_new, "RF-N1", 3000)
        self.assertEqual(r["refunded_amount"], 3000)
        self.assertEqual(r["current_due_refund"], 3000)  # 剩余应退
        # 旧笔应退不受影响
        self.assertEqual(self.payment(d_old)["current_due_refund"], 1000)
        # 原资助款 fund-b 恢复 3000
        fb = self.fund("fund-b")
        self.assertEqual((fb["refunded_amount"], fb["available_amount"]),
                         (3000, 3000))

        # 超过当前应退 3000 -> 拒绝
        status, payload = self.call(
            "POST", f"/payments/{d_new}/refunds",
            body={"bank_serial": "RF-N-BAD", "amount": 4000})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "refund_exceeds_due")

        # 第二次 3000 退清新笔
        self.refund(d_new, "RF-N2", 3000)
        p_new = self.payment(d_new)
        self.assertEqual(p_new["refunded_amount"], 6000)
        self.assertEqual(p_new["current_due_refund"], 0)
        self.assertEqual(self.fund("fund-b")["available_amount"], 6000)

        # 分摊重算：剩余超额 1000 全在旧笔
        c = self.claim("clm-1")
        self.assertEqual(c["recoverable_amount"], 1000)
        self.assertEqual([(s["payment_id"], s["current_due_refund"])
                           for s in c["recovery_schedule"]],
                         [(d_old, 1000), (d_new, 0)])

        # 退旧笔 1000 -> 全部追回完成
        self.refund(d_old, "RF-O1", 1000)
        fa = self.fund("fund-a")
        self.assertEqual((fa["refunded_amount"], fa["available_amount"]),
                         (1000, 1000))  # 4000 上限 - 4000 实付 + 1000 退回
        c = self.claim("clm-1")
        self.assertEqual((c["net_paid"], c["recoverable_amount"],
                          c["payable_amount"], c["pending_amount"]),
                         (3000, 0, 0, 0))

        # 退款只能针对已成功明细
        self.register_service("svc-2", "case-1", ORG_A)
        self.submit_claim("clm-2", "svc-2", 500)
        self.approve("clm-2", 500)
        self.register_fund("fund-c", 500, (ORG_A,))
        d_pending = self.open_batch("b2", ["clm-2"])["details"][0]["payment_id"]
        status, payload = self.call(
            "POST", f"/payments/{d_pending}/refunds",
            body={"bank_serial": "RF-P", "amount": 1})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "payment_not_paid")

    def test_late_success_joins_newest_and_waterfall_starts_there(self):
        """核减后仍有一笔待回执、一笔已付；晚到成功成为最近入账笔，
        超额先分摊给它。"""
        self.set_capacity(ORG_A, 10)
        self.place("case-1", ORG_A)
        self.register_service("svc-1", "case-1", ORG_A)
        self.submit_claim("clm-1", "svc-1", 10000)
        self.approve("clm-1", 10000)
        self.register_fund("fund-a", 4000, (ORG_A,))
        self.register_fund("fund-b", 10000, (ORG_A,))

        d1, d2 = [d["payment_id"] for d in self.open_batch("b1", ["clm-1"])["details"]]
        self.receipt(d1, "S1", "paid")          # 旧笔 4000 先成功
        # d2=6000 仍待回执
        self.reduce("clm-1", 5000)
        c = self.claim("clm-1")
        self.assertEqual((c["net_paid"], c["pending_amount"],
                          c["recoverable_amount"]), (4000, 6000, 0))

        # 晚到的成功回执照实记账，成为入账顺序最新
        self.receipt(d2, "S2-LATE", "paid")
        self.assertEqual(self.payment(d2)["booking_seq"], 2)
        c = self.claim("clm-1")
        self.assertEqual(c["net_paid"], 10000)
        self.assertEqual(c["recoverable_amount"], 5000)
        self.assertEqual([(s["payment_id"], s["current_due_refund"])
                           for s in c["recovery_schedule"]],
                         [(d1, 0), (d2, 5000)])
        # 退清 d2 应退 5000：d2 净付 1000 仍实占 fund-b，
        # 故 fund-b 可用 = 10000 上限 - 6000 实付 + 5000 退回 = 9000
        self.refund(d2, "RF-LATE", 5000)
        c = self.claim("clm-1")
        self.assertEqual(c["recoverable_amount"], 0)
        self.assertEqual(self.fund("fund-b")["available_amount"], 9000)
        self.assertEqual(self.fund("fund-a")["available_amount"], 0)

    # =================================================================
    # 9. 机构视图：付款/追缴明细归属隔离
    # =================================================================
    def test_org_views_only_own_payments_and_services(self):
        self.set_capacity(ORG_A, 10)
        self.set_capacity(ORG_B, 10)
        self.place("case-a", ORG_A)
        self.place("case-b", ORG_B)
        self.register_service("svc-a", "case-a", ORG_A)
        self.register_service("svc-b", "case-b", ORG_B)
        self.submit_claim("clm-a", "svc-a", 1000, org=ORG_A)
        self.submit_claim("clm-b", "svc-b", 2000, org=ORG_B)
        self.approve("clm-a", 1000)
        self.approve("clm-b", 2000)
        self.register_fund("fund-shared", 10000, (ORG_A, ORG_B))
        ba = self.open_batch("b-a", ["clm-a"])
        bb = self.open_batch("b-b", ["clm-b"])
        pa = ba["details"][0]["payment_id"]
        pb = bb["details"][0]["payment_id"]
        self.receipt(pa, "S-A", "paid")
        self.receipt(pb, "S-B", "paid")

        # 机构 A 的付款列表只含自己的明细
        status, payload = self.call("GET", "/payments", role=RECIPIENT, org=ORG_A)
        self.assertEqual([p["payment_id"] for p in payload["payments"]], [pa])
        # 越权取单条付款
        status, payload = self.call("GET", f"/payments/{pb}",
                                    role=RECIPIENT, org=ORG_A)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "wrong_org")
        # 本机构明细可见退款字段结构
        own = self.payment(pa, role=RECIPIENT, org=ORG_A)
        self.assertIn("refunds", own)
        self.assertEqual(own["org_id"], ORG_A)

        # 机构服务列表隔离
        status, payload = self.call("GET", "/services", role=RECIPIENT, org=ORG_B)
        self.assertEqual([s["service_id"] for s in payload["services"]], ["svc-b"])
        status, _ = self.call("GET", "/services/svc-a", role=RECIPIENT, org=ORG_B)
        self.assertEqual(status, 403)

        # 财务/批次/总览仅经理
        for path in ("/funds", "/batches", "/settlement/overview"):
            status, _ = self.call("GET", path, role=RECIPIENT, org=ORG_A)
            self.assertEqual(status, 403, path)
        for method, path, body in (
                ("POST", "/funds", {"fund_id": "f", "cap_amount": 1,
                                    "allowed_orgs": [ORG_A]}),
                ("POST", "/batches", {"batch_id": "x", "claim_ids": ["clm-a"]}),
                ("POST", "/services", {"service_id": "s", "case_id": "c",
                                       "org_id": ORG_A})):
            status, _ = self.call(method, path, role=RECIPIENT, org=ORG_A, body=body)
            self.assertEqual(status, 403, path)

        # 经理按 claim/fund 过滤付款
        status, payload = self.call("GET", "/payments",
                                     query={"claim_id": "clm-b"})
        self.assertEqual([p["payment_id"] for p in payload["payments"]], [pb])
        status, payload = self.call("GET", "/payments",
                                     query={"fund_id": "fund-shared"})
        self.assertEqual({p["payment_id"] for p in payload["payments"]},
                         {pa, pb})

    # =================================================================
    # 10. 持久化：重启后对到原记录并可继续业务
    # =================================================================
    def test_persistence_across_restart(self):
        with tempfile.TemporaryDirectory() as data_dir:
            placement = PlacementService(data_dir=data_dir)
            settlement = SettlementService(placement=placement, data_dir=data_dir)
            api = Api(placement_service=placement, settlement_service=settlement)

            def call(api, method, path, role=MANAGER, org=None, body=None):
                headers = {"X-Actor-Role": role, "X-Actor-Id": "persist-test"}
                if org:
                    headers["X-Org-Id"] = org
                return api.handle(method, path, body=body, headers=headers)

            call(api, "PUT", f"/orgs/{ORG_A}/capacity", body={"capacity": 10})
            call(api, "POST", "/placements",
                 body={"case_id": "case-1", "org_id": ORG_A})
            call(api, "POST", "/services",
                 body={"service_id": "svc-1", "case_id": "case-1", "org_id": ORG_A})
            call(api, "POST", "/claims", role=RECIPIENT, org=ORG_A,
                 body={"claim_id": "clm-1", "service_id": "svc-1", "amount": 10000})
            call(api, "POST", "/claims/clm-1/approve",
                 body={"approved_amount": 10000})
            call(api, "POST", "/funds",
                 body={"fund_id": "fund-1", "cap_amount": 10000,
                       "allowed_orgs": [ORG_A]})
            st, batch = call(api, "POST", "/batches",
                             body={"batch_id": "b1", "claim_ids": ["clm-1"]})
            self.assertEqual(st, 201, batch)
            pid = batch["details"][0]["payment_id"]
            call(api, "POST", f"/payments/{pid}/receipts",
                 body={"bank_serial": "SN-1", "result": "paid"})
            call(api, "POST", "/claims/clm-1/reduce",
                 body={"approved_amount": 6000})
            call(api, "POST", f"/payments/{pid}/refunds",
                 body={"bank_serial": "RF-1", "amount": 4000})

            state_file = os.path.join(data_dir, "settlement_state.json")
            self.assertTrue(os.path.exists(state_file))
            with open(state_file, encoding="utf-8") as fh:
                snap = json.load(fh)
            self.assertEqual(snap["schema"], 1)
            self.assertEqual(set(snap), {"schema", "saved_at", "detail_counter",
                                         "receipt_counter", "services", "claims",
                                         "funds", "batches", "payments", "serials"})

            # 模拟重启：同一目录重建两个服务与 Api
            placement2 = PlacementService(data_dir=data_dir)
            settlement2 = SettlementService(placement=placement2, data_dir=data_dir)
            api2 = Api(placement_service=placement2,
                       settlement_service=settlement2)

            st, claim = call(api2, "GET", "/claims/clm-1")
            self.assertEqual(st, 200, claim)
            self.assertEqual(claim["approved_amount"], 6000)
            self.assertEqual(claim["net_paid"], 6000)
            self.assertEqual(claim["recoverable_amount"], 0)
            self.assertEqual(claim["payable_amount"], 0)
            self.assertEqual(claim["reductions"][0]["to_amount"], 6000)

            st, fund = call(api2, "GET", "/funds/fund-1")
            self.assertEqual(st, 200, fund)
            self.assertEqual(fund["cap_amount"], 10000)
            self.assertEqual(fund["refunded_amount"], 4000)
            self.assertEqual(fund["available_amount"], 4000)

            st, pay = call(api2, "GET", f"/payments/{pid}")
            self.assertEqual(pay["status"], "paid")
            self.assertEqual(pay["receipt_serial"], "SN-1")
            self.assertEqual(pay["booking_seq"], 1)
            self.assertEqual([r["bank_serial"] for r in pay["refunds"]], ["RF-1"])

            st, batch2 = call(api2, "GET", "/batches/b1")
            self.assertEqual(batch2["detail_ids"], [pid])

            # 重启后幂等台账仍生效：重放批次/流水号不重复记账
            st, replay = call(api2, "POST", "/batches",
                              body={"batch_id": "b1", "claim_ids": ["clm-1"]})
            self.assertEqual(st, 200)
            self.assertTrue(replay["idempotent_replay"])
            st, replay_r = call(api2, "POST", f"/payments/{pid}/receipts",
                                body={"bank_serial": "SN-1", "result": "paid"})
            self.assertTrue(replay_r["idempotent_replay"])
            self.assertEqual(settlement2.overview()["counts"]["payment_details"], 1)
            self.assertEqual(settlement2.overview()["counts"]["bank_serials"], 2)

            # 重启后可继续业务：再核减到 5000 -> 又产生 1000 应退 -> 退款
            call(api2, "POST", "/claims/clm-1/reduce",
                 body={"approved_amount": 5000})
            st, claim = call(api2, "GET", "/claims/clm-1")
            self.assertEqual(claim["recoverable_amount"], 1000)
            st, refund = call(api2, "POST", f"/payments/{pid}/refunds",
                              body={"bank_serial": "RF-2", "amount": 1000})
            self.assertEqual(st, 200, refund)
            st, fund = call(api2, "GET", "/funds/fund-1")
            self.assertEqual(fund["available_amount"], 5000)  # 4000 + 1000

            # 第三次重启：全部结果仍在
            placement3 = PlacementService(data_dir=data_dir)
            settlement3 = SettlementService(placement=placement3, data_dir=data_dir)
            self.assertEqual(settlement3.get_fund("fund-1")["available_amount"],
                             5000)
            self.assertEqual(settlement3.get_claim("clm-1")["recoverable_amount"], 0)


class SettlementConcurrencyTest(unittest.TestCase):
    """并发：同一幂等键只生效一次；退款不超额；混合操作线性化且不变量成立。"""

    def setUp(self):
        self.placement = PlacementService()
        self.settlement = SettlementService(placement=self.placement)
        self.api = Api(placement_service=self.placement,
                       settlement_service=self.settlement)

    def call(self, method, path, role=MANAGER, org=None, body=None):
        headers = {"X-Actor-Role": role, "X-Actor-Id": "concurrency"}
        if org:
            headers["X-Org-Id"] = org
        return self.api.handle(method, path, body=body, headers=headers)

    def seed(self):
        self.call("PUT", "/orgs/org-a/capacity", body={"capacity": 100})
        self.call("POST", "/placements",
                  body={"case_id": "case-1", "org_id": "org-a"})
        self.call("POST", "/services",
                  body={"service_id": "svc-1", "case_id": "case-1", "org_id": "org-a"})
        self.call("POST", "/claims", role=RECIPIENT, org=ORG_A,
                  body={"claim_id": "clm-1", "service_id": "svc-1", "amount": 10000})
        self.call("POST", "/claims/clm-1/approve", body={"approved_amount": 10000})
        self.call("POST", "/funds",
                  body={"fund_id": "fund-1", "cap_amount": 10000,
                        "allowed_orgs": [ORG_A]})

    def test_concurrent_same_batch_id_creates_exactly_one_batch(self):
        self.seed()
        barrier = threading.Barrier(10)
        outcomes = []

        def open_batch():
            barrier.wait()
            outcomes.append(self.call("POST", "/batches",
                                      body={"batch_id": "b-dup",
                                            "claim_ids": ["clm-1"]}))

        threads = [threading.Thread(target=open_batch) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        created = [o for o in outcomes if o[0] == 201]
        replayed = [o for o in outcomes if o[0] == 200
                    and o[1].get("idempotent_replay")]
        self.assertEqual(len(created), 1, outcomes)
        self.assertEqual(len(replayed), 9, outcomes)
        batch = self.settlement.get_batch("b-dup")
        self.assertEqual(len(batch["detail_ids"]), 1)
        self.assertEqual(self.settlement.overview()["counts"]["batches"], 1)
        self.assertEqual(self.settlement.overview()["counts"]["payment_details"], 1)

    def test_concurrent_same_serial_receipt_books_once(self):
        self.seed()
        pid = self.settlement.create_batch("b1", ["clm-1"])[0]["details"][0]["payment_id"]
        barrier = threading.Barrier(10)
        outcomes = []

        def receipt():
            barrier.wait()
            outcomes.append(self.call(
                "POST", f"/payments/{pid}/receipts",
                body={"bank_serial": "SN-DUP", "result": "paid"}))

        threads = [threading.Thread(target=receipt) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        non_replay = [o for o in outcomes if o[1].get("idempotent_replay") is False]
        self.assertEqual(len(non_replay), 1, outcomes)
        self.assertTrue(all(o[0] == 200 for o in outcomes), outcomes)
        pay = self.settlement.get_payment(pid)
        self.assertEqual(pay["status"], "paid")
        self.assertEqual(pay["receipt_serial"], "SN-DUP")
        self.assertEqual(self.settlement.overview()["counts"]["bank_serials"], 1)

    def test_concurrent_refunds_never_exceed_current_due(self):
        self.seed()
        pid = self.settlement.create_batch("b1", ["clm-1"])[0]["details"][0]["payment_id"]
        self.settlement.confirm_receipt(pid, "SN-1", "paid")
        self.settlement.reduce_claim("clm-1", 4000)  # 超额 6000，全部应退该笔

        n_threads = 16
        barrier = threading.Barrier(n_threads)
        outcomes = []

        def refund(i):
            barrier.wait()
            outcomes.append(self.call(
                "POST", f"/payments/{pid}/refunds",
                body={"bank_serial": f"RF-C{i:02d}", "amount": 500}))

        threads = [threading.Thread(target=refund, args=(i,))
                   for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        accepted = [o for o in outcomes if o[0] == 200]
        rejected = [o for o in outcomes if o[0] == 409
                    and o[1]["error"]["code"] == "refund_exceeds_due"]
        self.assertEqual(len(accepted), 12, outcomes)   # 12 × 500 = 6000
        self.assertEqual(len(rejected), 4, outcomes)
        pay = self.settlement.get_payment(pid)
        self.assertEqual(pay["refunded_amount"], 6000)
        self.assertEqual(len(pay["refunds"]), 12)
        claim = self.settlement.get_claim("clm-1")
        self.assertEqual(claim["recoverable_amount"], 0)
        self.assertEqual(claim["net_paid"], 4000)
        fund = self.settlement.get_fund("fund-1")
        self.assertEqual(fund["available_amount"], 6000)  # 10000 - 10000 + 6000

    def test_mixed_concurrent_ops_are_linearizable_and_consistent(self):
        # 富状态：4 笔请款、两只资助款、5 条待回执明细
        self.call("PUT", "/orgs/org-a/capacity", body={"capacity": 200})
        self.call("POST", "/placements",
                  body={"case_id": "case-mix", "org_id": ORG_A})
        for i in range(1, 6):
            self.call("POST", "/services",
                      body={"service_id": f"svc-m{i}", "case_id": "case-mix",
                            "org_id": ORG_A})
            self.call("POST", "/claims", role=RECIPIENT, org=ORG_A,
                      body={"claim_id": f"clm-m{i}", "service_id": f"svc-m{i}",
                            "amount": 1_000_000})
            self.call("POST", f"/claims/clm-m{i}/approve",
                      body={"approved_amount": 1_000_000})
        self.call("POST", "/funds",
                  body={"fund_id": "fund-m1", "cap_amount": 1_500_000,
                        "allowed_orgs": [ORG_A]})
        self.call("POST", "/funds",
                  body={"fund_id": "fund-m2", "cap_amount": 10_000_000,
                        "allowed_orgs": [ORG_A]})
        st, batch = self.call("POST", "/batches",
                              body={"batch_id": "b-m0",
                                    "claim_ids": [f"clm-m{i}" for i in range(1, 6)]})
        self.assertEqual(st, 201, batch)
        pending = [d["payment_id"] for d in batch["details"]]
        # clm-m2 的 100 万被 fund-m1 剩余 50 万 + fund-m2 50 万分担，
        # 因此 5 笔请款产生 6 条明细。
        self.assertEqual(len(pending), 6)
        split = [(d["claim_id"], d["fund_id"], d["amount"])
                 for d in batch["details"] if d["claim_id"] == "clm-m2"]
        self.assertEqual(split, [("clm-m2", "fund-m1", 500_000),
                                  ("clm-m2", "fund-m2", 500_000)])

        errors = []
        stop = threading.Event()

        def watcher():
            """并发查询：派生恒等式任何时刻都必须成立。"""
            while not stop.is_set():
                st, funds = self.call("GET", "/funds")
                if st != 200:
                    errors.append(("funds-status", st, funds))
                    return
                for f in funds["funds"]:
                    expect_avail = (f["cap_amount"] - f["occupied_amount"]
                                    + f["refunded_amount"])
                    if f["available_amount"] != expect_avail:
                        errors.append(("fund-invariant", f["fund_id"], dict(f)))
                st, claims = self.call("GET", "/claims")
                if st != 200:
                    errors.append(("claims-status", st, claims))
                    return
                for c in claims["claims"]:
                    expect_payable = max(
                        0, c["approved_amount"] - c["net_paid"]
                        - c["pending_amount"])
                    if c["payable_amount"] != expect_payable:
                        errors.append(("payable-invariant", c["claim_id"], dict(c)))
                    expect_rec = max(0, c["net_paid"] - c["approved_amount"])
                    if c["recoverable_amount"] != expect_rec:
                        errors.append(("recovery-invariant", c["claim_id"], dict(c)))
                    schedule_sum = sum(s["current_due_refund"]
                                       for s in c["recovery_schedule"])
                    if schedule_sum != c["recoverable_amount"]:
                        errors.append(("schedule-sum", c["claim_id"],
                                       schedule_sum, c["recoverable_amount"]))

        def receipt_worker(i, pid):
            # 每笔明细一个独有流水号；另夹杂同号重放
            r1 = self.call("POST", f"/payments/{pid}/receipts",
                            body={"bank_serial": f"SN-M{i}", "result": "paid"})
            if r1[0] not in (200,):
                errors.append(("receipt", i, r1))
            r2 = self.call("POST", f"/payments/{pid}/receipts",
                           body={"bank_serial": f"SN-M{i}", "result": "paid"})
            if r2[0] != 200 or not r2[1].get("idempotent_replay"):
                errors.append(("receipt-replay", i, r2))

        def reduce_worker(target):
            st, p = self.call("POST", "/claims/clm-m1/reduce",
                              body={"approved_amount": target})
            if st not in (200, 409):
                errors.append(("reduce", target, st, p))

        def batch_worker(i):
            # 新请款 clm-m5 之外的余量？这里为 clm-m5 开独立批次链
            st, p = self.call("POST", "/batches",
                              body={"batch_id": f"b-mix-{i}",
                                    "claim_ids": ["clm-m5"]})
            if st != 201:
                errors.append(("mix-batch", i, st, p))

        watchers = [threading.Thread(target=watcher) for _ in range(4)]
        for t in watchers:
            t.start()

        n_workers = len(pending) + 3 + 6  # 6 回执 + 3 核减 + 6 开批
        barrier = threading.Barrier(n_workers)

        def run_receipt(i, pid):
            barrier.wait()
            receipt_worker(i, pid)

        def run_reduce(target):
            barrier.wait()
            reduce_worker(target)

        def run_batch(i):
            barrier.wait()
            batch_worker(i)

        threads = [threading.Thread(target=run_receipt, args=(i + 1, pid))
                   for i, pid in enumerate(pending)]
        threads += [threading.Thread(target=run_reduce, args=(t,))
                    for t in (900_000, 800_000, 700_000)]
        threads += [threading.Thread(target=run_batch, args=(i,))
                    for i in range(6)]
        self.assertEqual(len(threads), n_workers)
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        stop.set()
        for t in watchers:
            t.join()

        self.assertEqual(errors, [])

        # 终态不变量（直接读服务）
        for f in self.settlement.list_funds():
            totals = self.settlement._fund_totals(
                self.settlement.funds[f["fund_id"]])
            self.assertEqual(f["available_amount"], totals["available_amount"])
        for c in self.settlement.list_claims():
            totals = self.settlement._claim_totals(
                self.settlement.claims[c["claim_id"]])
            self.assertEqual(c["payable_amount"], totals["payable_amount"])
            self.assertEqual(c["recoverable_amount"],
                             totals["recoverable_amount"])
        # clm-m5 的并发批次分摊总额不得超过核准额
        m5 = self.settlement.get_claim("clm-m5")
        gross_m5 = sum(p["amount"] for p in m5["payments"])
        self.assertLessEqual(gross_m5, 1_000_000)
        self.assertEqual(m5["pending_amount"] + m5["net_paid"], gross_m5)
        # 6 条明细各一个成功流水号；重放不新增台账；无退款流水
        self.assertEqual(set(self.settlement.serials),
                         {f"SN-M{i}" for i in range(1, 7)})
        for rec in self.settlement.serials.values():
            self.assertEqual(rec["kind"], "payment_receipt")


class SettlementHttpSmokeTest(unittest.TestCase):
    """真实 socket：结算全链路 HTTP + 重启后状态仍在。"""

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

    def _serve(self, data_dir):
        placement = PlacementService(data_dir=data_dir)
        settlement = SettlementService(placement=placement, data_dir=data_dir)
        api = Api(placement_service=placement, settlement_service=settlement)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(api))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, f"http://127.0.0.1:{server.server_address[1]}"

    def test_settlement_over_real_socket_and_restart(self):
        with tempfile.TemporaryDirectory() as data_dir:
            server, base = self._serve(data_dir)
            try:
                status, _ = self._request(base, "PUT", "/orgs/org-a/capacity",
                                          role=MANAGER, body={"capacity": 10})
                self.assertEqual(status, 200)
                status, _ = self._request(base, "POST", "/placements",
                                          role=MANAGER,
                                          body={"case_id": "case-1", "org_id": ORG_A})
                self.assertEqual(status, 201)
                status, _ = self._request(base, "POST", "/services", role=MANAGER,
                                          body={"service_id": "svc-1",
                                                "case_id": "case-1",
                                                "org_id": ORG_A})
                self.assertEqual(status, 201)
                status, claim = self._request(
                    base, "POST", "/claims", role=RECIPIENT, org=ORG_A,
                    body={"claim_id": "clm-1", "service_id": "svc-1",
                          "amount": 10000})
                self.assertEqual(status, 201, claim)
                status, _ = self._request(base, "POST", "/claims/clm-1/approve",
                                          role=MANAGER,
                                          body={"approved_amount": 10000})
                self.assertEqual(status, 200)
                status, _ = self._request(base, "POST", "/funds", role=MANAGER,
                                          body={"fund_id": "fund-1",
                                                "cap_amount": 10000,
                                                "allowed_orgs": [ORG_A]})
                self.assertEqual(status, 201)
                status, batch = self._request(base, "POST", "/batches",
                                              role=MANAGER,
                                              body={"batch_id": "b1",
                                                    "claim_ids": ["clm-1"]})
                self.assertEqual(status, 201, batch)
                pid = batch["details"][0]["payment_id"]
                status, _ = self._request(
                    base, "POST", f"/payments/{pid}/receipts", role=MANAGER,
                    body={"bank_serial": "SN-HTTP", "result": "paid"})
                self.assertEqual(status, 200)
                status, _ = self._request(base, "POST", "/claims/clm-1/reduce",
                                         role=MANAGER,
                                         body={"approved_amount": 6000})
                self.assertEqual(status, 200)
                status, refund = self._request(
                    base, "POST", f"/payments/{pid}/refunds", role=MANAGER,
                    body={"bank_serial": "RF-HTTP", "amount": 4000})
                self.assertEqual(status, 200, refund)
                self.assertEqual(refund["fund_available"], 4000)

                status, claim = self._request(base, "GET", "/claims/clm-1",
                                             role=MANAGER)
                self.assertEqual(status, 200)
                self.assertEqual(claim["net_paid"], 6000)
                self.assertEqual(claim["recoverable_amount"], 0)
                status, fund = self._request(base, "GET", "/funds/fund-1",
                                             role=MANAGER)
                self.assertEqual(fund["available_amount"], 4000)

                # 机构经真实 HTTP 只能看本机构
                status, org_claims = self._request(base, "GET", "/claims",
                                                  role=RECIPIENT, org=ORG_A)
                self.assertEqual(status, 200)
                self.assertEqual([c["claim_id"] for c in org_claims["claims"]],
                                 ["clm-1"])
                status, forbidden = self._request(base, "GET", "/funds/fund-1",
                                                  role=RECIPIENT, org=ORG_A)
                self.assertEqual(status, 403)
                self.assertEqual(forbidden["error"]["code"], "forbidden")
            finally:
                server.shutdown()
                server.server_close()

            # 重启：同一数据目录，记录对到原状态
            server, base = self._serve(data_dir)
            try:
                status, claim = self._request(base, "GET", "/claims/clm-1",
                                              role=MANAGER)
                self.assertEqual(status, 200)
                self.assertEqual(claim["approved_amount"], 6000)
                self.assertEqual(claim["net_paid"], 6000)
                status, fund = self._request(base, "GET", "/funds/fund-1",
                                             role=MANAGER)
                self.assertEqual(status, 200)
                self.assertEqual(fund["available_amount"], 4000)
                status, replay = self._request(base, "POST", "/batches",
                                               role=MANAGER,
                                               body={"batch_id": "b1",
                                                     "claim_ids": ["clm-1"]})
                self.assertEqual(status, 200)
                self.assertTrue(replay["idempotent_replay"])
                self.assertEqual(len(replay["details"]), 1)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
