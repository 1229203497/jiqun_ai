"""蜂群系统调试 Web UI — 本地服务器。"""

from __future__ import annotations

import io
import json
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flask import Flask, Response, jsonify, request, g
import queue
import secrets
import threading

from src.schema import OUTPUT_FIELDS
from src.step_log import list_runs, load_run
from src.compare import compare_quality, analyze_optimization_opportunity
from src.prompts_versioned import (
    get_prompt_history,
    get_prompt_content_with_history,
    list_prompts,
    update_prompt,
)

app = Flask(__name__)

AI_FLOW_FILE = "flow_ai_ops.yaml"
AI_FLOW_PATH = str(Path(__file__).resolve().parent.parent / "config" / AI_FLOW_FILE)

# 异步任务注册表（SSE streaming 用）
_task_registry: dict[str, dict] = {}
_task_registry_lock = threading.Lock()

# 初始化认证中间件（通过 PLATFORM_AUTH=true 启用）
from src.auth_middleware import init_auth
init_auth(app)

# --- 字段长度阈值配置（补丁4）---
FIELD_THRESHOLDS = {
    "客户背景": 20,
    "核心需求": 20,
    "市场分析": 50,
    "竞品情况": 50,
    "解决方案": 80,
    "客户价值": 30,
    "风险与建议": 30,
    "线索评分": 20,
    "客户档案": 40,
    "触达策略": 30,
    "沟通话术": 40,
    "营销内容": 40,
    "分发计划": 30,
    "机会评估": 30,
    "竞品分析": 50,
    "产品定义": 40,
    "技术规格": 50,
    "成本定价": 30,
    "开发计划": 30,
    "合规路径": 30,
    "项目概要": 20,
    "系统配置": 40,
    "技术参数表": 60,
    "报价明细": 60,
    "合同条款": 40,
    "风险与建议": 30,
    "系统健康": 30,
    "成本分析": 30,
    "优化提案": 40,
    "测试方案": 40,
    "风险评估": 30,
    "实施建议": 30,
}
DEFAULT_SHORT_THRESHOLD = 30


def _compute_run_status(run_log) -> str:
    """补丁1：统一状态判定。pass / fail / partial。"""
    qa = run_log.qa_result or {}
    qa_result = qa.get("qa_result")

    # 任何 step 是 error → fail
    if any(s.status == "error" for s in run_log.steps):
        return "fail"

    # QA 明确 fail → fail
    if qa_result == "fail":
        return "fail"

    # final_output 不完整 → partial
    if run_log.final_output:
        # 用实际字段判断（兼容不同 Flow 的 output_fields）
        total = len(run_log.final_output)
        filled = sum(1 for v in run_log.final_output.values() if v and str(v).strip())
        if total > 0 and filled < total:
            return "partial"
    elif run_log.steps:
        return "partial"

    # QA pass 且 7/7 → pass
    if qa_result == "pass":
        return "pass"

    return "partial"


def _parse_run_meta(run_log) -> dict:
    """从 run_log 和 run_id 解析元信息。"""
    # 兼容新旧 meta 格式
    run_id = run_log.run_id
    m = re.search(r"_rerun_from_(\d+)$", run_id)
    is_rerun = m is not None
    from_step = int(m.group(1)) if m else None

    # 尝试从 meta 文件读 source_run_id（新格式）
    from src.step_log import RUNS_DIR

    meta_path = RUNS_DIR / run_id / "run_meta.json"
    source_run_id = None
    prompt_versions = {}
    quality_score = None
    if meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        source_run_id = meta.get("source_run_id")
        if meta.get("from_step") is not None:
            from_step = meta["from_step"]
        # 新增：读取prompt版本和质量评分
        prompt_versions = meta.get("prompt_versions", {})
        quality_score = meta.get("quality_score")

    return {
        "run_type": "rerun" if is_rerun else "normal",
        "from_step": from_step,
        "source_run_id": source_run_id,
        "prompt_versions": prompt_versions,
        "quality_score": quality_score,
    }


def _run_summary(run_log) -> dict:
    """构建 run 摘要。"""
    meta = _parse_run_meta(run_log)
    qa = run_log.qa_result or {}
    issues = qa.get("issues", [])
    created_at = run_log.steps[0].timestamp if run_log.steps else None

    run_status = _compute_run_status(run_log)

    # final output 字段统计（兼容不同 Flow 的 output_fields）
    fo = run_log.final_output
    field_count = 0
    complete_field_count = 0
    if fo:
        for f, v in fo.items():
            field_count += 1
            val = str(v).strip() if v else ""
            thresh = FIELD_THRESHOLDS.get(f, DEFAULT_SHORT_THRESHOLD)
            if len(val) >= thresh:
                complete_field_count += 1

    step_summaries = []
    total_tokens = 0
    total_prompt_tokens = 0
    total_completion_tokens = 0
    for s in run_log.steps:
        # 输出摘要：去掉空行，截断；JSON 输出取 qa_result 字段
        preview = _make_preview(s.output, s.step_id)
        # 提取 token usage
        usage = (s.raw_response or {}).get("usage", {})
        step_tokens = usage.get("total_tokens", 0) or 0
        prompt_tokens = usage.get("prompt_tokens", 0) or 0
        completion_tokens = usage.get("completion_tokens", 0) or 0
        total_tokens += step_tokens
        total_prompt_tokens += prompt_tokens
        total_completion_tokens += completion_tokens
        step_summaries.append(
            {
                "step_index": s.step_index,
                "step_id": s.step_id,
                "agent_name": s.agent_name,
                "status": s.status,
                "source": s.source,
                "model": s.model,
                "prompt_version": s.prompt_version,
                "output_length": len(s.output),
                "output_preview": preview,
                "tokens": step_tokens,
            }
        )

    # 质量评分信息
    quality_info = meta.get("quality_score", {})

    return {
        "run_id": run_log.run_id,
        "run_type": meta["run_type"],
        "run_status": run_status,
        "flow_name": run_log.flow_name,
        "qa_result": qa.get("qa_result"),
        "quality_score": quality_info,
        "grade": quality_info.get("grade") if quality_info else None,
        "total_score": quality_info.get("total_score") if quality_info else None,
        "issues_count": len(issues),
        "task_input": run_log.task_input,
        "created_at": created_at,
        "source_run_id": meta["source_run_id"],
        "from_step": meta["from_step"],
        "step_count": len(run_log.steps),
        "has_final_output": fo is not None,
        "field_count": field_count,
        "complete_field_count": complete_field_count,
        "step_summaries": step_summaries,
        "total_tokens": total_tokens,
        "prompt_tokens": total_prompt_tokens,
        "completion_tokens": total_completion_tokens,
    }


def _make_preview(output: str, step_id: str) -> str:
    """补丁11：智能输出摘要。"""
    text = output.strip()
    # QA 步骤输出是 JSON，提取 qa_result 和质量评分
    if step_id == "qa_tech_support" and text.startswith("{"):
        try:
            parsed = json.loads(text)
            qr = parsed.get("qa_result", "?")
            ic = len(parsed.get("issues", []))
            qs = parsed.get("quality_score", {})
            grade = qs.get("grade", "?") if qs else "?"
            return f"QA: {qr}, grade: {grade}, issues: {ic}"
        except json.JSONDecodeError:
            pass
    # 其他步骤：取第一个非空行，截断80字
    for line in text.split("\n"):
        line = line.strip()
        if line and not line.startswith("---"):
            return line[:80]
    return text[:80]


# --- Routes ---


# ===== 认证 API =====

@app.route("/api/auth/login", methods=["POST"])
def api_login():
    """用户登录。"""
    from src.tenant import authenticate
    body = request.get_json() or {}
    username = body.get("username", "").strip()
    password = body.get("password", "")
    if not username or not password:
        return jsonify({"error": "用户名和密码不能为空"}), 400
    result = authenticate(username, password)
    if not result:
        return jsonify({"error": "用户名或密码错误"}), 401
    resp = jsonify(result)
    resp.set_cookie("token", result["token"], httponly=True, max_age=86400)
    return resp


@app.route("/api/auth/me")
def api_auth_me():
    """获取当前登录用户信息。"""
    user = getattr(g, "user", None)
    if not user:
        return jsonify({"authenticated": False})
    return jsonify({"authenticated": True, "user": user})


@app.route("/api/auth/logout", methods=["POST"])
def api_logout():
    resp = jsonify({"status": "ok"})
    resp.delete_cookie("token")
    return resp


@app.route("/api/admin/tenants", methods=["GET"])
def api_list_tenants():
    """列出所有租户（管理员）。"""
    from src.tenant import list_tenants
    return jsonify(list_tenants())


