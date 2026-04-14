"""蜂群系统基础测试。"""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.schema import OUTPUT_FIELDS, validate_output
from src.flow_engine import _render_context, _parse_qa_output


# --- schema 测试 ---


def test_validate_output_pass():
    data = {field: f"{field}的内容" for field in OUTPUT_FIELDS}
    is_valid, issues = validate_output(data)
    assert is_valid is True
    assert issues == []


def test_validate_output_missing_fields():
    data = {"客户背景": "有内容"}
    is_valid, issues = validate_output(data)
    assert is_valid is False
    assert len(issues) == 6  # 缺少6个字段
    assert any("核心需求" in i for i in issues)


def test_validate_output_empty_field():
    data = {field: f"{field}的内容" for field in OUTPUT_FIELDS}
    data["市场分析"] = ""
    is_valid, issues = validate_output(data)
    assert is_valid is False
    assert any("市场分析" in i for i in issues)


def test_validate_output_not_dict():
    is_valid, issues = validate_output("not a dict")
    assert is_valid is False
    assert "不是字典类型" in issues[0]


# --- context 渲染测试 ---


def test_render_context_initial():
    context = {"task_input": "测试需求", "steps": []}
    rendered = _render_context(context)
    assert "## 原始客户需求" in rendered
    assert "测试需求" in rendered


def test_render_context_with_steps():
    context = {
        "task_input": "测试需求",
        "steps": [
            {"step": "opc_leader", "agent_name": "OPC负责人", "output": "第一步输出"},
            {
                "step": "market_intel",
                "agent_name": "市场情报专家",
                "output": "第二步输出",
            },
        ],
    }
    rendered = _render_context(context)
    assert "## 原始客户需求" in rendered
    assert "## OPC负责人 的分析结果" in rendered
    assert "第一步输出" in rendered
    assert "## 市场情报专家 的分析结果" in rendered
    assert "第二步输出" in rendered
    # 确认分隔符
    assert "---" in rendered


# --- QA 输出解析测试 ---


def test_parse_qa_output_valid():
    qa_json = json.dumps(
        {
            "qa_result": "pass",
            "issues": [],
            "final_output": {field: f"{field}内容" for field in OUTPUT_FIELDS},
        },
        ensure_ascii=False,
    )

    final_output, qa_result = _parse_qa_output(qa_json)
    assert final_output is not None
    assert qa_result["qa_result"] == "pass"
    assert len(qa_result["issues"]) == 0


def test_parse_qa_output_with_markdown_wrapper():
    inner = json.dumps(
        {
            "qa_result": "pass",
            "issues": [],
            "final_output": {field: f"{field}内容" for field in OUTPUT_FIELDS},
        },
        ensure_ascii=False,
    )
    wrapped = f"```json\n{inner}\n```"

    final_output, qa_result = _parse_qa_output(wrapped)
    assert final_output is not None
    assert qa_result["qa_result"] == "pass"


def test_parse_qa_output_invalid_json():
    final_output, qa_result = _parse_qa_output("这不是JSON")
    assert final_output is None
    assert qa_result["qa_result"] == "error"
    assert any("JSON解析失败" in i for i in qa_result["issues"])


def test_parse_qa_output_missing_fields():
    qa_json = json.dumps(
        {
            "qa_result": "pass",
            "issues": [],
            "final_output": {"客户背景": "有内容"},  # 缺6个字段
        },
        ensure_ascii=False,
    )

    final_output, qa_result = _parse_qa_output(qa_json)
    assert final_output is not None
    # 二次校验会把 qa_result 改为 fail
    assert qa_result["qa_result"] == "fail"
    assert len(qa_result["issues"]) >= 6


# --- Flow 配置加载测试 ---


def test_flow_config_loads():
    import yaml

    config_path = Path(__file__).resolve().parent.parent / "config" / "flow_opc.yaml"
    with open(config_path, encoding="utf-8") as f:
        config = yaml.safe_load(f)

    assert config["flow_name"] == "OPC市场方案流程"
    assert config["default_model"] == "openai/deepseek-chat"
    assert len(config["steps"]) == 5
    assert config["steps"][0]["id"] == "opc_leader"
    assert config["steps"][-1]["id"] == "qa_tech_support"
    assert len(config["output_fields"]) == 7
