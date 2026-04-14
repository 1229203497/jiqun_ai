# AGENTS.md — 智能体协同平台 项目指引

> 本文件是 opencode 的工作指引，等同于 CLAUDE.md 的作用。修改本文件前请先通读全文。

## 项目概述

多 Agent 蜂群系统 — 面向低温电池/锂电储能行业的多 Agent 协作平台。14 个开发阶段全部完成。

**业务域：** 低温电池与特种电池（电芯、PACK、BMS、储能系统）

**技术栈：** Python 3.10+ / LiteLLM / Flask / SQLite / ChromaDB / YAML配置驱动

**核心依赖（仅3个）：** `litellm>=1.40.0`、`pyyaml>=6.0`、`flask>=3.0.0`

**可选依赖：** `chromadb`（知识库RAG第2层）

**不使用任何 AI 框架：** 无 LangGraph/CrewAI/AutoGen，纯自研引擎。

## 系统架构（7层）

```
Agent层 → Flow流程层 → 状态与调度层 → 模型层(LiteLLM) → 工具层(MCP) → API层(Flask) → 可视化控制台
```

## 开发阶段（14个，全部完成）

| Phase | 内容 | 关键文件 |
|-------|------|---------|
| 1 | 最小可用系统（OPC 5-Agent串行+累积上下文+QA） | flow_engine.py, agent.py, schema.py |
| 2 | 多模型+Web调试面板+QA v2/v3评分 | web/app.py, model_adapter.py |
| 3 | Prompt优化+5个Flow+AB测试+自动修复 | ab_test.py, repair.py |
| 4 | 蜂群编排（EventBus+跨Flow事件驱动+质量门控） | swarm_orchestrator.py, event_bus.py |
| 5 | MCP工具层（ToolRouter+草稿模式+3级Skills） | tool_router.py, skill_manager.py |
| 6 | Prompt 5文件架构+三态升级引擎 | prompt_composer.py, prompt_validator.py |
| 7 | 部门自服务（Web UI+并发控制+修复按钮） | web/app.py |
| 8 | AI运维元蜂群（系统自检+修复洞察） | ai_ops_context.py, prompts_ai_ops.py |
| 9 | Skill包管理器+TOOLS.md自动生成 | skill_manager.py |
| 10 | 多租户+JWT认证+Docker部署 | tenant.py, auth_middleware.py |
| **11** | **知识库3层建设（YAML注入+RAG+经验归档）** | **knowledge_rag.py, case_archive.py, rag_server.py** |
| **12** | **冲突仲裁引擎（循环依赖+多绑定策略）** | **conflict_resolver.py** |
| **13** | **Step级重试+蜂群并行执行+SSE实时进度** | **flow_engine.py, swarm_orchestrator.py** |
| **14** | **Prompt文件边界校验器** | **prompt_validator.py** |

## 代码结构

