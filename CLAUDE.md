# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## ⚡ 快速上下文（必读）

**新会话开始时，先读 `PROJECT_MANIFEST.md`**（约 2,500 tokens），它包含：
- 所有核心模块的位置、行数、用途
- 全部 Flow 配置的步骤列表和输出字段
- 所有 Agent 的铁律数量和简介
- 关键设计决策（含"不用 LangGraph"等约定）
- 最近 8 条 git 提交记录
- 已知问题与注意事项

读完 `PROJECT_MANIFEST.md` 再决定是否需要深入读源文件，**不要直接遍历 src/ 或 runtime_prompts/**。

更新方法（修改代码后运行）：
```bash
.venv/bin/python3 scripts/gen_project_manifest.py
```

## Project Overview

多Agent智能体协同系统 — 面向新能源/锂电储能行业的多Agent协作平台。Phase 1 + Phase 2 核心功能已实现。

**业务域：** 低温电池与特种电池细分赛道（电芯、PACK、BMS、储能系统）

## Architecture

### System Layers (from `platform.md`)

```
Agent层 → Flow流程层 → 状态与调度层 → 模型层(LiteLLM) → 工具层 → API层 → 可视化控制台
```

### Four Design Principles

1. **Flow配置化** — 流程用配置驱动（YAML/JSON），不硬编码
2. **Agent无状态** — 纯 input → process → output，无内部持久状态
3. **Step级可观测** — 每步记录 input/prompt/model/output/tools
4. **局部重跑** — 从任意Step重新执行

### Agent Swarms (4 groups, 18+ agents)

| Swarm | Queen | Workers | Domain |
|-------|-------|---------|--------|
| 市场OPC团队 | OPC负责人 ⚔️ | 情报专家、架构师、客户成功、技术支持 | 市场拓展 |
| 郝龙-智能体市场 | (pipeline) | 获客AI→归档AI→触达AI→发布AI | 营销获客 |
| 郭云辉-产品部 | 产品经理 🎯 | 竞品研究、规划、合规、定制、运营 | 产品管理 |
| 独立Agent | — | 测试工程师、PM、Sourcing、简历搜索 | 支撑职能 |

### Agent File Convention

Each agent directory contains 4 standard files:

- `IDENTITY.md` — 角色定位、性格、能力边界、协作关系
- `SOUL.md` — 核心使命、价值观、行为准则
- `AGENTS.md` — 工作流程、功能模块（伪代码）、数据流、输出模板
- `USER.md` — 用户角色、权限矩阵、交互流程
- `TOOLS.md` (optional) — 外部平台配置

### Orchestration Patterns

- **Queen-Worker**: 一个Queen负责战略指挥，多个Worker执行专项（OPC团队、产品部）
- **Pipeline**: 顺序链式处理，标准化接口（获客→归档→触达→发布）
- **Cross-Swarm Interface**: 产品部↔OPC团队↔测试工程师，通过协同接口协作

## Implementation Plan (Phase 1 MVP)

已确定的执行方案：

- **链路**: OPC负责人 → 市场情报专家 → 解决方案架构师 → 客户成功经理 → 技术支持专家(QA)
- **任务**: 客户需求输入 → 输出结构化解决方案 JSON
- **Context传递**: 累积上下文（task_input + 全部历史steps），非简单串行
- **技术选型**: Python自研极简引擎，不用LangGraph/CrewAI/AutoGen
- **LiteLLM定位**: 仅做模型统一调用层，封装为 Agent → ModelAdapter → LiteLLM → 模型

### MVP Output Schema

```json
{
  "客户背景": "...",
  "核心需求": "...",
  "市场分析": "...",
  "竞品情况": "...",
  "解决方案": "...",
  "客户价值": "...",
  "风险与建议": "..."
}
```

### MVP Success Criteria

- 跑完 5-Agent 完整链路
- 每步有 step log（input/prompt/model/output）
- 可重跑某一步（修改prompt或切换模型后）
- QA Agent 输出 pass/fail + issues 列表

## Commands

```bash
# 运行完整 Flow
python3 cli.py run "客户需求描述"

# 指定 QA 版本运行（v1=基础校验, v2=六维度评分，默认v2）
python3 cli.py run "客户需求描述" --qa-version v2

# 查看历史运行
python3 cli.py show list

# 查看某次运行概览
python3 cli.py show <run_id>

# 查看某步详情（含 prompt、完整上下文、输出、质量评分）
python3 cli.py show <run_id> --step N

# 从某步重跑
python3 cli.py rerun <run_id> --from-step N

# 重跑并替换 prompt
python3 cli.py rerun <run_id> --from-step N --prompt "新的system prompt"

# 分析运行质量并给出优化建议
python3 cli.py optimize <run_id>

# 对比两次运行的质量
python3 cli.py compare-quality <run_id_1> <run_id_2>

# 查看 prompt 版本历史
python3 cli.py prompt-history <prompt_key>
python3 cli.py prompt-list

# AB 测试：同任务不同配置对比
python3 cli.py ab-test "任务描述" --config-a config/flow_opc.yaml --config-b config/flow_opc.yaml --qa-version-a v2 --qa-version-b v3

# 查看 AB 测试记录
python3 cli.py ab-list

# 跑测试
python3 -m pytest tests/ -v

# 启动调试 Web UI
python3 web/app.py --port 8080

# ── 跨蜂群编排 ──

# 查看编排配置（蜂群+事件绑定）
python3 cli.py swarm-list

# 跨蜂群编排执行（自动触发事件链: 获客→OPC→产品部）
python3 cli.py swarm-run "客户需求描述"

# 指定入口蜂群
python3 cli.py swarm-run "需求" --entry opc

# 查看编排会话列表
python3 cli.py swarm-status list

# 查看编排会话详情
python3 cli.py swarm-status <session_id>
```

模型密钥配置在 `.env` 文件中，当前使用智谱 GLM-4.7 模型（`ZHIPU_API_KEY`，OpenAI Compatible 接口）。

## Code Structure

```
src/
├── schema.py              # 7字段输出定义 + validate_output() + 六维度质量评分
├── model_adapter.py       # Agent→LiteLLM→Model 封装层（支持动态切换模型）
├── agent.py               # 无状态 Agent 基类（支持 step 级模型配置）
├── step_log.py            # StepLog/RunLog dataclass + 文件读写
├── prompts.py             # OPC 5个Agent的system prompt（PROMPT_MAP）
├── prompts_haolong.py     # 郝龙获客Pipeline 4个Agent prompt
├── prompts_product.py     # 产品部 4个Agent prompt
├── prompts_versioned.py   # Prompt 版本管理系统
├── prompts_qa_v2.py       # QA v2/v3 评分 prompt
├── quality.py             # 质量评估模块
├── compare.py             # 运行质量对比 + 优化建议
├── ab_test.py             # AB 测试引擎（并行执行+自动对比）
├── flow_engine.py         # FlowEngine: 顺序执行 + 累积上下文 + 重跑 + 多模型
├── event_bus.py           # 轻量级内存事件总线（Pub/Sub）
└── swarm_orchestrator.py  # 蜂群编排器: 跨Flow事件驱动 + 质量门控 + 数据转换
config/
├── flow_opc.yaml          # Flow 配置（step 定义 + 默认/step级模型 + QA版本）
└── swarm_orchestrator.yaml # 蜂群编排配置（蜂群注册 + 事件绑定规则）
prompt_versions/            # Prompt 版本存档（人类可读）
├── opc_leader/v1.txt, v2.txt
├── market_intel/v1.txt
├── solution_architect/v1.txt
├── customer_success/v1.txt
└── qa_tech_support/v1.txt
prompt_change_log.md        # 优化变更日志（改了什么/为什么/分数变化）
web/
├── app.py                 # Flask API（runs/steps/compare/export 端点）
└── index.html             # 调试面板（run列表 + 时间线 + step详情 + 对比 + 质量评分）
runs/                       # 运行日志（每次 run 一个目录）
events/                     # 事件总线日志（每个session一个目录）
swarm_sessions/             # 编排会话日志
```

核心数据流：`FlowEngine.run()` → 逐步调用 Agent → 每步写 StepLog JSON → QA 步骤产出 final_output + 质量评分

## Key Files

- `platform.md` — 系统总架构设计文档（7层架构、调试面板、LiteLLM策略、实施阶段）
- `agent_design/buildAgent/` — 所有Agent角色定义的根目录
- `src/flow_engine.py` — 核心引擎：累积上下文组装、顺序执行、重跑、多模型切换
- `src/prompts.py` — 5个Agent的prompt + 版本注册
- `src/prompts_qa_v2.py` — QA六维度评分prompt（完整性/逻辑一致性/需求匹配度/信息密度/行业专业性/可执行性）
- `config/flow_opc.yaml` — Flow配置：默认模型、step级模型覆盖、QA版本选择
- `docs/knowledge-base-plan.md` — 知识库(RAG)三层建设方案（静态注入→文档RAG→经验沉淀）

## Working with This Project

- 所有文档为中文，Agent设计面向中国新能源市场
- 修改Agent定义时保持5文件结构一致性（IDENTITY/SOUL/AGENTS/USER/TOOLS）
- Agent之间的协作关系在各自的IDENTITY.md和AGENTS.md中定义，修改时注意双向一致
- 跨Swarm接口变更需同步更新两端Agent的文档
- Context 内部用 dict 存储，渲染为文本喂给模型（存结构化，喂文本化）
- 运行日志不可变：rerun 创建新 run，不修改原始日志
- 每步立即写盘，中途失败不丢数据

## Progress Status

### Phase 1: 最小可用系统 ✅ 完成
- [x] OPC 5-Agent 串行 Flow
- [x] 累积上下文传递
- [x] 结构化 JSON 输出（7字段）
- [x] Step 级日志（input/prompt/model/output/rendered_context）
- [x] QA pass/fail 校验
- [x] 手动重跑（rerun --from-step）
- [x] CLI 入口（run/show/rerun）

### Phase 2: 调试能力 + 多模型 ✅ 完成
- [x] Web UI 调试面板（run列表/时间线/step详情/对比）
- [x] 多模型切换（step 级 model 配置）
- [x] QA v2 六维度质量评分
- [x] Prompt 版本管理
- [x] 运行质量对比（compare-quality）
- [x] 优化建议（optimize）
- [x] 导出功能（final JSON / prompt / output / compare）

### Phase 4: 蜂群编排（神经系统） ✅ 完成
- [x] EventBus 内存事件总线（Pub/Sub，事件持久化）
- [x] SwarmOrchestrator 蜂群编排器（跨Flow事件驱动）
- [x] 质量门控（上游质量分不达标则跳过下游）
- [x] 数据转换（auto/passthrough/指定字段 三种模式）
- [x] 编排配置文件（swarm_orchestrator.yaml）
- [x] CLI 集成（swarm-run/swarm-status/swarm-list）
- [x] 编排会话持久化与查询
- [x] 事件链路追踪（events/ 目录）
- [x] 冲突仲裁（循环依赖检测 + 多绑定策略 all/first_win/best_score + 配置校验 + payload 保护）

### Phase 3: Prompt 优化 + 扩展 ✅ 完成
- [x] Prompt 优化 v1：OPC负责人 prompt v2（结构化输出+置信度+预算速算+下游交办）
- [x] prompt_versions/ 目录：全部5个Agent的v1存档 + OPC v2
- [x] prompt_change_log.md：变更日志（改了什么/为什么/分数变化）
- [x] 模型切换：MiniMax-M2.7 → 智谱GLM-4.7（OpenAI Compatible）
- [x] QA Agent v3：锚点评分+结构化issues+weakest_fields+improvement_targets+中文引号修复
- [x] 市场情报v2：5模块结构化+竞品对比表+价格区间+置信度
- [x] 解决方案架构师v2：3条铁律(价格交叉验证+上游必答+无待确认)+BOM明细
- [x] 客户成功经理v2：禁止重复技术风险+TCO有假设+商务策略
- [x] 郝龙获客Pipeline：获客AI→归档AI→触达AI→发布AI（flow_haolong.yaml）
- [x] 产品部产品规划流程：产品经理→竞品研究→产品规划→合规评估（flow_product.yaml）
- [x] Web UI Flow编辑器：查看/编辑/增删/重排步骤/保存配置
- [x] AB 测试：同任务不同配置并行执行+自动对比（CLI ab-test/ab-list + Web API）

### 知识库(RAG) ✅ 基本完成（详见 docs/knowledge-base-plan.md）
- [x] 第1层：YAML静态注入（knowledge/ 目录 + max_tokens 限制 + 时效性检查）
- [x] 第2层：文档RAG + 预检索（ChromaDB + rag_server.py + 兜底搜索工具）
- [x] 第3层：经验沉淀（_finalize_run 高分自动归档 + pending_review → approved 审核流程）
- [ ] AB 测试验证效果（有知识注入 vs 无知识注入）

## Multi-Model Configuration

在 `flow_opc.yaml` 中，`default_model` 用于未单独配置的 step，每个 step 可通过 `model`/`api_base`/`api_key_env` 覆盖：

```yaml
default_model: "openai/GLM-4.7"
default_api_base: "https://open.bigmodel.cn/api/coding/paas/v4"
default_api_key_env: "ZHIPU_API_KEY"

steps:
  - id: "opc_leader"
    model: "gpt-4o"           # 覆盖默认模型
    api_key_env: "OPENAI_API_KEY"
  - id: "market_intel"        # 不指定 = 用默认模型
```
