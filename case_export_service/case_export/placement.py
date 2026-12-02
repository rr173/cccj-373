"""领域层：跨机构个案调换与名额协调。

本模块只处理个案编号、安置关系与机构名额；交接包仍走
``case_export.domain`` 的既有接口，两边互不影响。

规则速览
--------
* 个案经理为每家机构设置名额上限；登记个案的当前安置（一个个案最多一处）、
  办理普通转介或结束服务。
* 调换单由经理给出唯一编号、未来的截止时刻与若干条 (个案, 当前机构, 目标机构)。
  提交/修订时逐条核对当前安置；同一个案在单内只出现一次，且同一时间只能
  参与一张待批单；待批期间原安置继续占额。
* 名额预留：对每家机构只预留本单净增名额 max(0, 转入-转出)，同单转出与
  转入相抵；预期净转出的名额在实际交割以前不供其他调换单或普通转介使用。
  设置容量、普通安置/转介与其他调换单都要把现有占用与有效预留算进去。
* 审批：转入/转出涉及的每家机构对同一版调换单各决定一次。最后一份同意
  到达时，安置、容量占用与调换结果在同一把锁内一起生效；任一机构拒绝、
  经理撤回或到达截止时刻，立即解除本单预留与个案占用，原安置照常。
* 待批期间的紧急普通转介/结束服务：按"解除本单预留后"的容量判断能否
  办理；成功则同时作废涉及该个案的待批单，失败则该单仍有效。
* 修订生成新版：重新审批、按新版重新预留；修订失败则原版的预留与核准
  原封不动。修订、撤回与机构决定都须指明所针对的版本；过时决定不能生效，
  同一决定重送不会重复交割。
* 并发：所有读写都在同一把锁内串行，外部结果总对应某种完整先后顺序；
  到期采用惰性结算（任何请求先结算已到期的单据），对外等价于到点即失效。
* 持久化：每次变更后把快照原子写入 ``<data_dir>/placement_state.json``
  （临时文件 + os.replace），重启后恢复。
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field as dc_field
from datetime import datetime, timezone
from typing import Optional

from .domain import Conflict, DomainError, Forbidden, NotFound

# --- 调换单状态 ---------------------------------------------------------------
PENDING = "pending"          # 待批
EXECUTED = "executed"        # 已交割（全体核准）
REJECTED = "rejected"        # 被机构拒绝
WITHDRAWN = "withdrawn"      # 经理撤回
EXPIRED = "expired"          # 到达截止时刻
VOIDED = "voided"            # 因紧急普通转介/结束服务被作废

TERMINAL = frozenset({EXECUTED, REJECTED, WITHDRAWN, EXPIRED, VOIDED})

APPROVE = "approve"
REJECT = "reject"

SCHEMA = 1
STATE_FILE = "placement_state.json"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_moment(value, field_name: str = "deadline") -> datetime:
    """解析 ISO 8601 时刻；不带时区视为 UTC，统一转成 UTC。"""
    if not isinstance(value, str) or not value.strip():
        raise DomainError("bad_moment", f"{field_name} must be an ISO 8601 timestamp")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise DomainError("bad_moment",
                          f"{field_name} is not a valid ISO 8601 timestamp: {value!r}")
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _coerce_version(value) -> int:
    if isinstance(value, bool):
        raise DomainError("bad_version", "version must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    raise DomainError("bad_version", "version must be an integer")


@dataclass
class Placement:
    """一个个案的当前安置。一个个案最多有一处当前安置。"""

    case_id: str
    org_id: str
    placed_at: str


@dataclass
class SwapItem:
    case_id: str
    from_org: str
    to_org: str


@dataclass
class SwapVersion:
    version: int
    items: list                 # [SwapItem]
    deadline: str               # ISO 8601（UTC）
    created_at: str
    created_by: str


@dataclass
class SwapOrder:
    swap_id: str
    created_by: str
    created_at: str
    status: str = PENDING
    current_version: int = 1
    versions: list = dc_field(default_factory=list)   # [SwapVersion]，末位即当前版
    decisions: dict = dc_field(default_factory=dict)  # 当前版：org_id -> approve/reject
    settled_at: Optional[str] = None
    outcome_reason: Optional[str] = None
    history: list = dc_field(default_factory=list)


def _item_payload(item: SwapItem, canonical_case_id: str = None) -> dict:
    return {"case_id": item.case_id,
            "canonical_case_id": canonical_case_id or item.case_id,
            "from_org_id": item.from_org,
            "to_org_id": item.to_org}


def _order_to_dict(order: SwapOrder) -> dict:
    return {
        "swap_id": order.swap_id,
        "created_by": order.created_by,
        "created_at": order.created_at,
        "status": order.status,
        "current_version": order.current_version,
        "versions": [
            {"version": v.version, "deadline": v.deadline,
             "items": [{"case_id": it.case_id, "from_org": it.from_org, "to_org": it.to_org}
                       for it in v.items],
             "created_at": v.created_at, "created_by": v.created_by}
            for v in order.versions
        ],
        "decisions": dict(order.decisions),
        "settled_at": order.settled_at,
        "outcome_reason": order.outcome_reason,
        "history": list(order.history),
    }


def _order_from_dict(data: dict) -> SwapOrder:
    versions = [
        SwapVersion(
            version=v["version"],
            deadline=v["deadline"],
            items=[SwapItem(case_id=it["case_id"], from_org=it["from_org"],
                            to_org=it["to_org"]) for it in v["items"]],
            created_at=v["created_at"],
            created_by=v.get("created_by", ""),
        )
        for v in data["versions"]
    ]
    return SwapOrder(
        swap_id=data["swap_id"],
        created_by=data.get("created_by", ""),
        created_at=data.get("created_at", ""),
        status=data["status"],
        current_version=data["current_version"],
        versions=versions,
        decisions=dict(data.get("decisions", {})),
        settled_at=data.get("settled_at"),
        outcome_reason=data.get("outcome_reason"),
        history=list(data.get("history", [])),
    )


class PlacementService:
    """名额、安置与调换单的全部业务规则。

    线程安全：所有公共方法都在同一把 RLock 内串行，因此任何并行操作的
    外部结果都对应某种完整先后顺序，查询不会看到只交割了一半的调换。
    """

    def __init__(self, data_dir: str = None, now_fn=None, lock: threading.RLock = None):
        # 可注入共享锁：纠错（case_export.correction）跨安置/结算操作时，
        # 三个领域服务共用同一把 RLock，保证纠错与转介/调换决定/服务登记
        # 的并发交错等价于某种完整先后顺序。
        self._lock = lock or threading.RLock()
        self._now_fn = now_fn or _utcnow
        self.data_dir = data_dir
        self.capacities: dict[str, dict] = {}      # org_id -> {capacity, updated_at}
        self.placements: dict[str, Placement] = {}  # 主编号(case_id) -> Placement
        self.swaps: dict[str, SwapOrder] = {}       # swap_id -> SwapOrder
        # 个案身份解析器（CaseCorrectionService）：把合并旧编号解析到当前主编号。
        # 未接线时（直接使用本服务的旧测试）所有编号都解析为自身，行为不变。
        self.identity = None
        self._path: Optional[str] = None
        if data_dir:
            os.makedirs(data_dir, exist_ok=True)
            self._path = os.path.join(data_dir, STATE_FILE)
            self._load()

    # -------------------------------------------------------------- 身份解析
    def _resolve_case(self, case_id: str) -> str:
        """把任意个案编号（含合并旧编号）解析到当前档案主编号。"""
        if self.identity is not None:
            return self.identity.resolve(case_id)
        return case_id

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
            "capacities": {org: dict(rec) for org, rec in self.capacities.items()},
            "placements": {cid: {"org_id": p.org_id, "placed_at": p.placed_at}
                           for cid, p in self.placements.items()},
            "swaps": {sid: _order_to_dict(o) for sid, o in self.swaps.items()},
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
        try:  # 让目录项本身也落盘（尽力而为）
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
            raise DomainError("bad_snapshot", "unsupported placement snapshot schema")
        for org, rec in data.get("capacities", {}).items():
            self.capacities[org] = {"capacity": int(rec["capacity"]),
                                    "updated_at": rec.get("updated_at", "")}
        for case_id, rec in data.get("placements", {}).items():
            self.placements[case_id] = Placement(case_id=case_id,
                                                 org_id=rec["org_id"],
                                                 placed_at=rec.get("placed_at", ""))
        for swap_id, rec in data.get("swaps", {}).items():
            self.swaps[swap_id] = _order_from_dict(rec)

    # -------------------------------------------------------------- 惰性到期
    def _expire_overdue(self) -> bool:
        """把已到截止时刻的待批单结算为 expired：解除预留与个案占用。"""
        now = self._now()
        changed = False
        for order in self.swaps.values():
            if order.status != PENDING:
                continue
            deadline = parse_moment(self._current(order).deadline)
            if now >= deadline:
                order.status = EXPIRED
                order.settled_at = _iso(now)
                order.outcome_reason = "deadline_reached"
                order.history.append({"at": order.settled_at, "event": "expired",
                                      "version": order.current_version})
                changed = True
        return changed

    def _tick(self):
        """每个请求的入口：先结算已到期单据（对外等价于到点即失效）。"""
        if self._expire_overdue():
            self._save()

    # ---------------------------------------------------------------- 派生量
    @staticmethod
    def _current(order: SwapOrder) -> SwapVersion:
        return order.versions[-1]

    def _swap(self, swap_id: str) -> SwapOrder:
        try:
            return self.swaps[swap_id]
        except KeyError:
            raise NotFound("unknown_swap", f"no swap order {swap_id!r}")

    def _require_org(self, org_id: str):
        if org_id not in self.capacities:
            raise NotFound("unknown_org", f"no capacity registered for org {org_id!r}")

    def _occupancy(self) -> dict:
        occ = {}
        for placement in self.placements.values():
            occ[placement.org_id] = occ.get(placement.org_id, 0) + 1
        return occ

    @staticmethod
    def _net_by_org(items) -> dict:
        """一张单对每家机构的名额净变化：转入 - 转出（同单转出转入相抵）。"""
        net = {}
        for item in items:
            net[item.from_org] = net.get(item.from_org, 0) - 1
            net[item.to_org] = net.get(item.to_org, 0) + 1
        return net

    def _reservations(self, exclude_swap_id: str = None,
                      exclude_order_ids=frozenset()):
        """有效预留：org -> (合计, 明细)。只预留每张待批单的净增名额；
        预期净转出（net<=0）在交割前不释放名额，也不计入预留。

        ``exclude_swap_id`` 用于修订时先撤本单旧预留；
        ``exclude_order_ids`` 用于纠错（合并/拆回）作废相关单之前的名额试算。
        """
        excluded = set(exclude_order_ids or ())
        if exclude_swap_id:
            excluded.add(exclude_swap_id)
        totals, breakdown = {}, {}
        for order in self.swaps.values():
            if order.status != PENDING or order.swap_id in excluded:
                continue
            net = self._net_by_org(self._current(order).items)
            for org, n in net.items():
                reserved = max(0, n)
                if reserved <= 0:
                    continue
                totals[org] = totals.get(org, 0) + reserved
                breakdown.setdefault(org, []).append({
                    "swap_id": order.swap_id,
                    "version": order.current_version,
                    "net": n,
                    "reserved": reserved,
                })
        return totals, breakdown

    def _pending_order_of_case(self, case_id: str) -> Optional[SwapOrder]:
        """找锁定该个案档案（按身份解析后）的待批单；单内条目可能使用旧编号。"""
        canonical = self._resolve_case(case_id)
        for order in self.swaps.values():
            if order.status != PENDING:
                continue
            if any(self._resolve_case(it.case_id) == canonical
                   for it in self._current(order).items):
                return order
        return None

    def pending_swaps_for_cases(self, case_refs) -> list:
        """返回待批且涉及给定个案编号集合（经身份解析）的全部调换单。

        纠错合并/拆回用它找出"涉及任一受影响编号"的待批单并统一作废。
        调用时须持有领域锁（公共方法本身在锁内调用）。
        """
        targets = {self._resolve_case(c) for c in case_refs}
        out = []
        for order in self.swaps.values():
            if order.status != PENDING:
                continue
            if any(self._resolve_case(it.case_id) in targets
                   for it in self._current(order).items):
                out.append(order)
        return out

    @staticmethod
    def _involved_orgs(items) -> set:
        orgs = set()
        for item in items:
            orgs.add(item.from_org)
            orgs.add(item.to_org)
        return orgs

    def _org_involved(self, order: SwapOrder, org_id: str) -> bool:
        return any(org_id in self._involved_orgs(v.items) for v in order.versions)

    def _ensure_headroom(self, org_id: str, extra: int, exclude_swap_id: str = None):
        """org 在算入现有占用与有效预留后，是否还容得下 extra 个新增名额。"""
        cap = self.capacities[org_id]["capacity"]
        occ = self._occupancy().get(org_id, 0)
        reserved, _ = self._reservations(exclude_swap_id=exclude_swap_id)
        held = reserved.get(org_id, 0)
        if occ + held + extra > cap:
            raise Conflict(
                "capacity_exceeded",
                f"org {org_id!r} has no free slot (capacity {cap}, occupancy {occ}, "
                f"reserved {held}, requested {extra})")

    # ============================================================== 经理侧
    def set_capacity(self, org_id: str, capacity, actor: str = "") -> dict:
        """设置/调整机构名额上限。不得低于现有占用 + 有效预留。"""
        with self._lock:
            self._tick()
            if not isinstance(org_id, str) or not org_id.strip():
                raise DomainError("bad_org", "org_id must be a non-empty string")
            org_id = org_id.strip()
            if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 0:
                raise DomainError("bad_capacity", "capacity must be a non-negative integer")
            occ = self._occupancy().get(org_id, 0)
            reserved, _ = self._reservations()
            committed = occ + reserved.get(org_id, 0)
            if capacity < committed:
                raise Conflict(
                    "capacity_below_commitments",
                    f"capacity {capacity} is below occupancy+reservations "
                    f"({committed}) for {org_id!r}")
            self.capacities[org_id] = {"capacity": capacity,
                                       "updated_at": _iso(self._now())}
            self._save()
            return self.org_capacity_payload(org_id)

    def register_placement(self, case_id: str, org_id: str, actor: str = "") -> dict:
        """登记个案的当前安置。一个个案最多一处；须算入占用与有效预留。

        传入合并旧编号时解析到合并后的当前主编号，安置挂在主编号下。
        """
        with self._lock:
            self._tick()
            if not isinstance(case_id, str) or not case_id.strip():
                raise DomainError("bad_case", "case_id must be a non-empty string")
            requested = case_id.strip()
            case_id = self._resolve_case(requested)
            self._require_org(org_id)
            if case_id in self.placements:
                existing = self.placements[case_id]
                hint = (f" (requested id {requested!r} resolves to master {case_id!r})"
                        if requested != case_id else "")
                raise Conflict("case_already_placed",
                               f"case {case_id!r} is already placed at "
                               f"{existing.org_id!r}{hint}")
            self._ensure_headroom(org_id, extra=1)
            placement = Placement(case_id=case_id, org_id=org_id,
                                  placed_at=_iso(self._now()))
            self.placements[case_id] = placement
            self._save()
            payload = self.placement_payload(placement)
            if requested != case_id:
                payload["requested_case_id"] = requested
            return payload

    def transfer(self, case_id: str, to_org: str, actor: str = "") -> dict:
        """普通转介：把个案从当前机构转到目标机构。

        若个案正挂在某张待批单上（紧急转介）：按"解除该单预留后"的容量
        判断能否办理；成功则同时作废该单，失败则该单保持有效。
        """
        with self._lock:
            self._tick()
            if not isinstance(case_id, str) or not case_id.strip():
                raise DomainError("bad_case", "case_id must be a non-empty string")
            self._require_org(to_org)
            requested = case_id.strip()
            canonical = self._resolve_case(requested)
            placement = self.placements.get(canonical)
            if placement is None:
                raise NotFound("unknown_case",
                               f"case {case_id!r} has no current placement")
            from_org = placement.org_id
            if to_org == from_org:
                raise Conflict("same_org", f"case {canonical!r} is already at {to_org!r}")
            order = self._pending_order_of_case(canonical)
            # 容量判断：解除本单预留后再看目标机构是否容得下
            self._ensure_headroom(to_org, extra=1,
                                  exclude_swap_id=order.swap_id if order else None)
            placement.org_id = to_org
            placement.placed_at = _iso(self._now())
            voided = None
            if order is not None:
                self._void(order, reason="case_referred", actor=actor)
                voided = order.swap_id
            self._save()
            payload = self.placement_payload(placement)
            payload["from_org_id"] = from_org
            payload["voided_swap_id"] = voided
            if requested != canonical:
                payload["requested_case_id"] = requested
            return payload

    def end_service(self, case_id: str, actor: str = "") -> dict:
        """结束服务：移除当前安置（释放名额），并作废涉及该个案的待批单。"""
        with self._lock:
            self._tick()
            if not isinstance(case_id, str) or not case_id.strip():
                raise DomainError("bad_case", "case_id must be a non-empty string")
            requested = case_id.strip()
            canonical = self._resolve_case(requested)
            placement = self.placements.get(canonical)
            if placement is None:
                raise NotFound("unknown_case",
                               f"case {case_id!r} has no current placement")
            order = self._pending_order_of_case(canonical)
            voided = None
            if order is not None:
                self._void(order, reason="case_ended", actor=actor)
                voided = order.swap_id
            from_org = placement.org_id
            del self.placements[canonical]
            self._save()
            result = {"case_id": canonical, "ended": True,
                      "from_org_id": from_org, "voided_swap_id": voided}
            if requested != canonical:
                result["requested_case_id"] = requested
            return result

    # -------------------------------------------------------------- 调换单
    def create_swap(self, swap_id: str, deadline, items, actor: str = "") -> dict:
        with self._lock:
            self._tick()
            if not isinstance(swap_id, str) or not swap_id.strip():
                raise DomainError("bad_swap_id", "swap_id must be a non-empty string")
            swap_id = swap_id.strip()
            if swap_id in self.swaps:
                raise Conflict("swap_exists", f"swap order {swap_id!r} already exists")
            deadline_dt = parse_moment(deadline)
            if deadline_dt <= self._now():
                raise DomainError("deadline_not_future", "deadline must be in the future")
            parsed = self._validate_items(items, exclude_swap_id=None)
            now = _iso(self._now())
            order = SwapOrder(
                swap_id=swap_id,
                created_by=actor,
                created_at=now,
                versions=[SwapVersion(version=1, items=parsed,
                                      deadline=deadline_dt.isoformat(),
                                      created_at=now, created_by=actor)],
                history=[{"at": now, "event": "created", "version": 1, "actor": actor}],
            )
            self.swaps[swap_id] = order
            self._save()
            return self.swap_payload(order)

    def revise_swap(self, swap_id: str, version, deadline, items,
                    actor: str = "") -> dict:
        """修订待批单：生成新版，重新审批、按新版重新预留。

        任何校验失败都不改动原版 —— 原版的预留与已收到的核准保持有效。
        """
        with self._lock:
            self._tick()
            order = self._swap(swap_id)
            if order.status != PENDING:
                raise Conflict("order_not_pending",
                               f"swap {swap_id!r} is {order.status}, cannot revise")
            version = _coerce_version(version)
            if version != order.current_version:
                raise Conflict("stale_version",
                               f"revision targets version {version}, "
                               f"current is {order.current_version}")
            deadline_dt = parse_moment(deadline)
            if deadline_dt <= self._now():
                raise DomainError("deadline_not_future", "deadline must be in the future")
            # 先完整校验新版（含按新版重新预留的可行性），失败则原封不动
            parsed = self._validate_items(items, exclude_swap_id=swap_id)
            new_version = order.current_version + 1
            now = _iso(self._now())
            order.versions.append(SwapVersion(version=new_version, items=parsed,
                                              deadline=deadline_dt.isoformat(),
                                              created_at=now, created_by=actor))
            order.current_version = new_version
            order.decisions = {}  # 新版须重新审批
            order.history.append({"at": now, "event": "revised",
                                  "version": new_version, "actor": actor})
            self._save()
            return self.swap_payload(order)

    def withdraw_swap(self, swap_id: str, version, actor: str = "") -> dict:
        with self._lock:
            self._tick()
            order = self._swap(swap_id)
            if order.status != PENDING:
                raise Conflict("order_not_pending",
                               f"swap {swap_id!r} is {order.status}, cannot withdraw")
            version = _coerce_version(version)
            if version != order.current_version:
                raise Conflict("stale_version",
                               f"withdrawal targets version {version}, "
                               f"current is {order.current_version}")
            order.status = WITHDRAWN
            order.settled_at = _iso(self._now())
            order.outcome_reason = "withdrawn"
            order.history.append({"at": order.settled_at, "event": "withdrawn",
                                  "version": version, "actor": actor})
            self._save()
            return self.swap_payload(order)

    def decide(self, swap_id: str, org_id: str, version, decision: str) -> dict:
        """机构对当前版调换单作出一次决定。

        最后一份同意到达时原子交割；任一拒绝立即解除预留。过时版本的决定
        不能生效；同一决定重送不会重复交割。
        """
        with self._lock:
            self._tick()
            order = self._swap(swap_id)
            if order.status != PENDING:
                raise Conflict("order_not_pending",
                               f"swap {swap_id!r} is {order.status}, "
                               f"decisions are no longer accepted")
            version = _coerce_version(version)
            if version != order.current_version:
                raise Conflict("stale_version",
                               f"decision targets version {version}, "
                               f"current is {order.current_version}")
            involved = self._involved_orgs(self._current(order).items)
            if org_id not in involved:
                raise Forbidden("not_involved",
                                f"org {org_id!r} is not part of swap {swap_id!r}")
            if org_id in order.decisions:
                raise Conflict("duplicate_decision",
                               f"org {org_id!r} already decided on version {version}")
            if decision not in (APPROVE, REJECT):
                raise DomainError("bad_decision",
                                  "decision must be 'approve' or 'reject'")
            now = _iso(self._now())
            order.decisions[org_id] = decision
            order.history.append({"at": now, "event": "decision", "version": version,
                                  "org_id": org_id, "decision": decision})
            if decision == REJECT:
                order.status = REJECTED
                order.settled_at = now
                order.outcome_reason = "rejected"
                order.history.append({"at": now, "event": "rejected",
                                      "version": version, "org_id": org_id})
            elif all(order.decisions.get(org) == APPROVE for org in involved):
                self._settle(order)  # 最后一份同意：安置、占用与结果一起生效
            self._save()
            return self.swap_payload_for_org(order, org_id)

    # ---------------------------------------------------------- 调换单内部
    def _validate_items(self, items, exclude_swap_id: str):
        """校验一组调换条目，并验证按该组条目预留名额可行。

        用于建单（exclude=None）与修订（exclude=本单，先撤掉本单旧预留再算）。
        任何失败都抛异常，不产生任何副作用。
        """
        if not isinstance(items, list) or not items:
            raise DomainError("empty_swap", "a swap order needs at least one item")
        parsed, seen_canonical, raw_seen = [], set(), set()
        for idx, raw in enumerate(items):
            if not isinstance(raw, dict):
                raise DomainError("bad_item", f"item {idx} must be an object")
            try:
                case_id = raw["case_id"]
                from_org = raw["from_org_id"]
                to_org = raw["to_org_id"]
            except KeyError as exc:
                raise DomainError("bad_item", f"item {idx} is missing field {exc}")
            if not all(isinstance(v, str) and v for v in (case_id, from_org, to_org)):
                raise DomainError("bad_item",
                                  f"item {idx}: case_id/from_org_id/to_org_id "
                                  f"must be non-empty strings")
            if from_org == to_org:
                raise DomainError("same_org",
                                  f"item {idx}: from and to org are both {from_org!r}")
            if case_id in raw_seen:
                raise DomainError("duplicate_case",
                                  f"case {case_id!r} appears more than once in the order")
            raw_seen.add(case_id)
            # 身份纠错：旧编号解析到合并后的主编号；同一个案经不同编号出现在
            # 同一张单里时按重复个案拒绝。
            canonical = self._resolve_case(case_id.strip())
            if canonical in seen_canonical:
                raise DomainError(
                    "duplicate_case",
                    f"case {case_id!r} is the same case as another number in this "
                    f"order (both resolve to master {canonical!r}); a swap order "
                    "must not list one case under two ids")
            seen_canonical.add(canonical)
            self._require_org(from_org)
            self._require_org(to_org)
            placement = self.placements.get(canonical)
            if placement is None:
                raise Conflict("placement_mismatch",
                               f"case {case_id!r} (master {canonical!r}) has no "
                               f"current placement (declared at {from_org!r})")
            if placement.org_id != from_org:
                raise Conflict("placement_mismatch",
                               f"case {case_id!r} (master {canonical!r}) is placed at "
                               f"{placement.org_id!r}, not {from_org!r}")
            holder = self._pending_order_of_case(canonical)
            if holder is not None and holder.swap_id != exclude_swap_id:
                raise Conflict("case_locked",
                               f"case {canonical!r} is part of pending swap "
                               f"{holder.swap_id!r}")
            parsed.append(SwapItem(case_id=case_id.strip(), from_org=from_org,
                                   to_org=to_org))
        # 预留可行性：每家机构只预留本组净增名额；算入现有占用与其他单的有效预留
        net = self._net_by_org(parsed)
        reserved, _ = self._reservations(exclude_swap_id=exclude_swap_id)
        occupancy = self._occupancy()
        for org, n in net.items():
            need = max(0, n)
            if need == 0:
                continue
            cap = self.capacities[org]["capacity"]
            free = cap - occupancy.get(org, 0) - reserved.get(org, 0)
            if need > free:
                raise Conflict("capacity_exceeded",
                               f"swap needs {need} net slot(s) at {org!r} "
                               f"but only {free} free")
        return parsed

    def _settle(self, order: SwapOrder):
        """全体核准后的原子交割（调用时持锁）：一次性挪动全部安置。"""
        current = self._current(order)
        # 防御性核对：正常流程下待批单锁定的个案不可能被挪动
        for item in current.items:
            canonical = self._resolve_case(item.case_id)
            placement = self.placements.get(canonical)
            if placement is None or placement.org_id != item.from_org:
                order.status = VOIDED
                order.settled_at = _iso(self._now())
                order.outcome_reason = "placement_changed"
                order.history.append({"at": order.settled_at, "event": "voided",
                                      "version": order.current_version,
                                      "reason": "placement_changed"})
                raise Conflict("placement_changed",
                               f"case {item.case_id!r} is no longer at {item.from_org!r}")
        now = _iso(self._now())
        for item in current.items:
            canonical = self._resolve_case(item.case_id)
            placement = self.placements[canonical]
            placement.org_id = item.to_org
            placement.placed_at = now
        order.status = EXECUTED
        order.settled_at = now
        order.outcome_reason = "all_approved"
        order.history.append({"at": now, "event": "executed",
                              "version": order.current_version})

    def _void(self, order: SwapOrder, reason: str, actor: str = ""):
        """作废待批单：解除本单预留与个案占用，原安置照常。"""
        order.status = VOIDED
        order.settled_at = _iso(self._now())
        order.outcome_reason = reason
        order.history.append({"at": order.settled_at, "event": "voided",
                              "version": order.current_version,
                              "reason": reason, "actor": actor})

    # ---------------------------------------------------------------- 视图
    def placement_payload(self, placement: Placement) -> dict:
        holder = self._pending_order_of_case(placement.case_id)
        payload = {"case_id": placement.case_id,
                   "org_id": placement.org_id,
                   "placed_at": placement.placed_at,
                   "locked_by": holder.swap_id if holder else None}
        members = self._identity_members(placement.case_id)
        if members and len(members) > 1:
            payload["case_numbers"] = members
        return payload

    def _identity_members(self, master_id: str) -> Optional[list]:
        """当前档案包含的全部编号（主编号 + 旧编号）；无身份接线时返回 None。"""
        if self.identity is None:
            return None
        try:
            members = self.identity.members_of(master_id)
        except AttributeError:
            return None
        return sorted(members)

    def get_placement(self, case_id: str) -> dict:
        with self._lock:
            self._tick()
            if not isinstance(case_id, str) or not case_id.strip():
                raise DomainError("bad_case", "case_id must be a non-empty string")
            requested = case_id.strip()
            canonical = self._resolve_case(requested)
            placement = self.placements.get(canonical)
            if placement is None:
                raise NotFound("unknown_case",
                               f"case {case_id!r} has no current placement")
            payload = self.placement_payload(placement)
            if requested != canonical:
                payload["requested_case_id"] = requested
            return payload

    def list_placements(self, org_id: str = None, case_id: str = None) -> list:
        with self._lock:
            self._tick()
            canonical_filter = None
            if case_id is not None:
                if not isinstance(case_id, str) or not case_id.strip():
                    raise DomainError("bad_case", "case_id must be a non-empty string")
                canonical_filter = self._resolve_case(case_id.strip())
            out = []
            for placement in self.placements.values():
                if org_id is not None and placement.org_id != org_id:
                    continue
                if canonical_filter is not None and placement.case_id != canonical_filter:
                    continue
                out.append(self.placement_payload(placement))
            return sorted(out, key=lambda p: p["case_id"])

    def org_capacity_payload(self, org_id: str) -> dict:
        self._require_org(org_id)
        occupancy = self._occupancy().get(org_id, 0)
        reserved, breakdown = self._reservations()
        held = reserved.get(org_id, 0)
        cap = self.capacities[org_id]["capacity"]
        return {"org_id": org_id,
                "capacity": cap,
                "occupancy": occupancy,
                "reserved": held,
                "available": cap - occupancy - held,
                "reservations": breakdown.get(org_id, []),
                "updated_at": self.capacities[org_id]["updated_at"]}

    def get_org_capacity(self, org_id: str) -> dict:
        with self._lock:
            self._tick()
            return self.org_capacity_payload(org_id)

    def list_org_capacities(self) -> list:
        with self._lock:
            self._tick()
            return [self.org_capacity_payload(org) for org in sorted(self.capacities)]

    def swap_payload(self, order: SwapOrder) -> dict:
        """经理/拥有者视角：完整条目、各机构决定与历史。"""
        current = self._current(order)
        involved = sorted(self._involved_orgs(current.items))
        return {
            "swap_id": order.swap_id,
            "status": order.status,
            "created_by": order.created_by,
            "created_at": order.created_at,
            "current_version": order.current_version,
            "deadline": current.deadline,
            "items": [_item_payload(it, self._resolve_case(it.case_id))
                      for it in current.items],
            "required_orgs": involved,
            "decisions": dict(order.decisions),
            "awaiting": [org for org in involved if org not in order.decisions],
            "versions": [{"version": v.version, "deadline": v.deadline,
                          "items": [_item_payload(it, self._resolve_case(it.case_id))
                                    for it in v.items],
                          "created_at": v.created_at, "created_by": v.created_by}
                         for v in order.versions],
            "settled_at": order.settled_at,
            "outcome_reason": order.outcome_reason,
            "history": list(order.history),
        }

    def swap_payload_for_org(self, order: SwapOrder, org_id: str) -> dict:
        """机构视角：只能看到本机构涉及的调换项与本机构的决定。"""
        if not self._org_involved(order, org_id):
            raise Forbidden("not_involved",
                            f"org {org_id!r} is not involved in swap {order.swap_id!r}")
        current = self._current(order)
        items = [it for it in current.items
                 if org_id in (it.from_org, it.to_org)]
        involved_now = self._involved_orgs(current.items)
        return {
            "swap_id": order.swap_id,
            "status": order.status,
            "current_version": order.current_version,
            "deadline": current.deadline,
            "items": [_item_payload(it, self._resolve_case(it.case_id))
                      for it in items],
            "my_decision": order.decisions.get(org_id),
            "awaiting_my_decision": (order.status == PENDING
                                     and org_id in involved_now
                                     and org_id not in order.decisions),
            "settled_at": order.settled_at,
            "outcome_reason": order.outcome_reason,
        }

    def get_swap(self, swap_id: str) -> dict:
        with self._lock:
            self._tick()
            return self.swap_payload(self._swap(swap_id))

    def get_swap_for_org(self, swap_id: str, org_id: str) -> dict:
        with self._lock:
            self._tick()
            return self.swap_payload_for_org(self._swap(swap_id), org_id)

    def list_swaps(self, status: str = None) -> list:
        with self._lock:
            self._tick()
            out = [self.swap_payload(o) for o in self.swaps.values()
                   if status is None or o.status == status]
            return sorted(out, key=lambda s: s["swap_id"])

    def list_swaps_for_org(self, org_id: str, status: str = None) -> list:
        with self._lock:
            self._tick()
            out = [self.swap_payload_for_org(o, org_id) for o in self.swaps.values()
                   if (status is None or o.status == status)
                   and self._org_involved(o, org_id)]
            return sorted(out, key=lambda s: s["swap_id"])
