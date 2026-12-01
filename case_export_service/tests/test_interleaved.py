"""交错测试：拥有者 / 个案经理 / 接收方的操作以各种顺序交错，
验证定向导出服务的状态机与责任生成规则。

运行：
    cd case_export_service && python3 -m unittest discover -s tests -v
"""

import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from case_export.api import Api
from case_export.domain import content_hash
from case_export.server import make_handler

OWNER = "owner"
MANAGER = "manager"
RECIPIENT = "recipient"

ORG_RED = "org-red"
ORG_BLUE = "org-blue"

F_ALPHA = "f-alpha"
F_BETA = "f-beta"
C_ALPHA = "ALPHA-1"   # 短字符串模拟内容
C_BETA = "BETA-2"


class CaseExportTest(unittest.TestCase):
    def setUp(self):
        self.api = Api()

    # ------------------------------------------------------------- 基础调用
    def call(self, method, path, role, org=None, body=None, query=None, actor=None):
        headers = {"X-Actor-Role": role, "X-Actor-Id": actor or f"{role}-1"}
        if org is not None:
            headers["X-Org-Id"] = org
        return self.api.handle(method, path, body=body, headers=headers, query=query)

    # ------------------------------------------------------------- 编排助手
    def make_field(self, field_id=F_ALPHA, content=C_ALPHA):
        status, payload = self.call("POST", "/fields", OWNER,
                                    body={"field_id": field_id, "content": content})
        self.assertEqual(status, 201, payload)

    def grant(self, field_id, org):
        status, payload = self.call("POST", f"/fields/{field_id}/grants", OWNER,
                                    body={"org_id": org})
        self.assertEqual(status, 200, payload)
        return payload["epoch"]

    def revoke(self, field_id, org):
        status, payload = self.call("DELETE", f"/fields/{field_id}/grants/{org}", OWNER)
        self.assertEqual(status, 200, payload)
        return payload["responsibilities"]

    def make_package(self, org, fragments):
        status, payload = self.call("POST", "/packages", MANAGER,
                                    body={"org_id": org, "fragments": fragments})
        self.assertEqual(status, 201, payload)
        return payload

    def freeze(self, package_id):
        status, payload = self.call("POST", f"/packages/{package_id}/freeze", MANAGER)
        self.assertEqual(status, 200, payload)
        return payload

    def download(self, package_id, fragment_id, org):
        return self.call("POST",
                         f"/packages/{package_id}/fragments/{fragment_id}/download",
                         RECIPIENT, org=org)

    def confirm(self, fragment_id, org, delivery_id, version):
        return self.call("POST", f"/fragments/{fragment_id}/confirm", RECIPIENT,
                         org=org, body={"delivery_id": delivery_id, "version": version})

    def not_received(self, fragment_id, org):
        return self.call("POST", f"/fragments/{fragment_id}/not-received",
                         RECIPIENT, org=org)

    def responsibilities(self, role=OWNER, org=None, **query):
        status, payload = self.call("GET", "/responsibilities", role, org=org,
                                    query=query or None)
        self.assertEqual(status, 200, payload)
        return payload["responsibilities"]

    def evidence(self, fragment_id, role=OWNER, org=None):
        status, payload = self.call("GET", f"/fragments/{fragment_id}/evidence",
                                    role, org=org)
        self.assertEqual(status, 200, payload)
        return payload

    def standard_package(self, org=ORG_RED, fragments=((F_ALPHA,),)):
        """字段已授权给机构、包已冻结；返回 (pkg_payload, [fragment_id, ...])。"""
        self.make_field()
        self.grant(F_ALPHA, org)
        pkg = self.make_package(org, [list(f) for f in fragments])
        pkg = self.freeze(pkg["package_id"])
        return pkg, [f["fragment_id"] for f in pkg["fragments"]]

    # =================================================================
    # 交错场景 1：下载 -> 撤权 -> 补报取走（确认）-> 删除回执
    # =================================================================
    def test_late_report_after_revoke_advances_without_content(self):
        pkg, (frag,) = self.standard_package()

        # 接收方取片：内容只在此时可见，状态变为"可能已取走"
        status, dl = self.download(pkg["package_id"], frag, ORG_RED)
        self.assertEqual(status, 200, dl)
        self.assertEqual(dl["served"], {F_ALPHA: C_ALPHA})
        self.assertEqual(dl["state"], "possibly_taken")

        # 拥有者撤权：形成"待确认"责任，证据只有哈希
        rsps = self.revoke(F_ALPHA, ORG_RED)
        self.assertEqual(len(rsps), 1)
        self.assertEqual(rsps[0]["kind"], "pending_confirmation")
        self.assertEqual(rsps[0]["evidence"]["content_hash"], content_hash(C_ALPHA))
        self.assertNotIn(C_ALPHA, json.dumps(rsps))

        # 接收方补报取走：推进到"实际已收"，责任转为"待删除"，响应无内容
        status, conf = self.confirm(frag, ORG_RED, dl["delivery_id"], dl["version"])
        self.assertEqual(status, 200, conf)
        self.assertEqual(conf["state"], "confirmed")
        self.assertEqual(conf["converted_responsibilities"], [rsps[0]["responsibility_id"]])
        self.assertNotIn(C_ALPHA, json.dumps(conf))

        after = self.responsibilities()
        self.assertEqual(after[0]["kind"], "pending_deletion")
        self.assertEqual(after[0]["status"], "open")

        # 删除回执关闭责任，非内容证据仍保留
        status, ack = self.call(
            "POST", f"/responsibilities/{rsps[0]['responsibility_id']}/ack-deletion",
            RECIPIENT, org=ORG_RED)
        self.assertEqual(status, 200, ack)
        self.assertEqual(ack["status"], "closed")
        self.assertEqual(ack["resolution"], "deleted")
        ev = self.evidence(frag)
        self.assertEqual(ev["deliveries"][0]["served_hashes"][F_ALPHA],
                         content_hash(C_ALPHA))
        self.assertNotIn(C_ALPHA, json.dumps(ev))

    # =================================================================
    # 交错场景 2：撤权先于取片 —— 未开始的取片不得再读出该字段
    # =================================================================
    def test_revoke_before_download_blocks_not_started_fragment(self):
        pkg, (frag,) = self.standard_package()
        rsps = self.revoke(F_ALPHA, ORG_RED)
        self.assertEqual(rsps, [])  # 没人取过，不产生任何责任

        status, dl = self.download(pkg["package_id"], frag, ORG_RED)
        self.assertEqual(status, 200, dl)
        self.assertEqual(dl["served"], {})
        self.assertEqual(dl["withheld"], {F_ALPHA: "revoked"})
        self.assertNotIn(C_ALPHA, json.dumps(dl))
        self.assertEqual(self.responsibilities(), [])

    # =================================================================
    # 交错场景 3：撤权 -> 再授权 -> 旧包与新包分别取片
    # 新授权只能用于新包
    # =================================================================
    def test_new_grant_applies_only_to_new_packages(self):
        pkg1, (frag1,) = self.standard_package()
        self.revoke(F_ALPHA, ORG_RED)
        self.grant(F_ALPHA, ORG_RED)  # 再授权，产生新代次

        # 旧包：冻结快照代次已失效，读不出
        status, dl1 = self.download(pkg1["package_id"], frag1, ORG_RED)
        self.assertEqual(status, 200, dl1)
        self.assertEqual(dl1["served"], {})
        self.assertEqual(dl1["withheld"], {F_ALPHA: "grant_superseded"})

        # 新包：冻结在新授权之后，正常读出
        pkg2 = self.make_package(ORG_RED, [[F_ALPHA]])
        pkg2 = self.freeze(pkg2["package_id"])
        frag2 = pkg2["fragments"][0]["fragment_id"]
        status, dl2 = self.download(pkg2["package_id"], frag2, ORG_RED)
        self.assertEqual(status, 200, dl2)
        self.assertEqual(dl2["served"], {F_ALPHA: C_ALPHA})

    # =================================================================
    # 交错场景 4：冻结后才首次授权 —— 旧包同样看不到
    # =================================================================
    def test_grant_after_freeze_not_visible_to_frozen_package(self):
        self.make_field()
        pkg = self.make_package(ORG_RED, [[F_ALPHA]])
        pkg = self.freeze(pkg["package_id"])  # 冻结时还没有授权
        self.grant(F_ALPHA, ORG_RED)          # 授权发生在冻结之后

        frag = pkg["fragments"][0]["fragment_id"]
        status, dl = self.download(pkg["package_id"], frag, ORG_RED)
        self.assertEqual(status, 200, dl)
        self.assertEqual(dl["served"], {})
        self.assertEqual(dl["withheld"], {F_ALPHA: "not_in_frozen_scope"})

    # =================================================================
    # 交错场景 5：下载 -> 撤权 -> 显式不接收回执 -> 重新取片
    # =================================================================
    def test_not_received_receipt_cancels_possibly_taken(self):
        pkg, (frag,) = self.standard_package()
        status, dl = self.download(pkg["package_id"], frag, ORG_RED)
        self.assertEqual(dl["state"], "possibly_taken")

        rsps = self.revoke(F_ALPHA, ORG_RED)
        self.assertEqual(len(rsps), 1)
        self.assertEqual(rsps[0]["kind"], "pending_confirmation")

        # 显式不接收回执：撤销"可能已取走"，待确认责任关闭，无删除义务
        status, nr = self.not_received(frag, ORG_RED)
        self.assertEqual(status, 200, nr)
        self.assertEqual(nr["state"], "not_started")
        self.assertEqual(nr["closed_responsibilities"],
                         [rsps[0]["responsibility_id"]])
        closed = self.responsibilities()
        self.assertEqual(closed[0]["status"], "closed")
        self.assertEqual(closed[0]["resolution"], "not_received")
        self.assertEqual(self.responsibilities(status="open"), [])

        # 重新取片：字段已撤，读不出；证据里仍留着当初的交付哈希
        status, dl2 = self.download(pkg["package_id"], frag, ORG_RED)
        self.assertEqual(dl2["withheld"], {F_ALPHA: "revoked"})
        ev = self.evidence(frag)
        self.assertEqual(len(ev["deliveries"]), 2)
        self.assertNotIn(C_ALPHA, json.dumps(ev))

    # =================================================================
    # 交错场景 6：确认 -> 撤权 —— 已确认片段形成"待删除"责任
    # =================================================================
    def test_confirmed_then_revoke_creates_deletion_duty(self):
        pkg, (frag,) = self.standard_package()
        status, dl = self.download(pkg["package_id"], frag, ORG_RED)
        status, conf = self.confirm(frag, ORG_RED, dl["delivery_id"], dl["version"])
        self.assertEqual(conf["state"], "confirmed")

        rsps = self.revoke(F_ALPHA, ORG_RED)
        self.assertEqual(len(rsps), 1)
        self.assertEqual(rsps[0]["kind"], "pending_deletion")
        self.assertEqual(rsps[0]["evidence"]["content_hash"], content_hash(C_ALPHA))
        self.assertNotIn(C_ALPHA, json.dumps(rsps))

    # =================================================================
    # 交错场景 7：两家机构、多个片段 —— 不因建过包就群发任务
    # =================================================================
    def test_no_tasks_for_uninvolved_recipients(self):
        self.make_field()
        self.grant(F_ALPHA, ORG_RED)
        self.grant(F_ALPHA, ORG_BLUE)

        pkg_r = self.freeze(self.make_package(ORG_RED, [[F_ALPHA], [F_ALPHA]])["package_id"])
        pkg_b = self.freeze(self.make_package(ORG_BLUE, [[F_ALPHA]])["package_id"])
        frag_r0 = pkg_r["fragments"][0]["fragment_id"]
        frag_b0 = pkg_b["fragments"][0]["fragment_id"]

        # 建包、冻结本身不产生任何责任
        self.assertEqual(self.responsibilities(), [])

        # org-red 取走片段0（片段1不动）；org-blue 取走并确认
        self.download(pkg_r["package_id"], frag_r0, ORG_RED)
        status, dl_b = self.download(pkg_b["package_id"], frag_b0, ORG_BLUE)
        self.confirm(frag_b0, ORG_BLUE, dl_b["delivery_id"], dl_b["version"])
        self.assertEqual(self.responsibilities(), [])

        # 撤 org-red 的权：只有 org-red 真正取过的片段0 产生责任
        rsps = self.revoke(F_ALPHA, ORG_RED)
        self.assertEqual(len(rsps), 1)
        self.assertEqual(rsps[0]["org_id"], ORG_RED)
        self.assertEqual(rsps[0]["fragment_id"], frag_r0)
        self.assertEqual(rsps[0]["kind"], "pending_confirmation")
        self.assertEqual(self.responsibilities(org_id=ORG_BLUE), [])

        # org-blue 的授权未受影响，其已确认片段也不被波及
        pkg_b_view = self.call("GET", f"/packages/{pkg_b['package_id']}", OWNER)[1]
        self.assertEqual(pkg_b_view["fragments"][0]["state"], "confirmed")

    # =================================================================
    # 交错场景 8：确认必须匹配实际交付的版本
    # =================================================================
    def test_confirm_requires_matching_delivery_and_version(self):
        pkg, (frag,) = self.standard_package()
        status, dl1 = self.download(pkg["package_id"], frag, ORG_RED)
        status, dl2 = self.download(pkg["package_id"], frag, ORG_RED)  # 再取一次

        status, bad = self.confirm(frag, ORG_RED, dl1["delivery_id"], "bogus-version")
        self.assertEqual(status, 409)
        self.assertEqual(bad["error"]["code"], "version_mismatch")

        status, missing = self.confirm(frag, ORG_RED, "dlv-999", dl1["version"])
        self.assertEqual(status, 404)

        # 确认较早的一次交付（实际接收版本）是合法的
        status, ok = self.confirm(frag, ORG_RED, dl1["delivery_id"], dl1["version"])
        self.assertEqual(status, 200, ok)
        self.assertEqual(ok["confirmed_delivery"]["delivery_id"], dl1["delivery_id"])

    def test_confirm_without_download_rejected(self):
        pkg, (frag,) = self.standard_package()
        status, payload = self.confirm(frag, ORG_RED, "dlv-1", "whatever")
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "nothing_to_confirm")

    # =================================================================
    # 交错场景 9：未冻结的包不可取片
    # =================================================================
    def test_download_requires_frozen_package(self):
        self.make_field()
        self.grant(F_ALPHA, ORG_RED)
        pkg = self.make_package(ORG_RED, [[F_ALPHA]])  # 不冻结
        frag = pkg["fragments"][0]["fragment_id"]
        status, payload = self.download(pkg["package_id"], frag, ORG_RED)
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "package_not_frozen")

    # =================================================================
    # 交错场景 10：已确认片段是终态
    # =================================================================
    def test_confirmed_fragment_is_terminal(self):
        pkg, (frag,) = self.standard_package()
        status, dl = self.download(pkg["package_id"], frag, ORG_RED)
        self.confirm(frag, ORG_RED, dl["delivery_id"], dl["version"])

        status, again = self.download(pkg["package_id"], frag, ORG_RED)
        self.assertEqual(status, 409)
        self.assertEqual(again["error"]["code"], "fragment_confirmed")

        status, nr = self.not_received(frag, ORG_RED)
        self.assertEqual(status, 409)
        self.assertEqual(nr["error"]["code"], "not_possibly_taken")

    # =================================================================
    # 交错场景 11：撤权之后，任何接口都不得让内容重现
    # =================================================================
    def test_content_never_reappears_after_revoke(self):
        pkg, (frag0, frag1) = self.standard_package(
            fragments=((F_ALPHA,), (F_ALPHA,)))

        # frag0 确认，frag1 可能已取走
        status, dl0 = self.download(pkg["package_id"], frag0, ORG_RED)
        self.confirm(frag0, ORG_RED, dl0["delivery_id"], dl0["version"])
        status, dl1 = self.download(pkg["package_id"], frag1, ORG_RED)
        self.assertIn(C_ALPHA, json.dumps(dl1))  # 撤权前内容确实可见

        rsps = self.revoke(F_ALPHA, ORG_RED)
        self.assertEqual({r["kind"] for r in rsps},
                         {"pending_deletion", "pending_confirmation"})

        # 之后所有响应都不得包含内容字符串
        responses = []
        responses.append(self.download(pkg["package_id"], frag1, ORG_RED))   # 再取
        responses.append(self.confirm(frag1, ORG_RED,
                                      dl1["delivery_id"], dl1["version"]))   # 补报
        responses.append(self.call("GET", f"/packages/{pkg['package_id']}", OWNER))
        responses.append(self.call("GET", f"/fragments/{frag0}/evidence", OWNER))
        responses.append(self.call("GET", f"/fragments/{frag1}/evidence", OWNER))
        responses.append(self.call("GET", "/responsibilities", OWNER))
        for status, payload in responses:
            self.assertEqual(status, 200, payload)
            self.assertNotIn(C_ALPHA, json.dumps(payload))

        # 补报后 frag1 的责任已转为待删除
        kinds = {r["fragment_id"]: r["kind"] for r in self.responsibilities()}
        self.assertEqual(kinds[frag1], "pending_deletion")

    # =================================================================
    # 交错场景 12：角色分离 —— 经理、接收方、越权机构都被拒
    # =================================================================
    def test_role_separation(self):
        self.make_field()
        self.grant(F_ALPHA, ORG_RED)
        pkg = self.freeze(self.make_package(ORG_RED, [[F_ALPHA]])["package_id"])
        frag = pkg["fragments"][0]["fragment_id"]

        # 个案经理不能维护字段授权
        status, _ = self.call("POST", f"/fields/{F_ALPHA}/grants", MANAGER,
                              body={"org_id": ORG_BLUE})
        self.assertEqual(status, 403)
        # 接收方不能冻结包
        status, _ = self.call("POST", "/packages/pkg-1/freeze", RECIPIENT, org=ORG_RED)
        self.assertEqual(status, 403)
        # 拥有者不能取片
        status, _ = self.call(
            "POST", f"/packages/{pkg['package_id']}/fragments/{frag}/download", OWNER)
        self.assertEqual(status, 403)
        # 别家机构不能取本机构的片
        status, _ = self.download(pkg["package_id"], frag, ORG_BLUE)
        self.assertEqual(status, 403)
        # 缺角色头
        status, _ = self.api.handle("GET", "/responsibilities", headers={})
        self.assertEqual(status, 403)

    # =================================================================
    # 交错场景 13：再授权不清偿既有责任
    # =================================================================
    def test_regrant_does_not_clear_open_responsibilities(self):
        pkg, (frag,) = self.standard_package()
        status, dl = self.download(pkg["package_id"], frag, ORG_RED)
        self.confirm(frag, ORG_RED, dl["delivery_id"], dl["version"])
        rsps = self.revoke(F_ALPHA, ORG_RED)
        self.assertEqual(rsps[0]["kind"], "pending_deletion")

        self.grant(F_ALPHA, ORG_RED)  # 再授权
        open_rsps = self.responsibilities(status="open")
        self.assertEqual(len(open_rsps), 1)
        self.assertEqual(open_rsps[0]["kind"], "pending_deletion")

    # =================================================================
    # 交错场景 14：全链路 —— 两个字段、两家机构、撤权/补报/回执/再授权交错
    # =================================================================
    def test_full_interleaved_lifecycle(self):
        # 拥有者建字段、授权
        self.make_field(F_ALPHA, C_ALPHA)
        self.make_field(F_BETA, C_BETA)
        self.grant(F_ALPHA, ORG_RED)
        self.grant(F_BETA, ORG_RED)

        # 经理为 org-red 准备两片段的包并冻结
        pkg1 = self.freeze(
            self.make_package(ORG_RED, [[F_ALPHA, F_BETA], [F_BETA]])["package_id"])
        frag0, frag1 = [f["fragment_id"] for f in pkg1["fragments"]]

        # 接收方取走两个片段
        _, dl0 = self.download(pkg1["package_id"], frag0, ORG_RED)
        _, dl1 = self.download(pkg1["package_id"], frag1, ORG_RED)
        self.assertEqual(dl0["served"], {F_ALPHA: C_ALPHA, F_BETA: C_BETA})
        self.assertEqual(dl1["served"], {F_BETA: C_BETA})

        # 拥有者撤掉 f-beta：两个片段都进入"待确认"
        rsps = self.revoke(F_BETA, ORG_RED)
        self.assertEqual(len(rsps), 2)
        self.assertTrue(all(r["kind"] == "pending_confirmation" for r in rsps))
        by_frag = {r["fragment_id"]: r for r in rsps}

        # 接收方对 frag0 补报取走 -> 实际已收，责任转"待删除"
        status, conf = self.confirm(frag0, ORG_RED, dl0["delivery_id"], dl0["version"])
        self.assertEqual(conf["state"], "confirmed")
        self.assertNotIn(C_BETA, json.dumps(conf))
        r0 = self.responsibilities()[0]
        kinds = {r["fragment_id"]: r["kind"] for r in self.responsibilities()}
        self.assertEqual(kinds[frag0], "pending_deletion")
        self.assertEqual(kinds[frag1], "pending_confirmation")

        # 接收方对 frag1 出具不接收回执 -> 回到未开始，责任关闭
        status, nr = self.not_received(frag1, ORG_RED)
        self.assertEqual(nr["state"], "not_started")
        closed = {r["fragment_id"]: r["status"] for r in self.responsibilities()}
        self.assertEqual(closed[frag1], "closed")

        # 拥有者再授权 f-beta —— 旧包仍读不出
        self.grant(F_BETA, ORG_RED)
        status, dl_old = self.download(pkg1["package_id"], frag1, ORG_RED)
        self.assertEqual(dl_old["withheld"], {F_BETA: "grant_superseded"})

        # 经理出新包并冻结 —— 新授权生效
        pkg2 = self.freeze(self.make_package(ORG_RED, [[F_BETA]])["package_id"])
        frag2 = pkg2["fragments"][0]["fragment_id"]
        status, dl_new = self.download(pkg2["package_id"], frag2, ORG_RED)
        self.assertEqual(dl_new["served"], {F_BETA: C_BETA})

        # 接收方履行删除义务，全部责任关闭
        rsp_id = [r for r in self.responsibilities()
                  if r["fragment_id"] == frag0][0]["responsibility_id"]
        status, ack = self.call("POST", f"/responsibilities/{rsp_id}/ack-deletion",
                                RECIPIENT, org=ORG_RED)
        self.assertEqual(ack["status"], "closed")
        self.assertEqual(self.responsibilities(status="open"), [])

        # 审计视角：证据完整且无内容
        ev = self.evidence(frag0)
        self.assertEqual(ev["state"], "confirmed")
        self.assertEqual(ev["deliveries"][0]["served_hashes"][F_BETA],
                         content_hash(C_BETA))
        self.assertNotIn(C_ALPHA, json.dumps(ev))
        self.assertNotIn(C_BETA, json.dumps(ev))


class HttpSmokeTest(unittest.TestCase):
    """通过真实 socket 验证 HTTP 适配器与 Api 的接线。"""

    def test_over_real_socket(self):
        from http.server import ThreadingHTTPServer

        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Api()))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            req = urllib.request.Request(
                f"{base}/fields",
                data=json.dumps({"field_id": "f-x", "content": "X-1"}).encode(),
                headers={"Content-Type": "application/json",
                         "X-Actor-Role": "owner"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.status, 201)
                self.assertEqual(json.loads(resp.read()), {"field_id": "f-x"})

            req = urllib.request.Request(f"{base}/responsibilities",
                                         headers={"X-Actor-Role": "owner"})
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read()), {"responsibilities": []})

            # 无角色头 -> 403
            req = urllib.request.Request(f"{base}/responsibilities")
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req)
            self.assertEqual(cm.exception.code, 403)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
