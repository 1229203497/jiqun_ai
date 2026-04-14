"""Flask 认证中间件 + 租户注入。

使用方式：
    from src.auth_middleware import init_auth
    init_auth(app)

认证逻辑：
1. 检查 Authorization: Bearer <token> 或 Cookie: token=<token>
2. 验证 JWT → 提取 tenant_slug → 注入到线程上下文
3. 白名单路径跳过认证（登录页、静态资源、健康检查）

多租户数据隔离：
- 认证通过后，自动设置 tenant_context
- 所有下游的 get_tenant_data_dir() 调用都会返回该租户的路径
"""

from __future__ import annotations

from functools import wraps

from flask import Flask, g, jsonify, request

from src.tenant import (
    DEFAULT_TENANT_SLUG,
    set_current_tenant,
    verify_token,
)

# 不需要认证的路径前缀
AUTH_WHITELIST = [
    "/api/auth/",       # 登录/注册接口
    "/api/health",      # 健康检查
    "/",                # 前端页面
]

# 是否启用认证（可通过环境变量关闭，方便开发）
import os
AUTH_ENABLED = os.environ.get("PLATFORM_AUTH", "false").lower() in ("true", "1", "yes")


def init_auth(app: Flask):
    """初始化认证中间件。"""
    from src.tenant import ensure_admin
    ensure_admin()

    @app.before_request
    def _auth_middleware():
        # 静态资源和白名单跳过
        path = request.path
        if path == "/" or path.endswith((".html", ".css", ".js", ".ico")):
            set_current_tenant(DEFAULT_TENANT_SLUG)
            return
        for prefix in AUTH_WHITELIST:
            if path.startswith(prefix):
                set_current_tenant(DEFAULT_TENANT_SLUG)
                return

        if not AUTH_ENABLED:
            # 认证未启用时，使用默认租户
            set_current_tenant(DEFAULT_TENANT_SLUG)
            return

        # 提取 token
        token = None
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
        if not token:
            token = request.cookies.get("token")

        if not token:
            return jsonify({"error": "未登录，请先认证"}), 401

        payload = verify_token(token)
        if not payload:
            return jsonify({"error": "Token 无效或已过期"}), 401

        # 注入租户上下文
        tenant_slug = payload.get("tenant_slug", DEFAULT_TENANT_SLUG)
        set_current_tenant(tenant_slug)

        # 保存用户信息到 Flask g 对象
        g.user = {
            "user_id": payload.get("user_id"),
            "username": payload.get("username"),
            "role": payload.get("role"),
            "tenant_slug": tenant_slug,
        }
