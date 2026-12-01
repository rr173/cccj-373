"""API 层：纯标准库的路由 + 角色守卫，把 HTTP 语义映射到领域服务。

认证模型（演示用）：请求头
    X-Actor-Role: owner | manager | recipient   （拥有者 / 个案经理 / 接收方）
    X-Actor-Id:   操作者标识
    X-Org-Id:     接收方调用时必填，标识所属机构

`Api.handle()` 是无传输的入口，tests 与 http.server 适配器共用同一代码路径。
"""

from __future__ import annotations

import re

from .domain import (
    ExportService,
    DomainError,
    Forbidden,
    responsibility_payload,
)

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
    def __init__(self, service, body, role, actor, org, query):
        self.service = service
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


def _pattern(path: str) -> "re.Pattern":
    return re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", path) + "$")


class Api:
    def __init__(self, service: ExportService = None):
        self.service = service or ExportService()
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
            return e.status, {"error": {"code": e.code, "message": e.message}}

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
