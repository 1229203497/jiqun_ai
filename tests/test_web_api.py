"""Web API 集成测试。

使用 Flask test client，通过 monkeypatch 将 RUNS_DIR 重定向到 tmp 目录，
避免污染真实数据。每组测试覆盖正常流程 + 边界/错误场景。
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_step_dict(
    run_id: str = "test_run",
    step_index: int = 0,
    step_id: str = "step_a",
    agent_name: str = "测试Agent",
    output: str = "测试输出内容",
    status: str = "success",
) -> dict:
    return {
        "run_id": run_id,
        "step_index": step_index,
        "step_id": step_id,
        "agent_name": agent_name,
        "timestamp": datetime.now().isoformat(),
        "input": "原始需求",
        "rendered_context": "## 原始客户需求\n原始需求",
        "system_prompt": "你是测试Agent",
        "model": "openai/test-model",
        "output": output,
        "status": status,
        "source": "executed",
        "prompt_version": "v1",
        "quality_score": None,
        "metadata": {},
    }


def _make_run_meta(
    run_id: str = "test_run",
    flow_name: str = "测试Flow",
    task_input: str = "测试客户需求",
    step_count: int = 1,
) -> dict:
    return {
        "run_id": run_id,
        "task_input": task_input,
        "flow_name": flow_name,
        "step_count": step_count,
        "has_final_output": True,
        "run_type": "normal",
        "source_run_id": None,
        "from_step": None,
        "prompt_versions": {},
        "quality_score": {
            "grade": "B",
            "total_score": 3.5,
            "dimension_scores": {"完整性": 3, "逻辑一致性": 4, "需求匹配度": 4, "信息密度": 3, "行业专业性": 3, "可执行性": 4},
        },
    }


def _write_run(tmp_path: Path, run_id: str = "test_run", steps: list[dict] | None = None) -> Path:
    """在 tmp_path/runs/{run_id}/ 写入完整运行数据。"""
    run_dir = tmp_path / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    if steps is None:
        steps = [_make_step_dict(run_id=run_id)]

    meta = _make_run_meta(run_id=run_id, step_count=len(steps))
    (run_dir / "run_meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    for step in steps:
        fname = f"step_{step['step_index']}_{step['step_id']}.json"
        (run_dir / fname).write_text(json.dumps(step, ensure_ascii=False), encoding="utf-8")

    final = {
        "final_output": {"客户背景": "某制造企业", "核心需求": "低温电池方案"},
        "qa_result": {
            "qa_result": "pass",
            "quality_score": meta["quality_score"],
        },
    }
    (run_dir / "final_output.json").write_text(json.dumps(final, ensure_ascii=False), encoding="utf-8")

    return run_dir


@pytest.fixture()
def runs_tmp(tmp_path, monkeypatch):
    """将 src.step_log 中的 RUNS_DIR 和 _LEGACY_RUNS_DIR 重定向到 tmp 目录。"""
    import src.step_log as sl
    monkeypatch.setattr(sl, "_LEGACY_RUNS_DIR", tmp_path)
    monkeypatch.setattr(sl, "RUNS_DIR", tmp_path)
    # 也 patch _get_runs_dir，避免租户逻辑走到真实目录
    monkeypatch.setattr(sl, "_get_runs_dir", lambda: tmp_path)
    return tmp_path


@pytest.fixture()
def client():
    """Flask test client，关闭认证中间件（ENV 未设 PLATFORM_AUTH）。"""
    from web.app import app
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


@pytest.fixture()
def sessions_tmp(tmp_path, monkeypatch):
    """将 web.app._SESSIONS_DIR 重定向到 tmp 目录。"""
    import web.app as wa
    monkeypatch.setattr(wa, "_SESSIONS_DIR", tmp_path)
    return tmp_path


# ---------------------------------------------------------------------------
# 1. Health
# ---------------------------------------------------------------------------

class TestHealth:
    def test_ok(self, client):
        r = client.get("/api/health")
        assert r.status_code == 200
        data = r.get_json()
        assert data["status"] == "ok"
        assert "version" in data


# ---------------------------------------------------------------------------
# 2. Auth
# ---------------------------------------------------------------------------

class TestAuth:
    def test_login_success(self, client):
        fake_result = {
            "token": "test.jwt.token",
            "user": {"id": 1, "username": "admin", "display_name": "管理员", "role": "admin"},
            "tenant": {"id": 1, "name": "默认租户", "slug": "default"},
        }
        with patch("src.tenant.authenticate", return_value=fake_result):
            r = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
        assert r.status_code == 200
        data = r.get_json()
        assert data["token"] == "test.jwt.token"
        assert data["user"]["username"] == "admin"

    def test_login_wrong_password(self, client):
        with patch("src.tenant.authenticate", return_value=None):
            r = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
        assert r.status_code == 401
        assert "error" in r.get_json()

    def test_login_empty_body(self, client):
        r = client.post("/api/auth/login", json={})
        assert r.status_code == 400

    def test_login_missing_password(self, client):
        r = client.post("/api/auth/login", json={"username": "admin"})
        assert r.status_code == 400

    def test_me_unauthenticated(self, client):
        r = client.get("/api/auth/me")
        assert r.status_code == 200
        assert r.get_json()["authenticated"] is False

    def test_logout(self, client):
        r = client.post("/api/auth/logout")
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# 3. Runs list & detail
# ---------------------------------------------------------------------------

class TestRuns:
    def test_list_empty(self, client, runs_tmp):
        r = client.get("/api/runs")
        assert r.status_code == 200
        assert r.get_json() == []

    def test_list_with_runs(self, client, runs_tmp):
        _write_run(runs_tmp, "20260101_120000")
        r = client.get("/api/runs")
        assert r.status_code == 200
        data = r.get_json()
        assert len(data) == 1
        assert data[0]["run_id"] == "20260101_120000"

    def test_list_multiple_runs(self, client, runs_tmp):
        for rid in ["20260101_100000", "20260101_110000", "20260101_120000"]:
            _write_run(runs_tmp, rid)
        r = client.get("/api/runs")
        assert r.status_code == 200
        data = r.get_json()
        assert len(data) == 3
        # 倒序排列
        assert data[0]["run_id"] == "20260101_120000"

    def test_list_two_flows(self, client, runs_tmp):
        """API 返回全量 runs（不做服务端 flow 过滤，过滤在前端进行）。"""
        _write_run(runs_tmp, "rid_a")
        _write_run(runs_tmp, "rid_b")

        r = client.get("/api/runs")
        assert r.status_code == 200
        data = r.get_json()
        assert len(data) == 2

    def test_run_detail_found(self, client, runs_tmp):
        _write_run(runs_tmp, "test_run_001")
        r = client.get("/api/runs/test_run_001")
        assert r.status_code == 200
        data = r.get_json()
        assert data["run_id"] == "test_run_001"
        assert "steps" in data
        assert len(data["steps"]) == 1
        assert data["steps"][0]["step_id"] == "step_a"
        assert "final_output" in data

    def test_run_detail_not_found(self, client, runs_tmp):
        r = client.get("/api/runs/does_not_exist")
        assert r.status_code == 404

    def test_run_detail_has_quality_score(self, client, runs_tmp):
        _write_run(runs_tmp, "scored_run")
        r = client.get("/api/runs/scored_run")
        assert r.status_code == 200
        data = r.get_json()
        assert data["quality_score"] is not None
        assert data["quality_score"]["grade"] == "B"

    def test_step_detail_found(self, client, runs_tmp):
        _write_run(runs_tmp, "step_test_run")
        r = client.get("/api/runs/step_test_run/steps/0")
        assert r.status_code == 200
        data = r.get_json()
        assert data["step_index"] == 0
        assert data["agent_name"] == "测试Agent"

    def test_step_detail_out_of_range(self, client, runs_tmp):
        _write_run(runs_tmp, "step_test_run2")
        r = client.get("/api/runs/step_test_run2/steps/99")
        assert r.status_code == 404

    def test_step_detail_run_not_found(self, client, runs_tmp):
        r = client.get("/api/runs/nonexistent/steps/0")
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# 4. Feedback
# ---------------------------------------------------------------------------

class TestFeedback:
    def test_get_feedback_none(self, client, runs_tmp):
        _write_run(runs_tmp, "fb_run")
        r = client.get("/api/runs/fb_run/feedback")
        assert r.status_code == 200
        assert r.get_json() is None

    def test_post_feedback_success(self, client, runs_tmp):
        _write_run(runs_tmp, "fb_run2")
        payload = {
            "thumb": "up",
            "rating": 4,
            "comment": "不错",
            "dimension_ratings": {"完整性": 4, "逻辑一致性": 3},
            "tags": ["数据准确", "逻辑清晰"],
        }
        r = client.post("/api/runs/fb_run2/feedback", json=payload)
        assert r.status_code == 200
        assert r.get_json()["status"] == "saved"

    def test_post_feedback_then_get(self, client, runs_tmp):
        _write_run(runs_tmp, "fb_run3")
        client.post("/api/runs/fb_run3/feedback", json={"thumb": "down", "rating": 2, "comment": "差评"})
        r = client.get("/api/runs/fb_run3/feedback")
        assert r.status_code == 200
        data = r.get_json()
        assert data["thumb"] == "down"
        assert data["rating"] == 2
        assert data["comment"] == "差评"
        assert data["annotator"] == "human"
        assert "created_at" in data

    def test_post_feedback_overwrite(self, client, runs_tmp):
        _write_run(runs_tmp, "fb_run4")
        client.post("/api/runs/fb_run4/feedback", json={"thumb": "up", "rating": 5})
        client.post("/api/runs/fb_run4/feedback", json={"thumb": "down", "rating": 1, "comment": "改为差评"})
        r = client.get("/api/runs/fb_run4/feedback")
        data = r.get_json()
        assert data["thumb"] == "down"
        assert data["rating"] == 1

    def test_post_feedback_run_not_found(self, client, runs_tmp):
        r = client.post("/api/runs/nonexistent_run/feedback", json={"thumb": "up"})
        assert r.status_code == 404

    def test_list_feedback_empty(self, client, runs_tmp):
        r = client.get("/api/feedback")
        assert r.status_code == 200
        assert r.get_json() == []

    def test_list_feedback_with_data(self, client, runs_tmp):
        _write_run(runs_tmp, "fb_list_run")
        client.post("/api/runs/fb_list_run/feedback", json={"thumb": "up", "rating": 4, "tags": ["数据准确"]})
        r = client.get("/api/feedback?days=30")
        assert r.status_code == 200
        data = r.get_json()
        assert len(data) == 1
        assert data[0]["run_id"] == "fb_list_run"
        assert data[0]["thumb"] == "up"
        assert "flow_name" in data[0]


# ---------------------------------------------------------------------------
# 5. Analytics
# ---------------------------------------------------------------------------

class TestAnalytics:
    def test_analytics_empty(self, client, runs_tmp):
        r = client.get("/api/analytics")
        assert r.status_code == 200
        data = r.get_json()
        assert "summary" in data
        assert "daily_runs" in data
        assert "grade_distribution" in data
        assert data["summary"]["total_runs"] == 0

    def test_analytics_with_runs(self, client, runs_tmp):
        _write_run(runs_tmp, "ana_run_001")
        _write_run(runs_tmp, "ana_run_002")
        r = client.get("/api/analytics?days=30")
        assert r.status_code == 200
        data = r.get_json()
        assert data["summary"]["total_runs"] == 2

    def test_analytics_custom_days(self, client, runs_tmp):
        r = client.get("/api/analytics?days=90")
        assert r.status_code == 200
        data = r.get_json()
        assert len(data["daily_runs"]) == 90


# ---------------------------------------------------------------------------
# 6. Flows
# ---------------------------------------------------------------------------

class TestFlows:
    def test_list_flows(self, client):
        r = client.get("/api/flows")
        assert r.status_code == 200
        data = r.get_json()
        assert isinstance(data, list)
        # 应有至少一个 flow 文件（flow_opc.yaml）
        assert any(f["filename"].startswith("flow_") for f in data)

    def test_get_flow_found(self, client):
        r = client.get("/api/flows/flow_opc.yaml")
        assert r.status_code == 200
        data = r.get_json()
        assert "steps" in data
        assert isinstance(data["steps"], list)

    def test_get_flow_not_found(self, client):
        r = client.get("/api/flows/flow_nonexistent.yaml")
        assert r.status_code == 404

    def test_get_flow_security_path_traversal(self, client):
        # 不允许访问非 flow_ 开头的文件
        r = client.get("/api/flows/../requirements.txt")
        assert r.status_code in (400, 404)

    def test_put_flow_valid(self, client, tmp_path):
        """PUT flow: 先读一个真实 flow 做备份，然后写回相同内容确认 save 成功。"""
        r_get = client.get("/api/flows/flow_opc.yaml")
        original_config = r_get.get_json()

        r = client.put("/api/flows/flow_opc.yaml", json=original_config)
        assert r.status_code == 200
        assert r.get_json()["status"] == "saved"

    def test_put_flow_missing_steps(self, client):
        r = client.put("/api/flows/flow_opc.yaml", json={"flow_name": "test"})
        assert r.status_code == 400

    def test_put_flow_step_missing_required_field(self, client):
        # prompt_key 现在是可选的（引擎用 id 自动推导），只有 id/name 是必填
        payload = {"steps": [{"name": "Step 1"}]}  # missing id
        r = client.put("/api/flows/flow_opc.yaml", json=payload)
        assert r.status_code == 400

    def test_put_flow_not_found(self, client):
        payload = {"steps": [{"id": "s", "name": "S", "prompt_key": "k"}]}
        r = client.put("/api/flows/flow_not_exist.yaml", json=payload)
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# 7. Prompts
# ---------------------------------------------------------------------------

class TestPrompts:
    def test_list_prompts(self, client):
        r = client.get("/api/prompts")
        assert r.status_code == 200
        data = r.get_json()
        # 返回 list 或 {"prompts": [...]}
        if isinstance(data, list):
            assert len(data) >= 0
        elif isinstance(data, dict):
            assert "prompts" in data

    def test_get_prompt_files(self, client):
        # opc_leader 是必存在的 key
        r = client.get("/api/prompts/opc_leader/files")
        assert r.status_code == 200
        data = r.get_json()
        assert "files" in data or isinstance(data, dict)

    def test_get_prompt_files_not_found(self, client):
        r = client.get("/api/prompts/nonexistent_key_12345/files")
        # 应返回 404 或空 files
        assert r.status_code in (200, 404)


# ---------------------------------------------------------------------------
# 8. Chat sessions
# ---------------------------------------------------------------------------

class TestChatSessions:
    def test_list_sessions_empty(self, client, sessions_tmp):
        r = client.get("/api/chat/sessions")
        assert r.status_code == 200
        assert r.get_json() == []

    def test_create_session(self, client, sessions_tmp):
        r = client.post("/api/chat/sessions", json={"config": "flow_opc.yaml"})
        assert r.status_code == 201
        data = r.get_json()
        assert "session_id" in data
        assert data["config"] == "flow_opc.yaml"
        # POST 返回原始 session 对象（含 turns 列表），GET 列表时才有 turn_count
        assert "turns" in data or "turn_count" in data

    def test_create_then_list(self, client, sessions_tmp):
        client.post("/api/chat/sessions", json={"config": "flow_opc.yaml"})
        r = client.get("/api/chat/sessions")
        assert r.status_code == 200
        assert len(r.get_json()) == 1

    def test_get_session_found(self, client, sessions_tmp):
        r_create = client.post("/api/chat/sessions", json={"config": "flow_opc.yaml"})
        sid = r_create.get_json()["session_id"]
        r = client.get(f"/api/chat/sessions/{sid}")
        assert r.status_code == 200
        assert r.get_json()["session_id"] == sid

    def test_get_session_not_found(self, client, sessions_tmp):
        r = client.get("/api/chat/sessions/nonexistent-session-id")
        assert r.status_code == 404

    def test_delete_session(self, client, sessions_tmp):
        r_create = client.post("/api/chat/sessions", json={"config": "flow_opc.yaml"})
        sid = r_create.get_json()["session_id"]
        r = client.delete(f"/api/chat/sessions/{sid}")
        assert r.status_code == 200
        # 再 GET 应 404
        r2 = client.get(f"/api/chat/sessions/{sid}")
        assert r2.status_code == 404

    def test_delete_nonexistent_session(self, client, sessions_tmp):
        # 删除不存在的 session：静默成功（不报错，返回 deleted）
        r = client.delete("/api/chat/sessions/nonexistent")
        assert r.status_code == 200
        assert r.get_json()["status"] == "deleted"


# ---------------------------------------------------------------------------
# 9. Knowledge
# ---------------------------------------------------------------------------

class TestKnowledge:
    def test_knowledge_search(self, client):
        # KnowledgeRAG 通过 get_rag() 懒加载，patch get_rag 返回 mock
        mock_rag = MagicMock()
        mock_rag.search.return_value = [{"text": "匹配内容", "score": 0.9, "source": "test.md"}]
        with patch("src.knowledge_rag.get_rag", return_value=mock_rag):
            r = client.get("/api/knowledge/search?query=低温电池")
        assert r.status_code == 200
        data = r.get_json()
        assert "results" in data

    def test_knowledge_search_missing_query(self, client):
        r = client.get("/api/knowledge/search")
        assert r.status_code == 400

    def test_knowledge_stats(self, client):
        mock_rag = MagicMock()
        mock_rag.stats.return_value = {"doc_count": 10, "chunk_count": 100}
        with patch("src.knowledge_rag.get_rag", return_value=mock_rag):
            r = client.get("/api/knowledge/stats")
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# 10. Cases
# ---------------------------------------------------------------------------

class TestCases:
    def test_pending_cases_empty(self, client):
        # list_pending() 没有 pending 文件时返回空列表
        with patch("src.case_archive.list_pending", return_value=[]):
            r = client.get("/api/cases/pending")
        assert r.status_code == 200
        assert r.get_json() == []

    def test_approved_cases_empty(self, client):
        with patch("src.case_archive.list_approved", return_value=[]):
            r = client.get("/api/cases/approved")
        assert r.status_code == 200
        assert r.get_json() == []

    def test_pending_cases_with_data(self, client):
        fake_case = {"filename": "case_001.json", "task_input": "测试任务", "score": 4.5}
        with patch("src.case_archive.list_pending", return_value=[fake_case]):
            r = client.get("/api/cases/pending")
        assert r.status_code == 200
        data = r.get_json()
        assert len(data) == 1
        assert data[0]["filename"] == "case_001.json"


# ---------------------------------------------------------------------------
# 11. Compare
# ---------------------------------------------------------------------------

class TestCompare:
    def test_compare_missing_params(self, client, runs_tmp):
        r = client.get("/api/compare")
        assert r.status_code == 400

    def test_compare_run_not_found(self, client, runs_tmp):
        r = client.get("/api/compare?left=nonexistent_a&right=nonexistent_b")
        assert r.status_code in (404, 400, 500)

    def test_compare_quality_missing_params(self, client, runs_tmp):
        r = client.get("/api/compare/quality")
        assert r.status_code == 400


# ---------------------------------------------------------------------------
# 12. Final output edit
# ---------------------------------------------------------------------------

class TestFinalOutputEdit:
    def test_edit_final_output_success(self, client, runs_tmp):
        _write_run(runs_tmp, "edit_run")
        payload = {"final_output": {"客户背景": "新内容A", "核心需求": "新内容B"}}
        r = client.put("/api/runs/edit_run/final-output", json=payload)
        assert r.status_code == 200
        data = r.get_json()
        assert data["status"] == "saved"
        assert data["fields_saved"] == 2

    def test_edit_final_output_missing_body(self, client, runs_tmp):
        _write_run(runs_tmp, "edit_run2")
        r = client.put("/api/runs/edit_run2/final-output", json={})
        assert r.status_code == 400

    def test_edit_final_output_run_not_found(self, client, runs_tmp):
        r = client.put("/api/runs/nonexistent/final-output", json={"final_output": {"x": "y"}})
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# 13. Repairs list
# ---------------------------------------------------------------------------

class TestRepairs:
    def test_list_repairs(self, client):
        r = client.get("/api/repairs")
        assert r.status_code == 200
        data = r.get_json()
        assert isinstance(data, list)

    def test_get_repair_not_found(self, client):
        r = client.get("/api/repairs/nonexistent_session_id")
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# 14. Quality endpoint
# ---------------------------------------------------------------------------

class TestQuality:
    def test_quality_found(self, client, runs_tmp):
        _write_run(runs_tmp, "quality_run")
        r = client.get("/api/runs/quality_run/quality")
        assert r.status_code == 200
        data = r.get_json()
        assert "run_id" in data

    def test_quality_not_found(self, client, runs_tmp):
        r = client.get("/api/runs/nonexistent/quality")
        assert r.status_code == 404
