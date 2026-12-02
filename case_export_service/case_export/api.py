"""API 层：纯标准库的路由 + 角色守卫，把 HTTP 语义映射到领域服务。

认证模型（演示用）：请求头
    X-Actor-Role: owner | manager | recipient   （拥有者 / 个案经理 / 接收方）
    X-Actor-Id:   操作者标识
    X-Org-Id:     接收方调用时必填，标识所属机构

`Api.handle()` 是无传输的入口，tests 与 http.server 适配器共用同一代码路径。
"""

from __future__ import annotations

import re
import threading

from .domain import (
    ExportService,
    DomainError,
    Forbidden,
    responsibility_payload,
)
from .placement import PlacementService
from .settlement import SettlementService
from .correction import CaseCorrectionService

ROLE_OWNER = "owner"
ROLE_MANAGER = "manager"
ROLE_RECIPIENT = "recipient"


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class _Ctx:
    def __init__(self, service, placement, settlement, correction, body, role,
                 actor, org, query):
        self.service = service
        self.placement = placement
        self.settlement = settlement
        self.correction = correction
        self.body = body or {}
        self.role = role
        self.actor = actor
        self.org = org
        self.query = query or {}

    def require(self, *keys):
        missing = [k for k in keys if k not in self.body]
        if missing:
            raise ApiError(400, "bad_request", f"missing body fields: {', '.join(missing)}")
        return [self.body[k] for k in keys]

    def pick(self, *keys, default=None):
        """按候选字段名取第一个出现的键（兼容同义命名）。"""
        for k in keys:
            if k in self.body:
                return self.body[k]
        return default

    def require_any(self, *keys):
        for k in keys:
            if k in self.body:
                return self.body[k]
        raise ApiError(400, "bad_request",
                       f"missing body field: one of {', '.join(keys)}")


def _pattern(path: str) -> "re.Pattern":
    return re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", path) + "$")