```
src/
├── flow_engine.py         # 核心引擎：顺序执行、累积上下文、数据锚点注入、知识注入、RAG预检索、重跑、修复集成、Step级重试
├── agent.py               # 无状态 Agent 基类（纯文本模式 / 工具模式）
├── model_adapter.py       # LiteLLM 封装层（带 502/503 重试 + merge_system_to_user）
├── schema.py              # 输出字段定义 + 6维度质量评分 + 加权总分 + 等级(A+~D)
├── step_log.py            # StepLog/RunLog dataclass + JSON 持久化
├── prompts.py             # OPC 5个Agent prompt（PROMPT_MAP）
├── prompts_haolong.py     # 郝龙获客Pipeline 4个Agent prompt
├── prompts_product.py     # 产品部 4个Agent prompt
├── prompts_quotation.py   # 报价流程 4个Agent prompt
├── prompts_ai_ops.py      # AI运维元蜂群 4个Agent prompt
├── prompts_qa_v2.py       # QA v2/v3 评分prompt + 动态字段适配 build_qa_prompt()
├── prompts_versioned.py   # Prompt 版本管理（注册/查询/更新）
├── prompt_composer.py     # 5文件prompt组装 + 三态升级引擎 + TOOLS.md自动生成
├── prompt_validator.py    # Prompt文件边界校验器（4文件内容职责校验）
├── knowledge_rag.py       # 第2层：ChromaDB文档RAG引擎（离线/智谱双Embedding）
├── case_archive.py        # 第3层：高分运行自动归档 + pending_review审核流程
├── conflict_resolver.py   # 冲突仲裁引擎（循环依赖检测+多绑定策略+配置校验+Payload保护）
├── quality.py             # QualityResult 数据结构
├── compare.py             # 运行质量对比 + 优化建议生成
├── ab_test.py             # AB测试引擎（并行执行+自动对比）
├── repair.py              # QA驱动自动修复循环（维度→步骤映射+轮次评估）
├── event_bus.py           # 内存 Pub/Sub 事件总线（线程安全+持久化）
├── swarm_orchestrator.py  # 蜂群编排器（跨Flow事件驱动+质量门控+冲突仲裁+并行执行）
├── tool_router.py         # MCP工具中间件（function calling+草稿模式+3级工具合并）
├── skill_manager.py       # Skill 包管理器（安装/列表/删除/自动注册）
├── provider.py            # API供应商管理（切换/查询/配置注入）
├── auth_middleware.py      # Flask JWT 认证中间件
├── tenant.py              # 多租户+用户体系（SQLite / JWT / 数据隔离）
└── ai_ops_context.py      # AI运维系统上下文构建器（质量/Token/修复洞察采集）
cli.py                     # CLI 入口（1208行，24个子命令）
web/
├── app.py                 # Flask API（1835行，60+端点，含SSE实时进度流）
└── index.html             # 前端SPA调试面板
config/
├── flow_opc.yaml          # OPC市场方案流程（5步+知识注入+修复配置）
├── flow_opc_no_knowledge.yaml # 无知识注入版（用于AB测试对比）
├── flow_haolong.yaml      # 郝龙获客Pipeline（5步）
├── flow_product.yaml      # 产品部规划流程（5步）
├── flow_quotation.yaml    # 报价单生成流程（5步）
├── flow_ai_ops.yaml       # AI运维元蜂群（5步）
├── swarm_orchestrator.yaml # 蜂群编排配置（5蜂群+仲裁策略+事件绑定）
├── mcp_servers.yaml       # MCP Server 定义（6个Server）+ 全局工具
└── providers.yaml         # API供应商配置（zhipu/muskpay）
runtime_prompts/            # 21个Agent的5文件prompt（IDENTITY/SOUL/AGENTS/USER/TOOLS）
knowledge/
├── battery_prices.yaml    # 第1层：产品参数与价格区间（静态知识注入）
├── docs/                  # 第2层：RAG入库文档目录
│   ├── low_temp_battery_guide.md
│   └── industry_standards.md
└── chroma_db/             # ChromaDB 向量库持久化目录
cases/                      # 第3层：经验归档
├── pending_review/        # 待人工审核的高分运行
└── approved/              # 已批准的标杆案例
mcp_servers/                # MCP Server 实现
├── base_server.py          # stdio 传输层基类
├── crm_server.py           # CRM 客户管理
├── email_server.py         # 邮件服务
├── xiaohongshu_server.py   # 小红书社媒检索
└── rag_server.py           # RAG知识检索（search_docs + knowledge_stats）
skills/                     # 外部 Skill 包
└── example_weather/        # 示例天气查询 Skill
prompt_versions/            # Prompt 版本存档
runs/                       # 运行日志（每次run一个目录）
events/                     # 事件总线日志
swarm_sessions/             # 编排会话日志
repairs/                    # 修复会话日志
drafts/                     # 工具草稿（待人工确认）
data/                       # 租户数据（SQLite + 按租户隔离的目录）
agent_design/buildAgent/    # Agent角色设计文档（原始5文件结构）
docs/                       # 设计文档
├── knowledge-base-plan.md  # 知识库三层建设方案
└── skills-tools-mcp.md     # Skills/Tools/MCP三层工具体系设计
```

