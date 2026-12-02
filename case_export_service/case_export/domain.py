"""领域层：公益案例协作网络的定向导出服务。

规则速览
--------
* 案例拥有者按字段维护"当前可外发范围"（field -> org 的授权，带 epoch 代次）。
* 独立个案经理为某家机构准备可冻结的交接包；冻结时对当时生效的授权做
  代次快照（frozen_scope: field_id -> epoch）。
* 包分若干片段。下载请求被接受即视为"可能已取走"（possibly_taken）；
  接收方确认实际接收版本后进入"已确认"（confirmed）；只有显式的
  "不接收回执"（not-received）才能把 possibly_taken 撤销回 not_started。
* 拥有者撤权后：
  - 未开始的取片不得再读出该字段（下载时 withheld）；
  - 已确认 / 可能已取走的片段保留非内容证据（哈希），并分别形成
    待删除（pending_deletion）/ 待确认（pending_confirmation）责任；
  - 只针对真正暴露过该字段的片段生成责任，不因建过包就群发任务。
* 接收方补报取走（撤权后确认）会推进到"实际已收"，责任由待确认转为
  待删除，但任何响应都不得让内容重现（只回证据哈希）。
* 撤权之后的新授权只对新包生效：旧包的冻结快照代次与新授权代次不一致，
  旧包永远读不出该字段。

内容用短字符串模拟；一旦片段离开 not_started，只保留哈希形式的非内容证据。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field as dc_field
from datetime import datetime, timezone
from typing import Optional

# --- 片段状态 ---------------------------------------------------------------
NOT_STARTED = "not_started"            # 未开始
POSSIBLY_TAKEN = "possibly_taken"      # 可能已取走（下载已接受、未确认）
CONFIRMED = "confirmed"                # 已确认（实际已收）

# --- 包状态 -----------------------------------------------------------------
DRAFT = "draft"
FROZEN = "frozen"

# --- 责任类型 ---------------------------------------------------------------
PENDING_CONFIRMATION = "pending_confirmation"   # 待确认
PENDING_DELETION = "pending_deletion"           # 待删除

OPEN = "open"
CLOSED = "closed"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def content_hash(content: str) -> str:
    """内容的非内容证据指纹（截断 sha256）。"""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]


class DomainError(Exception):
    status = 400

    def __init__(self, code: str, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        # 可选的结构化细节（如缺项/多填清单、阻断的合并编号），随错误响应返回
        self.details = details


class NotFound(DomainError):
    status = 404


class Conflict(DomainError):
    status = 409


class Forbidden(DomainError):
    status = 403


@dataclass
class Grant:
    """某字段对某机构的一次授权。epoch 代次在每次授权时递增，
    撤权再授权会产生新代次 —— 这是"新授权只用于新包"的依据。"""

    epoch: int
    active: bool
    updated_at: str


@dataclass
class FieldRecord:
    field_id: str
    content: str                       # 短字符串模拟内容
    grants: dict = dc_field(default_factory=dict)  # org_id -> Grant


@dataclass
class Delivery:
    """一次被接受的下载。只存哈希，不存内容。"""

    delivery_id: str
    fragment_id: str
    served_hashes: dict                # field_id -> content_hash
    withheld: dict                     # field_id -> 原因
    version: str                       # 本次交付版本的指纹
    served_at: str


@dataclass
class Fragment:
    fragment_id: str
    package_id: str
    seq: int
    field_ids: list
    state: str = NOT_STARTED
    deliveries: list = dc_field(default_factory=list)
    confirmed_delivery_id: Optional[str] = None


@dataclass
class Package:
    package_id: str
    org_id: str
    created_by: str                    # 个案经理
    state: str = DRAFT
    fragment_ids: list = dc_field(default_factory=list)
    frozen_scope: dict = dc_field(default_factory=dict)  # field_id -> 冻结时的授权 epoch
    frozen_at: Optional[str] = None


@dataclass
class Responsibility:
    """撤权后落在接收方身上的责任（待确认 / 待删除）。"""

    responsibility_id: str
    org_id: str
    field_id: str
    fragment_id: str
    package_id: str
    kind: str                          # PENDING_CONFIRMATION | PENDING_DELETION
    evidence: dict                     # 非内容证据：delivery_id / content_hash / served_at
    status: str = OPEN
    resolution: Optional[str] = None   # not_received | deleted
    history: list = dc_field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""


class ExportService:
    """全部业务规则。内存存储，便于演示与测试。"""

    def __init__(self):
        self.fields: dict[str, FieldRecord] = {}
        self.packages: dict[str, Package] = {}
        self.fragments: dict[str, Fragment] = {}
        self.responsibilities: dict[str, Responsibility] = {}
        self._counters: dict[str, int] = {}
        self._epoch = 0

    # ------------------------------------------------------------------ ids
    def _next_id(self, prefix: str) -> str:
        self._counters[prefix] = self._counters.get(prefix, 0) + 1
        return f"{prefix}-{self._counters[prefix]}"

    # ------------------------------------------------------------- lookups
    def _field(self, field_id: str) -> FieldRecord:
        try:
            return self.fields[field_id]
        except KeyError:
            raise NotFound("unknown_field", f"no field {field_id!r}")

    def get_package(self, package_id: str) -> Package:
        try:
            return self.packages[package_id]
        except KeyError:
            raise NotFound("unknown_package", f"no package {package_id!r}")

    def get_fragment(self, fragment_id: str) -> Fragment:
        try:
            return self.fragments[fragment_id]
        except KeyError:
            raise NotFound("unknown_fragment", f"no fragment {fragment_id!r}")

    def get_responsibility(self, responsibility_id: str) -> Responsibility:
        try:
            return self.responsibilities[responsibility_id]
        except KeyError:
            raise NotFound("unknown_responsibility", f"no responsibility {responsibility_id!r}")

    # ---------------------------------------------------------- 拥有者侧
    def create_field(self, field_id: str, content: str) -> FieldRecord:
        if field_id in self.fields:
            raise Conflict("field_exists", f"field {field_id!r} already exists")
        rec = FieldRecord(field_id=field_id, content=content)
        self.fields[field_id] = rec
        return rec

    def grant(self, field_id: str, org_id: str) -> Grant:
        rec = self._field(field_id)
        current = rec.grants.get(org_id)
        if current and current.active:
            raise Conflict("already_granted", f"{field_id!r} already granted to {org_id!r}")
        self._epoch += 1
        grant = Grant(epoch=self._epoch, active=True, updated_at=_now())
        rec.grants[org_id] = grant
        return grant

    def revoke(self, field_id: str, org_id: str) -> list:
        """撤权。返回新生成的责任列表。

        只扫描该机构名下已冻结、且冻结快照里含该字段的包；
        只有真正暴露过该字段的片段（possibly_taken / confirmed 且
        某次交付确实含该字段）才生成责任 —— 不因建过包就群发任务。
        """
        rec = self._field(field_id)
        grant = rec.grants.get(org_id)
        if grant is None or not grant.active:
            raise Conflict("no_active_grant", f"{field_id!r} is not granted to {org_id!r}")
        grant.active = False
        grant.updated_at = _now()

        created = []
        for pkg in self.packages.values():
            if pkg.org_id != org_id or pkg.state != FROZEN:
                continue
            if field_id not in pkg.frozen_scope:
                continue
            for frag_id in pkg.fragment_ids:
                frag = self.fragments[frag_id]
                if field_id not in frag.field_ids or frag.state == NOT_STARTED:
                    continue
                delivery = next(
                    (d for d in reversed(frag.deliveries) if field_id in d.served_hashes),
                    None,
                )
                if delivery is None:
                    continue  # 从未真正暴露过该字段
                if any(
                    r.status == OPEN
                    and r.field_id == field_id
                    and r.fragment_id == frag.fragment_id
                    for r in self.responsibilities.values()
                ):
                    continue  # 同一字段同一片段不重复开责任
                kind = PENDING_DELETION if frag.state == CONFIRMED else PENDING_CONFIRMATION
                resp = Responsibility(
                    responsibility_id=self._next_id("rsp"),
                    org_id=org_id,
                    field_id=field_id,
                    fragment_id=frag.fragment_id,
                    package_id=pkg.package_id,
                    kind=kind,
                    evidence={
                        "delivery_id": delivery.delivery_id,
                        "content_hash": delivery.served_hashes[field_id],
                        "served_at": delivery.served_at,
                    },
                    history=[{"at": _now(), "event": "created", "kind": kind}],
                    created_at=_now(),
                    updated_at=_now(),
                )
                self.responsibilities[resp.responsibility_id] = resp
                created.append(resp)
        return created

    # ---------------------------------------------------------- 经理侧
    def create_package(self, org_id: str, created_by: str, fragment_fields: list) -> Package:
        if not fragment_fields:
            raise DomainError("empty_package", "a package needs at least one fragment")
        pkg_id = self._next_id("pkg")
        frag_ids = []
        for seq, fids in enumerate(fragment_fields):
            if not fids:
                raise DomainError("empty_fragment", f"fragment {seq} has no fields")
            for fid in fids:
                self._field(fid)  # 字段必须存在
            frag = Fragment(
                fragment_id=self._next_id("frg"),
                package_id=pkg_id,
                seq=seq,
                field_ids=list(dict.fromkeys(fids)),
            )
            self.fragments[frag.fragment_id] = frag
            frag_ids.append(frag.fragment_id)
        pkg = Package(package_id=pkg_id, org_id=org_id, created_by=created_by,
                      fragment_ids=frag_ids)
        self.packages[pkg_id] = pkg
        return pkg

    def freeze_package(self, package_id: str) -> Package:
        """冻结：对当前生效授权做代次快照。之后才允许取片。"""
        pkg = self.get_package(package_id)
        if pkg.state != DRAFT:
            raise Conflict("package_not_draft", "only a draft package can be frozen")
        scope = {}
        for frag_id in pkg.fragment_ids:
            for fid in self.fragments[frag_id].field_ids:
                grant = self._field(fid).grants.get(pkg.org_id)
                if grant and grant.active:
                    scope[fid] = grant.epoch
        pkg.frozen_scope = scope
        pkg.state = FROZEN
        pkg.frozen_at = _now()
        return pkg

    # ---------------------------------------------------------- 接收方侧
    def download(self, package_id: str, fragment_id: str) -> dict:
        """接受一次下载请求。这是唯一可能输出内容的入口，且逐字段校验：

        字段必须 (a) 落在冻结快照里，(b) 当前授权仍有效，
        (c) 当前授权代次 == 冻结代次（撤权后再授权只对新包生效）。
        """
        pkg = self.get_package(package_id)
        if pkg.state != FROZEN:
            raise Conflict("package_not_frozen", "fragments can only be taken from a frozen package")
        frag = self.get_fragment(fragment_id)
        if frag.package_id != pkg.package_id:
            raise NotFound("unknown_fragment", f"fragment {fragment_id!r} is not part of {package_id!r}")
        if frag.state == CONFIRMED:
            raise Conflict("fragment_confirmed", "a confirmed fragment is terminal")

        served, withheld = {}, {}
        for fid in frag.field_ids:
            rec = self._field(fid)
            grant = rec.grants.get(pkg.org_id)
            frozen_epoch = pkg.frozen_scope.get(fid)
            if frozen_epoch is None:
                withheld[fid] = "not_in_frozen_scope"
            elif grant is None or not grant.active:
                withheld[fid] = "revoked"
            elif grant.epoch != frozen_epoch:
                withheld[fid] = "grant_superseded"
            else:
                served[fid] = rec.content

        served_hashes = {fid: content_hash(text) for fid, text in served.items()}
        version = content_hash(json.dumps(served_hashes, sort_keys=True))
        delivery = Delivery(
            delivery_id=self._next_id("dlv"),
            fragment_id=frag.fragment_id,
            served_hashes=served_hashes,
            withheld=withheld,
            version=version,
            served_at=_now(),
        )
        frag.deliveries.append(delivery)
        frag.state = POSSIBLY_TAKEN  # 下载被接受即"可能已取走"
        return {
            "delivery_id": delivery.delivery_id,
            "fragment_id": frag.fragment_id,
            "package_id": pkg.package_id,
            "state": frag.state,
            "served": served,          # 内容只在此处、只对仍有效授权输出
            "withheld": withheld,
            "version": version,
        }

    def confirm(self, fragment_id: str, delivery_id: str, version: str) -> dict:
        """接收方确认实际接收版本。撤权后的补报取走也走这里：
        状态推进到 confirmed，待确认责任转为待删除；响应只有证据，无内容。"""
        frag = self.get_fragment(fragment_id)
        if frag.state == NOT_STARTED:
            raise Conflict("nothing_to_confirm", "no accepted download to confirm")
        if frag.state == CONFIRMED:
            raise Conflict("already_confirmed", "fragment already confirmed")
        delivery = next((d for d in frag.deliveries if d.delivery_id == delivery_id), None)
        if delivery is None:
            raise NotFound("unknown_delivery", f"no delivery {delivery_id!r} on {fragment_id!r}")
        if delivery.version != version:
            raise Conflict("version_mismatch", "reported version does not match the delivery")

        frag.state = CONFIRMED
        frag.confirmed_delivery_id = delivery_id

        converted = []
        for r in self.responsibilities.values():
            if (r.fragment_id == frag.fragment_id
                    and r.kind == PENDING_CONFIRMATION
                    and r.status == OPEN):
                r.kind = PENDING_DELETION
                r.updated_at = _now()
                r.history.append({
                    "at": _now(),
                    "event": "kind_changed",
                    "kind": PENDING_DELETION,
                    "reason": "recipient reported the fragment as actually received",
                })
                converted.append(r.responsibility_id)

        return {
            "fragment_id": frag.fragment_id,
            "state": frag.state,
            "confirmed_delivery": {   # 只回非内容证据
                "delivery_id": delivery.delivery_id,
                "version": delivery.version,
                "served_hashes": dict(delivery.served_hashes),
                "withheld": dict(delivery.withheld),
            },
            "converted_responsibilities": converted,
        }

    def not_received(self, fragment_id: str) -> dict:
        """显式不接收回执：把"可能已取走"撤销回"未开始"，
        并关闭该片段上未决的待确认责任（无删除义务）。"""
        frag = self.get_fragment(fragment_id)
        if frag.state != POSSIBLY_TAKEN:
            raise Conflict("not_possibly_taken",
                           "only an unconfirmed taken fragment can be rolled back")
        frag.state = NOT_STARTED
        closed = []
        for r in self.responsibilities.values():
            if (r.fragment_id == frag.fragment_id
                    and r.kind == PENDING_CONFIRMATION
                    and r.status == OPEN):
                r.status = CLOSED
                r.resolution = "not_received"
                r.updated_at = _now()
                r.history.append({"at": _now(), "event": "closed", "resolution": "not_received"})
                closed.append(r.responsibility_id)
        return {
            "fragment_id": frag.fragment_id,
            "state": frag.state,
            "closed_responsibilities": closed,
        }

    def ack_deletion(self, responsibility_id: str, org_id: str) -> Responsibility:
        """接收方确认已删除，关闭待删除责任。证据保留。"""
        r = self.get_responsibility(responsibility_id)
        if r.org_id != org_id:
            raise Forbidden("wrong_org", "responsibility belongs to another organisation")
        if r.kind != PENDING_DELETION:
            raise Conflict("not_a_deletion_duty", "responsibility is not pending deletion")
        if r.status != OPEN:
            raise Conflict("already_closed", "responsibility already closed")
        r.status = CLOSED
        r.resolution = "deleted"
        r.updated_at = _now()
        r.history.append({"at": _now(), "event": "closed", "resolution": "deleted"})
        return r

    # -------------------------------------------------------------- 视图
    def fragment_evidence(self, fragment_id: str) -> dict:
        """片段的非内容证据（交付哈希、版本、确认指向）。永不包含内容。"""
        frag = self.get_fragment(fragment_id)
        return {
            "fragment_id": frag.fragment_id,
            "package_id": frag.package_id,
            "state": frag.state,
            "confirmed_delivery_id": frag.confirmed_delivery_id,
            "deliveries": [
                {
                    "delivery_id": d.delivery_id,
                    "served_hashes": dict(d.served_hashes),
                    "withheld": dict(d.withheld),
                    "version": d.version,
                    "served_at": d.served_at,
                }
                for d in frag.deliveries
            ],
        }

    def list_responsibilities(self, org_id: str = None, status: str = None) -> list:
        out = []
        for r in self.responsibilities.values():
            if org_id is not None and r.org_id != org_id:
                continue
            if status is not None and r.status != status:
                continue
            out.append(r)
        return sorted(out, key=lambda r: r.responsibility_id)

    def package_payload(self, pkg: Package) -> dict:
        return {
            "package_id": pkg.package_id,
            "org_id": pkg.org_id,
            "state": pkg.state,
            "created_by": pkg.created_by,
            "frozen_scope": dict(pkg.frozen_scope),
            "frozen_at": pkg.frozen_at,
            "fragments": [self.fragment_payload(self.fragments[fid]) for fid in pkg.fragment_ids],
        }

    @staticmethod
    def fragment_payload(frag: Fragment) -> dict:
        return {
            "fragment_id": frag.fragment_id,
            "package_id": frag.package_id,
            "seq": frag.seq,
            "field_ids": list(frag.field_ids),
            "state": frag.state,
            "confirmed_delivery_id": frag.confirmed_delivery_id,
        }


def responsibility_payload(r: Responsibility) -> dict:
    return {
        "responsibility_id": r.responsibility_id,
        "org_id": r.org_id,
        "field_id": r.field_id,
        "fragment_id": r.fragment_id,
        "package_id": r.package_id,
        "kind": r.kind,
        "status": r.status,
        "resolution": r.resolution,
        "evidence": dict(r.evidence),
        "history": list(r.history),
        "created_at": r.created_at,
        "updated_at": r.updated_at,
    }