class Api:
    def __init__(self, service: ExportService = None,
                 placement_service: PlacementService = None,
                 settlement_service: SettlementService = None,
                 correction_service: CaseCorrectionService = None):
        self.service = service or ExportService()
        self.placement = placement_service or PlacementService()
        # 三个领域服务共用同一把 RLock：身份纠错跨安置/调换与结算，共享锁
        # 使纠错与普通转介、调换决定、服务登记的并发交错等价于某种完整
        # 先后顺序（RLock 可重入，服务内部嵌套调用不会死锁）。
        domain_lock = getattr(self.placement, "_lock", None)
        if domain_lock is None:
            domain_lock = threading.RLock()
            self.placement._lock = domain_lock
        if settlement_service is None:
            # 默认与安置状态共用同一持久化目录；PlacementService 默认纯内存
            # （data_dir=None）时结算同样纯内存，互不影响既有测试。
            settlement_service = SettlementService(
                placement=self.placement,
                data_dir=getattr(self.placement, "data_dir", None),
                lock=domain_lock)
        else:
            settlement_service._lock = domain_lock
        self.settlement = settlement_service
        if correction_service is None:
            correction_service = CaseCorrectionService(
                placement=self.placement,
                settlement=self.settlement,
                data_dir=getattr(self.placement, "data_dir", None),
                lock=domain_lock)
        else:
            correction_service._lock = domain_lock
            correction_service.placement = self.placement
            correction_service.settlement = self.settlement
        self.correction = correction_service
        # 安置/结算在按个案号查找时经身份层识别合并旧编号；服务记录本身的
        # 登记个案号仍由 settlement 原样保存。
        self.placement.identity = self.correction
        self.settlement.identity = self.correction
        self._routes: list = []
        self._register_routes()

    # ------------------------------------------------------------- 框架
    def _register(self, method, path, roles, handler):
        self._routes.append((method, _pattern(path), frozenset(roles), handler))

    def handle(self, method, path, body=None, headers=None, query=None):
        """统一入口：返回 (status, payload)。永不抛异常。"""
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        try:
            ctx = _Ctx(
                service=self.service,
                placement=self.placement,
                settlement=self.settlement,
                correction=self.correction,
                body=body,
                role=headers.get("x-actor-role"),
                actor=headers.get("x-actor-id", ""),
                org=headers.get("x-org-id"),
                query=query,
            )
            for m, rx, roles, handler in self._routes:
                if m != method:
                    continue
                match = rx.match(path)
                if not match:
                    continue
                if ctx.role not in roles:
                    raise ApiError(403, "forbidden",
                                   f"role {ctx.role!r} may not call {method} {path}")
                result = handler(ctx, **match.groupdict())
                if isinstance(result, tuple):
                    return result
                return 200, result
            raise ApiError(404, "no_route", f"no route for {method} {path}")
        except ApiError as e:
            return e.status, {"error": {"code": e.code, "message": e.message}}
        except DomainError as e:
            error = {"code": e.code, "message": e.message}
            if getattr(e, "details", None):
                error["details"] = e.details
            return e.status, {"error": error}

    # ------------------------------------------------------------- 路由
    def _register_routes(self):
        # 拥有者：维护字段与每个字段的当前可外发范围
        self._register("POST", "/fields", {ROLE_OWNER}, self._create_field)
        self._register("POST", "/fields/{field_id}/grants", {ROLE_OWNER}, self._grant)
        self._register("DELETE", "/fields/{field_id}/grants/{org_id}", {ROLE_OWNER}, self._revoke)
        # 个案经理：为某家机构准备并冻结交接包
        self._register("POST", "/packages", {ROLE_MANAGER}, self._create_package)
        self._register("POST", "/packages/{package_id}/freeze", {ROLE_MANAGER}, self._freeze)
        # 只读视图
        self._register("GET", "/packages/{package_id}",
                       {ROLE_OWNER, ROLE_MANAGER, ROLE_RECIPIENT}, self._get_package)
        self._register("GET", "/fragments/{fragment_id}/evidence",
                       {ROLE_OWNER, ROLE_MANAGER, ROLE_RECIPIENT}, self._evidence)
        self._register("GET", "/responsibilities",
                       {ROLE_OWNER, ROLE_MANAGER, ROLE_RECIPIENT}, self._list_responsibilities)
        # 接收方：取片、确认实际接收版本、不接收回执、删除回执
        self._register("POST", "/packages/{package_id}/fragments/{fragment_id}/download",
                       {ROLE_RECIPIENT}, self._download)
        self._register("POST", "/fragments/{fragment_id}/confirm",
                       {ROLE_RECIPIENT}, self._confirm)
        self._register("POST", "/fragments/{fragment_id}/not-received",
                       {ROLE_RECIPIENT}, self._not_received)
        self._register("POST", "/responsibilities/{responsibility_id}/ack-deletion",
                       {ROLE_RECIPIENT}, self._ack_deletion)
        # 个案经理：名额上限、安置登记、普通转介、结束服务
        self._register("PUT", "/orgs/{org_id}/capacity", {ROLE_MANAGER}, self._set_capacity)
        self._register("POST", "/placements", {ROLE_MANAGER}, self._create_placement)
        self._register("POST", "/transfers", {ROLE_MANAGER}, self._transfer)
        self._register("DELETE", "/placements/{case_id}", {ROLE_MANAGER}, self._end_service)
        # 个案经理：调换单的提交、修订、撤回
        self._register("POST", "/swaps", {ROLE_MANAGER}, self._create_swap)
        self._register("POST", "/swaps/{swap_id}/revise", {ROLE_MANAGER}, self._revise_swap)
        self._register("POST", "/swaps/{swap_id}/withdraw", {ROLE_MANAGER}, self._withdraw_swap)
        # 机构（接收方角色）：对本机构涉及的调换单作出决定
        self._register("POST", "/swaps/{swap_id}/decisions",
                       {ROLE_RECIPIENT}, self._decide_swap)
        # 只读视图：安置、名额占用与有效预留、调换单结果
        self._register("GET", "/orgs",
                       {ROLE_OWNER, ROLE_MANAGER}, self._list_orgs)
        self._register("GET", "/orgs/{org_id}/capacity",
                       {ROLE_OWNER, ROLE_MANAGER, ROLE_RECIPIENT}, self._get_capacity)
        self._register("GET", "/placements",
                       {ROLE_OWNER, ROLE_MANAGER, ROLE_RECIPIENT}, self._list_placements)
        self._register("GET", "/placements/{case_id}",
                       {ROLE_OWNER, ROLE_MANAGER, ROLE_RECIPIENT}, self._get_placement)
        self._register("GET", "/swaps",
                       {ROLE_OWNER, ROLE_MANAGER, ROLE_RECIPIENT}, self._list_swaps)
        self._register("GET", "/swaps/{swap_id}",
                       {ROLE_OWNER, ROLE_MANAGER, ROLE_RECIPIENT}, self._get_swap)

        # ============================================================
        # 个案身份纠错：经理合并重复档案 / 按合并编号拆回 / 档案查询。
        # 合并档案的查询与写操作一律仅 manager 可用；旧编号在上面的
        # 安置、调换、服务登记接口中已由身份解析自动识别。
        # ============================================================
        self._register("POST", "/corrections/merges",
                       {ROLE_MANAGER}, self._create_merge)
        self._register("GET", "/corrections/merges",
                       {ROLE_MANAGER}, self._list_merges)
        self._register("GET", "/corrections/merges/{merge_id}",
                       {ROLE_MANAGER}, self._get_merge)
        self._register("POST", "/corrections/merges/{merge_id}/split",
                       {ROLE_MANAGER}, self._split_merge)
        self._register("GET", "/cases/{case_id}",
                       {ROLE_MANAGER}, self._get_case_archive)

        # ============================================================
        # 报销结算：经理（兼财务）登记服务/资助款、核准核减、开批、
        # 银行回执与退款登记；机构（recipient + X-Org-Id）提交并查看
        # 归属本机构的请款与付款/追缴明细。
        # ============================================================
        # 经理登记已完成服务（登记时核对当前安置机构）
        self._register("POST", "/services", {ROLE_MANAGER}, self._register_service)
        self._register("GET", "/services",
                       {ROLE_MANAGER, ROLE_RECIPIENT}, self._list_services)
        self._register("GET", "/services/{service_id}",
                       {ROLE_MANAGER, ROLE_RECIPIENT}, self._get_service)
        # 机构提交请款（每服务一次）
        self._register("POST", "/claims", {ROLE_RECIPIENT}, self._submit_claim)
        # 经理核准 / 核减
        self._register("POST", "/claims/{claim_id}/approve",
                       {ROLE_MANAGER}, self._approve_claim)
        self._register("POST", "/claims/{claim_id}/reduce",
                       {ROLE_MANAGER}, self._reduce_claim)
        # 请款查询：经理全量；机构仅本机构
        self._register("GET", "/claims",
                       {ROLE_MANAGER, ROLE_RECIPIENT}, self._list_claims)
        self._register("GET", "/claims/{claim_id}",
                       {ROLE_MANAGER, ROLE_RECIPIENT}, self._get_claim)
        # 资助款（财务视角）
        self._register("POST", "/funds", {ROLE_MANAGER}, self._register_fund)
        self._register("GET", "/funds", {ROLE_MANAGER}, self._list_funds)
        self._register("GET", "/funds/{fund_id}", {ROLE_MANAGER}, self._get_fund)
        # 付款批次
        self._register("POST", "/batches", {ROLE_MANAGER}, self._create_batch)
        self._register("GET", "/batches", {ROLE_MANAGER}, self._list_batches)
        self._register("GET", "/batches/{batch_id}", {ROLE_MANAGER}, self._get_batch)
        # 银行回执（HTTP 模拟银行）：按付款明细确认整笔已付/失败
        self._register("POST", "/payments/{payment_id}/receipts",
                       {ROLE_MANAGER}, self._confirm_receipt)
        # 兼容"银行回调"式入口：body 内带 payment_id
        self._register("POST", "/bank-receipts",
                       {ROLE_MANAGER}, self._bank_receipt)
        # 退款（追缴到账）登记：按原付款明细分次
        self._register("POST", "/payments/{payment_id}/refunds",
                       {ROLE_MANAGER}, self._register_refund)
        # 付款明细查询
        self._register("GET", "/payments",
                       {ROLE_MANAGER, ROLE_RECIPIENT}, self._list_payments)
        self._register("GET", "/payments/{payment_id}",
                       {ROLE_MANAGER, ROLE_RECIPIENT}, self._get_payment)
        # 财务总览
        self._register("GET", "/settlement/overview",
                       {ROLE_MANAGER}, self._settlement_overview)

    # --------------------------------------------------------- 工具
    @staticmethod
    def _require_org(ctx):
        if not ctx.org:
            raise ApiError(403, "org_required", "recipient calls need the X-Org-Id header")

    @staticmethod
    def _check_fragment_org(ctx, fragment_id):
        frag = ctx.service.get_fragment(fragment_id)
        pkg = ctx.service.get_package(frag.package_id)
        if pkg.org_id != ctx.org:
            raise Forbidden("wrong_org", "fragment belongs to another organisation")
        return frag, pkg

    # --------------------------------------------------------- 处理器
    @staticmethod
    def _create_field(ctx):
        field_id, content = ctx.require("field_id", "content")
        rec = ctx.service.create_field(field_id, content)
        return 201, {"field_id": rec.field_id}

    @staticmethod
    def _grant(ctx, field_id):
        (org_id,) = ctx.require("org_id")
        grant = ctx.service.grant(field_id, org_id)
        return 200, {"field_id": field_id, "org_id": org_id,
                     "epoch": grant.epoch, "active": grant.active}

    @staticmethod
    def _revoke(ctx, field_id, org_id):
        created = ctx.service.revoke(field_id, org_id)
        return 200, {
            "field_id": field_id,
            "org_id": org_id,
            "revoked": True,
            "responsibilities": [responsibility_payload(r) for r in created],
        }

    @staticmethod
    def _create_package(ctx):
        org_id, fragments = ctx.require("org_id", "fragments")
        pkg = ctx.service.create_package(org_id, created_by=ctx.actor,
                                         fragment_fields=fragments)
        return 201, ctx.service.package_payload(pkg)

    def _freeze(self, ctx, package_id):
        pkg = ctx.service.freeze_package(package_id)
        return 200, ctx.service.package_payload(pkg)

    @staticmethod
    def _get_package(ctx, package_id):
        pkg = ctx.service.get_package(package_id)
        if ctx.role == ROLE_RECIPIENT and pkg.org_id != ctx.org:
            raise Forbidden("wrong_org", "package belongs to another organisation")
        return 200, ctx.service.package_payload(pkg)

    def _download(self, ctx, package_id, fragment_id):
        self._require_org(ctx)
        pkg = ctx.service.get_package(package_id)
        if pkg.org_id != ctx.org:
            raise Forbidden("wrong_org", "package belongs to another organisation")
        return 200, ctx.service.download(package_id, fragment_id)

    def _confirm(self, ctx, fragment_id):
        self._require_org(ctx)
        delivery_id, version = ctx.require("delivery_id", "version")
        self._check_fragment_org(ctx, fragment_id)
        return 200, ctx.service.confirm(fragment_id, delivery_id, version)

    def _not_received(self, ctx, fragment_id):
        self._require_org(ctx)
        self._check_fragment_org(ctx, fragment_id)
        return 200, ctx.service.not_received(fragment_id)

    def _evidence(self, ctx, fragment_id):
        if ctx.role == ROLE_RECIPIENT:
            self._require_org(ctx)
            self._check_fragment_org(ctx, fragment_id)
        return 200, ctx.service.fragment_evidence(fragment_id)

    @staticmethod
    def _list_responsibilities(ctx):
        if ctx.role == ROLE_RECIPIENT:
            if not ctx.org:
                raise ApiError(403, "org_required", "recipient calls need the X-Org-Id header")
            org_id = ctx.org  # 接收方只能看本机构的责任
        else:
            org_id = ctx.query.get("org_id")
        rs = ctx.service.list_responsibilities(org_id=org_id,
                                               status=ctx.query.get("status"))
        return 200, {"responsibilities": [responsibility_payload(r) for r in rs]}

    def _ack_deletion(self, ctx, responsibility_id):
        self._require_org(ctx)
        r = ctx.service.ack_deletion(responsibility_id, ctx.org)
        return 200, responsibility_payload(r)

    # --------------------------------------------------------- 名额与安置
    @staticmethod
    def _set_capacity(ctx, org_id):
        (capacity,) = ctx.require("capacity")
        return 200, ctx.placement.set_capacity(org_id, capacity, actor=ctx.actor)

    @staticmethod
    def _list_orgs(ctx):
        return 200, {"orgs": ctx.placement.list_org_capacities()}

    def _get_capacity(self, ctx, org_id):
        if ctx.role == ROLE_RECIPIENT:
            self._require_org(ctx)
            if ctx.org != org_id:
                raise Forbidden("wrong_org",
                                "recipients may only view their own organisation")
        return 200, ctx.placement.get_org_capacity(org_id)

    @staticmethod
    def _create_placement(ctx):
        case_id, org_id = ctx.require("case_id", "org_id")
        return 201, ctx.placement.register_placement(case_id, org_id, actor=ctx.actor)

    def _list_placements(self, ctx):
        org_id = ctx.query.get("org_id")
        if ctx.role == ROLE_RECIPIENT:
            self._require_org(ctx)
            org_id = ctx.org  # 接收方只能看本机构的安置
        placements = ctx.placement.list_placements(
            org_id=org_id, case_id=ctx.query.get("case_id"))
        return 200, {"placements": placements}

    def _get_placement(self, ctx, case_id):
        payload = ctx.placement.get_placement(case_id)
        if ctx.role == ROLE_RECIPIENT:
            self._require_org(ctx)
            if payload["org_id"] != ctx.org:
                raise Forbidden("wrong_org",
                                "placement belongs to another organisation")
        return 200, payload

    @staticmethod
    def _transfer(ctx):
        case_id, to_org_id = ctx.require("case_id", "to_org_id")
        return 200, ctx.placement.transfer(case_id, to_org_id, actor=ctx.actor)

    @staticmethod
    def _end_service(ctx, case_id):
        return 200, ctx.placement.end_service(case_id, actor=ctx.actor)

    # --------------------------------------------------------- 调换单
    @staticmethod
    def _create_swap(ctx):
        swap_id, deadline, items = ctx.require("swap_id", "deadline", "items")
        return 201, ctx.placement.create_swap(swap_id, deadline, items,
                                              actor=ctx.actor)

    @staticmethod
    def _revise_swap(ctx, swap_id):
        version, deadline, items = ctx.require("version", "deadline", "items")
        return 200, ctx.placement.revise_swap(swap_id, version, deadline, items,
                                              actor=ctx.actor)

    @staticmethod
    def _withdraw_swap(ctx, swap_id):
        (version,) = ctx.require("version")
        return 200, ctx.placement.withdraw_swap(swap_id, version, actor=ctx.actor)

    def _decide_swap(self, ctx, swap_id):
        self._require_org(ctx)
        version, decision = ctx.require("version", "decision")
        return 200, ctx.placement.decide(swap_id, ctx.org, version, decision)

    def _list_swaps(self, ctx):
        status = ctx.query.get("status")
        if ctx.role == ROLE_RECIPIENT:
            self._require_org(ctx)
            return 200, {"swaps": ctx.placement.list_swaps_for_org(ctx.org,
                                                                   status=status)}
        return 200, {"swaps": ctx.placement.list_swaps(status=status)}

    def _get_swap(self, ctx, swap_id):
        if ctx.role == ROLE_RECIPIENT:
            self._require_org(ctx)
            return 200, ctx.placement.get_swap_for_org(swap_id, ctx.org)
        return 200, ctx.placement.get_swap(swap_id)

    # --------------------------------------------------------- 个案身份纠错
    @staticmethod
    def _create_merge(ctx):
        merge_id = ctx.require_any("merge_id", "correction_id", "merge_number")
        case_a = ctx.require_any("case_id_a", "master_a", "case_a",
                                 "current_master_a")
        case_b = ctx.require_any("case_id_b", "master_b", "case_b",
                                 "current_master_b")
        kept_master = ctx.require_any("kept_master", "keep_master",
                                      "kept_case_id", "kept")
        retained_org = ctx.pick("retained_org_id", "retained_org",
                                "retained_org_ids", "org_id", default=None)
        payload = ctx.correction.merge_cases(
            merge_id, case_a, case_b, kept_master,
            retained_org_id=retained_org, actor=ctx.actor)
        return 201, payload

    @staticmethod
    def _list_merges(ctx):
        return 200, {"merges": ctx.correction.list_merges()}

    @staticmethod
    def _get_merge(ctx, merge_id):
        return 200, ctx.correction.get_merge(merge_id)

    @staticmethod
    def _split_merge(ctx, merge_id):
        assignments = ctx.require_any("assignments", "service_assignments",
                                      "service_allocations")
        placements_spec = ctx.require_any("placements", "placement_specs",
                                          "split_placements")
        payload = ctx.correction.split_merge(
            merge_id, assignments, placements_spec, actor=ctx.actor)
        return 200, payload

    @staticmethod
    def _get_case_archive(ctx, case_id):
        return 200, ctx.correction.get_case_archive(case_id)

    # ============================================================
    # 报销结算
    # ============================================================
    # --------------------------------------------------------- 服务登记
    @staticmethod
    def _register_service(ctx):
        service_id, case_id, org_id = ctx.require("service_id", "case_id", "org_id")
        rec = ctx.settlement.register_service(
            service_id, case_id, org_id, actor=ctx.actor)
        return 201, rec

    def _list_services(self, ctx):
        if ctx.role == ROLE_RECIPIENT:
            self._require_org(ctx)
            org_id = ctx.org
        else:
            org_id = ctx.query.get("org_id")
        return 200, {"services": ctx.settlement.list_services(org_id=org_id)}

    def _get_service(self, ctx, service_id):
        payload = ctx.settlement.get_service(service_id)
        if ctx.role == ROLE_RECIPIENT:
            self._require_org(ctx)
            if payload["org_id"] != ctx.org:
                raise Forbidden("wrong_org",
                                "service belongs to another organisation")
        return 200, payload

    # --------------------------------------------------------- 请款
    def _submit_claim(self, ctx):
        self._require_org(ctx)
        claim_id = ctx.require_any("claim_id", "request_id")
        service_id = ctx.require_any("service_id")
        amount = ctx.require_any("amount", "requested_amount", "requested",
                                 "amount_cents")
        rec = ctx.settlement.submit_claim(
            claim_id, service_id, amount, org_id=ctx.org, actor=ctx.actor)
        return 201, rec

    @staticmethod
    def _approve_claim(ctx, claim_id):
        approved = ctx.pick("approved_amount", "approved", "amount",
                            "approved_cents", default=None)
        payload = ctx.settlement.approve_claim(claim_id, approved,
                                                actor=ctx.actor)
        return 200, payload

    @staticmethod
    def _reduce_claim(ctx, claim_id):
        target = ctx.require_any("approved_amount", "amount", "new_approved_amount",
                                 "target_amount", "approved_cents")
        payload = ctx.settlement.reduce_claim(claim_id, target, actor=ctx.actor)
        return 200, payload

    def _list_claims(self, ctx):
        if ctx.role == ROLE_RECIPIENT:
            self._require_org(ctx)
            org_id = ctx.org  # 机构只能看归属本机构的请款
        else:
            org_id = ctx.query.get("org_id")
        claims = ctx.settlement.list_claims(
            org_id=org_id, status=ctx.query.get("status"),
            service_id=ctx.query.get("service_id"))
        return 200, {"claims": claims}

    def _get_claim(self, ctx, claim_id):
        payload = ctx.settlement.get_claim(claim_id)
        if ctx.role == ROLE_RECIPIENT:
            self._require_org(ctx)
            if payload["org_id"] != ctx.org:
                raise Forbidden("wrong_org",
                                "claim belongs to another organisation")
        return 200, payload

    # --------------------------------------------------------- 资助款
    @staticmethod
    def _register_fund(ctx):
        fund_id = ctx.require_any("fund_id", "grant_id")
        cap = ctx.require_any("cap_amount", "cap", "amount", "cap_cents")
        allowed = ctx.require_any("allowed_orgs", "orgs", "allowed_org_ids")
        rec = ctx.settlement.register_fund(
            fund_id, cap, allowed, actor=ctx.actor)
        return 201, rec

    @staticmethod
    def _list_funds(ctx):
        return 200, {"funds": ctx.settlement.list_funds()}

    @staticmethod
    def _get_fund(ctx, fund_id):
        return 200, ctx.settlement.get_fund(fund_id)

    # --------------------------------------------------------- 批次
    @staticmethod
    def _create_batch(ctx):
        batch_id = ctx.require_any("batch_id")
        claim_ids = ctx.require_any("claim_ids", "claims")
        payload, replayed = ctx.settlement.create_batch(
            batch_id, claim_ids, actor=ctx.actor)
        payload["idempotent_replay"] = replayed
        return (200 if replayed else 201), payload

    @staticmethod
    def _list_batches(ctx):
        return 200, {"batches": ctx.settlement.list_batches()}

    @staticmethod
    def _get_batch(ctx, batch_id):
        return 200, ctx.settlement.get_batch(batch_id)

    # --------------------------------------------------------- 银行回执
    @staticmethod
    def _confirm_receipt(ctx, payment_id):
        serial = ctx.require_any("bank_serial", "serial", "transaction_id",
                                 "bank_ref", "receipt_serial")
        result = ctx.require_any("result", "outcome", "receipt_result")
        payload, replayed = ctx.settlement.confirm_receipt(
            payment_id, serial, result, actor=ctx.actor)
        payload["idempotent_replay"] = replayed
        return 200, payload

    def _bank_receipt(self, ctx):
        """银行回调式入口：``{bank_serial, payment_id, result}``。"""
        payment_id = ctx.require_any("payment_id", "detail_id")
        return self._confirm_receipt(ctx, payment_id)

    # --------------------------------------------------------- 退款
    @staticmethod
    def _register_refund(ctx, payment_id):
        serial = ctx.require_any("bank_serial", "serial", "transaction_id",
                                 "refund_serial")
        amount = ctx.require_any("amount", "refund_amount", "amount_cents")
        payload, replayed = ctx.settlement.register_refund(
            payment_id, serial, amount, actor=ctx.actor)
        payload["idempotent_replay"] = replayed
        return 200, payload

    # --------------------------------------------------------- 付款明细
    def _list_payments(self, ctx):
        if ctx.role == ROLE_RECIPIENT:
            self._require_org(ctx)
            org_id = ctx.org
        else:
            org_id = ctx.query.get("org_id")
        payments = ctx.settlement.list_payments(
            org_id=org_id, claim_id=ctx.query.get("claim_id"),
            fund_id=ctx.query.get("fund_id"))
        return 200, {"payments": payments}

    def _get_payment(self, ctx, payment_id):
        payload = ctx.settlement.get_payment(payment_id)
        if ctx.role == ROLE_RECIPIENT:
            self._require_org(ctx)
            if payload["org_id"] != ctx.org:
                raise Forbidden("wrong_org",
                                "payment detail belongs to another organisation")
        return 200, payload

    @staticmethod
    def _settlement_overview(ctx):
        return 200, ctx.settlement.overview()