## 5个Flow + 26个Agent步骤

| Flow | 配置文件 | 步骤链 | 输出字段数 |
|------|----------|--------|-----------|
| OPC市场方案 | `flow_opc.yaml` | opc_leader → market_intel → solution_architect → customer_success → qa_tech_support | 7 |
| 郝龙获客 | `flow_haolong.yaml` | lead_acquisition → lead_archive → lead_outreach → content_publish → qa_tech_support | 6 |
| 产品部规划 | `flow_product.yaml` | product_manager → competitive_research → product_planning → compliance_check → qa_tech_support | 7 |
| 报价单 | `flow_quotation.yaml` | quotation_analyst → cost_engineer → commercial_manager → tech_solution → qa_tech_support | 6 |
| AI运维 | `flow_ai_ops.yaml` | quality_inspector → cost_analyst → prompt_optimizer → regression_tester → qa_tech_support | 6 |

每个 Flow 最后一步都是 qa_tech_support（QA校验），所有 Flow 共享 QA prompt 逻辑但动态适配字段。

## 核心数据流

```
CLI: python3 cli.py run "需求描述" --config config/flow_opc.yaml
  → FlowEngine.__init__(config_path) 加载YAML配置
    → 加载知识注入（knowledge_inject → YAML静态数据 → 时效性检查 → token截断）
    → 初始化RAG预检索（knowledge_pre_retrieval 配置）
  → FlowEngine.run(task_input)
    → RAG预检索：根据任务描述检索 ChromaDB Top-K 文档片段
    → 循环遍历 steps[]
      → PromptComposer.compose(step.prompt_key) 从runtime_prompts/组装system prompt
      → Agent.run(rendered_context) 调用模型
        → ModelAdapter.call(system_prompt, user_prompt) → LiteLLM → 模型API
        → 若有tools配置 → ToolRouter.call_with_tools() 处理function calling
      → Step级重试：失败时指数退避重试（可配置 max_retries/delay/backoff）
      → save_step() 立即写盘（中途崩溃不丢数据）
      → 累积上下文：后续步骤看到所有前序步骤的输出
    → QA步骤：build_qa_prompt() 动态构建评审prompt → 6维度评分
    → repair配置：若enabled且分数不达标 → RepairEngine自动修复循环
    → 经验归档：quality_score ≥ 4.0 → 自动归档到 pending_review/
  → save_final_output() 保存最终JSON
  → 返回 run_id
```

### 累积上下文机制

每个 Agent 接收的 user_input 包含（按注入顺序）：
1. 原始 task_input（客户需求）
2. 知识注入（knowledge_inject 配置的 YAML 文件内容，含时效性警告）
3. RAG预检索结果（ChromaDB文档片段，标注来源和相关度）
4. 所有前序步骤的输出（累积拼接为结构化文本）
5. 数据锚点（从上游输出自动提取的价格/参数/预算，注入下游防止编造数字）

### QA 评分体系

6个维度（0-5分），加权总分：
- 完整性 (×1.2) / 逻辑一致性 (×1.0) / 需求匹配度 (×1.5) / 信息密度 (×1.0) / 行业专业性 (×1.3) / 可执行性 (×1.0)

等级：A+(≥4.5) / A(≥4.0) / B+(≥3.5) / B(≥3.0) / C(≥2.0) / D(<2.0)

QA 版本：v1=基础pass/fail, v2=6维度评分, v3=锚点评分+结构化issues（当前默认v3）

## 知识库（3层体系，已全部实现）

详见 `docs/knowledge-base-plan.md`

### 第1层：YAML静态注入（已实现）

- 配置在 flow YAML 的 `knowledge_inject` 段
- `knowledge/battery_prices.yaml`：产品参数+价格区间+竞品对比
- 自动时效性检查（>30天未更新注入警告）
- Token硬限制（max_tokens，超出截断）
- AB测试配置：`flow_opc_no_knowledge.yaml`（无注入版，对比用）

### 第2层：文档RAG + 预检索（已实现）

