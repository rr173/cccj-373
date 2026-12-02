"""领域层：个案身份纠错（重复档案合并 / 误并拆回）。

同一位服务对象有时被登记成两个个案：重复占用名额，已完成服务散在不同
编号下。本模块在既有"安置/调换"（``placement``）与"报销结算"
（``settlement``）之上提供身份层：

* **合并**（经理提交合并编号 + 两个当前主编号 + 指定保留主编号 + 从两边
  原有安置机构中选定唯一保留机构）：
  - 两个档案的全部编号（主编号与各自旧编号）此后都解析到保留主编号；
  - 合并后只保留一处安置（选定机构；两边都无安置则无安置）；
  - 涉及任一受影响编号的待批调换单全部作废并解除预留；已结束调换原样保留；
  - 合并时把当时已归属两边的服务编号快照到各自边上（这些服务拆回时
    自动归回原边，无需再分配）。
* **拆回**（经理按合并编号）：
  - 合并结果后来又参与其他合并时，必须先拆回覆盖它的外层合并
    （合并树按创建顺序反向 unwind）；
  - 恢复当时两边的主编号及其各自旧编号（身份解析索引从其余 active 合并
    记录重建）；
  - 合并后新归入该组的服务由经理逐条指定分到哪边；缺项、多填、重复指定
    一律拒绝，且整次拆回无副作用；
  - 经理分别指定两边是否保留安置及机构，按拆回后的占用 + 其余有效预留
    核对名额；拆回同样作废涉及受影响编号的待批单。
* **原子性与并发**：本服务与 placement / settlement 共用同一把
  RLock（由 Api 注入），合并/拆回在同一临界区内完成身份、安置、调换、
  快照与落盘，与普通转介、调换决定、服务登记的任意并发交错都等价于
  某种完整先后顺序；任何校验失败都在变更前抛出，原有归属/安置/有效单
  照常。
* **持久化**：合并记录原子写入 ``<data_dir>/case_corrections_state.json``，
  重启后重建身份索引，可继续查询与拆回。服务记录里登记时使用的个案号、
  服务机构、请款归属与银行明细始终保留在 settlement 原记录中，本模块
  只做身份聚合，不改写它们。
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field as dc_field
from datetime import datetime, timezone
from typing import Optional

from .domain import Conflict, DomainError, NotFound
from .placement import Placement, PlacementService

# --- 合并记录状态 -------------------------------------------------------------
MERGE_ACTIVE = "active"    # 合并生效中（可拆回，受覆盖顺序约束）
MERGE_SPLIT = "split"      # 已拆回（历史记录原样保留）

SIDE_A = "a"               # 提交顺序中的第一个当前主编号 case_id_a
SIDE_B = "b"               # 提交顺序中的第二个当前主编号 case_id_b
_SIDE_KEYS = (SIDE_A, SIDE_B)

SCHEMA = 1
STATE_FILE = "case_corrections_state.json"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _str_id(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DomainError("bad_id", f"{field} must be a non-empty string")
    return value.strip()


@dataclass
class MergeSide:
    """合并时其中一边的档案快照。"""

    side_key: str                          # "a" | "b"
    master_id: str                         # 合并时该边的当前主编号
    numbers: list                          # 该边档案当时包含的全部编号（含主编号）
    placement_org: Optional[str]          # 合并时该主编号的当前安置机构
    service_ids: list                       # 合并前已归该边的服务编号
    # 拆回时经理指定的安置（拆回完成后填充）
    split_keep: Optional[bool] = None
    split_org: Optional[str] = None


@dataclass
class MergeRecord:
    merge_id: str
    seq: int                               # 全局创建顺序（链式覆盖判定用）
    created_at: str
    created_by: str
    root_id: str                           # 合并后档案的当前主编号 = 指定保留的主编号
    kept_side: str                          # "a" | "b"
    retained_org: Optional[str]             # 合并后唯一保留的安置机构（None=无安置）
    sides: list                             # [MergeSide, MergeSide]
    status: str = MERGE_ACTIVE
    voided_swap_ids: list = dc_field(default_factory=list)        # 合并时作废的单
    split_voided_swap_ids: list = dc_field(default_factory=list)  # 拆回时作废的单
    assignments: dict = dc_field(default_factory=dict)  # service_id -> side_key
    split_at: Optional[str] = None
    split_by: str = ""
    history: list = dc_field(default_factory=list)

    def all_numbers(self) -> list:
        out = []
        for side in self.sides:
            for num in side.numbers:
                if num not in out:
                    out.append(num)
        return out

    def side_by_key(self, key: str) -> MergeSide:
        return next(s for s in self.sides if s.side_key == key)

    def side_key_of_master(self, master_id: str) -> Optional[str]:
        for side in self.sides:
            if side.master_id == master_id:
                return side.side_key
        return None


# --------------------------------------------------------------------------- #
# 序列化
# --------------------------------------------------------------------------- #
def _side_to_dict(s: MergeSide) -> dict:
    return {"side_key": s.side_key, "master_id": s.master_id,
            "numbers": list(s.numbers), "placement_org": s.placement_org,
            "service_ids": list(s.service_ids),
            "split_keep": s.split_keep, "split_org": s.split_org}


def _side_from_dict(d: dict) -> MergeSide:
    return MergeSide(side_key=d["side_key"], master_id=d["master_id"],
                      numbers=list(d.get("numbers", [])),
                      placement_org=d.get("placement_org"),
                      service_ids=list(d.get("service_ids", [])),
                      split_keep=d.get("split_keep"),
                      split_org=d.get("split_org"))


def _merge_to_dict(m: MergeRecord) -> dict:
    return {
        "merge_id": m.merge_id, "seq": m.seq, "created_at": m.created_at,
        "created_by": m.created_by, "root_id": m.root_id,
        "kept_side": m.kept_side, "retained_org": m.retained_org,
        "sides": [_side_to_dict(s) for s in m.sides],
        "status": m.status, "voided_swap_ids": list(m.voided_swap_ids),
        "split_voided_swap_ids": list(m.split_voided_swap_ids),
        "assignments": dict(m.assignments), "split_at": m.split_at,
        "split_by": m.split_by, "history": list(m.history),
    }


def _merge_from_dict(d: dict) -> MergeRecord:
    return MergeRecord(
        merge_id=d["merge_id"], seq=int(d.get("seq", 0)),
        created_at=d.get("created_at", ""), created_by=d.get("created_by", ""),
        root_id=d["root_id"], kept_side=d["kept_side"],
        retained_org=d.get("retained_org"),
        sides=[_side_from_dict(s) for s in d["sides"]],
        status=d.get("status", MERGE_ACTIVE),
        voided_swap_ids=list(d.get("voided_swap_ids", [])),
        split_voided_swap_ids=list(d.get("split_voided_swap_ids", [])),
        assignments=dict(d.get("assignments", {})),
        split_at=d.get("split_at"), split_by=d.get("split_by", ""),
        history=list(d.get("history", [])),
    )


class CaseCorrectionService:
    """个案身份纠错的全部业务规则。

    线程安全：所有公共方法在同一把 RLock 内串行。生产装配时 Api 把
    placement / settlement 的锁也替换为这把锁，因此跨服务的纠错操作与
    既有写操作全局串行化。
    """

    def __init__(self, placement: PlacementService = None, settlement=None,
                 data_dir: str = None, now_fn=None, lock: threading.RLock = None):
        self._lock = lock or threading.RLock()
        self._now_fn = now_fn or _utcnow
        self.placement = placement
        self.settlement = settlement
        self.data_dir = data_dir
        self.merges: dict[str, MergeRecord] = {}
        self._merge_seq = 0
        # number -> 当前主编号；由 active 合并记录重建（合并链按 seq 顺序
        # 覆盖，外层合并的映射最后生效）。未出现在任何 active 合并中的编号
        # 解析为自身。
        self._master_of: dict[str, str] = {}
        self._path: Optional[str] = None
        if data_dir:
            os.makedirs(data_dir, exist_ok=True)
            self._path = os.path.join(data_dir, STATE_FILE)
            self._load()
        self._rebuild_alias()

    # ------------------------------------------------------------------ 时间
    def _now(self) -> datetime:
        moment = self._now_fn()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)

    def _tick_placement(self):
        """进入纠错操作前先让安置服务惰性结算到期调换（共用锁，可重入）。"""
        if self.placement is not None:
            self.placement._tick()

    # -------------------------------------------------------------- 持久化
    def _snapshot(self) -> dict:
        return {
            "schema": SCHEMA,
            "saved_at": _iso(self._now()),
            "merge_seq": self._merge_seq,
            "merges": {mid: _merge_to_dict(m) for mid, m in self.merges.items()},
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
            raise DomainError("bad_snapshot", "unsupported correction snapshot schema")
        self._merge_seq = int(data.get("merge_seq", 0))
        for mid, rec in data.get("merges", {}).items():
            self.merges[mid] = _merge_from_dict(rec)
        if self.merges:
            self._merge_seq = max(self._merge_seq,
                                  max(m.seq for m in self.merges.values()))

    # -------------------------------------------------------------- 身份索引
    def _rebuild_alias(self):
        """从全部 active 合并记录重建 编号->当前主编号 索引。

        按 seq（创建顺序）依次写入；链式合并中外层（更晚）合并的快照包含
        内层全部编号，后写入即得到最外层当前主编号。拆回后跳过该记录，
        索引自然恢复到合并前状态。
        """
        mapping: dict[str, str] = {}
        for m in sorted(self.merges.values(), key=lambda x: x.seq):
            if m.status != MERGE_ACTIVE:
                continue
            for side in m.sides:
                for num in side.numbers:
                    mapping[num] = m.root_id
            mapping[m.root_id] = m.root_id
        self._master_of = mapping

    def resolve(self, case_id: str) -> str:
        """把任意个案编号解析到当前档案主编号；未知编号解析为自身。"""
        if not isinstance(case_id, str):
            return case_id
        return self._master_of.get(case_id, case_id)

    def members_of(self, master_id: str) -> list:
        """当前档案包含的全部编号（主编号 + 仍生效的旧编号）。"""
        members = {master_id}
        for num, master in self._master_of.items():
            if master == master_id:
                members.add(num)
        return sorted(members)

    # -------------------------------------------------------------- 发现编号
    def _known_numbers(self) -> set:
        """所有可参与纠错的个案号来源：当前安置、全部调换记录（含历史版本）、
        已完成服务登记、以及纠错记录自身。已结案个案（安置已删除）仍可由
        服务/调换记录覆盖。"""
        nums = set()
        if self.placement is not None:
            nums.update(self.placement.placements.keys())
            for order in self.placement.swaps.values():
                for version in order.versions:
                    for it in version.items:
                        nums.add(it.case_id)
        if self.settlement is not None:
            for svc in self.settlement.services.values():
                nums.add(svc.case_id)
        for m in self.merges.values():
            for side in m.sides:
                nums.add(side.master_id)
                nums.update(side.numbers)
        return nums

    def _merge(self, merge_id: str) -> MergeRecord:
        try:
            return self.merges[merge_id]
        except KeyError:
            raise NotFound("unknown_merge", f"no correction merge {merge_id!r}")

    def _next_seq(self) -> int:
        self._merge_seq += 1
        return self._merge_seq

    # -------------------------------------------------------------- 覆盖判定
    def _blocking_merges(self, m: MergeRecord) -> list:
        """返回仍 active 且在 m 之后创建、覆盖 m 之合并结果的外层合并编号
        （按 seq 升序）。

        判定：更晚的 active 合并 N 的快照编号集合包含 m 的当前主编号
        m.root_id —— N 合并的档案正是 m 产出的档案；链式时多层快照逐层
        包含。更早的内层合并不算"覆盖"m。
        """
        blockers = []
        for n in self.merges.values():
            if n is m or n.status != MERGE_ACTIVE or n.seq <= m.seq:
                continue
            if m.root_id in n.all_numbers():
                blockers.append(n.merge_id)
        return sorted(blockers, key=lambda mid: self.merges[mid].seq)

    def _split_first(self, blocker_ids: list) -> Optional[str]:
        """阻断链最外层（seq 最大的 active 覆盖合并）：经理应先拆它。"""
        if not blocker_ids:
            return None
        return max(blocker_ids, key=lambda mid: self.merges[mid].seq)

    # ============================================================== 合并
    def merge_cases(self, merge_id: str, case_id_a: str, case_id_b: str,
                    kept_master: str, retained_org_id=None,
                    actor: str = "") -> dict:
        """合并两个当前主编号档案。完整校验通过后才产生任何变更。"""
        with self._lock:
            self._tick_placement()
            mid = _str_id(merge_id, "merge_id")
            a = _str_id(case_id_a, "case_id_a")
            b = _str_id(case_id_b, "case_id_b")
            kept = _str_id(kept_master, "kept_master")
            if mid in self.merges:
                raise Conflict("merge_exists",
                               f"merge {mid!r} already exists")
            if a == b:
                raise DomainError("same_case",
                                  "the two case master ids to merge must be distinct")
            if kept not in (a, b):
                raise DomainError("bad_kept_master",
                                  f"kept_master {kept!r} must be one of the two "
                                  f"submitted current masters {a!r} or {b!r}")
            known = self._known_numbers()
            for cid in (a, b):
                if cid not in known:
                    raise NotFound(
                        "unknown_case_number",
                        f"case number {cid!r} does not appear in any placement, "
                        "completed service or swap record; only recorded case "
                        "numbers can participate in correction",
                        details={"case_id": cid})
            # 两个入参都必须是"当前主编号"：解析后必须仍是自身
            resolved_a = self.resolve(a)
            resolved_b = self.resolve(b)
            if resolved_a != a:
                raise Conflict(
                    "not_current_master",
                    f"{a!r} is an old number of merged archive "
                    f"{resolved_a!r}; submit the current master {resolved_a!r}",
                    details={"case_id": a, "current_master": resolved_a})
            if resolved_b != b:
                raise Conflict(
                    "not_current_master",
                    f"{b!r} is an old number of merged archive "
                    f"{resolved_b!r}; submit the current master {resolved_b!r}",
                    details={"case_id": b, "current_master": resolved_b})

            # 两边当前安置（主编号即安置字典键）与可选保留机构
            place_a = self.placement.placements.get(a)
            place_b = self.placement.placements.get(b)
            candidates = sorted({p.org_id for p in (place_a, place_b) if p})
            if retained_org_id is None:
                retained = None
            else:
                retained = _str_id(retained_org_id, "retained_org_id")
                if retained not in candidates:
                    raise Conflict(
                        "retained_org_invalid",
                        f"retained org {retained!r} must be one of the two sides' "
                        f"original placement orgs {candidates}",
                        details={"candidate_orgs": candidates,
                                 "retained_org_id": retained})
            if retained_org_id is None and len(candidates) == 1:
                retained = candidates[0]  # 只有一个候选机构时自然唯一保留
            if retained_org_id is None and len(candidates) >= 2:
                raise Conflict(
                    "retained_org_required",
                    "both sides have placements at different orgs; manager must "
                    "choose the single retained org from the original placement orgs",
                    details={"candidate_orgs": candidates})
            if retained is not None and retained not in self.placement.capacities:
                # 安置机构理论上必然已登记名额；防御性核对
                raise NotFound("unknown_org",
                               f"no capacity registered for org {retained!r}")

            # 两边档案编号集合 + 合并前服务归属（按登记时个案号解析）
            numbers_a = self.members_of(a)
            numbers_b = self.members_of(b)
            services_a, services_b = [], []
            if self.settlement is not None:
                for svc in sorted(self.settlement.services.values(),
                                  key=lambda s: s.service_id):
                    canon = self.resolve(svc.case_id)
                    if canon == a:
                        services_a.append(svc.service_id)
                    elif canon == b:
                        services_b.append(svc.service_id)

            # 涉及任一受影响编号的待批单（先找出，校验阶段不改动）
            affected = self.placement.pending_swaps_for_cases(
                numbers_a + numbers_b)

            now = _iso(self._now())
            side_a = MergeSide(side_key=SIDE_A, master_id=a, numbers=numbers_a,
                               placement_org=place_a.org_id if place_a else None,
                               service_ids=services_a)
            side_b = MergeSide(side_key=SIDE_B, master_id=b, numbers=numbers_b,
                               placement_org=place_b.org_id if place_b else None,
                               service_ids=services_b)
            record = MergeRecord(
                merge_id=mid, seq=self._next_seq(), created_at=now,
                created_by=actor or "", root_id=kept,
                kept_side=SIDE_A if kept == a else SIDE_B,
                retained_org=retained, sides=[side_a, side_b],
                history=[{"at": now, "event": "merged",
                          "case_id_a": a, "case_id_b": b,
                          "kept_master": kept, "retained_org_id": retained,
                          "actor": actor or ""}])

            # ---- 变更阶段（上述校验全部通过；同一把锁内原子完成）----
            voided_ids = []
            for order in affected:
                self.placement._void(order, reason="case_identity_merge",
                                     actor=actor or "")
                voided_ids.append(order.swap_id)
            record.voided_swap_ids = voided_ids

            # 安置迁移：清除两边原主编号的安置，在保留主编号下建立唯一安置
            self.placement.placements.pop(a, None)
            self.placement.placements.pop(b, None)
            if retained is not None:
                self.placement.placements[kept] = Placement(
                    case_id=kept, org_id=retained, placed_at=now)

            self.merges[mid] = record
            self._rebuild_alias()
            record.history.append({"at": now, "event": "merge_applied",
                                    "voided_swap_ids": voided_ids})
            self._save()
            self.placement._save()
            return self.merge_payload(record)

    # ============================================================== 拆回
    def _required_assignments(self, m: MergeRecord) -> list:
        """该合并拆回时必须逐条分配的服务：合并后新归入该组、且不在两边
        合并前快照服务清单中的已完成服务。按服务编号排序保证确定性。"""
        snapshot_ids = set()
        for side in m.sides:
            snapshot_ids.update(side.service_ids)
        covered = set(m.all_numbers())
        required = []
        if self.settlement is not None:
            for svc in self.settlement.services.values():
                if svc.service_id in snapshot_ids:
                    continue
                if svc.case_id in covered:
                    required.append(svc)
        required.sort(key=lambda s: s.service_id)
        return required

    def _normalize_side_ref(self, ref, m: MergeRecord) -> Optional[str]:
        """把请求里的边引用（"a"/"b" 或某边主编号）归一为 side_key。"""
        if not isinstance(ref, str) or not ref.strip():
            return None
        token = ref.strip()
        low = token.lower()
        if low in _SIDE_KEYS:
            return low
        return m.side_key_of_master(token)

    def split_merge(self, merge_id: str, assignments, placements_spec,
                    actor: str = "") -> dict:
        """按合并编号拆回。分配清单与两边安置规格全部校验通过后才变更。"""
        with self._lock:
            self._tick_placement()
            mid = _str_id(merge_id, "merge_id")
            m = self._merge(mid)
            if m.status != MERGE_ACTIVE:
                raise Conflict(
                    "merge_not_active",
                    f"merge {mid!r} is already split (status={m.status}); "
                    "it cannot be split again")
            blockers = self._blocking_merges(m)
            if blockers:
                top = self._split_first(blockers)
                raise Conflict(
                    "merge_covered",
                    f"merge {mid!r} is covered by a later active merge "
                    f"{blockers}; split the covering merge {top!r} first",
                    details={"blocking_merge_ids": blockers,
                             "split_first_merge_id": top})

            required = self._required_assignments(m)
            required_by_id = {s.service_id: s for s in required}

            # ---- 解析 + 校验分配清单（结构、重复、边、缺项/多填）----
            if not isinstance(assignments, list):
                raise DomainError("bad_assignments",
                                  "assignments must be a list of "
                                  "{service_id, side}")
            parsed_assignments: list[tuple[str, str]] = []
            seen_services = set()
            for idx, raw in enumerate(assignments):
                if not isinstance(raw, dict):
                    raise DomainError("bad_assignment",
                                      f"assignments[{idx}] must be an object")
                sid = raw.get("service_id")
                side_ref = raw.get("side", raw.get("side_key", raw.get("master_id")))
                if not isinstance(sid, str) or not sid.strip():
                    raise DomainError("bad_assignment",
                                      f"assignments[{idx}] missing non-empty service_id")
                sid = sid.strip()
                if sid in seen_services:
                    raise DomainError(
                        "assignment_duplicate",
                        f"service {sid!r} is specified more than once in the "
                        "split assignments")
                seen_services.add(sid)
                side_key = self._normalize_side_ref(side_ref, m)
                if side_key is None:
                    valid = [s.master_id for s in m.sides] + list(_SIDE_KEYS)
                    raise DomainError(
                        "bad_assignment_side",
                        f"assignments[{idx}] side {side_ref!r} is not one of the "
                        f"merge sides {valid}")
                parsed_assignments.append((sid, side_key))
            submitted_ids = {sid for sid, _ in parsed_assignments}
            missing = [s.service_id for s in required if s.service_id not in submitted_ids]
            extra = sorted(sid for sid in submitted_ids if sid not in required_by_id)
            if missing or extra:
                raise Conflict(
                    "assignment_mismatch",
                    "split assignments must cover exactly the services newly "
                    "brought into the merged group; missing or extra entries",
                    details={"missing_service_ids": missing,
                             "extra_service_ids": extra,
                             "required_service_ids": [s.service_id for s in required]})

            # ---- 解析 + 校验两边安置规格 ----
            if not isinstance(placements_spec, dict):
                raise DomainError("bad_split_placements",
                                  "placements must be an object keyed by side "
                                  "master id (or 'a'/'b') with "
                                  "{keep: bool, org_id?}")
            specs: dict[str, dict] = {}
            for key, spec in placements_spec.items():
                side_key = self._normalize_side_ref(key, m)
                if side_key is None:
                    raise DomainError("bad_split_placement",
                                      f"placement key {key!r} is not one of the "
                                      f"merge sides")
                if side_key in specs:
                    raise DomainError("bad_split_placement",
                                      f"placement spec for side {side_key!r} given twice")
                if not isinstance(spec, dict):
                    raise DomainError("bad_split_placement",
                                      f"placement spec for side {side_key!r} must be an object")
                keep = spec.get("keep")
                if not isinstance(keep, bool):
                    raise DomainError("bad_split_placement",
                                      f"placement spec for side {side_key!r} requires "
                                      "boolean 'keep'")
                org_id = None
                if keep:
                    org_raw = spec.get("org_id", spec.get("org"))
                    if not isinstance(org_raw, str) or not org_raw.strip():
                        raise DomainError("bad_split_placement",
                                          f"side {side_key!r} keeps a placement but "
                                          "no non-empty org_id was given")
                    org_id = org_raw.strip()
                    self.placement._require_org(org_id)
                specs[side_key] = {"keep": keep, "org_id": org_id}
            for side in m.sides:
                if side.side_key not in specs:
                    raise DomainError(
                        "split_placement_required",
                        f"placement spec for side {side.side_key!r} "
                        f"(master {side.master_id!r}) is required: specify whether "
                        "it keeps a placement and at which org")

            # ---- 名额试算：拆回后的占用 + 作废受影响单后其余有效预留 ----
            affected = self.placement.pending_swaps_for_cases(m.all_numbers())
            affected_ids = {o.swap_id for o in affected}
            hyp_occ = dict(self.placement._occupancy())
            # 先移除合并档案当前挂在两边主编号键下的安置
            for side in m.sides:
                current = self.placement.placements.get(side.master_id)
                if current is not None:
                    hyp_occ[current.org_id] = hyp_occ.get(current.org_id, 0) - 1
            # 再把经理指定的两边保留安置全部计入（同机构两边会累加）
            for side in m.sides:
                spec = specs[side.side_key]
                if spec["keep"]:
                    org = spec["org_id"]
                    hyp_occ[org] = hyp_occ.get(org, 0) + 1
            reserved_after, _ = self.placement._reservations(
                exclude_order_ids=affected_ids)
            checked_orgs = set()
            for side in m.sides:
                spec = specs[side.side_key]
                if not spec["keep"]:
                    continue
                org = spec["org_id"]
                if org in checked_orgs:
                    continue  # 同机构多边已在 hyp_occ 中累加，统一核对一次
                checked_orgs.add(org)
                cap = self.placement.capacities[org]["capacity"]
                used = hyp_occ.get(org, 0) + reserved_after.get(org, 0)
                if used > cap:
                    raise Conflict(
                        "capacity_exceeded",
                        f"split placement at {org!r} exceeds quota: capacity {cap}, "
                        f"post-split occupancy {hyp_occ.get(org, 0)}, "
                        f"remaining reservations {reserved_after.get(org, 0)}",
                        details={"org_id": org, "capacity": cap,
                                 "occupancy_after": hyp_occ.get(org, 0),
                                 "reserved_after": reserved_after.get(org, 0)})

            # ---- 变更阶段 ----
            now = _iso(self._now())
            voided_ids = []
            for order in affected:
                self.placement._void(order, reason="case_identity_split",
                                     actor=actor or "")
                voided_ids.append(order.swap_id)
            m.split_voided_swap_ids = voided_ids

            # 清掉合并档案当前安置（挂在合并根/任一边主编号键下的防御性清理），
            # 再按经理指定为两边分别建立安置。
            for side in m.sides:
                self.placement.placements.pop(side.master_id, None)
            for side in m.sides:
                spec = specs[side.side_key]
                side.split_keep = spec["keep"]
                side.split_org = spec["org_id"]
                if spec["keep"]:
                    self.placement.placements[side.master_id] = Placement(
                        case_id=side.master_id, org_id=spec["org_id"], placed_at=now)

            m.assignments = {sid: key for sid, key in parsed_assignments}
            m.status = MERGE_SPLIT
            m.split_at = now
            m.split_by = actor or ""
            m.history.append({"at": now, "event": "split", "actor": actor or "",
                              "assignments": [{"service_id": sid, "side": key}
                                              for sid, key in parsed_assignments],
                              "placements": {k: dict(v) for k, v in specs.items()},
                              "voided_swap_ids": voided_ids})

            self._rebuild_alias()  # 移除本合并映射，恢复两边主编号与各自旧编号
            self._save()
            self.placement._save()
            return self.merge_payload(m)

    # ---------------------------------------------------------------- 视图
    def _service_brief(self, svc) -> dict:
        claim = None
        if self.settlement is not None:
            claim = next((c for c in self.settlement.claims.values()
                          if c.service_id == svc.service_id), None)
        out = {
            "service_id": svc.service_id,
            "case_id": svc.case_id,           # 登记时使用的个案号，原记录不改写
            "org_id": svc.org_id,            # 登记时冻结的服务机构
            "registered_at": svc.registered_at,
            "registered_by": svc.registered_by,
        }
        if claim is not None:
            out["claim_id"] = claim.claim_id
            out["claim_status"] = claim.status
            out["claim_org_id"] = claim.org_id
        return out

    def merge_payload(self, m: MergeRecord) -> dict:
        blockers = self._blocking_merges(m) if m.status == MERGE_ACTIVE else []
        required = self._required_assignments(m) if m.status == MERGE_ACTIVE else []
        required_ids = [s.service_id for s in required]
        pending_services = [self._service_brief(s) for s in required]
        side_payloads = []
        for side in m.sides:
            side_payloads.append({
                "side": side.side_key,
                "master_id": side.master_id,
                "numbers": list(side.numbers),
                "placement_org_at_merge": side.placement_org,
                "pre_merge_service_ids": list(side.service_ids),
                "split_keep": side.split_keep,
                "split_org_id": side.split_org,
            })
        assignments = [{"service_id": sid, "side": key,
                        "master_id": m.side_by_key(key).master_id}
                       for sid, key in sorted(m.assignments.items())]
        return {
            "merge_id": m.merge_id,
            "seq": m.seq,
            "status": m.status,
            "created_at": m.created_at,
            "created_by": m.created_by,
            "split_at": m.split_at,
            "split_by": m.split_by,
            "kept_master": m.root_id,
            "root_id": m.root_id,
            "kept_side": m.kept_side,
            "retained_org_id": m.retained_org,
            "sides": side_payloads,
            "covered_numbers": m.all_numbers(),
            "voided_swap_ids": list(m.voided_swap_ids),
            "split_voided_swap_ids": list(m.split_voided_swap_ids),
            "assignments": assignments,
            "pending_service_ids": required_ids,
            "pending_services": pending_services,
            "splittable": m.status == MERGE_ACTIVE and not blockers,
            "blocking_merge_ids": blockers,
            "history": list(m.history),
        }

    def list_merges(self) -> list:
        with self._lock:
            self._tick_placement()
            return [self.merge_payload(m)
                    for m in sorted(self.merges.values(), key=lambda x: x.seq)]

    def get_merge(self, merge_id: str) -> dict:
        with self._lock:
            self._tick_placement()
            return self.merge_payload(self._merge(_str_id(merge_id, "merge_id")))

    def get_case_archive(self, case_id: str) -> dict:
        """经理的档案视图：任意编号 -> 当前主编号、档案包含编号、当前安置、
        名下已完成服务（保留登记时个案号/机构/请款归属）与相关合并链。"""
        with self._lock:
            self._tick_placement()
            raw = _str_id(case_id, "case_id")
            if raw not in self._known_numbers():
                raise NotFound(
                    "unknown_case_number",
                    f"case number {raw!r} does not appear in any placement, "
                    "completed service or swap record",
                    details={"case_id": raw})
            master = self.resolve(raw)
            numbers = self.members_of(master)
            placement = None
            if self.placement is not None:
                p = self.placement.placements.get(master)
                if p is not None:
                    placement = self.placement.placement_payload(p)
            services = []
            if self.settlement is not None:
                for svc in sorted(self.settlement.services.values(),
                                 key=lambda s: s.service_id):
                    if self.resolve(svc.case_id) == master:
                        services.append(self._service_brief(svc))
            related = []
            for m in sorted(self.merges.values(), key=lambda x: x.seq):
                if set(m.all_numbers()) & set(numbers) or raw in m.all_numbers():
                    related.append({
                        "merge_id": m.merge_id,
                        "status": m.status,
                        "root_id": m.root_id,
                        "created_at": m.created_at,
                        "split_at": m.split_at,
                        "covers_current_archive": m.status == MERGE_ACTIVE
                        and master in m.all_numbers(),
                    })
            active_chain = [r["merge_id"] for r in related
                             if r["covers_current_archive"]]
            return {
                "queried_case_id": raw,
                "master_id": master,
                "is_current_master": raw == master,
                "numbers": numbers,
                "current_placement": placement,
                "services": services,
                "service_count": len(services),
                "active_merge_ids": active_chain,
                "related_merges": related,
            }