@app.route("/api/admin/tenants", methods=["POST"])
def api_create_tenant():
    """创建租户（管理员）。"""
    from src.tenant import create_tenant
    body = request.get_json() or {}
    name = body.get("name", "").strip()
    slug = body.get("slug", "").strip()
    if not name or not slug:
        return jsonify({"error": "name 和 slug 不能为空"}), 400
    try:
        tid = create_tenant(name, slug)
        return jsonify({"status": "created", "tenant_id": tid}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/admin/users", methods=["GET"])
def api_list_users():
    """列出用户（管理员）。"""
    from src.tenant import list_users
    return jsonify(list_users())


@app.route("/api/admin/users", methods=["POST"])
def api_create_user():
    """创建用户（管理员）。"""
    from src.tenant import create_user
    body = request.get_json() or {}
    username = body.get("username", "").strip()
    password = body.get("password", "")
    tenant_id = body.get("tenant_id")
    role = body.get("role", "user")
    display_name = body.get("display_name", "")
    if not username or not password or not tenant_id:
        return jsonify({"error": "username/password/tenant_id 必填"}), 400
    try:
        uid = create_user(username, password, tenant_id, role, display_name)
        return jsonify({"status": "created", "user_id": uid}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/health")
def api_health():
    """健康检查端点。"""
    return jsonify({"status": "ok", "version": "1.0"})


# ===== 多轮对话会话管理 =====

_SESSIONS_DIR = Path(__file__).resolve().parent.parent / "sessions"
_SESSIONS_DIR.mkdir(exist_ok=True)
AB_TESTS_DIR = Path(__file__).resolve().parent.parent / "ab_tests"
AB_TESTS_DIR.mkdir(exist_ok=True)


def _resolve_flow_config(value: str | None) -> str:
    """仅允许返回 AI运维Flow配置路径，兼容None为默认值。"""
    raw = (value or AI_FLOW_FILE).strip()
    if Path(raw).name != AI_FLOW_FILE:
        raise ValueError("目前系统仅支持 AI 运维 Flow: flow_ai_ops.yaml")
    return AI_FLOW_PATH


def _load_session(session_id: str) -> dict | None:
    p = _SESSIONS_DIR / f"{session_id}.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _save_session(session: dict) -> None:
    p = _SESSIONS_DIR / f"{session['session_id']}.json"
    p.write_text(json.dumps(session, ensure_ascii=False, indent=2), encoding="utf-8")


def _ab_test_path(test_id: str) -> Path:
    return AB_TESTS_DIR / f"{test_id}.json"


def _load_ab_test(test_id: str) -> dict | None:
    path = _ab_test_path(test_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _save_ab_test(record: dict) -> None:
    path = _ab_test_path(record["test_id"])
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")


def _list_ab_tests() -> list[dict]:
    items: list[dict] = []
    for p in sorted(AB_TESTS_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        data = _load_ab_test(p.stem)
        if data:
            items.append(data)
    return items


def _run_single_for_ab(task_input: str, config_path: str) -> str:
    from src.flow_engine import FlowEngine
    engine = FlowEngine(config_path)
    run_log = engine.run(task_input)
    return run_log.run_id


def _run_ab_task(task_id: str, task_input: str, config_a: str, config_b: str) -> None:
    record = _load_ab_test(task_id)
    if not record:
        return
    record["status"] = "running"
    record["updated_at"] = datetime.now().isoformat()
    _save_ab_test(record)

    from concurrent.futures import ThreadPoolExecutor

    def _safe_run(name: str, cfg: str) -> tuple[str | None, str | None]:
        try:
            run_id = _run_single_for_ab(task_input, cfg)
            return run_id, None
        except Exception as e:
            return None, f"{name}: {e!s}"

    run_id_a = None
    run_id_b = None
    err_a = None
    err_b = None

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = {
            executor.submit(_safe_run, "A", config_a): "A",
            executor.submit(_safe_run, "B", config_b): "B",
        }
        for future in futures:
            branch = futures[future]
            run_id, err = future.result()
            if branch == "A":
                run_id_a = run_id
                err_a = err
            else:
                run_id_b = run_id
                err_b = err

    if err_a and not err_b:
        status_error = err_a
    elif err_b and not err_a:
        status_error = err_b
    elif err_a and err_b:
        status_error = f"{err_a}; {err_b}"
    else:
        status_error = None

    record["run_id_a"] = run_id_a
    record["run_id_b"] = run_id_b
    record["updated_at"] = datetime.now().isoformat()

    if status_error:
        record["status"] = "error"
        record["error"] = status_error
        _save_ab_test(record)
        return

    if run_id_a is None or run_id_b is None:
        record["status"] = "error"
        record["error"] = "A/B 任一分支未产出 run_id"
        _save_ab_test(record)
        return

    try:
        left = load_run(run_id_a)
        right = load_run(run_id_b)
        if left is None or right is None:
            raise RuntimeError("run log 缺失")
        diff = compare_quality(left, right)
        record["status"] = "done"
        record["compare"] = diff.to_dict()
        qa_left = left.qa_result or {}
        qa_right = right.qa_result or {}
        record["quality_a"] = qa_left.get("quality_score")
        record["quality_b"] = qa_right.get("quality_score")
    except Exception as e:
        record["status"] = "error"
        record["error"] = f"对比失败: {e!s}"

    _save_ab_test(record)


@app.route("/api/chat/sessions", methods=["GET"])
def api_list_chat_sessions():
    """列出所有对话会话。"""
    sessions = []
    for p in sorted(_SESSIONS_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            s = json.loads(p.read_text(encoding="utf-8"))
            sessions.append({
                "session_id": s["session_id"],
                "config": s.get("config", ""),
                "created_at": s.get("created_at", ""),
                "turn_count": len(s.get("turns", [])),
                "last_input": s["turns"][-1]["user"] if s.get("turns") else "",
            })
        except Exception:
            pass
    return jsonify(sessions)


@app.route("/api/chat/sessions", methods=["POST"])
def api_create_chat_session():
    """创建新的对话会话。"""
    body = request.get_json() or {}
    try:
        config_path = _resolve_flow_config(body.get("config"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    session_id = secrets.token_hex(8)
    session = {
        "session_id": session_id,
        "config": Path(config_path).name,
        "created_at": datetime.now().isoformat(),
        "turns": [],
    }
    _save_session(session)
    return jsonify(session), 201


@app.route("/api/chat/sessions/<session_id>", methods=["GET"])
def api_get_chat_session(session_id: str):
    s = _load_session(session_id)
    if s is None:
        return jsonify({"error": "Session not found"}), 404
    return jsonify(s)


@app.route("/api/chat/sessions/<session_id>", methods=["DELETE"])
def api_delete_chat_session(session_id: str):
    p = _SESSIONS_DIR / f"{session_id}.json"
    if p.exists():
        p.unlink()
    return jsonify({"status": "deleted"})


@app.route("/api/chat/sessions/<session_id>/turns", methods=["POST"])
def api_chat_session_turn(session_id: str):
    """在会话中发起新一轮对话（异步，返回 task_id）。"""
    s = _load_session(session_id)
    if s is None:
        return jsonify({"error": "Session not found"}), 404

    body = request.get_json() or {}
    user_input = body.get("user_input", "").strip()
    if not user_input:
        return jsonify({"error": "user_input 不能为空"}), 400

    session_config = s.get("config")
    if session_config and Path(session_config).name != AI_FLOW_FILE:
        session_config = None
    try:
        config_path = _resolve_flow_config(body.get("config") or session_config)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    qa_version = body.get("qa_version")

    task_id = secrets.token_hex(8)
    q = queue.Queue()
    with _task_registry_lock:
        _task_registry[task_id] = {"queue": q, "status": "running", "run_id": None, "error": None}

    def _run():
        try:
            from src.flow_engine import FlowEngine
            engine = FlowEngine(config_path, qa_version=qa_version)

            # 构建多轮对话历史上下文
            prev_turns = s.get("turns", [])
            context_extra: dict = {}
            if prev_turns:
                history_parts = []
                for t in prev_turns[-3:]:  # 最近3轮
                    history_parts.append(f"用户：{t['user']}")
                    if t.get("summary"):
                        history_parts.append(f"助手摘要：{t['summary']}")
                    elif t.get("final_output"):
                        fo = t["final_output"]
                        if isinstance(fo, dict):
                            # 只取最关键字段
                            summary_fields = list(fo.items())[:3]
                            history_parts.append("助手输出（摘要）：" + "；".join(
                                f"{k}={str(v)[:100]}" for k, v in summary_fields
                            ))
                if history_parts:
                    context_extra["conversation_history"] = "\n".join(history_parts)

            def on_step_done(i, total, name, elapsed, status, output=""):
                q.put({"type": "step", "step": i, "total": total,
                       "name": name, "elapsed": round(elapsed, 1), "status": status,
                       "output": output[:4000] if output else ""})

            def on_token(step_idx, token):
                q.put({"type": "token", "step": step_idx, "content": token})

            run_log = engine.run(user_input, on_step_done=on_step_done,
                                 on_token=on_token, context_extra=context_extra)

            # 更新会话历史
            turn = {
                "user": user_input,
                "run_id": run_log.run_id,
                "timestamp": datetime.now().isoformat(),
                "final_output": run_log.final_output,
                "summary": None,
            }
            s_fresh = _load_session(session_id) or s
            s_fresh.setdefault("turns", []).append(turn)
            _save_session(s_fresh)

            q.put({"type": "done", "run_id": run_log.run_id, "session_id": session_id})
            with _task_registry_lock:
                _task_registry[task_id]["status"] = "done"
                _task_registry[task_id]["run_id"] = run_log.run_id
        except Exception as e:
            q.put({"type": "error", "message": str(e)})
            with _task_registry_lock:
                _task_registry[task_id]["status"] = "error"
                _task_registry[task_id]["error"] = str(e)

    threading.Thread(target=_run, daemon=True).start()
    return jsonify({"task_id": task_id, "status": "running"})


@app.route("/api/runs/async", methods=["POST"])
def api_run_async():
    """异步启动 Flow 并返回 task_id，通过 /api/runs/stream/<task_id> 获取进度。"""
    body = request.get_json() or {}
    task_input = body.get("task_input", "").strip()
    if not task_input:
        return jsonify({"error": "task_input 不能为空"}), 400

    try:
        config_path = _resolve_flow_config(body.get("config"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    qa_version = body.get("qa_version")
    swarm = body.get("swarm")  # 是否用蜂群编排

    task_id = secrets.token_hex(8)
    q = queue.Queue()

    with _task_registry_lock:
        _task_registry[task_id] = {
            "queue": q,
            "status": "running",
            "run_id": None,
            "error": None,
        }

    def _run():
        try:
            if swarm:
                from src.swarm_orchestrator import SwarmOrchestrator
                orch = SwarmOrchestrator("config/swarm_orchestrator.yaml")

                def on_swarm_start(sid, name):
                    q.put({"type": "swarm_start", "swarm_id": sid, "name": name})

                def on_swarm_done(sid, name, run_log):
                    run_id = run_log.run_id if run_log else None
                    score = None
                    if run_log and run_log.quality_score:
                        score = run_log.quality_score.get("total_score")
                    q.put({
                        "type": "swarm_done",
                        "swarm_id": sid,
                        "name": name,
                        "run_id": run_id,
                        "quality_score": score,
                    })

                def on_step_done(i, total, name, elapsed, status, output=""):
                    q.put({
                        "type": "step",
                        "step": i,
                        "total": total,
                        "name": name,
                        "elapsed": round(elapsed, 1),
                        "status": status,
                        "output": output[:4000] if output else "",
                    })

                session = orch.run(
                    task_input,
                    entry_swarm=swarm if swarm is not True else None,
                    on_swarm_start=on_swarm_start,
                    on_swarm_done=on_swarm_done,
                    on_step_done=on_step_done,
                )
                q.put({"type": "done", "session_id": session.session_id})
                with _task_registry_lock:
                    _task_registry[task_id]["status"] = "done"
                    _task_registry[task_id]["run_id"] = session.session_id
            else:
                from src.flow_engine import FlowEngine
                engine = FlowEngine(config_path, qa_version=qa_version)

                def on_step_done(i, total, name, elapsed, status, output=""):
                    q.put({
                        "type": "step",
                        "step": i,
                        "total": total,
                        "name": name,
                        "elapsed": round(elapsed, 1),
                        "status": status,
                        "output": output[:4000] if output else "",
                    })

                def on_token(step_idx, token):
                    q.put({"type": "token", "step": step_idx, "content": token})

                def on_step_metrics(step_idx, metrics):
                    q.put({"type": "step_metrics", "step": step_idx, **metrics})

                run_log = engine.run(task_input, on_step_done=on_step_done,
                                     on_token=on_token, on_step_metrics=on_step_metrics)
                q.put({"type": "done", "run_id": run_log.run_id})
                with _task_registry_lock:
                    _task_registry[task_id]["status"] = "done"
                    _task_registry[task_id]["run_id"] = run_log.run_id

        except Exception as e:
            q.put({"type": "error", "message": str(e)})
            with _task_registry_lock:
                _task_registry[task_id]["status"] = "error"
                _task_registry[task_id]["error"] = str(e)

    t = threading.Thread(target=_run, daemon=True)
    t.start()

    return jsonify({"task_id": task_id, "status": "running"})


@app.route("/api/runs/stream/<task_id>")
def api_stream_run(task_id: str):
    """SSE 端点：实时推送 Flow/Swarm 执行进度。

    客户端用法:
        const source = new EventSource(`/api/runs/stream/${taskId}`);
        source.onmessage = (e) => { const event = JSON.parse(e.data); ... };
    """
    with _task_registry_lock:
        task = _task_registry.get(task_id)
    if not task:
        return jsonify({"error": "task 不存在"}), 404

    def generate():
        q = task["queue"]
        # 心跳保持连接
        heartbeat_interval = 15  # seconds
        while True:
            try:
                event = q.get(timeout=heartbeat_interval)
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                if event.get("type") in ("done", "error"):
                    break
            except queue.Empty:
                # 心跳包，防止代理超时断连
                yield "data: {\"type\": \"heartbeat\"}\n\n"

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # 关闭 nginx 缓冲
        },
    )


@app.route("/api/runs/stream/<task_id>/status")
def api_task_status(task_id: str):
    """查询异步任务状态（轮询备用接口）。"""
    with _task_registry_lock:
        task = _task_registry.get(task_id)
    if not task:
        return jsonify({"error": "task 不存在"}), 404
    return jsonify({
        "task_id": task_id,
        "status": task["status"],
        "run_id": task.get("run_id"),
        "error": task.get("error"),
    })


@app.route("/api/runs")
def api_runs():
    runs = []
    for run_id in list_runs():
        try:
            run_log = load_run(run_id)
            if run_log is None:
                continue
            runs.append(_run_summary(run_log))
        except Exception:
            # 补丁6：文件损坏时跳过，不崩溃
            runs.append(
                {
                    "run_id": run_id,
                    "run_type": "unknown",
                    "run_status": "error",
                    "qa_result": None,
                    "quality_score": None,
                    "grade": None,
                    "total_score": None,
                    "issues_count": 0,
                    "task_input": "(文件损坏或不完整)",
                    "created_at": None,
                    "source_run_id": None,
                    "from_step": None,
                    "step_count": 0,
                    "has_final_output": False,
                    "field_count": 0,
                    "complete_field_count": 0,
                    "step_summaries": [],
                }
            )
    return jsonify(runs)


@app.route("/api/analytics")
def api_analytics():
    """聚合分析端点：运行质量趋势、Token消耗、成功率、维度分析。"""
    from datetime import datetime, timedelta
    days = int(request.args.get("days", 7))
    flow_filter = request.args.get("flow")

    cutoff = datetime.now() - timedelta(days=days)
    run_ids = list_runs()

    # 过滤日期窗口和flow（加载摘要数据）
    filtered = []
    for run_id in run_ids:
        try:
            run_log = load_run(run_id)
            if run_log is None:
                continue
            r = _run_summary(run_log)
        except Exception:
            continue
        ts = r.get("created_at") or ""
        try:
            run_dt = datetime.fromisoformat(ts)
        except Exception:
            run_dt = datetime.now()
        if run_dt < cutoff:
            continue
        if flow_filter and r.get("flow_name") != flow_filter:
            continue
        filtered.append((r, run_dt))

    # 日期分组
    daily: dict[str, dict] = {}
    for r, dt in filtered:
        day = dt.strftime("%m/%d")
        if day not in daily:
            daily[day] = {"date": day, "count": 0, "pass_count": 0, "scores": []}
        daily[day]["count"] += 1
        if r.get("run_status") == "pass":
            daily[day]["pass_count"] += 1
        score = r.get("total_score")
        if score is not None:
            daily[day]["scores"].append(float(score))

    # 生成最近N天（补零）
    daily_runs = []
    for i in range(days - 1, -1, -1):
        d = (datetime.now() - timedelta(days=i)).strftime("%m/%d")
        entry = daily.get(d, {"date": d, "count": 0, "pass_count": 0, "scores": []})
        scores = entry.get("scores", [])
        daily_runs.append({
            "date": d,
            "count": entry["count"],
            "pass_count": entry["pass_count"],
            "avg_score": round(sum(scores) / len(scores), 2) if scores else None,
        })

    # 等级分布
    grade_dist: dict[str, int] = {}
    # 维度均值
    dim_sums: dict[str, list[float]] = {}
    # Flow 统计
    flow_stats: dict[str, dict] = {}
    # Top issues
    issue_counts: dict[str, int] = {}
    # Token 统计
    total_tokens = 0
    token_by_flow: dict[str, int] = {}

    total_pass = 0
    scores_all: list[float] = []

    for r, _ in filtered:
        grade = r.get("grade")
        if grade:
            grade_dist[grade] = grade_dist.get(grade, 0) + 1

        score = r.get("total_score")
        if score is not None:
            scores_all.append(float(score))

        if r.get("run_status") == "pass":
            total_pass += 1

        fname = r.get("flow_name", "unknown")
        if fname not in flow_stats:
            flow_stats[fname] = {"runs": 0, "pass": 0, "scores": []}
        flow_stats[fname]["runs"] += 1
        if r.get("run_status") == "pass":
            flow_stats[fname]["pass"] += 1
        if score is not None:
            flow_stats[fname]["scores"].append(float(score))

        # 从 qa_result 提取维度分数和 issues
        qa = r.get("qa_result") or {}
        if isinstance(qa, dict):
            dim_scores = qa.get("scores") or {}
            if isinstance(dim_scores, dict):
                for dim, val in dim_scores.items():
                    if dim not in dim_sums:
                        dim_sums[dim] = []
                    try:
                        dim_sums[dim].append(float(val))
                    except Exception:
                        pass
            issues = qa.get("issues") or []
            if isinstance(issues, list):
                for issue in issues:
                    dim = None
                    if isinstance(issue, dict):
                        dim = issue.get("dimension")
                    elif isinstance(issue, str):
                        dim = issue
                    if dim:
                        issue_counts[dim] = issue_counts.get(dim, 0) + 1

        # Token 统计（从 step_summaries）
        run_tokens = r.get("total_tokens") or 0
        total_tokens += int(run_tokens)
        token_by_flow[fname] = token_by_flow.get(fname, 0) + int(run_tokens)

    n = len(filtered)
    avg_score = round(sum(scores_all) / len(scores_all), 2) if scores_all else None
    pass_rate = round(total_pass / n * 100, 1) if n > 0 else 0.0

    dimension_avg = {
        dim: round(sum(vals) / len(vals), 2)
        for dim, vals in dim_sums.items() if vals
    }

    flow_stats_out = {}
    for fname, fs in flow_stats.items():
        sc = fs["scores"]
        flow_stats_out[fname] = {
            "runs": fs["runs"],
            "pass_rate": round(fs["pass"] / fs["runs"] * 100, 1) if fs["runs"] else 0,
            "avg_score": round(sum(sc) / len(sc), 2) if sc else None,
        }

    top_issues = sorted(
        [{"dimension": d, "count": c} for d, c in issue_counts.items()],
        key=lambda x: x["count"], reverse=True,
    )[:8]

    return jsonify({
        "summary": {
            "total_runs": n,
            "pass_rate": pass_rate,
            "avg_score": avg_score,
            "avg_tokens_per_run": round(total_tokens / n) if n else 0,
        },
        "daily_runs": daily_runs,
        "grade_distribution": grade_dist,
        "dimension_avg": dimension_avg,
        "token_stats": {
            "total": total_tokens,
            "avg_per_run": round(total_tokens / n) if n else 0,
            "by_flow": token_by_flow,
        },
        "flow_stats": flow_stats_out,
        "top_issues": top_issues,
    })


@app.route("/api/runs/<run_id>")
def api_run_detail(run_id: str):
    try:
        run_log = load_run(run_id)
    except Exception as e:
        return jsonify({"error": f"加载失败: {e!s}"}), 500
    if run_log is None:
        return jsonify({"error": f"Run {run_id} 不存在"}), 404

    meta = _parse_run_meta(run_log)
    steps = []
    for s in run_log.steps:
        step_data = {
            "step_index": s.step_index,
            "step_id": s.step_id,
            "agent_name": s.agent_name,
            "timestamp": s.timestamp,
            "model": s.model,
            "status": s.status,
            "source": s.source,
            "prompt_version": s.prompt_version,
            "quality_score": s.quality_score,
            "system_prompt": s.system_prompt,
            "rendered_context": s.rendered_context,
            "input": s.input,
            "output": s.output,
            "output_length": len(s.output),
            "raw_response": s.raw_response,
        }
        steps.append(step_data)

    return jsonify(
        {
            "run_id": run_log.run_id,
            "run_type": meta["run_type"],
            "run_status": _compute_run_status(run_log),
            "source_run_id": meta["source_run_id"],
            "from_step": meta["from_step"],
            "prompt_versions": meta["prompt_versions"],
            "quality_score": meta["quality_score"],
            "task_input": run_log.task_input,
            "flow_name": run_log.flow_name,
            "steps": steps,
            "final_output": run_log.final_output,
            "qa_result": run_log.qa_result,
            "field_thresholds": FIELD_THRESHOLDS,
        }
    )


@app.route("/api/runs/<run_id>/steps/<int:step_index>")
def api_step_detail(run_id: str, step_index: int):
    try:
        run_log = load_run(run_id)
    except Exception as e:
        return jsonify({"error": f"加载失败: {e!s}"}), 500
    if run_log is None:
        return jsonify({"error": f"Run {run_id} 不存在"}), 404
    if step_index < 0 or step_index >= len(run_log.steps):
        return jsonify(
            {"error": f"Step {step_index} 不存在 (共 {len(run_log.steps)} 步)"}
        ), 404

    s = run_log.steps[step_index]
    return jsonify(
        {
            "step_index": s.step_index,
            "step_id": s.step_id,
            "agent_name": s.agent_name,
            "timestamp": s.timestamp,
            "model": s.model,
            "status": s.status,
            "source": s.source,
            "prompt_version": s.prompt_version,
            "quality_score": s.quality_score,
            "system_prompt": s.system_prompt,
            "rendered_context": s.rendered_context,
            "input": s.input,
            "output": s.output,
            "output_length": len(s.output),
            "raw_response": s.raw_response,
        }
    )


# ===== 单 Flow 运行 API =====

import threading as _threading

_run_threads: dict[str, _threading.Thread] = {}
_flow_semaphore = _threading.Semaphore(2)  # 最多 2 个 Flow 同时执行


@app.route("/api/run", methods=["POST"])
def api_run_flow():
    """启动单个 Flow 运行（异步）。

    Request body:
    {
        "task_input": "客户需求描述",
    "config": "config/flow_ai_ops.yaml",  // 必填
        "provider": "zhipu"                     // 可选
    }
    """
    body = request.get_json() or {}
    task_input = body.get("task_input", "").strip()
    if not task_input:
        return jsonify({"error": "task_input 不能为空"}), 400

    try:
        config_path = _resolve_flow_config(body.get("config"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    provider = body.get("provider")

    from src.flow_engine import FlowEngine

    engine = FlowEngine(config_path, provider=provider)

    # 预生成 run_id 用于前端轮询
    from datetime import datetime as _dt

    run_id_prefix = _dt.now().strftime("%Y%m%d_%H%M%S")

    def _run():
        acquired = _flow_semaphore.acquire(timeout=5)
        if not acquired:
            return  # 并发数已满，静默退出
        try:
            engine.run(task_input)
        except Exception as e:
            import traceback
            traceback.print_exc()
        finally:
            _flow_semaphore.release()

    t = _threading.Thread(target=_run, daemon=True)
    t.start()
    _run_threads[run_id_prefix] = t

    return jsonify({
        "status": "started",
        "run_id_prefix": run_id_prefix,
        "config": body.get("config", ""),
        "task_input": task_input,
    }), 202


@app.route("/api/runs/<run_id>/final-output", methods=["PUT"])
def api_edit_final_output(run_id: str):
    """手动编辑最终输出（Human-in-the-loop）。

    Request body:
    {
        "final_output": {"字段名": "编辑后内容", ...},
        "edit_note": "修改原因（可选）"
    }
    """
    run_log = load_run(run_id)
    if run_log is None:
        return jsonify({"error": f"Run {run_id} not found"}), 404

    body = request.get_json() or {}
    new_output = body.get("final_output")
    if not new_output or not isinstance(new_output, dict):
        return jsonify({"error": "final_output 必须是非空 dict"}), 400

    edit_note = body.get("edit_note", "")

    from src.step_log import RUNS_DIR, save_final_output

    # 保存编辑前的版本作为备份
    run_dir = RUNS_DIR / run_id
    backup_path = run_dir / "final_output_before_edit.json"
    orig_path = run_dir / "final_output.json"
    if orig_path.exists() and not backup_path.exists():
        import shutil
        shutil.copy2(orig_path, backup_path)

    # 保存编辑后的版本
    save_final_output(run_id, new_output, run_log.qa_result)

    # 记录编辑历史到 run_meta
    meta_path = run_dir / "run_meta.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    else:
        meta = {}
    edits = meta.get("manual_edits", [])
    edits.append({
        "timestamp": datetime.now().isoformat(),
        "edit_note": edit_note,
        "fields_changed": list(new_output.keys()),
    })
    meta["manual_edits"] = edits
    meta["has_manual_edit"] = True
    meta_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    return jsonify({
        "status": "saved",
        "run_id": run_id,
        "fields_saved": len(new_output),
        "backup": backup_path.name,
    })


# ---------------------------------------------------------------------------
# Human Feedback / Annotation
# ---------------------------------------------------------------------------

def _feedback_path(run_id: str) -> Path:
    from src.step_log import RUNS_DIR
    return RUNS_DIR / run_id / "feedback.json"


@app.route("/api/runs/<run_id>/feedback", methods=["GET"])
def api_get_feedback(run_id: str):
    """获取某次运行的人工标注。"""
    fp = _feedback_path(run_id)
    if not fp.exists():
        return jsonify(None)
    return jsonify(json.loads(fp.read_text(encoding="utf-8")))


@app.route("/api/runs/<run_id>/feedback", methods=["POST"])
def api_post_feedback(run_id: str):
    """提交或更新人工标注。

    Body: {
        "rating": 1-5,
        "thumb": "up" | "down",
        "comment": "",
        "dimension_ratings": {"完整性": 4, ...},
        "tags": ["数据准确", ...]
    }
    """
    from src.step_log import RUNS_DIR
    run_dir = RUNS_DIR / run_id
    if not run_dir.exists():
        return jsonify({"error": f"Run {run_id} 不存在"}), 404

    body = request.get_json() or {}
    feedback = {
        "run_id": run_id,
        "rating": body.get("rating"),           # 1-5
        "thumb": body.get("thumb"),             # "up" | "down"
        "comment": body.get("comment", ""),
        "dimension_ratings": body.get("dimension_ratings", {}),
        "tags": body.get("tags", []),
        "annotator": "human",
        "created_at": datetime.now().isoformat(),
    }
    fp = _feedback_path(run_id)
    fp.write_text(json.dumps(feedback, ensure_ascii=False, indent=2), encoding="utf-8")
    return jsonify({"status": "saved", "run_id": run_id})


@app.route("/api/feedback", methods=["GET"])
def api_list_feedback():
    """列出所有人工标注（供分析看板使用）。

    Query params:
        flow: 按 flow_name 过滤
        days: 最近 N 天（默认 30）
    """
    from src.step_log import RUNS_DIR, list_runs
    flow_filter = request.args.get("flow")
    days = int(request.args.get("days", 30))

    from datetime import timedelta
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()

    results = []
    for run_id in list_runs():
        fp = _feedback_path(run_id)
        if not fp.exists():
            continue
        fb = json.loads(fp.read_text(encoding="utf-8"))
        if fb.get("created_at", "") < cutoff:
            continue
        # 附上 flow_name
        try:
            run_log = load_run(run_id)
            if run_log is None:
                continue
            fb["flow_name"] = run_log.flow_name
            if flow_filter and run_log.flow_name != flow_filter:
                continue
        except Exception:
            continue
        results.append(fb)

    results.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return jsonify(results)


@app.route("/api/runs/<run_id>/quality")
def api_run_quality(run_id: str):
    """获取运行质量详情"""
    try:
        run_log = load_run(run_id)
    except Exception as e:
        return jsonify({"error": f"加载失败: {e!s}"}), 500
    if run_log is None:
        return jsonify({"error": f"Run {run_id} 不存在"}), 404

    analysis = analyze_optimization_opportunity(run_log)

    return jsonify(
        {
            "run_id": run_id,
            "analysis": analysis,
            "quality_score": run_log.quality_score,
            "prompt_versions": run_log.prompt_versions,
        }
    )


@app.route("/api/compare")
def api_compare():
    left_id = request.args.get("left")
    right_id = request.args.get("right")
    if not left_id or not right_id:
        return jsonify({"error": "需要 left 和 right 参数"}), 400

    try:
        left = load_run(left_id)
        right = load_run(right_id)
    except Exception as e:
        return jsonify({"error": f"加载失败: {e!s}"}), 500
    if left is None:
        return jsonify({"error": f"Run {left_id} 不存在"}), 404
    if right is None:
        return jsonify({"error": f"Run {right_id} 不存在"}), 404

    # 补丁3：按 step_index 对齐
    max_steps = max(len(left.steps), len(right.steps))
    step_diff = []
    for i in range(max_steps):
        ls = left.steps[i] if i < len(left.steps) else None
        rs = right.steps[i] if i < len(right.steps) else None
        step_diff.append(
            {
                "step_index": i,
                "left": _step_cmp_data(ls) if ls else None,
                "right": _step_cmp_data(rs) if rs else None,
            }
        )

    lqa = left.qa_result or {}
    rqa = right.qa_result or {}

    return jsonify(
        {
            "left": {
                "run_id": left_id,
                "final_output": left.final_output,
                "qa_result": lqa,
            },
            "right": {
                "run_id": right_id,
                "final_output": right.final_output,
                "qa_result": rqa,
            },
            "step_diff": step_diff,
            "field_thresholds": FIELD_THRESHOLDS,
        }
    )


@app.route("/api/compare/quality")
def api_compare_quality():
    """质量对比API"""
    left_id = request.args.get("left")
    right_id = request.args.get("right")
    if not left_id or not right_id:
        return jsonify({"error": "需要 left 和 right 参数"}), 400

    try:
        left = load_run(left_id)
        right = load_run(right_id)
    except Exception as e:
        return jsonify({"error": f"加载失败: {e!s}"}), 500
    if left is None:
        return jsonify({"error": f"Run {left_id} 不存在"}), 404
    if right is None:
        return jsonify({"error": f"Run {right_id} 不存在"}), 404

    diff = compare_quality(left, right)
    return jsonify(diff.to_dict())


@app.route("/api/ab-tests")
def api_list_ab_tests():
    """列出 AB 测试任务。"""
    return jsonify(_list_ab_tests())


@app.route("/api/ab-tests/<test_id>")
def api_get_ab_test(test_id: str):
    """获取单条 AB 测试记录。"""
    record = _load_ab_test(test_id)
    if record is None:
        return jsonify({"error": "AB 测试不存在"}), 404
    return jsonify(record)


@app.route("/api/ab-tests", methods=["POST"])
def api_create_ab_test():
    """创建 AB 测试任务（并发跑两条运行），返回 test_id。"""
    body = request.get_json() or {}
    task = body.get("task", "").strip()
    if not task:
        return jsonify({"error": "task 不能为空"}), 400

    try:
        config_a = _resolve_flow_config(body.get("config_a"))
        config_b = _resolve_flow_config(body.get("config_b"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    from datetime import datetime as _dt

    test_id = f"ab_{_dt.now().strftime('%Y%m%d_%H%M%S_%f')}"
    record = {
        "test_id": test_id,
        "task": task,
        "config_a": Path(config_a).name,
        "config_b": Path(config_b).name,
        "status": "pending",
        "created_at": datetime.now().isoformat(),
        "updated_at": datetime.now().isoformat(),
        "run_id_a": None,
        "run_id_b": None,
        "error": None,
        "compare": None,
        "quality_a": None,
        "quality_b": None,
    }
    _save_ab_test(record)
    threading.Thread(
        target=_run_ab_task, args=(test_id, task, config_a, config_b), daemon=True
    ).start()
    return jsonify({"test_id": test_id, "status": "pending"}), 202


def _step_cmp_data(s) -> dict:
    return {
        "agent_name": s.agent_name,
        "status": s.status,
        "source": s.source,
        "model": s.model,
        "prompt_version": s.prompt_version,
        "output_length": len(s.output),
        "output_preview": _make_preview(s.output, s.step_id),
    }


# --- Prompt版本管理API ---


@app.route("/api/prompts")
def api_prompts_list():
    """列出所有Prompt及其版本、角色名、所属Flow"""
    prompts = list_prompts()
    return jsonify({"prompts": prompts})


@app.route("/api/prompts/grouped")
def api_prompts_grouped():
    """按蜂群分组列出 Prompt Agent，供前端分组展示。"""
    from src.prompt_composer import RUNTIME_PROMPTS_DIR

    swarm_config_path = CONFIG_DIR / "swarm_orchestrator.yaml"
    if not swarm_config_path.exists():
        return jsonify({"swarms": [], "ungrouped": []})

    with open(swarm_config_path, encoding="utf-8") as f:
        swarm_cfg = yaml.safe_load(f) or {}

    swarms = []
    grouped_keys: set = set()
    _app_root = Path(__file__).resolve().parent.parent

    for swarm in swarm_cfg.get("swarms", []):
        flow_rel = swarm.get("config", "")
        flow_path = _app_root / flow_rel
        if not flow_path.exists():
            continue
        with open(flow_path, encoding="utf-8") as f:
            flow_cfg = yaml.safe_load(f) or {}

        agents = []
        for step in flow_cfg.get("steps", []):
            key = step.get("id") or step.get("prompt_key", "")
            display_name = step.get("name", key)
            if key:
                agents.append({"key": key, "display_name": display_name})
                grouped_keys.add(key)

        swarms.append({"id": swarm["id"], "name": swarm["name"], "agents": agents})

    # 不属于任何蜂群的 agent（在 runtime_prompts 下但未出现在任何 flow 的 steps 中）
    ungrouped = []
    if RUNTIME_PROMPTS_DIR.exists():
        for d in sorted(RUNTIME_PROMPTS_DIR.iterdir()):
            if d.is_dir() and not d.name.startswith(".") and d.name not in grouped_keys:
                ungrouped.append(d.name)

    return jsonify({"swarms": swarms, "ungrouped": ungrouped})


@app.route("/api/prompts/upgrades")
def api_prompt_upgrades():
    """列出所有待处理的升级提案。"""
    from src.prompt_composer import list_upgrade_proposals
    return jsonify({"proposals": list_upgrade_proposals()})


@app.route("/api/prompts/upgrades/check", methods=["POST"])
def api_prompt_upgrade_check():
    """运行升级检查（对比代码最新版与 runtime_prompts）。"""
    from src.prompt_composer import upgrade_prompts
    result = upgrade_prompts()
    return jsonify(result)


@app.route("/api/prompts/<key>/files")
def api_prompt_files(key: str):
    """获取 Agent 的 4 个结构化文件（IDENTITY/SOUL/AGENTS/USER）。"""
    from src.prompt_composer import get_prompt_file, PROMPT_FILES, RUNTIME_PROMPTS_DIR
    agent_dir = RUNTIME_PROMPTS_DIR / key
    if not agent_dir.exists():
        return jsonify({"error": f"Agent '{key}' 没有 runtime_prompts 目录"}), 404
    files = {}
    for f in PROMPT_FILES:
        files[f] = get_prompt_file(key, f)
    return jsonify({"key": key, "files": files})


@app.route("/api/prompts/<key>/files/<filename>", methods=["PUT"])
def api_prompt_file_save(key: str, filename: str):
    """保存单个 prompt 文件。"""
    from src.prompt_composer import save_prompt_file, PROMPT_FILES
    if filename not in PROMPT_FILES:
        return jsonify({"error": f"无效文件名，必须是: {PROMPT_FILES}"}), 400
    body = request.get_json() or {}
    content = body.get("content", "")
    save_prompt_file(key, filename, content)
    return jsonify({"status": "saved", "key": key, "filename": filename, "length": len(content)})


@app.route("/api/prompts/<key>/files/<filename>/accept", methods=["POST"])
def api_prompt_accept_proposal(key: str, filename: str):
    """采纳升级提案。"""
    from src.prompt_composer import accept_proposal
    if accept_proposal(key, filename):
        return jsonify({"status": "accepted", "key": key, "filename": filename})
    return jsonify({"error": "提案不存在"}), 404


@app.route("/api/prompts/<key>/files/<filename>/reject", methods=["POST"])
def api_prompt_reject_proposal(key: str, filename: str):
    """驳回升级提案。"""
    from src.prompt_composer import reject_proposal
    if reject_proposal(key, filename):
        return jsonify({"status": "rejected", "key": key, "filename": filename})
    return jsonify({"error": "提案不存在"}), 404


@app.route("/api/prompts/<key>/versions")
def api_prompt_versions(key: str):
    """获取Prompt版本历史（含content）"""
    history = get_prompt_history(key)
    if not history:
        return jsonify({"error": f"Prompt '{key}' 不存在"}), 404
    return jsonify({
        "key": key,
        "current_version": history[-1].version if history else "unknown",
        "versions": [v.to_dict(include_content=True) for v in history],
    })


@app.route("/api/prompts/<key>", methods=["GET"])
def api_prompt_get(key: str):
    """获取Prompt当前内容 + 版本历史"""
    try:
        data = get_prompt_content_with_history(key)
    except KeyError:
        return jsonify({"error": f"Prompt '{key}' 不存在"}), 404
    return jsonify(data)


@app.route("/api/prompts/<key>", methods=["PUT"])
def api_prompt_update(key: str):
    """更新Prompt内容，创建新版本并持久化。

    Request body:
    {
        "content": "新的prompt内容",
        "reason": "修改原因",
        "author": "user"  // 可选
    }
    """
    body = request.get_json() or {}
    content = body.get("content", "").strip()
    if not content:
        return jsonify({"error": "content 不能为空"}), 400

    reason = body.get("reason", "Web编辑器修改")
    author = body.get("author", "user")

    try:
        new_version = update_prompt(key, content, reason, author)
    except KeyError as e:
        return jsonify({"error": str(e)}), 404

    updated = get_prompt_content_with_history(key)
    return jsonify({
        "status": "saved",
        "key": key,
        "new_version": new_version,
        "current_content_length": len(content),
        "versions_count": len(updated["versions"]),
    })


# --- 补丁8：下载/导出 ---


@app.route("/api/runs/<run_id>/export/final")
def export_final(run_id: str):
    run_log = load_run(run_id)
    if run_log is None or run_log.final_output is None:
        return jsonify({"error": "无最终输出"}), 404
    data = json.dumps(run_log.final_output, ensure_ascii=False, indent=2)
    return Response(
        data,
        mimetype="application/json",
        headers={
            "Content-Disposition": f"attachment; filename={run_id}_final_output.json"
        },
    )


@app.route("/api/runs/<run_id>/steps/<int:step_index>/export/prompt")
def export_prompt(run_id: str, step_index: int):
    run_log = load_run(run_id)
    if run_log is None or step_index >= len(run_log.steps):
        return jsonify({"error": "不存在"}), 404
    s = run_log.steps[step_index]
    return Response(
        s.system_prompt,
        mimetype="text/plain",
        headers={
            "Content-Disposition": f"attachment; filename={run_id}_step{step_index}_prompt.txt"
        },
    )


@app.route("/api/runs/<run_id>/steps/<int:step_index>/export/output")
def export_output(run_id: str, step_index: int):
    run_log = load_run(run_id)
    if run_log is None or step_index >= len(run_log.steps):
        return jsonify({"error": "不存在"}), 404
    s = run_log.steps[step_index]
    return Response(
        s.output,
        mimetype="text/plain",
        headers={
            "Content-Disposition": f"attachment; filename={run_id}_step{step_index}_output.txt"
        },
    )


@app.route("/api/compare/export")
def export_compare():
    left_id = request.args.get("left")
    right_id = request.args.get("right")
    if not left_id or not right_id:
        return jsonify({"error": "需要 left 和 right 参数"}), 400
    # 复用 compare API
    with app.test_request_context(f"/api/compare?left={left_id}&right={right_id}"):
        resp = api_compare()
        if isinstance(resp, tuple):
            return resp
        data = resp.get_json()
    return Response(
        json.dumps(data, ensure_ascii=False, indent=2),
        mimetype="application/json",
        headers={
            "Content-Disposition": f"attachment; filename=compare_{left_id}_vs_{right_id}.json"
        },
    )


# --- 优化闭环API ---


@app.route("/api/runs/<run_id>/optimize/trigger")
def api_optimize_trigger(run_id: str):
    """检查是否需要优化（触发阈值检测）"""
    try:
        run_log = load_run(run_id)
    except Exception as e:
        return jsonify({"error": f"加载失败: {e!s}"}), 500
    if run_log is None:
        return jsonify({"error": f"Run {run_id} 不存在"}), 404

    analysis = analyze_optimization_opportunity(run_log)
    return jsonify(analysis)


@app.route("/api/runs/<run_id>/optimize/apply", methods=["POST"])
def api_optimize_apply(run_id: str):
    """应用优化建议，生成Prompt新版本并重跑

    请求体:
    {
        "suggestion_indices": [0, 1],  # 要应用的建议索引（可选，默认全部）
        "from_step": 0,  # 从哪一步开始重跑（可选，默认0）
        "author": "user"  # 修改人（可选）
    }
    """
    try:
        run_log = load_run(run_id)
    except Exception as e:
        return jsonify({"error": f"加载失败: {e!s}"}), 500
    if run_log is None:
        return jsonify({"error": f"Run {run_id} 不存在"}), 404

    data = request.get_json() or {}
    suggestion_indices = data.get("suggestion_indices", [])
    from_step = data.get("from_step", 0)
    author = data.get("author", "user")

    # 获取优化建议
    analysis = analyze_optimization_opportunity(run_log)
    if not analysis.get("has_data"):
        return jsonify({"error": "无优化建议数据"}), 400

    if not analysis.get("needs_optimization"):
        return jsonify(
            {
                "error": "未达到优化触发阈值",
                "message": analysis.get("trigger_reason", "质量良好"),
                "analysis": analysis,
            }
        ), 400

    suggestions = []
    for step_sugs in analysis.get("suggestions_by_step", {}).values():
        suggestions.extend(step_sugs)

    if not suggestions:
        return jsonify({"error": "无可用优化建议"}), 400

    # 选择要应用的建议
    if suggestion_indices:
        selected_sugs = [
            suggestions[i] for i in suggestion_indices if 0 <= i < len(suggestions)
        ]
    else:
        selected_sugs = suggestions

    if not selected_sugs:
        return jsonify({"error": "未选择有效的建议"}), 400

    # 按target_step分组
    from collections import defaultdict

    step_changes = defaultdict(list)
    for sug in selected_sugs:
        step = sug.get("target_step", "unknown")
        step_changes[step].append(sug)

    # 更新prompts（生成新版本）
    updated_prompts = []
    from src.prompts_versioned import update_prompt, get_prompt

    for step_id, changes in step_changes.items():
        try:
            # 构建修改原因
            reasons = [f"{c.get('issue', '')}" for c in changes]
            change_reason = f"优化闭环: {', '.join(reasons[:2])}"
            if len(reasons) > 2:
                change_reason += f" 等{len(reasons)}项改进"

            # 获取当前prompt并修改（简化版：在prompt末尾添加改进提示）
            current_prompt = get_prompt(step_id)
            # 这里可以根据suggestion智能修改prompt，目前采用标记方式
            new_prompt = current_prompt + f"\n\n# 优化改进 ({change_reason})\n"

            # 创建新版本
            new_version = update_prompt(step_id, new_prompt, change_reason, author)
            updated_prompts.append(
                {
                    "step_id": step_id,
                    "old_version": get_prompt(
                        step_id, version="v" + str(int(new_version[1:]) - 1)
                    )
                    if new_version != "v1"
                    else None,
                    "new_version": new_version,
                    "changes": len(changes),
                }
            )
        except Exception as e:
            return jsonify({"error": f"更新prompt失败 ({step_id}): {e!s}"}), 500

    # 执行重跑
    from src.flow_engine import FlowEngine

    config_path = _resolve_config_path(run_id)

    try:
        engine = FlowEngine(config_path)
        new_run_log = engine.rerun_from(
            run_id=run_id,
            from_step=from_step,
            on_step_done=lambda i, total, name, elapsed, status: print(
                f"  [{i + 1}/{total}] {name} ... {status}"
            ),
        )
    except Exception as e:
        return jsonify({"error": f"重跑失败: {e!s}"}), 500

    # 返回结果
    return jsonify(
        {
            "success": True,
            "original_run_id": run_id,
            "new_run_id": new_run_log.run_id,
            "updated_prompts": updated_prompts,
            "from_step": from_step,
            "trigger_analysis": {
                "needs_optimization": analysis["needs_optimization"],
                "trigger_reason": analysis["trigger_reason"],
                "old_grade": analysis["grade"],
                "old_total_score": analysis["total_score"],
            },
            "new_qa_result": new_run_log.qa_result.get("qa_result")
            if new_run_log.qa_result
            else None,
            "new_quality_score": new_run_log.quality_score,
            "comparison_url": f"/api/compare?left={run_id}&right={new_run_log.run_id}",
        }
    )


# ===== Flow 配置管理 API =====

import yaml

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


@app.route("/api/flows")
def api_list_flows():
    """列出所有可用 Flow 配置文件。"""
    filepath = CONFIG_DIR / AI_FLOW_FILE
    if not filepath.exists():
        return jsonify([])
    try:
        with open(filepath, encoding="utf-8") as fh:
            config = yaml.safe_load(fh)
    except Exception:
        return jsonify([])
    return jsonify([{
        "filename": filepath.name,
        "flow_name": config.get("flow_name", filepath.stem),
        "steps_count": len(config.get("steps", [])),
        "default_model": config.get("default_model", ""),
        "qa_version": config.get("qa_version", ""),
    }])


@app.route("/api/flows/<filename>")
def api_get_flow(filename):
    """获取指定 Flow 配置详情。"""
    if filename != AI_FLOW_FILE:
        return jsonify({"error": f"仅支持 Flow: {AI_FLOW_FILE}"}), 404
    filepath = CONFIG_DIR / filename
    if not filepath.exists():
        return jsonify({"error": f"Flow '{filename}' not found"}), 404
    with open(filepath, encoding="utf-8") as f:
        config = yaml.safe_load(f)
    return jsonify(config)


@app.route("/api/flows/<filename>", methods=["PUT"])
def api_update_flow(filename):
    """保存修改后的 Flow 配置。"""
    if filename != AI_FLOW_FILE:
        return jsonify({"error": f"仅支持编辑 Flow: {AI_FLOW_FILE}"}), 400
    filepath = CONFIG_DIR / filename
    if not filepath.exists():
        return jsonify({"error": f"Flow '{filename}' not found"}), 404

    data = request.get_json()
    if not data:
        return jsonify({"error": "No data provided"}), 400

    # 基本校验
    if "steps" not in data or not isinstance(data["steps"], list):
        return jsonify({"error": "steps must be a non-empty list"}), 400
    for i, step in enumerate(data["steps"]):
        for field in ("id", "name"):  # prompt_key 可选，不存在时引擎自动用 id 替代
            if field not in step:
                return jsonify({"error": f"Step {i} missing required field: {field}"}), 400

    # 备份原文件
    backup_path = filepath.with_suffix(".yaml.bak")
    if filepath.exists():
        backup_path.write_text(filepath.read_text(encoding="utf-8"), encoding="utf-8")

    # 写入新配置
    with open(filepath, "w", encoding="utf-8") as f:
        yaml.dump(data, f, allow_unicode=True, default_flow_style=False, sort_keys=False)

    return jsonify({"status": "saved", "backup": backup_path.name})


@app.route("/api/flows", methods=["POST"])
def api_create_flow():
    """创建新的 Flow 配置文件。"""
    return jsonify({"error": "当前仅保留 flow_ai_ops.yaml，不允许创建新 Flow 文件"}), 400


# ===== 自动修复 API =====

from src.repair import (
    RepairConfig,
    list_repair_sessions,
    load_repair_history,
    needs_repair,
    repair_cycle,
)
from src.flow_engine import FlowEngine

DEFAULT_CONFIG_PATH = AI_FLOW_PATH


def _resolve_config_path(run_id: str) -> str:
    """从 run_meta.json 读取 config_path，回退到 flow_ai_ops.yaml。"""
    from src.step_log import RUNS_DIR

    meta_path = RUNS_DIR / run_id / "run_meta.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        cp = meta.get("config_path")
        if cp and Path(cp).name == AI_FLOW_FILE and Path(cp).exists():
            return cp
    return DEFAULT_CONFIG_PATH


@app.route("/api/runs/<run_id>/rerun", methods=["POST"])
def api_rerun(run_id: str):
    """从指定步骤重新执行 Flow。
    请求体: { "from_step": 0 }
    """
    try:
        run_log = load_run(run_id)
    except Exception as e:
        return jsonify({"error": f"加载失败: {e!s}"}), 500
    if run_log is None:
        return jsonify({"error": f"Run {run_id} 不存在"}), 404

    data = request.get_json() or {}
    from_step = int(data.get("from_step", 0))
    config_path = _resolve_config_path(run_id)

    try:
        from src.flow_engine import FlowEngine
        engine = FlowEngine(config_path)
        new_run_log = engine.rerun_from(run_id=run_id, from_step=from_step)
    except Exception as e:
        return jsonify({"error": f"重跑失败: {e!s}"}), 500

    return jsonify({
        "original_run_id": run_id,
        "new_run_id": new_run_log.run_id,
        "from_step": from_step,
    })


@app.route("/api/runs/<run_id>/repair", methods=["POST"])
def api_repair(run_id: str):
    """启动自动修复循环。

    Request body (all optional):
    {
        "max_retries": 3,
        "min_score": 3.5,
        "min_delta": 0.2,
        "config": "config/flow_ai_ops.yaml"
    }
    """
    run_log = load_run(run_id)
    if run_log is None:
        return jsonify({"error": f"Run {run_id} not found"}), 404

    data = request.get_json() or {}
    config = RepairConfig(
        enabled=True,
        max_retries=data.get("max_retries", 3),
        min_score=data.get("min_score", 3.5),
        min_delta=data.get("min_delta", 0.2),
        min_dimension_score=data.get("min_dimension_score", 3.0),
    )

    if not needs_repair(run_log, config):
        return jsonify({
            "status": "no_repair_needed",
            "run_id": run_id,
            "message": "质量评分已达标，无需修复",
        })

    try:
        config_path = _resolve_flow_config(data.get("config") or _resolve_config_path(run_id))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if not _flow_semaphore.acquire(timeout=10):
        return jsonify({"error": "系统繁忙，请稍后重试（并发数已满）"}), 429

    try:
        engine = FlowEngine(config_path)
        history = repair_cycle(engine, run_log, config)
    finally:
        _flow_semaphore.release()

    return jsonify(history.to_dict()), 200


@app.route("/api/runs/<run_id>/repair/async", methods=["POST"])
def api_repair_async(run_id: str):
    """异步启动修复循环，返回 task_id，通过 /api/runs/stream/<task_id> 获取进度。"""
    run_log = load_run(run_id)
    if run_log is None:
        return jsonify({"error": f"Run {run_id} not found"}), 404

    data = request.get_json() or {}
    config = RepairConfig(
        enabled=True,
        max_retries=data.get("max_retries", 3),
        min_score=data.get("min_score", 3.5),
        min_delta=data.get("min_delta", 0.2),
        min_dimension_score=data.get("min_dimension_score", 3.0),
    )

    if not needs_repair(run_log, config):
        return jsonify({"status": "no_repair_needed", "message": "质量评分已达标，无需修复"})

    try:
        config_path = _resolve_flow_config(data.get("config") or _resolve_config_path(run_id))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    task_id = secrets.token_hex(8)
    q = queue.Queue()
    with _task_registry_lock:
        _task_registry[task_id] = {"queue": q, "status": "running", "run_id": None, "error": None}

    def _run():
        try:
            engine = FlowEngine(config_path)

            def on_round_start(round_num, from_step, n_instr):
                q.put({"type": "repair_round_start", "round": round_num,
                       "from_step": from_step, "instructions": n_instr,
                       "max_retries": config.max_retries})

            def on_step_done(i, total, name, elapsed, status, output=""):
                q.put({"type": "step", "step": i, "total": total,
                       "name": name, "elapsed": round(elapsed, 1), "status": status,
                       "output": output[:4000] if output else ""})

            def on_round_done(round_num, round_record):
                q.put({"type": "repair_round_done", "round": round_num,
                       "total_before": round_record.total_before,
                       "total_after": round_record.total_after,
                       "delta": round_record.delta,
                       "outcome": round_record.outcome})

            history = repair_cycle(engine, run_log, config,
                                   on_round_done=on_round_done,
                                   on_round_start=on_round_start,
                                   on_step_done=on_step_done)
            q.put({"type": "done", "run_id": history.final_run_id,
                   "session_id": history.session_id,
                   "stop_reason": history.stop_reason,
                   "rounds": len(history.rounds)})
            with _task_registry_lock:
                _task_registry[task_id]["status"] = "done"
                _task_registry[task_id]["run_id"] = history.final_run_id
        except Exception as e:
            q.put({"type": "error", "message": str(e)})
            with _task_registry_lock:
                _task_registry[task_id]["status"] = "error"
                _task_registry[task_id]["error"] = str(e)

    import threading as _threading
    _threading.Thread(target=_run, daemon=True).start()
    return jsonify({"task_id": task_id, "status": "running"})


@app.route("/api/repairs")
def api_list_repairs():
    """列出所有修复会话。"""
    return jsonify(list_repair_sessions())


@app.route("/api/repairs/<session_id>")
def api_get_repair(session_id: str):
    """获取修复会话详情。"""
    history = load_repair_history(session_id)
    if history is None:
        return jsonify({"error": f"Repair session '{session_id}' not found"}), 404
    return jsonify(history.to_dict())


@app.route("/api/repair-insights")
def api_repair_insights():
    """分析修复历史，提取高频修复模式和经验。

    返回：
    - 高频被修的维度/步骤排行
    - 成功修复的 bad→good case 摘要
    - 建议 prompt 改进方向
    """
    sessions = list_repair_sessions()
    if not sessions:
        return jsonify({"insights": [], "dimension_stats": {}, "step_stats": {}, "cases": []})

    dim_fail_count: dict[str, int] = {}
    step_fail_count: dict[str, int] = {}
    success_cases: list[dict] = []
    total_rounds = 0
    total_sessions = len(sessions)
    improved_sessions = 0

    for s in sessions:
        history = load_repair_history(s["session_id"])
        if not history:
            continue

        session_improved = False
        for rnd in history.rounds:
            total_rounds += 1
            for inst in rnd.get("instructions", []) if isinstance(rnd, dict) else []:
                # 统计维度失败频次
                for dim in inst.get("failure_dimensions", []):
                    dim_fail_count[dim] = dim_fail_count.get(dim, 0) + 1
                # 统计步骤被修频次
                step = inst.get("target_step", "")
                if step:
                    step_fail_count[step] = step_fail_count.get(step, 0) + 1

            # 检查是否改善
            rnd_data = rnd if isinstance(rnd, dict) else {}
            if rnd_data.get("outcome") == "improved":
                session_improved = True

        if session_improved:
            improved_sessions += 1

        # 收集成功修复的 case pair（只取 stop_reason=threshold_met 的）
        if history.stop_reason == "threshold_met" and history.rounds:
            first_round = history.rounds[0]
            last_round = history.rounds[-1]
            fr = first_round if isinstance(first_round, dict) else {}
            lr = last_round if isinstance(last_round, dict) else {}
            success_cases.append({
                "session_id": history.session_id,
                "task_preview": history.task_input[:80] if history.task_input else "",
                "original_run_id": history.original_run_id,
                "final_run_id": history.final_run_id,
                "score_before": fr.get("total_before", 0),
                "score_after": lr.get("total_after", 0),
                "rounds_needed": len(history.rounds),
                "dimensions_fixed": list(set(
                    dim for rnd in history.rounds
                    for inst in (rnd.get("instructions", []) if isinstance(rnd, dict) else [])
                    for dim in inst.get("failure_dimensions", [])
                )),
            })

    # 生成洞察建议
    insights = []
    sorted_dims = sorted(dim_fail_count.items(), key=lambda x: -x[1])
    for dim, count in sorted_dims[:3]:
        insights.append({
            "type": "dimension",
            "target": dim,
            "frequency": count,
            "suggestion": f"维度「{dim}」被修复 {count} 次，建议在相关 Agent 的 prompt 中增加针对性铁律约束",
        })

    sorted_steps = sorted(step_fail_count.items(), key=lambda x: -x[1])
    for step, count in sorted_steps[:3]:
        insights.append({
            "type": "step",
            "target": step,
            "frequency": count,
            "suggestion": f"步骤「{step}」被修复 {count} 次，建议审查该 Agent 的 prompt 质量",
        })

    return jsonify({
        "total_sessions": total_sessions,
        "improved_sessions": improved_sessions,
        "total_rounds": total_rounds,
        "success_rate": round(improved_sessions / total_sessions * 100, 1) if total_sessions else 0,
        "dimension_stats": dict(sorted_dims),
        "step_stats": dict(sorted_steps),
        "insights": insights,
        "cases": success_cases[:20],  # 最近 20 个成功 case
    })


# ===== 草稿审批 API =====

from src.tool_router import list_drafts, approve_draft, reject_draft


@app.route("/api/drafts")
def api_list_drafts():
    """列出所有草稿（支持按状态过滤）。"""
    status = request.args.get("status")
    drafts = list_drafts(status=status)
    return jsonify(drafts)


@app.route("/api/drafts/<draft_id>")
def api_get_draft(draft_id: str):
    """获取草稿详情。"""
    from src.tool_router import DRAFTS_DIR
    path = DRAFTS_DIR / f"{draft_id}.json"
    if not path.exists():
        return jsonify({"error": f"Draft '{draft_id}' not found"}), 404
    return jsonify(json.loads(path.read_text(encoding="utf-8")))


@app.route("/api/drafts/<draft_id>/approve", methods=["POST"])
def api_approve_draft(draft_id: str):
    """审批通过草稿。"""
    result = approve_draft(draft_id)
    if result is None:
        return jsonify({"error": f"Draft '{draft_id}' not found"}), 404
    return jsonify({"status": "approved", "draft": result})


@app.route("/api/drafts/<draft_id>/reject", methods=["POST"])
def api_reject_draft(draft_id: str):
    """驳回草稿。"""
    body = request.get_json() or {}
    reason = body.get("reason", "")
    result = reject_draft(draft_id, reason)
    if result is None:
        return jsonify({"error": f"Draft '{draft_id}' not found"}), 404
    return jsonify({"status": "rejected", "draft": result})


@app.route("/api/drafts/<draft_id>/execute", methods=["POST"])
def api_execute_draft(draft_id: str):
    """执行已审批的草稿（实际发送邮件/创建线索等）。

    当前实现：标记为已执行。
    未来：对接真实的邮件/CRM API。
    """
    from src.tool_router import DRAFTS_DIR
    path = DRAFTS_DIR / f"{draft_id}.json"
    if not path.exists():
        return jsonify({"error": f"Draft '{draft_id}' not found"}), 404

    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("status") != "approved":
        return jsonify({"error": f"Draft must be approved first (current: {data.get('status')})"}), 400

    # 标记为已执行
    data["status"] = "executed"
    data["executed_at"] = datetime.now().isoformat()
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    return jsonify({"status": "executed", "draft": data})


@app.route("/api/drafts/stats")
def api_drafts_stats():
    """草稿统计概览。"""
    all_drafts = list_drafts()
    stats = {"pending": 0, "approved": 0, "rejected": 0, "executed": 0, "total": len(all_drafts)}
    for d in all_drafts:
        s = d.get("status", "pending")
        stats[s] = stats.get(s, 0) + 1
    return jsonify(stats)


# ===== 蜂群编排 API =====

import threading
from src.swarm_orchestrator import SwarmOrchestrator, load_session, list_sessions

_swarm_threads: dict[str, threading.Thread] = {}


@app.route("/api/swarm/sessions")
def api_swarm_sessions():
    """列出所有编排会话（摘要列表）。"""
    session_ids = list_sessions()
    result = []
    for sid in session_ids:
        data = load_session(sid)
        if not data:
            continue
        runs = data.get("swarm_runs", [])
        completed = sum(1 for r in runs if r.get("status") == "completed")
        duration = ""
        if data.get("start_time") and data.get("end_time"):
            try:
                from datetime import datetime
                st = datetime.fromisoformat(data["start_time"])
                et = datetime.fromisoformat(data["end_time"])
                duration = f"{(et - st).total_seconds():.0f}s"
            except Exception:
                pass
        result.append({
            "session_id": sid,
            "task_input": data.get("task_input", ""),
            "status": data.get("status", "unknown"),
            "swarm_count": len(runs),
            "completed_count": completed,
            "start_time": data.get("start_time", ""),
            "end_time": data.get("end_time", ""),
            "duration": duration,
        })
    return jsonify(result)


@app.route("/api/swarm/sessions/<session_id>")
def api_swarm_session_detail(session_id: str):
    """获取编排会话详情 + 链路图数据。"""
    data = load_session(session_id)
    if not data:
        return jsonify({"error": f"会话 '{session_id}' 不存在"}), 404

    swarm_runs = data.get("swarm_runs", [])
    events = data.get("events", [])

    nodes = []
    for r in swarm_runs:
        nodes.append({
            "id": f"{r['swarm_id']}_{r.get('run_id', r['swarm_id'])}",
            "swarm_id": r["swarm_id"],
            "run_id": r.get("run_id", ""),
            "status": r.get("status", "unknown"),
            "quality_score": r.get("quality_score"),
            "triggered_by": r.get("triggered_by", ""),
            "error": r.get("error", ""),
        })

    edges = []
    for i in range(len(swarm_runs) - 1):
        src = swarm_runs[i]
        tgt = swarm_runs[i + 1]
        if tgt.get("triggered_by") and tgt["triggered_by"] != "manual":
            matching_events = [e for e in events if e.get("event_id") == tgt["triggered_by"]]
            topic = matching_events[0]["topic"] if matching_events else f"{src['swarm_id']}_completed"
        else:
            topic = f"{src['swarm_id']}_completed"
        edges.append({
            "source": f"{src['swarm_id']}_{src.get('run_id', src['swarm_id'])}",
            "target": f"{tgt['swarm_id']}_{tgt.get('run_id', tgt['swarm_id'])}",
            "topic": topic,
        })

    data["graph"] = {"nodes": nodes, "edges": edges}
    return jsonify(data)


@app.route("/api/swarm/run", methods=["POST"])
def api_swarm_run():
    """启动跨蜂群编排运行（异步）。"""
    body = request.get_json() or {}
    task_input = body.get("task_input", "").strip()
    if not task_input:
        return jsonify({"error": "task_input 不能为空"}), 400

    config_path = body.get("config_path", "config/swarm_orchestrator.yaml")
    base = Path(__file__).resolve().parent.parent
    if not Path(config_path).is_absolute():
        config_path = str(base / config_path)

    provider = body.get("provider")
    entry_swarm = body.get("entry_swarm")

    orch = SwarmOrchestrator(config_path, provider=provider)

    session_id = datetime.now().strftime("%Y%m%d_%H%M%S")

    def _run():
        orch.run(
            task_input=task_input,
            entry_swarm=entry_swarm,
            session_id=session_id,
        )

    t = threading.Thread(target=_run, daemon=True)
    _swarm_threads[session_id] = t
    t.start()

    return jsonify({
        "success": True,
        "session_id": session_id,
        "message": "编排已启动",
    }), 202


@app.route("/api/swarm/config")
def api_swarm_config():
    """获取编排配置（蜂群列表 + 事件绑定）。"""
    config_path = str(Path(__file__).resolve().parent.parent / "config" / "swarm_orchestrator.yaml")
    try:
        orch = SwarmOrchestrator(config_path)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    swarms = []
    for sid, s in orch.swarms.items():
        swarms.append({
            "id": sid,
            "name": s.name,
            "config": s.config_path,
            "qa_version": s.qa_version,
        })

    bindings = []
    for b in orch.bindings:
        bindings.append({
            "topic": b.topic,
            "target_swarm": b.target_swarm,
            "transform": b.transform,
            "min_quality_score": b.min_quality_score,
            "enabled": b.enabled,
        })

    return jsonify({"swarms": swarms, "bindings": bindings})


# ===== 案例归档 API =====

@app.route("/api/cases/pending")
def api_cases_pending():
    """列出待审核的归档案例。"""
    from src.case_archive import list_pending
    return jsonify(list_pending())


@app.route("/api/cases/approved")
def api_cases_approved():
    """列出已批准的归档案例。"""
    from src.case_archive import list_approved
    return jsonify(list_approved())


@app.route("/api/cases/<filename>/approve", methods=["POST"])
def api_case_approve(filename):
    """批准一条待审核案例。"""
    from src.case_archive import approve_case
    ok = approve_case(filename)
    return jsonify({"ok": ok})


@app.route("/api/cases/<filename>/reject", methods=["POST"])
def api_case_reject(filename):
    """拒绝一条待审核案例。"""
    reason = request.json.get("reason", "") if request.is_json else ""
    from src.case_archive import reject_case
    ok = reject_case(filename, reason)
    return jsonify({"ok": ok})


# ===== 知识库 RAG API =====

@app.route("/api/knowledge/search")
def api_knowledge_search():
    """搜索知识库。"""
    query = request.args.get("query", "")
    top_k = int(request.args.get("top_k", 3))
    if not query:
        return jsonify({"error": "缺少 query 参数"}), 400
    try:
        from src.knowledge_rag import get_rag
        results = get_rag().search(query, top_k=top_k)
        return jsonify({"results": results})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/knowledge/stats")
def api_knowledge_stats():
    """知识库统计信息。"""
    try:
        from src.knowledge_rag import get_rag
        return jsonify(get_rag().stats())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/knowledge/index", methods=["POST"])
def api_knowledge_index():
    """将 knowledge/docs/ 目录下的文档入库。"""
    try:
        from src.knowledge_rag import get_rag
        result = get_rag().add_directory()
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="蜂群调试 Web UI")
    parser.add_argument("--port", type=int, default=8080, help="端口号")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址")
    args = parser.parse_args()

    try:
        print(f"\n蜂群调试面板: http://localhost:{args.port}\n")
    except UnicodeEncodeError:
        print(f"\nBeehive Debug Panel: http://localhost:{args.port}\n")
    app.run(host=args.host, port=args.port, debug=True)
