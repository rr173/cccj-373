"""领域层：资助款报销结算（请款 / 批次 / 银行回执 / 核减追缴）。

全部金额以**整数分**记账，不使用浮点。本模块与既有定向导出
（``case_export.domain``）、名额安置调换（``case_export.placement``）
解耦，只在"服务登记"时只读核对个案的当前安置机构。

规则速览
--------
* **服务登记**（经理）：服务编号全局唯一，登记 ``{service_id, case_id,
  org_id}`` 时必须核对 ``org_id`` 正是该个案的*当前*安置机构。服务记录
  一旦登记，服务机构即冻结：此后个案调走或结案，该服务仍由原机构请款。
* **请款**（机构，``X-Org-Id``）：``{claim_id, service_id, amount}``；
  每个服务最多一次请款，且只能为归属本机构的服务请款。经理在申请金额
  内核准（核准额 ≤ 申请额）；已核准额之后只允许下调（核减），最低 0。
* **资助款**（经理）：``{fund_id, cap_amount, allowed_orgs}``，金额上限
  与可使用机构名单。
* **付款批次**（经理）：``{batch_id, claim_ids}``。先按请款编号升序逐笔
  处理；每笔请款的待付额
  ``payable = max(0, approved - net_paid - pending_receipt)``，
  再按资助款编号升序用尽*适用*（名单含收款机构）余额；一笔请款可由多笔
  资助款分担，资金不足的余数留待后续批次。每条分摊生成带编号的付款明细，
  立即占用对应资助款余额。
* **银行回执**（经理，HTTP 模拟银行）：用全局唯一流水号确认某条付款明细
  整笔 ``paid`` / ``failed``。失败才释放待回执占款；成功把占款转为实付，
  并按成功回执的入账顺序分配单调序号。
* **核减与追缴**：核减不改任何在途占款——待回执款仍占原资助款，晚到的
  成功回执照实记账。当请款净实付（成功款 − 已确认退回）超过现核准额时，
  超额按成功回执入账顺序*从最近一笔向前*在各笔成功付款的净余额上分摊，
  得到各笔原付款"当前应退额"。退款按原付款明细分次登记，每次一个独立
  银行流水号，金额不得超过该明细当前应退额；退款入账多少，就给原资助款
  恢复多少可用余额。
* **幂等**：批次号、银行流水号全局唯一。同键重发且业务内容（规范化指纹）
  相同只记一次并返回成功；内容有变返回 409。
* **并发与持久化**：所有公共方法在同一把 RLock 内串行，任意并发交错都
  等价于某种完整先后顺序；每次变更原子写入
  ``<data_dir>/settlement_state.json``（临时文件 + os.replace），重启恢复。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass, field as dc_field
from datetime import datetime, timezone
from typing import Optional

from .domain import Conflict, DomainError, Forbidden, NotFound

# --- 请款状态 -----------------------------------------------------------------
CLAIM_SUBMITTED = "submitted"      # 已提交，待经理核准
CLAIM_APPROVED = "approved"        # 已核准（核准额可继续下调）

# --- 付款明细状态 -------------------------------------------------------------
PAY_PENDING = "pending"            # 已开批占款，待银行回执
PAY_PAID = "paid"                  # 银行确认成功（占款转实付）
PAY_FAILED = "failed"              # 银行确认失败（占款已释放）

# --- 银行回执结果 -------------------------------------------------------------
RESULT_PAID = "paid"
RESULT_FAILED = "failed"

_RESULT_ALIASES = {
    "paid": RESULT_PAID, "success": RESULT_PAID, "succeeded": RESULT_PAID,
    "ok": RESULT_PAID, "confirmed": RESULT_PAID, "done": RESULT_PAID,
    "failed": RESULT_FAILED, "fail": RESULT_FAILED, "failure": RESULT_FAILED,
    "error": RESULT_FAILED, "rejected": RESULT_FAILED,
}

# --- 流水号台账种类 -----------------------------------------------------------
SERIAL_RECEIPT = "payment_receipt"
SERIAL_REFUND = "refund"

SCHEMA = 1
STATE_FILE = "settlement_state.json"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _fingerprint(content: dict) -> str:
    raw = json.dumps(content, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _str_id(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DomainError("bad_id", f"{field} must be a non-empty string")
    return value.strip()


def _cents(value, field: str, *, positive: bool = False) -> int:
    """把金额规范化为整数分。只接受整数（或整数字符串），拒绝浮点。"""
    if isinstance(value, bool):
        raise DomainError("bad_amount", f"{field} must be an integer number of cents")
    if isinstance(value, int):
        amount = value
    elif isinstance(value, str) and value.strip().isdigit():
        amount = int(value.strip())
    else:
        raise DomainError("bad_amount",
                          f"{field} must be an integer number of cents (got {value!r})")
    if amount < 0:
        raise DomainError("bad_amount", f"{field} must be non-negative cents")
    if positive and amount == 0:
        raise DomainError("bad_amount", f"{field} must be a positive amount in cents")
    return amount


def _normalize_result(value) -> str:
    if not isinstance(value, str):
        raise DomainError("bad_receipt_result",
                          "receipt result must be 'paid' or 'failed'")
    normalized = _RESULT_ALIASES.get(value.strip().lower())
    if normalized is None:
        raise DomainError("bad_receipt_result",
                          f"receipt result {value!r} must be 'paid' or 'failed'")
    return normalized


@dataclass
class ServiceRecord:
    """一条已完成服务的登记；服务机构在登记时冻结。"""

    service_id: str
    case_id: str
    org_id: str
    registered_at: str
    registered_by: str = ""


@dataclass
class Reduction:
    """一次核减：核准额从 from_amount 下调到 to_amount。"""

    from_amount: int
    to_amount: int
    at: str
    by: str = ""


@dataclass
class Claim:
    """机构对某条服务的一次请款（每条服务至多一次）。"""

    claim_id: str
    service_id: str
    case_id: str
    org_id: str                 # 收款机构 = 登记时冻结的服务机构
    requested_amount: int        # 申请金额（分）
    approved_amount: int = 0    # 当前核准额（分），只允许下调
    status: str = CLAIM_SUBMITTED
    created_at: str = ""
    created_by: str = ""
    approved_at: Optional[str] = None
    approved_by: str = ""
    reductions: list = dc_field(default_factory=list)  # [Reduction]


@dataclass
class Fund:
    """一笔定向资助款：金额上限 + 可使用机构名单。"""

    fund_id: str
    cap_amount: int
    allowed_orgs: list
    created_at: str = ""
    created_by: str = ""


@dataclass
class RefundRecord:
    """一次实际到账的退款登记，绑定独立银行流水号。"""

    serial: str
    amount: int
    at: str
    by: str = ""


@dataclass
class PaymentDetail:
    """批次分摊产生的一条付款明细（对应一次对某机构、某资助款的付款）。"""

    payment_id: str
    batch_id: str
    seq: int                    # 批次内序号（从 1 起）
    order: int                  # 全局创建顺序（列表排序用）
    fund_id: str
    claim_id: str
    org_id: str
    amount: int                 # 明细金额（分），整笔回执
    status: str = PAY_PENDING
    created_at: str = ""
    receipt_serial: Optional[str] = None
    receipt_result: Optional[str] = None
    receipt_at: Optional[str] = None
    paid_seq: Optional[int] = None   # 成功回执入账顺序（从 1 起）
    refunds: list = dc_field(default_factory=list)  # [RefundRecord]


@dataclass
class Batch:
    """一个付款批次及其处理结果。"""

    batch_id: str
    request_claim_ids: list     # 请求中给出的顺序（规范化后）
    processed_claim_ids: list   # 实际处理顺序（请款编号升序）
    fingerprint: str            # 业务内容指纹（幂等判断）
    created_at: str
    created_by: str = ""
    detail_ids: list = dc_field(default_factory=list)


# --------------------------------------------------------------------------- #
# 序列化辅助
# --------------------------------------------------------------------------- #
def _service_to_dict(s: ServiceRecord) -> dict:
    return {"service_id": s.service_id, "case_id": s.case_id, "org_id": s.org_id,
            "registered_at": s.registered_at, "registered_by": s.registered_by}


def _service_from_dict(d: dict) -> ServiceRecord:
    return ServiceRecord(service_id=d["service_id"], case_id=d["case_id"],
                         org_id=d["org_id"], registered_at=d.get("registered_at", ""),
                         registered_by=d.get("registered_by", ""))


def _claim_to_dict(c: Claim) -> dict:
    return {
        "claim_id": c.claim_id, "service_id": c.service_id, "case_id": c.case_id,
        "org_id": c.org_id, "requested_amount": c.requested_amount,
        "approved_amount": c.approved_amount, "status": c.status,
        "created_at": c.created_at, "created_by": c.created_by,
        "approved_at": c.approved_at, "approved_by": c.approved_by,
        "reductions": [{"from_amount": r.from_amount, "to_amount": r.to_amount,
                        "at": r.at, "by": r.by} for r in c.reductions],
    }


def _claim_from_dict(d: dict) -> Claim:
    return Claim(
        claim_id=d["claim_id"], service_id=d["service_id"], case_id=d["case_id"],
        org_id=d["org_id"], requested_amount=int(d["requested_amount"]),
        approved_amount=int(d.get("approved_amount", 0)),
        status=d.get("status", CLAIM_SUBMITTED),
        created_at=d.get("created_at", ""), created_by=d.get("created_by", ""),
        approved_at=d.get("approved_at"), approved_by=d.get("approved_by", ""),
        reductions=[Reduction(from_amount=int(r["from_amount"]),
                              to_amount=int(r["to_amount"]),
                              at=r.get("at", ""), by=r.get("by", ""))
                     for r in d.get("reductions", [])],
    )


def _fund_to_dict(f: Fund) -> dict:
    return {"fund_id": f.fund_id, "cap_amount": f.cap_amount,
            "allowed_orgs": list(f.allowed_orgs), "created_at": f.created_at,
            "created_by": f.created_by}


def _fund_from_dict(d: dict) -> Fund:
    return Fund(fund_id=d["fund_id"], cap_amount=int(d["cap_amount"]),
                allowed_orgs=list(d.get("allowed_orgs", [])),
                created_at=d.get("created_at", ""), created_by=d.get("created_by", ""))


def _payment_to_dict(p: PaymentDetail) -> dict:
    return {
        "payment_id": p.payment_id, "batch_id": p.batch_id, "seq": p.seq,
        "order": p.order, "fund_id": p.fund_id, "claim_id": p.claim_id,
        "org_id": p.org_id, "amount": p.amount, "status": p.status,
        "created_at": p.created_at, "receipt_serial": p.receipt_serial,
        "receipt_result": p.receipt_result, "receipt_at": p.receipt_at,
        "paid_seq": p.paid_seq,
        "refunds": [{"serial": r.serial, "amount": r.amount, "at": r.at, "by": r.by}
                    for r in p.refunds],
    }


def _payment_from_dict(d: dict) -> PaymentDetail:
    return PaymentDetail(
        payment_id=d["payment_id"], batch_id=d["batch_id"], seq=int(d["seq"]),
        order=int(d.get("order", 0)), fund_id=d["fund_id"], claim_id=d["claim_id"],
        org_id=d["org_id"], amount=int(d["amount"]), status=d.get("status", PAY_PENDING),
        created_at=d.get("created_at", ""), receipt_serial=d.get("receipt_serial"),
        receipt_result=d.get("receipt_result"), receipt_at=d.get("receipt_at"),
        paid_seq=d.get("paid_seq"),
        refunds=[RefundRecord(serial=r["serial"], amount=int(r["amount"]),
                              at=r.get("at", ""), by=r.get("by", ""))
                 for r in d.get("refunds", [])],
    )


def _batch_to_dict(b: Batch) -> dict:
    return {"batch_id": b.batch_id, "request_claim_ids": list(b.request_claim_ids),
            "processed_claim_ids": list(b.processed_claim_ids),
            "fingerprint": b.fingerprint, "created_at": b.created_at,
            "created_by": b.created_by, "detail_ids": list(b.detail_ids)}


def _batch_from_dict(d: dict) -> Batch:
    return Batch(batch_id=d["batch_id"],
                 request_claim_ids=list(d.get("request_claim_ids", [])),
                 processed_claim_ids=list(d.get("processed_claim_ids", [])),
                 fingerprint=d["fingerprint"], created_at=d.get("created_at", ""),
                 created_by=d.get("created_by", ""), detail_ids=list(d.get("detail_ids", [])))


class SettlementService:
    """报销结算的全部业务规则。

    线程安全：所有公共方法都在同一把 RLock 内串行；派生余额每次实时计算，
    因此"退款入账"与"资助款余额恢复"在同一临界区内同时生效、同时可查。
    """

    def __init__(self, placement=None, data_dir: str = None, now_fn=None,
                 lock: threading.RLock = None):
        # 可注入与安置/纠错共用的领域锁，保证跨服务的纠错并发线性化。
        self._lock = lock or threading.RLock()
        self._now_fn = now_fn or _utcnow
        self._placement = placement  # 只读使用 placements / get_placement
        # 身份解析器（由 Api 接线）；服务记录始终保留登记时使用的原始个案号，
        # 这里仅在需要按档案聚合时使用，登记核对走 placement 的解析。
        self.identity = None

        self.services: dict[str, ServiceRecord] = {}
        self.claims: dict[str, Claim] = {}
        self.funds: dict[str, Fund] = {}
        self.batches: dict[str, Batch] = {}
        self.payments: dict[str, PaymentDetail] = {}
        # bank_serial -> 台账记录（付款回执与退款共用全局唯一流水号空间）
        self.serials: dict[str, dict] = {}
        self._detail_counter = 0     # 付款明细全局创建序号
        self._receipt_counter = 0    # 成功回执入账序号

        self._path: Optional[str] = None
        if data_dir:
            os.makedirs(data_dir, exist_ok=True)
            self._path = os.path.join(data_dir, STATE_FILE)
            self._load()

    # ------------------------------------------------------------------ 时间
    def _now(self) -> datetime:
        moment = self._now_fn()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)

    # -------------------------------------------------------------- 持久化
    def _snapshot(self) -> dict:
        return {
            "schema": SCHEMA,
            "saved_at": _iso(self._now()),
            "detail_counter": self._detail_counter,
            "receipt_counter": self._receipt_counter,
            "services": {sid: _service_to_dict(s) for sid, s in self.services.items()},
            "claims": {cid: _claim_to_dict(c) for cid, c in self.claims.items()},
            "funds": {fid: _fund_to_dict(f) for fid, f in self.funds.items()},
            "batches": {bid: _batch_to_dict(b) for bid, b in self.batches.items()},
            "payments": {pid: _payment_to_dict(p) for pid, p in self.payments.items()},
            "serials": {serial: dict(rec) for serial, rec in self.serials.items()},
        }

    def _save(self):
        """原子写快照：临时文件 + fsync + os.replace。调用时须持锁。"""
        if not self._path:
            return
        payload = json.dumps(self._snapshot(), ensure_ascii=False,
                             indent=1, sort_keys=True)
        tmp_path = self._path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, self._path)
        try:
            dir_fd = os.open(os.path.dirname(self._path) or ".", os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass

    def _load(self):
        if not self._path or not os.path.exists(self._path):
            return
        with open(self._path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("schema") != SCHEMA:
            raise DomainError("bad_snapshot", "unsupported settlement snapshot schema")
        self._detail_counter = int(data.get("detail_counter", 0))
        self._receipt_counter = int(data.get("receipt_counter", 0))
        for sid, rec in data.get("services", {}).items():
            self.services[sid] = _service_from_dict(rec)
        for cid, rec in data.get("claims", {}).items():
            self.claims[cid] = _claim_from_dict(rec)
        for fid, rec in data.get("funds", {}).items():
            self.funds[fid] = _fund_from_dict(rec)
        for bid, rec in data.get("batches", {}).items():
            self.batches[bid] = _batch_from_dict(rec)
        for pid, rec in data.get("payments", {}).items():
            self.payments[pid] = _payment_from_dict(rec)
        for serial, rec in data.get("serials", {}).items():
            self.serials[serial] = dict(rec)

    # ------------------------------------------------------------ 派生金额
    def _payments_of_claim(self, claim_id: str) -> list:
        return [p for p in self.payments.values() if p.claim_id == claim_id]

    @staticmethod
    def _refunded(p: PaymentDetail) -> int:
        return sum(r.amount for r in p.refunds)

    def _claim_totals(self, claim: Claim) -> dict:
        """请款的四个关键金额（分）。"""
        pending = 0
        net_paid = 0
        for p in self._payments_of_claim(claim.claim_id):
            if p.status == PAY_PENDING:
                pending += p.amount
            elif p.status == PAY_PAID:
                net_paid += p.amount - self._refunded(p)
        payable = max(0, claim.approved_amount - net_paid - pending)
        recoverable = max(0, net_paid - claim.approved_amount)
        return {"pending_amount": pending, "net_paid": net_paid,
                "payable_amount": payable, "recoverable_amount": recoverable}

    def _recovery(self, claim: Claim):
        """超额追缴的向后分摊（调用时持锁）。

        返回 ``(excess, due_map, schedule)``：
        * excess = max(0, 净实付 - 现核准额)，即请款当前待追回总额；
        * due_map[payment_id] = 该笔成功付款*当前尚应退回*的金额；
        * schedule 按成功回执入账顺序（旧→新）排列。
        分摊从最近一笔成功回执向前，在各笔付款的净余额
        （付款额 - 已确认退款）上切分。
        """
        paid = [p for p in self._payments_of_claim(claim.claim_id)
                if p.status == PAY_PAID]
        paid.sort(key=lambda p: (p.paid_seq if p.paid_seq is not None else 0,
                                 p.order))
        net_paid = sum(p.amount - self._refunded(p) for p in paid)
        excess = max(0, net_paid - claim.approved_amount)
        due_map: dict[str, int] = {p.payment_id: 0 for p in paid}
        remaining = excess
        for p in reversed(paid):  # 最近入账的一笔先承担
            capacity = p.amount - self._refunded(p)
            share = min(remaining, capacity)
            due_map[p.payment_id] = share
            remaining -= share
        schedule = []
        for p in paid:
            refunded = self._refunded(p)
            schedule.append({
                "payment_id": p.payment_id,
                "batch_id": p.batch_id,
                "fund_id": p.fund_id,
                "org_id": p.org_id,
                "bank_serial": p.receipt_serial,
                "receipt_at": p.receipt_at,
                "booking_seq": p.paid_seq,
                "payment_amount": p.amount,
                "refunded_amount": refunded,
                "net_paid": p.amount - refunded,
                "current_due_refund": due_map[p.payment_id],
            })
        return excess, due_map, schedule

    def _fund_totals(self, fund: Fund) -> dict:
        """资助款余额派生（调用时持锁）。

        可用余额 = 上限 - 待回执/已付明细占用 + 已确认退款恢复。
        失败明细不占用（其占款已释放）。
        """
        occupied = 0
        pending_total = 0
        paid_gross = 0
        refunded_total = 0
        for p in self.payments.values():
            if p.fund_id != fund.fund_id:
                continue
            if p.status in (PAY_PENDING, PAY_PAID):
                occupied += p.amount
            if p.status == PAY_PENDING:
                pending_total += p.amount
            elif p.status == PAY_PAID:
                paid_gross += p.amount
            refunded_total += self._refunded(p)
        return {
            "cap_amount": fund.cap_amount,
            "occupied_amount": occupied,
            "pending_amount": pending_total,
            "paid_amount": paid_gross,
            "refunded_amount": refunded_total,
            "available_amount": fund.cap_amount - occupied + refunded_total,
        }

    def _fund(self, fund_id: str) -> Fund:
        try:
            return self.funds[fund_id]
        except KeyError:
            raise NotFound("unknown_fund", f"no fund {fund_id!r}")

    def _claim(self, claim_id: str) -> Claim:
        try:
            return self.claims[claim_id]
        except KeyError:
            raise NotFound("unknown_claim", f"no claim {claim_id!r}")

    def _payment(self, payment_id: str) -> PaymentDetail:
        try:
            return self.payments[payment_id]
        except KeyError:
            raise NotFound("unknown_payment", f"no payment detail {payment_id!r}")

    def _service(self, service_id: str) -> ServiceRecord:
        try:
            return self.services[service_id]
        except KeyError:
            raise NotFound("unknown_service", f"no service {service_id!r}")

    # ============================================================== 服务登记
    def register_service(self, service_id: str, case_id: str, org_id: str,
                         actor: str = "") -> dict:
        """经理登记一条已完成服务；核对机构确为个案当前安置机构。"""
        with self._lock:
            sid = _str_id(service_id, "service_id")
            cid = _str_id(case_id, "case_id")
            oid = _str_id(org_id, "org_id")
            if sid in self.services:
                raise Conflict("service_exists",
                               f"service {sid!r} already registered")
            if self._placement is None:
                raise DomainError("placement_unavailable",
                                 "settlement service has no placement source")
            try:
                current = self._placement.get_placement(cid)
            except NotFound:
                raise Conflict("placement_mismatch",
                               f"case {cid!r} has no current placement; "
                               f"cannot register service at {oid!r}")
            if current.get("org_id") != oid:
                raise Conflict(
                    "placement_mismatch",
                    f"case {cid!r} is currently placed at "
                    f"{current.get('org_id')!r}, not {oid!r}; "
                    "the service org must be the current placement org at registration")
            rec = ServiceRecord(service_id=sid, case_id=cid, org_id=oid,
                                registered_at=_iso(self._now()),
                                registered_by=actor or "")
            self.services[sid] = rec
            self._save()
            return self.service_payload(rec)

    # ================================================================ 请款
    def submit_claim(self, claim_id: str, service_id: str, amount,
                     org_id: str, actor: str = "") -> dict:
        """机构为归属本机构的服务提交一次请款（每服务限一次）。"""
        with self._lock:
            clid = _str_id(claim_id, "claim_id")
            sid = _str_id(service_id, "service_id")
            oid = _str_id(org_id, "org_id")
            requested = _cents(amount, "amount", positive=True)
            service = self._service(sid)
            if service.org_id != oid:
                raise Forbidden(
                    "wrong_org",
                    f"service {sid!r} belongs to org {service.org_id!r}, "
                    f"not {oid!r}; an organisation may only claim its own services")
            if clid in self.claims:
                raise Conflict("claim_exists", f"claim {clid!r} already exists")
            for existing in self.claims.values():
                if existing.service_id == sid:
                    raise Conflict(
                        "service_already_claimed",
                        f"service {sid!r} already has claim "
                        f"{existing.claim_id!r}; each service may be claimed once")
            claim = Claim(claim_id=clid, service_id=sid, case_id=service.case_id,
                          org_id=service.org_id, requested_amount=requested,
                          created_at=_iso(self._now()), created_by=actor or "")
            self.claims[clid] = claim
            self._save()
            return self.claim_payload(claim)

    def approve_claim(self, claim_id: str, approved_amount=None,
                      actor: str = "") -> dict:
        """经理在申请金额内核准；不传核准额则按申请额全额核准。"""
        with self._lock:
            clid = _str_id(claim_id, "claim_id")
            claim = self._claim(clid)
            if claim.status == CLAIM_APPROVED:
                raise Conflict("claim_already_approved",
                               f"claim {clid!r} is already approved; "
                               "use the reduction endpoint to lower the approved amount")
            if approved_amount is None:
                approved = claim.requested_amount
            else:
                approved = _cents(approved_amount, "approved_amount")
                if approved > claim.requested_amount:
                    raise DomainError(
                        "approved_exceeds_requested",
                        f"approved amount {approved} exceeds requested "
                        f"{claim.requested_amount} cents")
            now = _iso(self._now())
            claim.status = CLAIM_APPROVED
            claim.approved_amount = approved
            claim.approved_at = now
            claim.approved_by = actor or ""
            self._save()
            return self.claim_payload(claim)

    def reduce_claim(self, claim_id: str, approved_amount, actor: str = "") -> dict:
        """核减：把已核准额下调到新总额（只允许下调，最低 0）。

        不改动任何在途付款：待回执明细仍占原资助款；追缴额由派生分摊实时算出。
        """
        with self._lock:
            clid = _str_id(claim_id, "claim_id")
            claim = self._claim(clid)
            if claim.status != CLAIM_APPROVED:
                raise Conflict("claim_not_approved",
                               f"claim {clid!r} is {claim.status}; "
                               "only an approved claim can be reduced")
            target = _cents(approved_amount, "approved_amount")
            if target > claim.approved_amount:
                raise Conflict(
                    "approved_amount_increase",
                    f"approved amount may only be lowered: current "
                    f"{claim.approved_amount}, requested {target}")
            if target == claim.approved_amount:
                return self.claim_payload(claim)
            now = _iso(self._now())
            claim.reductions.append(Reduction(from_amount=claim.approved_amount,
                                               to_amount=target, at=now,
                                               by=actor or ""))
            claim.approved_amount = target
            self._save()
            return self.claim_payload(claim)

    # ================================================================ 资助款
    def register_fund(self, fund_id: str, cap_amount, allowed_orgs,
                      actor: str = "") -> dict:
        """经理登记一笔资助款：编号、金额上限（分）、可使用机构名单。"""
        with self._lock:
            fid = _str_id(fund_id, "fund_id")
            cap = _cents(cap_amount, "cap_amount")
            if not isinstance(allowed_orgs, list) or not allowed_orgs:
                raise DomainError("bad_allowed_orgs",
                                  "allowed_orgs must be a non-empty list of org ids")
            orgs, seen = [], set()
            for idx, raw in enumerate(allowed_orgs):
                oid = _str_id(raw, f"allowed_orgs[{idx}]")
                if oid not in seen:
                    seen.add(oid)
                    orgs.append(oid)
            if fid in self.funds:
                raise Conflict("fund_exists", f"fund {fid!r} already registered")
            fund = Fund(fund_id=fid, cap_amount=cap, allowed_orgs=orgs,
                        created_at=_iso(self._now()), created_by=actor or "")
            self.funds[fid] = fund
            self._save()
            return self.fund_payload(fund)

    # ============================================================== 付款批次
    def create_batch(self, batch_id: str, claim_ids, actor: str = ""):
        """开批次并按规则分摊，立即返回带编号的付款明细。

        返回 ``(payload, replayed)``：同批次号 + 相同业务内容重放时
        ``replayed=True`` 且不产生任何新明细。
        """
        with self._lock:
            bid = _str_id(batch_id, "batch_id")
            if not isinstance(claim_ids, list) or not claim_ids:
                raise DomainError("bad_batch",
                                  "claim_ids must be a non-empty list of claim ids")
            ids, seen = [], set()
            for idx, raw in enumerate(claim_ids):
                cid = _str_id(raw, f"claim_ids[{idx}]")
                if cid in seen:
                    raise DomainError("duplicate_claim_in_batch",
                                      f"claim {cid!r} appears more than once in batch")
                seen.add(cid)
                ids.append(cid)
            canonical = sorted(ids)  # 处理顺序：请款编号升序
            fingerprint = _fingerprint({"claim_ids": canonical})

            existing = self.batches.get(bid)
            if existing is not None:
                if existing.fingerprint != fingerprint:
                    raise Conflict(
                        "idempotency_conflict",
                        f"batch {bid!r} was already created with different "
                        "business content; same batch id may only replay identical content")
                return self.batch_payload(existing), True

            # 开批前完整校验：所有请款都存在且已核准（失败则不产生任何副作用）
            for cid in canonical:
                claim = self.claims.get(cid)
                if claim is None:
                    raise NotFound("unknown_claim", f"no claim {cid!r}")
                if claim.status != CLAIM_APPROVED:
                    raise Conflict("claim_not_approved",
                                   f"claim {cid!r} is {claim.status}; "
                                   "only approved claims can be batched")

            now = _iso(self._now())
            batch = Batch(batch_id=bid, request_claim_ids=ids,
                          processed_claim_ids=canonical, fingerprint=fingerprint,
                          created_at=now, created_by=actor or "")
            self.batches[bid] = batch  # 先占位；后续分摊在同一临界区内完成

            seq_in_batch = 0
            for cid in canonical:
                claim = self.claims[cid]
                totals = self._claim_totals(claim)
                payable = totals["payable_amount"]
                if payable <= 0:
                    continue
                applicable = [f for f in self.funds.values()
                              if claim.org_id in f.allowed_orgs]
                applicable.sort(key=lambda f: f.fund_id)  # 资助款编号升序
                remaining = payable
                for fund in applicable:
                    if remaining <= 0:
                        break
                    available = self._fund_totals(fund)["available_amount"]
                    if available <= 0:
                        continue
                    alloc = min(remaining, available)
                    if alloc <= 0:
                        continue
                    seq_in_batch += 1
                    self._detail_counter += 1
                    pid = f"{bid}-D{seq_in_batch:03d}"
                    detail = PaymentDetail(
                        payment_id=pid, batch_id=bid, seq=seq_in_batch,
                        order=self._detail_counter, fund_id=fund.fund_id,
                        claim_id=cid, org_id=claim.org_id, amount=alloc,
                        status=PAY_PENDING, created_at=now)
                    self.payments[pid] = detail
                    batch.detail_ids.append(pid)
                    remaining -= alloc
                # remaining > 0：适用资金余额不足，余数自然留待后续批次
            self._save()
            return self.batch_payload(batch), False

    # ============================================================== 银行回执
    def confirm_receipt(self, payment_id: str, bank_serial: str, result,
                        actor: str = ""):
        """用全局唯一流水号确认某条付款明细整笔已付/失败。

        返回 ``(payload, replayed)``。同流水号 + 相同内容重放只记一次。
        """
        with self._lock:
            pid = _str_id(payment_id, "payment_id")
            serial = _str_id(bank_serial, "bank_serial")
            outcome = _normalize_result(result)
            payment = self._payment(pid)
            fingerprint = _fingerprint(
                {"kind": SERIAL_RECEIPT, "payment_id": pid, "result": outcome})

            ledger = self.serials.get(serial)
            if ledger is not None:
                if ledger.get("fingerprint") != fingerprint:
                    raise Conflict(
                        "serial_conflict",
                        f"bank serial {serial!r} was already used with different "
                        "content; a serial may only replay identical content")
                return self.payment_payload(payment), True

            if payment.status != PAY_PENDING:
                raise Conflict(
                    "payment_already_receipted",
                    f"payment {pid!r} already has receipt status {payment.status!r}; "
                    "each detail is confirmed exactly once")

            now = _iso(self._now())
            payment.receipt_serial = serial
            payment.receipt_result = outcome
            payment.receipt_at = now
            if outcome == RESULT_PAID:
                payment.status = PAY_PAID
                self._receipt_counter += 1
                payment.paid_seq = self._receipt_counter  # 成功入账顺序
            else:
                payment.status = PAY_FAILED  # 派生余额自动释放该占款
            self.serials[serial] = {
                "fingerprint": fingerprint, "kind": SERIAL_RECEIPT,
                "payment_id": pid, "result": outcome, "at": now, "by": actor or "",
            }
            self._save()
            return self.payment_payload(payment), False

    # ================================================================ 退款
    def register_refund(self, payment_id: str, bank_serial: str, amount,
                         actor: str = ""):
        """登记一笔实际到账的退款（独立流水号，分次、限额）。

        退款额不得超过该明细当前应退额；入账后原资助款余额立即恢复。
        返回 ``(payload, replayed)``。
        """
        with self._lock:
            pid = _str_id(payment_id, "payment_id")
            serial = _str_id(bank_serial, "bank_serial")
            refund_amount = _cents(amount, "amount", positive=True)
            payment = self._payment(pid)
            fingerprint = _fingerprint(
                {"kind": SERIAL_REFUND, "payment_id": pid, "amount": refund_amount})

            ledger = self.serials.get(serial)
            if ledger is not None:
                if ledger.get("fingerprint") != fingerprint:
                    raise Conflict(
                        "serial_conflict",
                        f"bank serial {serial!r} was already used with different "
                        "content; a serial may only replay identical content")
                return self.payment_payload(payment), True

            if payment.status != PAY_PAID:
                raise Conflict(
                    "payment_not_paid",
                    f"payment {pid!r} is {payment.status}; refunds can only be "
                    "registered against a successfully paid detail")

            claim = self._claim(payment.claim_id)
            _, due_map, _ = self._recovery(claim)
            due = due_map.get(pid, 0)
            if refund_amount > due:
                raise Conflict(
                    "refund_exceeds_due",
                    f"refund {refund_amount} cents exceeds the current due refund "
                    f"{due} cents of payment {pid!r}")

            now = _iso(self._now())
            payment.refunds.append(RefundRecord(serial=serial, amount=refund_amount,
                                                at=now, by=actor or ""))
            self.serials[serial] = {
                "fingerprint": fingerprint, "kind": SERIAL_REFUND,
                "payment_id": pid, "amount": refund_amount, "at": now,
                "by": actor or "",
            }
            self._save()  # 退款与余额恢复在同一快照内同时落盘
            return self.payment_payload(payment), False

    # ---------------------------------------------------------------- 视图
    def service_payload(self, s: ServiceRecord) -> dict:
        return {"service_id": s.service_id, "case_id": s.case_id,
                "org_id": s.org_id, "registered_at": s.registered_at,
                "registered_by": s.registered_by}

    def payment_payload(self, p: PaymentDetail, due_map: dict = None) -> dict:
        refunded = self._refunded(p)
        if due_map is None:
            claim = self.claims.get(p.claim_id)
            if claim is not None and p.status == PAY_PAID:
                _, due_map, _ = self._recovery(claim)
            else:
                due_map = {}
        due = due_map.get(p.payment_id, 0) if p.status == PAY_PAID else 0
        fund = self.funds.get(p.fund_id)
        fund_available = self._fund_totals(fund)["available_amount"] if fund else None
        return {
            "payment_id": p.payment_id,
            "batch_id": p.batch_id,
            "seq": p.seq,
            "fund_id": p.fund_id,
            "claim_id": p.claim_id,
            "org_id": p.org_id,
            "amount": p.amount,
            "status": p.status,
            "created_at": p.created_at,
            "receipt_serial": p.receipt_serial,
            "receipt_result": p.receipt_result,
            "receipt_at": p.receipt_at,
            "booking_seq": p.paid_seq,
            "refunded_amount": refunded,
            "current_due_refund": due,
            "due_refund": due,  # 别名
            "fund_available": fund_available,
            "refunds": [{"bank_serial": r.serial, "amount": r.amount,
                         "at": r.at, "registered_by": r.by}
                        for r in p.refunds],
        }

    def claim_payload(self, c: Claim) -> dict:
        totals = self._claim_totals(c)
        excess, due_map, schedule = self._recovery(c)
        details = sorted(self._payments_of_claim(c.claim_id),
                         key=lambda p: p.order)
        payments = [self.payment_payload(p, due_map=due_map) for p in details]
        return {
            "claim_id": c.claim_id,
            "service_id": c.service_id,
            "case_id": c.case_id,
            "org_id": c.org_id,
            "requested_amount": c.requested_amount,
            "approved_amount": c.approved_amount,
            "status": c.status,
            "created_at": c.created_at,
            "created_by": c.created_by,
            "approved_at": c.approved_at,
            "approved_by": c.approved_by,
            "reductions": [{"from_amount": r.from_amount, "to_amount": r.to_amount,
                            "at": r.at, "by": r.by} for r in c.reductions],
            # 财务四量（整数分）
            "pending_amount": totals["pending_amount"],
            "pending_receipt_amount": totals["pending_amount"],  # 别名
            "net_paid": totals["net_paid"],
            "payable_amount": totals["payable_amount"],
            "recoverable_amount": totals["recoverable_amount"],
            "recovery_amount": excess,  # 与 recoverable 同源（= 分摊合计）
            "payment_count": len(payments),
            "payments": payments,
            "recovery_schedule": schedule,
        }

    def fund_payload(self, f: Fund, with_payments: bool = False) -> dict:
        totals = self._fund_totals(f)
        payload = {
            "fund_id": f.fund_id,
            "cap_amount": f.cap_amount,
            "cap": f.cap_amount,  # 别名
            "allowed_orgs": list(f.allowed_orgs),
            "created_at": f.created_at,
            "created_by": f.created_by,
            **totals,
            "available": totals["available_amount"],  # 别名
        }
        if with_payments:
            pays = [self.payment_payload(p) for p in self.payments.values()
                    if p.fund_id == f.fund_id]
            pays.sort(key=lambda d: self.payments[d["payment_id"]].order)
            payload["payments"] = pays
        return payload

    def batch_payload(self, b: Batch) -> dict:
        details = [self.payment_payload(self.payments[pid]) for pid in b.detail_ids]
        return {
            "batch_id": b.batch_id,
            "created_at": b.created_at,
            "created_by": b.created_by,
            "request_claim_ids": list(b.request_claim_ids),
            "claim_ids": list(b.processed_claim_ids),
            "detail_ids": list(b.detail_ids),
            "details": details,
            "detail_count": len(details),
            "total_amount": sum(d["amount"] for d in details),
        }

    def get_service(self, service_id: str) -> dict:
        with self._lock:
            return self.service_payload(self._service(_str_id(service_id, "service_id")))

    def list_services(self, org_id: str = None) -> list:
        with self._lock:
            out = [self.service_payload(s) for s in self.services.values()
                   if org_id is None or s.org_id == org_id]
            return sorted(out, key=lambda s: s["service_id"])

    def get_claim(self, claim_id: str) -> dict:
        with self._lock:
            return self.claim_payload(self._claim(_str_id(claim_id, "claim_id")))

    def list_claims(self, org_id: str = None, status: str = None,
                    service_id: str = None) -> list:
        with self._lock:
            out = []
            for c in self.claims.values():
                if org_id is not None and c.org_id != org_id:
                    continue
                if status is not None and c.status != status:
                    continue
                if service_id is not None and c.service_id != service_id:
                    continue
                out.append(self.claim_payload(c))
            return sorted(out, key=lambda c: c["claim_id"])

    def get_fund(self, fund_id: str) -> dict:
        with self._lock:
            return self.fund_payload(self._fund(_str_id(fund_id, "fund_id")),
                                    with_payments=True)

    def list_funds(self) -> list:
        with self._lock:
            return [self.fund_payload(f) for f in
                    sorted(self.funds.values(), key=lambda f: f.fund_id)]

    def get_batch(self, batch_id: str) -> dict:
        with self._lock:
            bid = _str_id(batch_id, "batch_id")
            try:
                return self.batch_payload(self.batches[bid])
            except KeyError:
                raise NotFound("unknown_batch", f"no batch {bid!r}")

    def list_batches(self) -> list:
        with self._lock:
            return [self.batch_payload(b) for b in
                    sorted(self.batches.values(), key=lambda b: b.batch_id)]

    def get_payment(self, payment_id: str) -> dict:
        with self._lock:
            return self.payment_payload(self._payment(_str_id(payment_id, "payment_id")))

    def list_payments(self, org_id: str = None, claim_id: str = None,
                      fund_id: str = None) -> list:
        with self._lock:
            out = []
            for p in self.payments.values():
                if org_id is not None and p.org_id != org_id:
                    continue
                if claim_id is not None and p.claim_id != claim_id:
                    continue
                if fund_id is not None and p.fund_id != fund_id:
                    continue
                out.append(self.payment_payload(p))
            out.sort(key=lambda d: self.payments[d["payment_id"]].order)
            return out

    def overview(self) -> dict:
        """财务总览：资金余额、请款四量、批次一览。"""
        with self._lock:
            return {
                "funds": [self.fund_payload(f) for f in
                          sorted(self.funds.values(), key=lambda f: f.fund_id)],
                "claims": [self.claim_payload(c) for c in
                           sorted(self.claims.values(), key=lambda c: c.claim_id)],
                "batches": [self.batch_payload(b) for b in
                            sorted(self.batches.values(), key=lambda b: b.batch_id)],
                "counts": {
                    "services": len(self.services),
                    "claims": len(self.claims),
                    "funds": len(self.funds),
                    "batches": len(self.batches),
                    "payment_details": len(self.payments),
                    "bank_serials": len(self.serials),
                },
            }