- `src/knowledge_rag.py`：ChromaDB文档RAG引擎
- 双Embedding：优先智谱 embedding-3（中文语义好），fallback本地字符n-gram（完全离线）
- 按章节分块（Markdown标题切分，保留标题上下文）
- 预检索：Flow启动前根据任务描述检索 Top-K 文档片段注入上下文
- 兜底工具：`rag_server.py` MCP Server，Agent可主动调用 search_docs
- 管理命令：`python3 cli.py knowledge index/search/stats/clear`

### 第3层：经验沉淀（已实现）

- `src/case_archive.py`：QA评分 ≥ 4.0（A级）自动归档
- 归档流程：`pending_review/` → 人工审核 → `approved/`
- 已批准案例可用于 Few-Shot 注入和 RAG 检索
- 管理命令：`python3 cli.py cases pending/approved/approve/reject`

## 蜂群编排（跨Flow协作）

```
EventBus (Pub/Sub) → ConflictResolver → 质量门控 → 数据转换 → 触发下游Flow

编排链路：haolong_completed → opc → product → quotation
         （获客完成）     （方案）  （规划）  （报价，质量门控≥3.5）
```

数据转换模式：`auto`(拼接所有字段) / `passthrough`(透传原始输入) / 指定字段名(提取单字段)

### 冲突仲裁

`src/conflict_resolver.py`，解决蜂群编排中的四类冲突：
1. **循环依赖检测** — 配置加载时DFS拓扑排序检测环
2. **多绑定仲裁策略** — `all`(依次执行) / `first_win`(先到先得) / `best_score`(最高分优先)
3. **配置校验** — 重复绑定、无效引用、不可达蜂群、transform字段引用
4. **Payload保护** — 事件数据深拷贝，防止篡改

### 并行执行

配置 `execution.parallel_workers: N`（默认1=顺序，>1=并行执行同层蜂群）

## 工具层（MCP）

### 3级Skills体系
- **Global tools** — 所有Agent可用（如 send_notification）
- **Flow tools** — Flow级别配置（在flow YAML的flow_tools段）
- **Step tools** — 单步级别配置（在step的tools段）

### 已注册MCP Server（config/mcp_servers.yaml）
| Server | Transport | 工具 |
|--------|-----------|------|
| mock | mock | search_contacts, prepare_email_draft |
| crm | stdio | search_customers, get_customer_detail, create_lead, prepare_email_draft |
| email | stdio | prepare_email_draft, send_notification |
| xiaohongshu | stdio | search_notes, get_note_detail, search_competitors |
| knowledge_rag | stdio | search_docs, knowledge_stats |
| skill_example_weather | stdio | get_weather, get_weather_forecast |

### 安全机制
- `approval_level: none` → 直接执行
- `approval_level: draft` → 存入 drafts/ 目录，需人工在Web UI确认
- 结果截断：`result_max_chars: 2000`
- 轮次限制：`max_tool_rounds: 5`

## Provider 系统

配置文件 `config/providers.yaml`：
- zhipu（当前激活）：智谱官方API，默认模型 openai/GLM-5.1
- muskpay：代理API，merge_system_to_user=true（解决长system prompt问题）

切换：`python3 cli.py provider use <id>`

## Prompt 架构（5文件结构）

每个 Agent 目录 `runtime_prompts/{prompt_key}/`：
```
IDENTITY.md  — 角色定位、核心信条、能力边界
SOUL.md      — 铁律、行为准则
AGENTS.md    — 工作流程、输出模块定义
USER.md      — 输出规范、交互约束
TOOLS.md     — 可用工具说明（自动生成）
.factory     — 出厂指纹（JSON，记录文件hash）
```

组装顺序：IDENTITY → SOUL → AGENTS → USER → TOOLS

### 三态升级引擎
- factory_v1（.factory中记录的hash）vs factory_v2（代码新版hash）vs user_current
- 用户没改过 → 安全覆盖；用户改过 → 生成 .upgrade_proposal，不覆盖

### Prompt文件边界校验

