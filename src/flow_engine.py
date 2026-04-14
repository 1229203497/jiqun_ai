"""FlowEngine: 顺序执行 Flow，管理累积上下文，支持重跑。

Harness Engineering 增强（6层架构）：
- L1 信息边界:    ContextBudget 上下文利用率监控 (40%/60%/75% 阈值)
- L3 执行编排:    StepAssertions 步间断言（语义/依赖约束）
- L4 记忆与状态:  RunState 结构化状态 + artifacts 提取
- L5 评估与观测:  Model Tiering 差异化模型策略 + 步级 metrics
- L6 约束/验证/恢复: OutputLinter 输出结构校验 + 自愈循环
                      GuardRails 预/后执行拦截器（注入检测/压缩/拒绝）
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

from src.agent import Agent
from src.context_budget import ContextBudget
from src.guard_rails import GuardRails, _semantic_extract_step, _STEP_HEADER_RE
from src.model_adapter import ModelAdapter
from src.output_linter import OutputLinter
from src.run_state import RunState
from src.step_assertions import StepAssertions
from src.prompts import PROMPT_MAP
from src.prompts_qa_v2 import QA_TECH_SUPPORT_V2, QA_TECH_SUPPORT_V3, build_qa_prompt
from src.prompts_versioned import get_prompt_version
from src.schema import validate_output, validate_quality_score
from src.step_log import (
    RunLog,
    StepLog,
    load_run,
    save_final_output,
    save_run_meta,
    save_step,
)

# 加载 .env（如果存在）
_env_path = Path(__file__).resolve().parent.parent / ".env"
if _env_path.exists():
    for line in _env_path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip())

# 修复 SOCKS 代理兼容性：httpx 的 SOCKS+SSL 有 bug，统一用 HTTP 代理
_http_proxy = os.environ.get("HTTP_PROXY", os.environ.get("http_proxy", ""))
if _http_proxy:
    for _var in ("ALL_PROXY", "all_proxy"):
        if os.environ.get(_var, "").startswith("socks"):
            os.environ[_var] = _http_proxy


class FlowEngine:
    """加载 Flow 配置，创建 Agent，顺序执行并记录日志。

    支持多模型切换：每个 step 可以单独指定 model、api_base、api_key。
    支持Prompt版本管理：记录每个step使用的prompt版本。
    支持质量评分：QA步骤输出6维度评分。
    """

    def __init__(
        self,
        config_path: str,
        qa_version: str | None = None,
        provider: str | None = None,
    ):
        with open(config_path, encoding="utf-8") as f:
            self.config = yaml.safe_load(f)

        # 如果指定了 provider，用 provider 配置覆盖默认模型设置
        self._merge_system_to_user = False
        if provider:
            from src.provider import apply_provider_to_flow_config, get_provider_env
            self.config = apply_provider_to_flow_config(self.config, provider)
            env = get_provider_env(provider)
            self._merge_system_to_user = env.get("merge_system_to_user", False)

        self.config_path: str = config_path
        self.flow_name: str = self.config["flow_name"]

        # 读取默认模型配置
        self.default_model: str = self.config.get(
            "default_model", self.config.get("model", "anthropic/MiniMax-M2.7")
        )
        self.default_api_base: str | None = self.config.get(
            "default_api_base", self.config.get("api_base")
        )
        default_api_key_env = self.config.get(
            "default_api_key_env", self.config.get("api_key_env")
        )
        self.default_api_key: str | None = (
            os.environ.get(default_api_key_env, "") if default_api_key_env else None
        )

        self.step_configs: list[dict] = self.config["steps"]
        self.output_fields: list[str] = self.config["output_fields"]

        self.default_temperature: float | None = self.config.get("default_temperature")
        self.default_max_tokens: int | None = self.config.get("default_max_tokens")
        self.max_context_chars: int = self.config.get("max_context_chars", 0)

        # 创建默认 ModelAdapter（用于没有单独配置模型的 step）
        self.default_adapter = ModelAdapter(
            model=self.default_model,
            api_base=self.default_api_base,
            api_key=self.default_api_key,
            merge_system_to_user=self._merge_system_to_user,
            temperature=self.default_temperature,
            max_tokens=self.default_max_tokens,
        )

        # 读取QA版本配置（v1或v2，默认v2）
        # CLI参数优先于配置文件
        self.qa_version: str = qa_version or self.config.get("qa_version", "v2")

        # ── Harness: 加载 Model Tiers 配置（必须在 Agent 创建之前） ──
        self._model_tiers = self._load_model_tiers()

        # 初始化 ToolRouter（如果有任何工具配置：global/flow/step 级）
        self._tool_router = None
        has_tools = (
            any(sc.get("tools") for sc in self.step_configs)
            or self.config.get("flow_tools")
        )
        if has_tools:
            mcp_config = str(
                Path(config_path).resolve().parent / "mcp_servers.yaml"
            )
            from src.tool_router import ToolRouter
            self._tool_router = ToolRouter(mcp_config)

        # 创建 Agent 列表，每个 Agent 可以有独立的模型配置
        from src.prompt_composer import compose_prompt

        self.agents: list[Agent] = []
        for sc in self.step_configs:
            prompt_key = sc["prompt_key"]
            # QA步骤根据配置选择版本（QA prompt 是动态生成的，不走文件）
            if prompt_key == "qa_tech_support":
                step_ids = [s["id"] for s in self.step_configs]
                step_names = [s["name"] for s in self.step_configs]
                system_prompt = build_qa_prompt(
                    output_fields=self.output_fields,
                    step_ids=step_ids,
                    step_names=step_names,
                    qa_version=self.qa_version,
                )
            else:
                # 优先从 runtime_prompts/ 组装（4文件模式）
                system_prompt = compose_prompt(prompt_key)
                if system_prompt is None:
                    # fallback: 代码中注册的 prompt
                    if prompt_key in PROMPT_MAP:
                        system_prompt = PROMPT_MAP[prompt_key]
                    else:
                        system_prompt = _load_prompt_from_module(
                            sc.get("prompt_module"), prompt_key
                        )

            # 读取 step 级别的模型配置（可选）
            # Harness L5: tier 字段可引用 providers.yaml 中的 model_tiers
            tier_overrides = self._resolve_tier(sc)
            step_model = sc.get("model") or tier_overrides.get("model")
            step_api_base = sc.get("api_base") or tier_overrides.get("api_base")
            step_api_key = None
            if sc.get("api_key_env"):
                step_api_key = os.environ.get(sc["api_key_env"], "")
            elif tier_overrides.get("api_key"):
                step_api_key = tier_overrides["api_key"]
            step_temperature = sc.get("temperature")
            step_max_tokens = sc.get("max_tokens")

            # 解析工具配置（三级合并：global + flow + step）
            step_tools = None          # 传入 Agent API 的正式工具定义
            global_tools_text = None   # 仅注入 prompt 文字说明，不走 API tool_calls
            # 只有步骤自身显式配置了 tools 才走正式 API tool_calls；
            # flow_tools / global_tools 仅作文字说明注入 prompt，避免 DeepSeek 等
            # 模型把分析内容塞进工具参数而非直接输出。
            has_explicit_tools = bool(sc.get("tools"))
            if has_explicit_tools and self._tool_router:
                # 步骤显式配置了工具 → 正式 API tool_calls 模式
                step_tools = self._tool_router.get_tools_for_step(
                    sc, flow_config=self.config
                )
            elif self._tool_router and self._tool_router.get_global_tools():
                # 全局工具：只把说明文字追加到 prompt，不走 API tool_calls
                # 避免 DeepSeek 等模型把分析内容塞进工具参数而非直接输出
                global_tools_text = self._tool_router.get_tools_for_step(
                    sc, flow_config=self.config
                )

            # 有工具时自动生成 TOOLS.md 内容追加到 prompt
            tools_for_md = step_tools or global_tools_text
            if tools_for_md:
                from src.prompt_composer import generate_tools_md
                tools_md = generate_tools_md(tools_for_md)
                if tools_md:
                    system_prompt = system_prompt + "\n\n" + tools_md

            agent = Agent(
                step_id=sc["id"],
                name=sc["name"],
                system_prompt=system_prompt,
                adapter=self.default_adapter,
                model=step_model,
                api_base=step_api_base,
                api_key=step_api_key,
                tools=step_tools or None,          # 只有显式配置时才传
                tool_router=self._tool_router if step_tools else None,
                temperature=step_temperature,
                max_tokens=step_max_tokens,
            )
            self.agents.append(agent)

        # ── Harness: 初始化所有 Harness 组件 ──
        self._linter = OutputLinter()
        self._budget = ContextBudget()
        self._assertions = StepAssertions()
        self._guard = GuardRails()

        # 加载知识注入（静态 YAML 数据）
        self._knowledge_text = self._load_knowledge_inject()

        # 预检索配置（RAG 文档检索）
        self._pre_retrieval_cfg = self.config.get("knowledge_pre_retrieval", {})

    def _load_model_tiers(self) -> dict:
        """从 providers.yaml 加载 model_tiers 配置。

        Harness L5: 差异化模型策略 — 用 tier 名引用模型配置。
        """
        providers_path = Path(self.config_path).resolve().parent / "providers.yaml"
        if not providers_path.exists():
            return {}
        try:
            data = yaml.safe_load(providers_path.read_text(encoding="utf-8"))
            return data.get("model_tiers", {})
        except Exception as e:
            logger.warning("加载 model_tiers 失败: %s", e)
            return {}

    def _resolve_tier(self, step_config: dict) -> dict:
        """将 step 的 tier 配置解析为具体的 model/api_base/api_key。

        如果 step 没有 tier 字段或 tier 不存在，返回空 dict（不影响现有逻辑）。
        step 自带的 model 字段优先于 tier。
        """
        # step 已显式指定 model，tier 不生效
        if step_config.get("model"):
            return {}

        tier_name = step_config.get("tier")
        if not tier_name or tier_name not in self._model_tiers:
            return {}

        tier = self._model_tiers[tier_name]
        result = {}
        if tier.get("model"):
            result["model"] = tier["model"]
        if tier.get("api_base"):
            result["api_base"] = tier["api_base"]
        if tier.get("api_key_env"):
            result["api_key"] = os.environ.get(tier["api_key_env"], "")
        return result

    def _load_knowledge_inject(self) -> str | None:
        """读取 knowledge_inject 配置，返回渲染后的知识文本（含时效性检查）。

        配置示例（Flow YAML）：
            knowledge_inject:
              file: "knowledge/battery_prices.yaml"
              max_tokens: 2000
        """
        ki_cfg = self.config.get("knowledge_inject")
        if not ki_cfg:
            return None

        file_path = ki_cfg.get("file", "")
        if not file_path:
            return None

        # 解析路径（相对于项目根目录）
        project_root = Path(__file__).resolve().parent.parent
        knowledge_path = Path(file_path)
        if not knowledge_path.is_absolute():
            knowledge_path = project_root / knowledge_path

        if not knowledge_path.exists():
            logger.warning("知识文件不存在: %s", knowledge_path)
            return None

        data = yaml.safe_load(knowledge_path.read_text(encoding="utf-8"))
        if not data:
            return None

        # 时效性检查
        freshness_warning = ""
        meta = data.get("meta", {})
        updated_at = meta.get("updated_at", "")
        if updated_at:
            try:
                from datetime import date
                last_update = date.fromisoformat(str(updated_at))
                days_ago = (date.today() - last_update).days
                if days_ago > 30:
                    freshness_warning = (
                        f"\n⚠️ 以下数据最后更新于 {days_ago} 天前（{updated_at}），"
                        "报价和参数仅供参考，请建议客户与产品部确认最新价格。\n"
                    )
                    logger.warning(
                        "知识文件 %s 已 %d 天未更新", knowledge_path.name, days_ago
                    )
            except (ValueError, TypeError):
                pass

        # 渲染为文本
        rendered = self._render_knowledge_data(data)

        # Token 硬限制（粗估：1 中文字 ≈ 1.5 token）
        max_tokens = ki_cfg.get("max_tokens", 2000)
        max_chars = int(max_tokens / 1.5)
        if len(rendered) > max_chars:
            rendered = rendered[:max_chars] + "\n\n... (数据已截断，完整数据请查阅产品参数库)"
            logger.warning(
                "知识注入超过 %d token 限制，已截断（原始 %d 字符 → %d 字符）",
                max_tokens, len(rendered), max_chars,
            )

        return freshness_warning + rendered

    @staticmethod
    def _render_knowledge_data(data: dict) -> str:
        """将知识 YAML 数据渲染为 Agent 可读的文本格式。"""
        parts = []

        # 产品参数
        products = data.get("products", [])
        if products:
            parts.append("### 产品参数与价格（公司内部数据）")
            for p in products:
                line = (
                    f"- **{p.get('model', '?')}** ({p.get('category', '')}): "
                    f"容量{p.get('capacity', '?')}, "
                    f"温度范围{p.get('temp_range', '?')}, "
                    f"循环寿命{p.get('cycle_life', '?')}, "
                    f"能��密度{p.get('energy_density', '?')}, "
                    f"价格{p.get('price_range', '?')}, "
                    f"交期{p.get('lead_time', '?')}"
                )
                if p.get("note"):
                    line += f" — {p['note']}"
                parts.append(line)

        # PACK方案
        packs = data.get("pack_solutions", [])
        if packs:
            parts.append("\n### PACK 方案与报价")
            for pk in packs:
                line = (
                    f"- **{pk.get('name', '?')}**: "
                    f"{pk.get('config', '?')}, "
                    f"容量{pk.get('capacity', '?')}, "
                    f"BMS: {pk.get('bms', '?')}, "
                    f"价格{pk.get('price_range', '?')}"
                )
                if pk.get("note"):
                    line += f" �� {pk['note']}"
                parts.append(line)

        # 竞品参考
        competitors = data.get("competitor_reference", [])
        if competitors:
            parts.append("\n### 竞品参考（公开信息）")
            for c in competitors:
                parts.append(
                    f"- **{c.get('brand', '?')}**: "
                    f"{c.get('low_temp_product', '?')}, "
                    f"温度{c.get('temp_range', '?')}, "
                    f"价格水平: {c.get('price_level', '?')}, "
                    f"优势: {c.get('advantage', '?')}"
                )

        return "\n".join(parts)

    def _do_pre_retrieval(self, task_input: str) -> str:
        """执行 RAG 预检索，返回格式化文本。"""
        top_k = self._pre_retrieval_cfg.get("top_k", 3)
        max_tokens = self._pre_retrieval_cfg.get("max_tokens", 1500)
        try:
            from src.knowledge_rag import pre_retrieve
            text = pre_retrieve(task_input, top_k=top_k, max_tokens=max_tokens)
            if text:
                logger.info("RAG 预检索命中 %d 字符", len(text))
            return text
        except Exception as e:
            logger.warning("RAG 预检索失败: %s", e)
            return ""

    def _load_repair_config(self):
        """从 Flow 配置文件中读取 repair 配置段。"""
        from src.repair import RepairConfig

        repair_cfg = self.config.get("repair", {})
        if not repair_cfg:
            return None
        return RepairConfig(
            enabled=repair_cfg.get("enabled", False),
            max_retries=repair_cfg.get("max_retries", 3),
            min_score=repair_cfg.get("min_score", 3.5),
            min_delta=repair_cfg.get("min_delta", 0.2),
            min_dimension_score=repair_cfg.get("min_dimension_score", 3.0),
            regression_tolerance=repair_cfg.get("regression_tolerance", -0.1),
        )

    def run_with_repair(
        self,
        task_input: str,
        repair_config=None,
        on_step_done=None,
        on_round_done=None,
    ) -> tuple[RunLog, object | None]:
        """执行完整 Flow，QA 不达标时自动修复循环。

        Returns:
            (最终 RunLog, RepairHistory | None)
        """
        from src.repair import RepairConfig, needs_repair, repair_cycle

        run_log = self.run(task_input, on_step_done=on_step_done)

        config = repair_config or self._load_repair_config()
        if not config or not config.enabled:
            return run_log, None

        if not needs_repair(run_log, config):
            return run_log, None

        history = repair_cycle(
            engine=self,
            run_log=run_log,
            config=config,
            on_round_done=on_round_done,
        )

        final_run = load_run(history.final_run_id) if history.final_run_id else run_log
        return final_run, history

    # ─── 共用执行逻辑 ─────────────────────────────────

    def _execute_step(
        self, agent: Agent, i: int, run_id: str, context: dict,
        task_input: str, rendered_override: str | None = None,
        on_token=None,
    ) -> tuple[StepLog, float]:
        """执行单个 step，返回 (StepLog, elapsed_seconds)。

        run() 和 rerun_from() 共用此方法，消除代码重复。

        Harness 增强：
        - L1/L5: ContextBudget 追踪 token 利用率和成本
        - L6: OutputLinter 校验输出 + 自愈循环
        """
        rendered = rendered_override or _render_context(context)
        step_config = self.step_configs[i]

        prompt_key = step_config["prompt_key"]
        prompt_version = get_prompt_version(prompt_key)

        # ── Harness L1/L5: 上下文预算预检查 ──
        actual_model = agent.model or self.default_model
        budget_report = self._budget.pre_check(
            agent.system_prompt, rendered, actual_model,
        )

        # ── Harness L6: GuardRails 预执行检查 ──
        guard_pre = self._guard.pre_check(
            agent.step_id, step_config, rendered, agent.system_prompt,
        )
        if not guard_pre.passed:
            # hard block：返回错误 StepLog
            step_metadata = {"guard_block": guard_pre.issues}
            step_log = StepLog(
                run_id=run_id, step_index=i, step_id=agent.step_id,
                agent_name=agent.name, timestamp=datetime.now().isoformat(),
                input=task_input if i == 0 else context["steps"][-1]["output"],
                rendered_context=rendered, system_prompt=agent.system_prompt,
                model=actual_model,
                output=f"[GUARD_BLOCK] {'; '.join(guard_pre.issues)}",
                status="error", metadata=step_metadata,
            )
            save_step(step_log)
            return step_log, 0.0
        if guard_pre.action == "compress" and guard_pre.compressed_context:
            rendered = guard_pre.compressed_context
            logger.info("GuardRails [%s]: 已应用上下文压缩", agent.step_id)

        # Merge flow-level default_retry with step-level retry (step takes precedence)
        flow_retry = self.config.get("default_retry", {})
        step_retry = step_config.get("retry", {})
        retry_cfg = {**flow_retry, **step_retry}
        max_retries = retry_cfg.get("max_retries", 0)
        retry_delay = retry_cfg.get("delay", 2.0)
        retry_backoff = retry_cfg.get("backoff", 2.0)
        retry_on = retry_cfg.get("retry_on", ["error"])

        current_delay = retry_delay
        retry_count = 0
        last_result = None
        elapsed = 0.0
        for attempt in range(max_retries + 1):
            t0 = time.time()
            result = agent.run(rendered, on_token=on_token)
            elapsed = time.time() - t0
            last_result = result
            if result["status"] not in retry_on or attempt >= max_retries:
                break
            retry_count += 1
            logger.warning(
                "Step %s 第%d次失败(status=%s)，%.1fs后重试...",
                agent.step_id, attempt + 1, result["status"], current_delay,
            )
            time.sleep(current_delay)
            current_delay *= retry_backoff
        result = last_result

        # ── Harness L6: OutputLinter 校验 + 自愈循环 ──
        output_rules = step_config.get("output_rules", [])
        lint_max_retries = step_config.get("lint_max_retries", 2)
        lint_retries = 0
        lint_passed = True

        if output_rules and result["status"] == "success":
            lint_result = self._linter.lint(result["output"], output_rules, rendered)
            lint_passed = lint_result.passed

            # 保留迄今最优结果（错误最少且输出最长），防止修复重试反而破坏输出
            best_result = result
            best_lint_errors = len(lint_result.errors)

            while not lint_result.passed and lint_retries < lint_max_retries:
                lint_retries += 1
                fix_prompt = self._linter.build_fix_prompt(
                    result["output"], lint_result
                )
                logger.warning(
                    "Step %s lint 失败 (%d errors)，第%d次自愈重试...",
                    agent.step_id, len(lint_result.errors), lint_retries,
                )
                # 将修复提示追加到上下文，让 Agent 重新生成
                fix_rendered = rendered + "\n\n---\n\n" + fix_prompt
                t0 = time.time()
                result = agent.run(fix_rendered, on_token=on_token)
                elapsed += time.time() - t0

                if result["status"] != "success":
                    break
                lint_result = self._linter.lint(
                    result["output"], output_rules, rendered
                )
                lint_passed = lint_result.passed

                # 更新最优：错误更少，或错误相同但输出更完整
                cur_errors = len(lint_result.errors)
                if cur_errors < best_lint_errors or (
                    cur_errors == best_lint_errors
                    and len(result.get("output", "")) > len(best_result.get("output", ""))
                ):
                    best_result = result
                    best_lint_errors = cur_errors

            if not lint_passed:
                logger.warning(
                    "Step %s lint 最终未通过 (重试 %d 次后仍有 %d 个错误)，使用最优输出",
                    agent.step_id, lint_retries, best_lint_errors,
                )
                # 回退到最优输出，而非最后一次可能更差的修复尝试
                result = best_result

        # ── Harness L6: GuardRails 后执行检查 ──
        guard_post = self._guard.post_check(agent.step_id, result["output"], step_config)
        if not guard_post.passed:
            # 后置检查失败（空输出、ERROR）：覆盖状态
            result["status"] = "error"
        guard_warnings = guard_post.issues if guard_post.action == "warn" else []

        # ── Harness L3: StepAssertions 断言检查 ──
        assertions_cfg = step_config.get("assertions", {})
        post_assertions = assertions_cfg.get("post", []) if assertions_cfg else []
        propagation_cfg = assertions_cfg.get("propagation", []) if assertions_cfg else []
        assertion_report = self._assertions.check_post(
            agent.step_id, result["output"], post_assertions, context
        )
        prop_report = self._assertions.check_propagation(
            agent.step_id, result["output"], propagation_cfg
        )
        if assertion_report.hard_failures:
            errs = [r.message for r in assertion_report.hard_failures]
            logger.warning("Step %s 断言失败 (hard_fail): %s", agent.step_id, errs)
        if prop_report.warnings:
            for w in prop_report.warnings:
                logger.info("Step %s 传播警告: %s", agent.step_id, w.message)

        # ── Harness L5: 记录实际 token 用量和成本 ──
        budget_report = self._budget.post_record(
            budget_report, result.get("raw_response", {}), actual_model,
        )

        # 提取工具调用日志（如果有）
        step_metadata = {}
        if result.get("tool_calls_log"):
            step_metadata["tool_calls_log"] = result["tool_calls_log"]
        if retry_count > 0:
            step_metadata["retry_count"] = retry_count

        # Harness metrics 注入 metadata
        step_metadata["context_metrics"] = budget_report.to_dict()
        step_metadata["lint"] = {
            "rules_count": len(output_rules),
            "passed": lint_passed,
            "retries": lint_retries,
        }
        step_metadata["assertions"] = {
            "post_count": len(post_assertions),
            "all_passed": assertion_report.all_passed,
            "hard_failures": [r.message for r in assertion_report.hard_failures],
            "warnings": guard_warnings + [w.message for w in prop_report.warnings],
        }

        step_log = StepLog(
            run_id=run_id,
            step_index=i,
            step_id=agent.step_id,
            agent_name=agent.name,
            timestamp=datetime.now().isoformat(),
            input=task_input if i == 0 else context["steps"][-1]["output"],
            rendered_context=rendered,
            system_prompt=result["prompt"],
            model=result["model"],
            output=result["output"],
            status=result["status"],
            raw_response=result["raw_response"],
            prompt_version=prompt_version,
            input_tokens=budget_report.actual_prompt_tokens,
            output_tokens=budget_report.actual_completion_tokens,
            metadata=step_metadata,
        )

        save_step(step_log)
        return step_log, elapsed

    def _finalize_run(
        self, run_log: RunLog, prompt_versions: dict,
        run_type: str = "normal", source_run_id: str | None = None,
        from_step: int | None = None,
    ) -> RunLog:
        """解析 QA 输出、保存 final_output 和 run_meta。

        run() 和 rerun_from() 共用此方法。
        """
        final_output, qa_result = _parse_qa_output(
            run_log.steps[-1].output, self.output_fields
        )
        run_log.final_output = final_output
        run_log.qa_result = qa_result
        run_log.prompt_versions = prompt_versions

        if qa_result and qa_result.get("quality_score"):
            run_log.quality_score = qa_result.get("quality_score")
            run_log.steps[-1].quality_score = qa_result.get("quality_score")
            save_step(run_log.steps[-1])

        # Harness L5: 将预算汇总写入 qa_result
        if qa_result is not None:
            qa_result["harness_metrics"] = self._budget.get_run_summary()

        if final_output:
            save_final_output(run_log.run_id, final_output, qa_result)

        save_run_meta(
            run_log,
            run_type=run_type,
            source_run_id=source_run_id,
            from_step=from_step,
            config_path=self.config_path,
        )

        # 第3层知识库：高质量结果自动归档
        if final_output and run_log.quality_score:
            try:
                from src.case_archive import auto_archive
                auto_archive(
                    run_id=run_log.run_id,
                    task_input=run_log.task_input,
                    final_output=final_output,
                    quality_score=run_log.quality_score,
                    flow_name=self.flow_name,
                    config_path=self.config_path,
                )
            except Exception as e:
                logger.warning("自动归档失败（不影响运行结果）: %s", e)

        return run_log

    # ─── 公开方法 ─────────────────────────────────────

    def run(self, task_input: str, on_step_done=None, on_token=None,
            context_extra: dict | None = None,
            on_step_metrics=None) -> RunLog:
        """执行完整 Flow。

        on_token: 可选回调 (step_idx: int, token: str) → None，流式输出时逐 token 调用。
        context_extra: 额外注入 context 的键值（如多轮对话历史）。
        on_step_metrics: 可选回调 (step_idx: int, metrics: dict) → None，
                         每步完成后推送 Harness metrics（token/成本/利用率/lint/断言）。
        """
        import concurrent.futures

        # Harness: 每次 run 重置预算追踪器
        self._budget = ContextBudget()

        run_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        run_log = RunLog(run_id=run_id, task_input=task_input, flow_name=self.flow_name)
        prompt_versions = {}
        context: dict = {"task_input": task_input, "steps": []}
        if self._knowledge_text:
            context["knowledge"] = self._knowledge_text
        if context_extra:
            context.update(context_extra)

        # Harness L4: 初始化 RunState（结构化状态）
        run_state = RunState(
            task_input=task_input,
            knowledge=self._knowledge_text,
        )

        # RAG 预检索（在 Flow 开始前，根据任务描述检索相关文档）
        if self._pre_retrieval_cfg.get("enabled"):
            rag_text = self._do_pre_retrieval(task_input)
            context["rag_docs"] = rag_text
            run_state.rag_docs = rag_text

        max_chars = self.max_context_chars
        prev_step_log = None

        # 构建执行组（支持 parallel_group）
        groups: list[list[int]] = []  # 每个元素是一组 step 索引
        i = 0
        while i < len(self.agents):
            pg = self.step_configs[i].get("parallel_group")
            if pg:
                group = [i]
                j = i + 1
                while j < len(self.agents) and self.step_configs[j].get("parallel_group") == pg:
                    group.append(j)
                    j += 1
                groups.append(group)
                i = j
            else:
                groups.append([i])
                i += 1

        for group in groups:
            if len(group) == 1:
                # ── 顺序执行 ───────────────────────────────────────────
                idx = group[0]
                agent = self.agents[idx]
                prompt_key = self.step_configs[idx]["prompt_key"]
                run_if = self.step_configs[idx].get("run_if", "")

                if run_if and not _eval_run_if(run_if, context, prev_step_log):
                    # 跳过此步骤
                    skipped = StepLog(
                        run_id=run_id, step_index=idx, step_id=agent.step_id,
                        agent_name=agent.name, timestamp=datetime.now().isoformat(),
                        input="", rendered_context="", system_prompt="",
                        model=agent.model or self.default_model, output="[已跳过]",
                        status="skipped", source="executed",
                        prompt_version=prompt_key,
                    )
                    run_log.steps.append(skipped)
                    if on_step_done:
                        on_step_done(idx, len(self.agents), agent.name, 0.0, "skipped", "[已跳过]")
                    prev_step_log = skipped
                    continue

                # 传入 max_chars 用于渲染
                rendered = _render_context(context, max_chars)
                step_on_token = (lambda i2: lambda t: on_token(i2, t))(idx) if on_token else None
                step_log, elapsed = self._execute_step(
                    agent, idx, run_id, context, task_input,
                    rendered_override=rendered,
                    on_token=step_on_token,
                )
                run_log.steps.append(step_log)
                prompt_versions[prompt_key] = step_log.prompt_version
                context["steps"].append({
                    "step": agent.step_id, "agent_name": agent.name, "output": step_log.output,
                })
                # Harness L4: 更新 RunState
                run_state.add_step(agent.step_id, agent.name, step_log.output, step_log.status)
                artifacts_extract = self.step_configs[idx].get("artifacts_extract", [])
                if artifacts_extract:
                    run_state.extract_artifacts(agent.step_id, step_log.output, artifacts_extract)

                prev_step_log = step_log
                if on_step_done:
                    on_step_done(idx, len(self.agents), agent.name, elapsed, step_log.status, step_log.output)
                # Harness L5: 推送 step_metrics 给可观测性仪表盘
                if on_step_metrics:
                    on_step_metrics(idx, _build_step_metrics(step_log))

            else:
                # ── 并行执行 ───────────────────────────────────────────
                # 所有并行步骤共享同一上下文快照
                shared_rendered = _render_context(context, max_chars)
                results: dict[int, tuple] = {}

                def _run_parallel_step(idx: int) -> tuple:
                    a = self.agents[idx]
                    tok_cb = (lambda i2: lambda t: on_token(i2, t))(idx) if on_token else None
                    return idx, *self._execute_step(
                        a, idx, run_id, context, task_input,
                        rendered_override=shared_rendered,
                        on_token=tok_cb,
                    )

                with concurrent.futures.ThreadPoolExecutor(max_workers=len(group)) as executor:
                    futures = {executor.submit(_run_parallel_step, idx): idx for idx in group}
                    for fut in concurrent.futures.as_completed(futures):
                        res = fut.result()
                        results[res[0]] = (res[1], res[2])  # step_log, elapsed

                # 按原始顺序合并结果
                for idx in group:
                    step_log, elapsed = results[idx]
                    agent = self.agents[idx]
                    prompt_key = self.step_configs[idx]["prompt_key"]
                    run_log.steps.append(step_log)
                    prompt_versions[prompt_key] = step_log.prompt_version
                    context["steps"].append({
                        "step": agent.step_id, "agent_name": agent.name, "output": step_log.output,
                    })
                    # Harness L4: 更新 RunState（并行步骤）
                    run_state.add_step(agent.step_id, agent.name, step_log.output, step_log.status)
                    artifacts_extract = self.step_configs[idx].get("artifacts_extract", [])
                    if artifacts_extract:
                        run_state.extract_artifacts(agent.step_id, step_log.output, artifacts_extract)

                    prev_step_log = step_log
                    if on_step_done:
                        on_step_done(idx, len(self.agents), agent.name, elapsed, step_log.status, step_log.output)
                    if on_step_metrics:
                        on_step_metrics(idx, _build_step_metrics(step_log))

        # Harness L4: 将 artifacts 写入 run_meta（供后续查询）
        if run_state.artifacts:
            logger.info("RunState artifacts: %s", list(run_state.artifacts.keys()))

        return self._finalize_run(run_log, prompt_versions)

    def rerun_from(
        self,
        run_id: str,
        from_step: int,
        prompt_override: str | None = None,
        context_overlay: str | None = None,
        on_step_done=None,
    ) -> RunLog:
        """从某一步重跑。用旧 step 的 output 重建 context。"""
        # Harness: 每次 rerun 重置预算追踪器
        self._budget = ContextBudget()

        old_run = load_run(run_id)
        if old_run is None:
            raise ValueError(f"Run {run_id} not found")
        if from_step < 0 or from_step >= len(self.agents):
            raise ValueError(f"from_step must be 0..{len(self.agents) - 1}")

        new_run_id = (
            datetime.now().strftime("%Y%m%d_%H%M%S_%f") + f"_rerun_from_{from_step}"
        )
        new_run_log = RunLog(
            run_id=new_run_id, task_input=old_run.task_input, flow_name=self.flow_name,
        )
        context = {"task_input": old_run.task_input, "steps": []}
        if self._knowledge_text:
            context["knowledge"] = self._knowledge_text
        if self._pre_retrieval_cfg.get("enabled"):
            context["rag_docs"] = self._do_pre_retrieval(old_run.task_input)
        prompt_versions = {}

        # 复制旧 step（继承 metadata，修复数据丢失）
        for old_step in old_run.steps[:from_step]:
            copied = StepLog(
                run_id=new_run_id,
                step_index=old_step.step_index,
                step_id=old_step.step_id,
                agent_name=old_step.agent_name,
                timestamp=old_step.timestamp,
                input=old_step.input,
                rendered_context=old_step.rendered_context,
                system_prompt=old_step.system_prompt,
                model=old_step.model,
                output=old_step.output,
                status=old_step.status,
                source="inherited",
                raw_response=old_step.raw_response,
                prompt_version=old_step.prompt_version,
                metadata=old_step.metadata,  # 继承 tool_calls_log 等
            )
            save_step(copied)
            new_run_log.steps.append(copied)

            prompt_key = self.step_configs[old_step.step_index]["prompt_key"]
            prompt_versions[prompt_key] = old_step.prompt_version

            context["steps"].append({
                "step": old_step.step_id,
                "agent_name": old_step.agent_name,
                "output": old_step.output,
            })

        # 从 from_step 开始重新执行
        for i in range(from_step, len(self.agents)):
            agent = self.agents[i]
            prompt_key = self.step_configs[i]["prompt_key"]

            # 仅对 from_step 本身应用 prompt_override
            if i == from_step and prompt_override:
                agent_to_run = Agent(
                    step_id=agent.step_id,
                    name=agent.name,
                    system_prompt=prompt_override,
                    adapter=self.default_adapter,
                    model=agent.model,
                    api_base=agent.api_base,
                    api_key=agent.api_key,
                )
            else:
                agent_to_run = agent

            rendered = _render_context(context, self.max_context_chars)
            if context_overlay and i == from_step:
                rendered = rendered + "\n\n---\n\n" + context_overlay

            step_log, elapsed = self._execute_step(
                agent_to_run, i, new_run_id, context, old_run.task_input,
                rendered_override=rendered,
            )
            new_run_log.steps.append(step_log)
            prompt_versions[prompt_key] = step_log.prompt_version

            context["steps"].append({
                "step": agent_to_run.step_id,
                "agent_name": agent_to_run.name,
                "output": step_log.output,
            })

            if on_step_done:
                on_step_done(
                    i, len(self.agents), agent_to_run.name, elapsed, step_log.status, step_log.output,
                )

        return self._finalize_run(
            new_run_log, prompt_versions,
            run_type="rerun", source_run_id=run_id, from_step=from_step,
        )


def _render_context(context: dict, max_chars: int = 0) -> str:
    """将结构化 context 渲染为喂给模型的文本。

    如果存在已完成的步骤，会自动提取关键数据锚点（价格、预算、技术参数等），
    注入到上下文末尾，强制下游 Agent 引用而非自编数据。

    max_chars: 上下文最大字符数（0 = 不限制）。超出时从最早的步骤输出开始截断。
    """
    SEP = "\n\n---\n\n"
    fixed_parts: list[str] = [f"## 原始客户需求\n{context['task_input']}"]

    # 知识注入（静态数据，插在需求之后、历史步骤之前）
    if context.get("knowledge"):
        fixed_parts.append(
            "## 📋 产品知识库（公司内部数据，必须优先引用）\n"
            "以下数据来自公司产品参数库，涉及产品选型和报价时必须引用这些数据，"
            "不得凭空编造与下列数据矛盾的价格或参数。\n\n"
            + context["knowledge"]
        )

    # RAG 预检索结果（文档片段，插在静态知识之后）
    if context.get("rag_docs"):
        fixed_parts.append(
            "## 📚 相关文档参考（知识库检索结果）\n"
            "以下内容来自公司知识库的自动检索，可作为分析参考。\n\n"
            + context["rag_docs"]
        )

    # 多轮对话历史（Chat 模式注入）
    if context.get("conversation_history"):
        fixed_parts.append(
            "## 💬 对话历史（本次之前的轮次摘要）\n"
            "以下是本次对话之前的交互记录，可作为参考，但本次任务以当前用户输入为主。\n\n"
            + context["conversation_history"]
        )

    step_parts: list[str] = [
        f"## {step['agent_name']} 的分析结果\n{step['output']}"
        for step in context["steps"]
    ]

    # 上下文窗口管理：超出 max_chars 时从最旧的步骤开始丢弃，并生成语义摘要
    if max_chars > 0 and step_parts:
        fixed_base = SEP.join(fixed_parts)
        dropped_step_parts: list[str] = []
        while len(step_parts) > 1:
            candidate = SEP.join([fixed_base] + step_parts)
            # 留 10% 余量给数据锚点
            if len(candidate) <= int(max_chars * 0.9):
                break
            dropped_step_parts.append(step_parts.pop(0))  # 记录被丢弃的步骤
        if context.get("_window_notice") is not False and dropped_step_parts:
            summary_lines: list[str] = []
            for part in dropped_step_parts:
                header_match = _STEP_HEADER_RE.match(part)
                agent_label = header_match.group(1) if header_match else "早期步骤"
                parts_split = part.split("\n", 1)
                body = parts_split[1] if len(parts_split) > 1 else part
                digest = _semantic_extract_step(body, max_chars=300)
                summary_lines.append(f"**{agent_label}** | {digest}")
            step_parts.insert(
                0,
                f"## [增量上下文摘要] 已压缩最早的 {len(dropped_step_parts)} 个步骤（保留关键数据）\n"
                + "\n\n".join(summary_lines),
            )

    rendered = SEP.join(fixed_parts + step_parts)

    # 提取并注入数据锚点
    anchors = _extract_data_anchors(context)
    if anchors:
        anchor_lines = "\n".join(f"- {a}" for a in anchors)
        rendered += (
            "\n\n---\n\n"
            "## ⚠ 数据锚点（必须引用，不得自编数字）\n"
            "以下数据来自上游分析或原始需求，下游输出中涉及这些数据时必须直接引用，"
            "不得凭空编造不同的数字。如需调整，必须说明调整理由。\n\n"
            f"{anchor_lines}"
        )

    # 最终硬截断（极端情况兜底）
    if max_chars > 0 and len(rendered) > max_chars:
        rendered = rendered[:max_chars] + "\n\n...[上下文已截断，已达上下文窗口上限]"

    return rendered


def _eval_run_if(condition: str, context: dict, prev_step_log=None) -> bool:
    """安全地评估 run_if 条件表达式。

    可用变量：
        prev_status   上一步骤的状态（'success'/'error'/'warning'/'skipped'/'none'）
        prev_score    上一步骤的质量总分（float 或 None）
        step_count    当前已完成的步骤数
        True/False    布尔常量

    示例：
        run_if: "prev_status == 'success'"
        run_if: "prev_score is not None and prev_score >= 3.5"
        run_if: "step_count > 0"
    """
    if not condition or condition.strip().lower() in ("true", "1", "yes"):
        return True
    if condition.strip().lower() in ("false", "0", "no"):
        return False

    prev_score = None
    prev_status = "none"
    if prev_step_log is not None:
        prev_status = getattr(prev_step_log, "status", "none") or "none"
        qs = getattr(prev_step_log, "quality_score", None)
        if isinstance(qs, dict):
            prev_score = qs.get("total_score")

    safe_vars: dict = {
        "True": True, "False": False, "None": None,
        "prev_status": prev_status,
        "prev_score": prev_score,
        "step_count": len(context.get("steps", [])),
    }
    try:
        return bool(eval(condition, {"__builtins__": {}}, safe_vars))  # noqa: S307
    except Exception as e:
        logger.warning("run_if 条件 '%s' 评估失败: %s，默认执行", condition, e)
        return True


import re as _re

# 数据锚点提取的正则模式
_ANCHOR_PATTERNS = [
    # 价格/成本：匹配 "xx元/Wh" "xx万元" 等
    (_re.compile(
        r'(?:单价|售价|成本|报价|定价|预算|价格|BOM)[^\n]{0,20}?'
        r'[\d.]+\s*(?:[-~～至到]\s*[\d.]+\s*)?'
        r'(?:元/[Ww][Hh]|万元?|亿元?|元)',
    ), "价格/成本"),
    # 技术参数：匹配 "-30℃" "≥85%" "≥6000次" 等
    (_re.compile(
        r'(?:保持率|放电|循环寿命|可用率|容量|效率|能量密度)[^\n]{0,30}?'
        r'[≥≤><]?\s*[\d.]+\s*(?:%|次|℃|[Ww][Hh]|[Aa][Hh]|年)',
    ), "技术参数"),
    # 预算：匹配 "预算xxx万"
    (_re.compile(
        r'预算[^\n]{0,15}?[\d.]+\s*(?:[-~～至到]\s*[\d.]+\s*)?(?:万元?|亿元?|元)',
    ), "预算"),
    # 交付周期：匹配 "xx周" "xx个月"
    (_re.compile(
        r'(?:周期|交付|工期)[^\n]{0,15}?[\d.]+\s*(?:周|个?月|天)',
    ), "交付周期"),
    # 毛利率
    (_re.compile(
        r'毛利[率]?[^\n]{0,10}?[\d.]+\s*%',
    ), "毛利"),
]


def _extract_data_anchors(context: dict) -> list[str]:
    """从原始需求和已完成步骤中提取关键数据锚点。"""
    anchors = []
    seen = set()

    # 从原始需求提取
    _extract_from_text(context["task_input"], "原始需求", anchors, seen)

    # 从每个已完成步骤提取
    for step in context.get("steps", []):
        _extract_from_text(step["output"], step["agent_name"], anchors, seen)

    return anchors


def _extract_from_text(text: str, source: str, anchors: list, seen: set) -> None:
    """从文本中提取数据锚点。"""
    if not text or text.startswith("[ERROR]"):
        return

    for pattern, category in _ANCHOR_PATTERNS:
        for match in pattern.finditer(text):
            raw = match.group(0).strip()
            # 去重：相同数据不重复添加
            key = _re.sub(r'\s+', '', raw)
            if key in seen or len(raw) < 5:
                continue
            seen.add(key)
            anchors.append(f"【{category}｜{source}】{raw}")


def _load_prompt_from_module(module_path: str | None, prompt_key: str) -> str:
    """从指定模块动态加载 prompt。

    自动发现模块中所有 PROMPT_MAP_* 变量（不再硬编码），
    新增 Flow 只需在 prompt 模块中定义 PROMPT_MAP_XXX 即可。
    """
    if not module_path:
        raise ValueError(f"Prompt '{prompt_key}' not in PROMPT_MAP and no prompt_module specified")
    import importlib
    mod = importlib.import_module(module_path)
    # 自动发现所有 PROMPT_MAP_* 变量
    for attr_name in dir(mod):
        if attr_name.startswith("PROMPT_MAP_"):
            prompt_map = getattr(mod, attr_name)
            if isinstance(prompt_map, dict) and prompt_key in prompt_map:
                return prompt_map[prompt_key]
    raise ValueError(f"Prompt '{prompt_key}' not found in module '{module_path}'")


def _sanitize_json_text(text: str) -> str:
    """修复模型输出中常见的 JSON 破坏问题。

    主要处理：中文引号 \u201c\u201d 在 JSON 字符串值内与 JSON 双引号冲突。
    策略：将中文引号替换为书名号或单引号，避免 JSON 解析器误判。
    """
    import re

    # 替换中文左右双引号为「」（在 JSON 字符串值内不会冲突）
    # 只替换不在 JSON 结构位置的引号（即不在 key: "value" 的边界位置）
    # 简单策略：中文引号总是成对出现在内容中，直接替换
    text = text.replace("\u201c", "\u300c")  # " → 「
    text = text.replace("\u201d", "\u300d")  # " → 」
    text = text.replace("\u2018", "\u300e")  # ' → 『
    text = text.replace("\u2019", "\u300f")  # ' → 』
    return text


def _build_step_metrics(step_log) -> dict:
    """从 StepLog 提取 Harness metrics，用于 SSE step_metrics 事件。"""
    meta = step_log.metadata or {}
    ctx_metrics = meta.get("context_metrics", {})
    lint_meta = meta.get("lint", {})
    assert_meta = meta.get("assertions", {})
    return {
        "step_id": step_log.step_id,
        "step_index": step_log.step_index,
        "model": step_log.model,
        "status": step_log.status,
        # Context budget
        "prompt_tokens": ctx_metrics.get("actual_prompt_tokens", 0),
        "completion_tokens": ctx_metrics.get("actual_completion_tokens", 0),
        "total_tokens": (
            ctx_metrics.get("actual_prompt_tokens", 0)
            + ctx_metrics.get("actual_completion_tokens", 0)
        ),
        "context_utilization": ctx_metrics.get("utilization_ratio", 0.0),
        "context_zone": ctx_metrics.get("zone", "smart"),
        "cost_usd": ctx_metrics.get("cost_usd", 0.0),
        # Lint
        "lint_passed": lint_meta.get("passed", True),
        "lint_retries": lint_meta.get("retries", 0),
        # Assertions
        "assertions_all_passed": assert_meta.get("all_passed", True),
        "assertions_hard_failures": assert_meta.get("hard_failures", []),
        "warnings": assert_meta.get("warnings", []),
    }


def _parse_qa_output(
    raw_output: str, output_fields: list[str] | None = None
) -> tuple[dict | None, dict | None]:
    """解析 QA Agent 的 JSON 输出。容错处理。"""
    text = raw_output.strip()

    # 去除可能的 markdown 代码块标记
    if text.startswith("```"):
        lines = text.split("\n")
        # 去掉首行 ``` 和末行 ```
        lines = [l for l in lines if not l.strip().startswith("```")]
        text = "\n".join(lines).strip()

    # 修复中文引号等常见 JSON 破坏问题
    text = _sanitize_json_text(text)

    # 若文本不是纯 JSON，从中提取第一个顶层 JSON 对象（处理模型在 JSON 前后附加说明文字的情况）
    if not text.startswith("{"):
        import re as _re
        m = _re.search(r"\{[\s\S]*\}", text)
        if m:
            text = m.group(0)

    try:
        parsed = json.loads(text)
        final_output = parsed.get("final_output")
        qa_result = {
            "qa_result": parsed.get("qa_result", "unknown"),
            "issues": parsed.get("issues", []),
        }

        # 提取质量评分（新增）
        quality_score = parsed.get("quality_score")
        if quality_score:
            # 验证评分结构
            is_valid, issues = validate_quality_score(quality_score)
            if is_valid:
                qa_result["quality_score"] = quality_score
            else:
                qa_result["quality_score_validation_issues"] = issues
                # 尝试修复或保留原始数据
                qa_result["quality_score"] = quality_score
        
        # 计算总分和等级（如果评分存在）
        if qa_result.get("quality_score"):
            from src.schema import calculate_total_score, get_grade
            scores = qa_result["quality_score"].get("scores", {})
            if scores:
                total = calculate_total_score(scores)
                qa_result["quality_score"]["total_score"] = total
                qa_result["quality_score"]["grade"] = get_grade(total)

        # 二次校验（使用当前 Flow 的字段列表���
        if final_output:
            is_valid, issues = validate_output(final_output, fields=output_fields)
            if not is_valid:
                qa_result["qa_result"] = "fail"
                qa_result["issues"].extend(issues)

        return final_output, qa_result

    except json.JSONDecodeError as e:
        return None, {
            "qa_result": "error",
            "issues": [f"QA输出JSON解析失败: {e!s}"],
            "raw_output": raw_output[:500],
        }
