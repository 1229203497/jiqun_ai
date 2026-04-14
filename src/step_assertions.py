"""StepAssertions: 步间验证断言引擎，Harness L3 执行编排 + L6 约束层。

在步骤执行后立即检查输出是否满足硬性约束，提前拦截错误传播。
与 OutputLinter 的区别：
- OutputLinter: 格式/结构校验，失败时自愈重试
- StepAssertions: 语义/依赖约束，失败时按策略处理（中止/重试/警告）
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class AssertionResult:
    passed: bool
    assertion_type: str
    message: str
    severity: str = "hard_fail"  # hard_fail / retry / warn


@dataclass
class AssertionReport:
    step_id: str
    all_passed: bool
    results: list[AssertionResult] = field(default_factory=list)

    @property
    def hard_failures(self) -> list[AssertionResult]:
        return [r for r in self.results if not r.passed and r.severity == "hard_fail"]

    @property
    def retryable(self) -> bool:
        return any(not r.passed and r.severity == "retry" for r in self.results)

    @property
    def warnings(self) -> list[AssertionResult]:
        return [r for r in self.results if not r.passed and r.severity == "warn"]


class StepAssertions:
    """步间断言引擎。

    YAML 配置示例（flow_*.yaml）：
        steps:
          - id: opc_leader
            assertions:
              post:
                - type: output_not_empty
                - type: contains_all
                  values: ["客户画像", "核心需求"]
                  on_fail: hard_fail
                - type: min_word_count
                  count: 50
                  on_fail: retry
              propagation:
                - type: context_field_required
                  field: "客户等级"
                  downstream: ["market_intel"]
    """

    def check_post(
        self,
        step_id: str,
        output: str,
        assertions: list[dict],
        context: dict | None = None,
    ) -> AssertionReport:
        """执行 step 的后置断言（output 已产出后）。"""
        if not assertions:
            return AssertionReport(step_id=step_id, all_passed=True)

        results = []
        for a in assertions:
            atype = a.get("type", "")
            on_fail = a.get("on_fail", "hard_fail")
            handler = _POST_HANDLERS.get(atype)
            if handler is None:
                logger.warning("未知断言类型: %s，跳过", atype)
                continue
            passed, msg = handler(output, a, context or {})
            results.append(AssertionResult(
                passed=passed,
                assertion_type=atype,
                message=msg,
                severity=on_fail if not passed else "hard_fail",
            ))

        all_passed = all(r.passed for r in results)
        return AssertionReport(step_id=step_id, all_passed=all_passed, results=results)

    def check_propagation(
        self,
        step_id: str,
        output: str,
        propagation: list[dict],
    ) -> AssertionReport:
        """检查传播给下游的字段是否存在（在当前步骤输出中提取）。"""
        if not propagation:
            return AssertionReport(step_id=step_id, all_passed=True)

        results = []
        for p in propagation:
            ptype = p.get("type", "")
            on_fail = p.get("on_fail", "warn")  # 传播失败默认 warn
            if ptype == "context_field_required":
                field_name = p.get("field", "")
                found = field_name in output if field_name else True
                msg = (
                    f"步骤 {step_id} 输出中未找到字段「{field_name}」，"
                    f"下游 {p.get('downstream', [])} 可能无法正确执行"
                    if not found else "OK"
                )
                results.append(AssertionResult(
                    passed=found,
                    assertion_type="context_field_required",
                    message=msg,
                    severity=on_fail if not found else "warn",
                ))

        all_passed = all(r.passed for r in results)
        return AssertionReport(step_id=step_id, all_passed=all_passed, results=results)


# ─── 断言处理器 ───────────────────────────────────────────


def _assert_output_not_empty(output: str, _cfg: dict, _ctx: dict) -> tuple[bool, str]:
    ok = bool(output.strip()) and not output.startswith("[ERROR]")
    return ok, ("OK" if ok else "输出为空或为错误信息")


def _assert_contains_all(output: str, cfg: dict, _ctx: dict) -> tuple[bool, str]:
    values = cfg.get("values", [])
    missing = [v for v in values if v not in output]
    if missing:
        return False, f"输出缺少必需内容：{missing}"
    return True, "OK"


def _assert_contains_any(output: str, cfg: dict, _ctx: dict) -> tuple[bool, str]:
    values = cfg.get("values", [])
    found = any(v in output for v in values)
    if not found:
        return False, f"输出未包含以下任一内容：{values}"
    return True, "OK"


def _assert_min_word_count(output: str, cfg: dict, _ctx: dict) -> tuple[bool, str]:
    count = cfg.get("count", 0)
    actual = len(output.replace(" ", "").replace("\n", ""))
    if actual < count:
        return False, f"输出字数不足（{actual} < {count}）"
    return True, "OK"


def _assert_json_extractable(output: str, cfg: dict, _ctx: dict) -> tuple[bool, str]:
    """验证输出中能提取特定字段（用正则）。"""
    fields = cfg.get("fields", [])
    for f in fields:
        pattern = rf"{re.escape(f)}[：:]\s*(\S+)"
        if not re.search(pattern, output):
            return False, f"无法从输出中提取字段「{f}」（格式：{f}：值）"
    return True, "OK"


def _assert_no_error_marker(output: str, _cfg: dict, _ctx: dict) -> tuple[bool, str]:
    if output.startswith("[ERROR]"):
        return False, f"输出包含错误标记: {output[:100]}"
    return True, "OK"


def _assert_language_match(output: str, cfg: dict, _ctx: dict) -> tuple[bool, str]:
    """检查输出语言是否符合要求（中文/英文）。"""
    expected = cfg.get("language", "zh")
    if expected == "zh":
        chinese_ratio = sum(1 for c in output if '\u4e00' <= c <= '\u9fff') / max(len(output), 1)
        if chinese_ratio < 0.1:
            return False, f"要求中文输出，但检测到大量非中文内容（中文占比 {chinese_ratio:.1%}）"
    return True, "OK"


def _assert_score_above(output: str, cfg: dict, ctx: dict) -> tuple[bool, str]:
    """检查前序步骤的质量评分是否达标（用于条件触发）。"""
    threshold = cfg.get("threshold", 3.0)
    step_id = cfg.get("from_step")
    # 从 context 的 steps 中查找质量评分
    for step in ctx.get("steps", []):
        if step_id and step.get("step") != step_id:
            continue
        score = step.get("quality_score", {})
        if isinstance(score, dict):
            total = score.get("total_score", 0)
            if total < threshold:
                return False, f"步骤 {step.get('step', '?')} 质量评分 {total:.1f} 低于阈值 {threshold}"
    return True, "OK"


_POST_HANDLERS: dict[str, Any] = {
    "output_not_empty": _assert_output_not_empty,
    "contains_all": _assert_contains_all,
    "contains_any": _assert_contains_any,
    "min_word_count": _assert_min_word_count,
    "json_extractable": _assert_json_extractable,
    "no_error_marker": _assert_no_error_marker,
    "language_match": _assert_language_match,
    "score_above": _assert_score_above,
}