`src/prompt_validator.py` 校验4文件内容职责：
- IDENTITY.md 不应含工作流程和价格数据
- SOUL.md 不应含操作步骤和输出格式
- USER.md 不应含技术实现
- 校验命令：`python3 cli.py validate-prompts [--agent <name>]`

### 双层配置
- `runtime_prompts/` — 运行时prompt（可通过Web UI编辑）
- `src/prompts_*.py` — 出厂默认prompt（git-tracked，fallback用）

## 多租户

- SQLite 存储：`data/platform.db`（用户表+租户表）
- 数据隔离：`data/{tenant_slug}/` 下的 runs/repairs/drafts/events/swarm_sessions
- JWT认证：自定义HS256实现（无外部依赖），24h过期
- 默认管理员：admin / admin123
- 环境变量控制：`PLATFORM_AUTH=false`（默认关闭，方便开发）

## 自动修复循环

配置在 flow YAML 的 `repair` 段：
```yaml
repair:
  enabled: false      # 需手动启用
  max_retries: 3      # 最大修复轮次
  min_score: 3.5      # 目标总分
  min_delta: 0.2      # 每轮最小改善幅度
  min_dimension_score: 3.0  # 单维度最低分
```

流程：QA检测低分 → 定位薄弱维度 → 映射到责任步骤 → 生成RepairInstructions → 从最早责任步骤重跑 → 评估改善 → 循环

## Step级重试

Flow配置支持 step 级别重试（指数退避）：
```yaml
default_retry:
  max_retries: 2
  delay: 2.0
  backoff: 2.0
  retry_on: ["error"]

steps:
  - id: "opc_leader"
    retry: { max_retries: 3, delay: 3.0 }  # step级覆盖
```

## CLI 命令完整列表（24个子命令）

```bash
# 基础操作
python3 cli.py run "需求" --config <yaml> --qa-version <v1|v2|v3> --provider <id>
python3 cli.py show list
python3 cli.py show <run_id>
python3 cli.py show <run_id> --step N
python3 cli.py rerun <run_id> --from-step N --prompt "新prompt"

# 质量分析
python3 cli.py optimize <run_id>
python3 cli.py compare-quality <id1> <id2>

# AB测试
python3 cli.py ab-test "任务" --config-a <yaml> --config-b <yaml>
python3 cli.py ab-list

# Prompt管理
python3 cli.py prompt-list
python3 cli.py prompt-history <key>
python3 cli.py prompt-edit <key>  # 编辑并创建新版本
python3 cli.py prompt-show <key>  # 显示当前内容
python3 cli.py prompt-upgrade     # 检查并升级（三态对比）
python3 cli.py validate-prompts [--agent <name>]  # 校验4文件边界约束

# 蜂群编排
python3 cli.py swarm-list
python3 cli.py swarm-run "需求" --entry <swarm_id>
python3 cli.py swarm-status list
python3 cli.py swarm-status <session_id>

# Provider
python3 cli.py provider list
python3 cli.py provider use <id>
python3 cli.py provider status

# AI运维
python3 cli.py ai-ops --recent 20 --dry-run

# 修复历史
python3 cli.py repair-history list
python3 cli.py repair-history <session_id>

# Skill管理
python3 cli.py skill install <source> --name <name>
python3 cli.py skill list
python3 cli.py skill remove <name>

# 知识库管理（第2层RAG）
python3 cli.py knowledge index    # 入库 knowledge/docs/ 下所有文档
python3 cli.py knowledge search --query "低温电池" --top-k 3
python3 cli.py knowledge stats
python3 cli.py knowledge clear

# 案例归档管理（第3层经验沉淀）
python3 cli.py cases pending      # 列出待审核
python3 cli.py cases approved     # 列出已批准
python3 cli.py cases approve --filename <file>
python3 cli.py cases reject --filename <file> --reason "原因"
```

## Web API

`python3 web/app.py --port 8080` 启动 Flask 服务（60+ REST 端点）

主要端点分组：
- `/api/runs` — 运行管理（创建/查询/重跑/编辑输出/异步+SSE实时进度流）
- `/api/steps` — 步骤详情
- `/api/compare` — 质量对比
- `/api/ab-tests` — AB测试
- `/api/prompts` — Prompt查看/编辑/三态升级/版本历史
- `/api/flows` — Flow配置查看/编辑/保存
- `/api/swarm` — 蜂群编排（运行/会话/配置）
- `/api/providers` — Provider管理
- `/api/skills` — Skill管理
- `/api/tools` — 工具管理/草稿审批
- `/api/repair` — 修复管理/修复洞察
- `/api/auth` — 登录/注册
- `/api/export` — 导出（JSON/Prompt/对比报告）
- `/api/cases` — 案例归档管理（pending/approved/approve/reject）
- `/api/knowledge` — 知识库（search/stats/index）

## 测试

```bash
python3 -m pytest tests/ -v
```

测试文件：
- `tests/test_flow.py` — Flow引擎核心测试
- `tests/test_event_bus.py` — 事件总线测试
- `tests/test_orchestrator.py` — 编排器测试
- `tests/test_tool_router.py` — 工具路由测试
- `tests/test_qa_generic.py` — QA动态字段验证测试
- `tests/test_repair.py` — 自动修复循环测试
- `tests/test_knowledge_inject.py` — 知识注入（渲染/加载/截断/时效性/注入顺序）测试
- `tests/test_knowledge_rag.py` — RAG引擎12项测试
- `tests/test_case_archive.py` — 案例归档11项测试
- `tests/test_conflict_resolver.py` — 冲突仲裁20项测试
- `tests/test_prompt_validator.py` — Prompt边界校验测试

## 设计原则

1. **Flow配置化** — 流程用YAML驱动，不硬编码
2. **Agent无状态** — 纯 input → process → output
3. **Step级可观测** — 每步记录 input/prompt/model/output/tools/rendered_context
4. **局部重跑** — 从任意Step重新执行（rerun创建新run，不修改原日志）
5. **运行日志不可变** — rerun 创建新 run，原始日志不修改
6. **每步立即写盘** — 中途失败不丢数据
7. **Context存结构喂文本** — 内部dict存储，渲染为文本喂给模型
8. **知识库与Prompt分工** — Prompt管推理规则（铁律、交叉验证），知识库管事实数据（参数、价格、案例）

## 编码约定

- 所有文档和Agent输出为中文
- 代码注释和docstring用中文
- Agent之间协作关系在各自的IDENTITY.md和AGENTS.md中定义，修改时注意双向一致
- 跨Swarm接口变更需同步更新两端Agent文档
- 修改Agent定义时保持5文件结构一致性（IDENTITY/SOUL/AGENTS/USER/TOOLS）
- 代码风格：类型注解、dataclass、from __future__ import annotations
- 不要添加任何外部依赖（目前仅3个：litellm, pyyaml, flask；chromadb为可选）
- 不要添加注释，除非用户明确要求

## 模型配置

默认使用智谱 GLM-5.1（OpenAI Compatible 接口）：
- API Base: `https://open.bigmodel.cn/api/coding/paas/v4`
- API Key 环境变量: `ZHIPU_API_KEY`
- 模型ID格式: `openai/GLM-5.1`（LiteLLM路由前缀）

Flow配置支持三级模型覆盖：Provider全局 → Flow默认 → Step级别

## 待实现功能

1. **真实外部API** — 替换mock CRM/email为真实飞书/钉钉/CRM
2. **SSE Transport** — 远程HTTP MCP Server支持
3. **输出格式导出** — PDF/Word/Excel客户交付物
4. **Few-Shot召回** — 已批准案例自动注入Agent上下文作为参考
5. **知识库数据维护机制** — 责任人提醒、定期巡检

## Docker 部署

```bash
docker-compose up -d
```

- 镜像：Python 3.11-slim
- 端口：8080（可配置）
- 卷挂载：`data/`、`runs/`、`events/`、`swarm_sessions/`、`config/`、`runtime_prompts/`、`knowledge/`、`cases/`
- 环境变量通过 `.env` 文件注入
