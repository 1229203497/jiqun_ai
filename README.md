# 智能体协同平台 — 多Agent协作平台

面向新能源/锂电储能行业的多Agent协作平台，聚焦低温电池与特种电池细分赛道（电芯、PACK、BMS、储能系统）。通过配置驱动的Flow编排多个AI Agent，实现市场方案、获客营销、产品规划、报价生成等业务流程的自动化。

## 系统架构

```
Agent层 → Flow流程层 → 状态与调度层 → 模型层(LiteLLM) → 工具层 → API层 → 可视化控制台
```

### 四大设计原则

1. **Flow配置化** — 流程用YAML配置驱动，不硬编码
2. **Agent无状态** — 纯 input → process → output，无内部持久状态
3. **Step级可观测** — 每步记录 input/prompt/model/output/rendered_context
4. **局部重跑** — 从任意Step重新执行，不重复前序步骤

### 蜂群(Agent Swarms)

| 蜂群 | 模式 | Agent链路 | 业务域 |
|------|------|-----------|--------|
| OPC市场团队 | Queen-Worker | OPC负责人→市场情报→方案架构师→客户成功→QA | 市场方案 |
| 郝龙获客Pipeline | Pipeline | 获客AI→归档AI→触达AI→发布AI→QA | 营销获客 |
| 产品部 | Queen-Worker | 产品经理→竞品研究→产品规划→合规评估→QA | 产品管理 |
| 报价单生成 | Pipeline | 报价分析师→成本核算师→商务经理→技术方案→QA | 报价生成 |
| AI运维元蜂群 | Pipeline | 质量巡检员→成本分析师→Prompt优化师→回归测试员→QA | 系统自运维 |

### 跨蜂群编排链路

通过事件总线实现蜂群间的自动触发：

```
获客Pipeline(haolong) → OPC市场方案(opc) → 产品部规划(product) → 报价单生成(quotation)
```

上游蜂群完成后发布 `xxx_completed` 事件，下游蜂群自动启动。支持质量门控（上游评分不达标则跳过下游）、冲突仲裁（循环依赖检测 + 多绑定策略 + Payload保护）。

## 核心功能

### Flow引擎
- YAML配置驱动的多Agent串行执行
- 累积上下文传递（每步Agent可看到全部历史步骤的输出）
- 数据锚点注入（自动提取价格、技术参数等关键数据，防止下游Agent编造数字）
- Step级模型配置（每个Agent可用不同模型）
- 运行日志持久化（每步立即写盘，中途失败不丢数据）

### QA质量体系
- **v1**: 基础pass/fail校验
- **v2**: 六维度质量评分（完整性/逻辑一致性/需求匹配度/信息密度/行业专业性/可执行性），加权总分，等级评定(A+/A/B+/B/C/D)
- **v3**: 锚点评分 + 结构化issues + weakest_fields + improvement_targets + 中文引号修复

### 自动修复循环
QA评分不达标时自动触发：
1. 定位弱维度 → 映射到责任Agent步骤
2. 生成结构化修复指令（修复目标 + 约束条件）
3. 从最早问题步骤重跑
4. 评估改善效果（improved/no_change/regressed）
5. 循环直到达标或达到最大轮次

### Prompt 5文件架构

每个Agent的prompt拆分为5个职责分明的文件，存储在 `runtime_prompts/{agent_key}/`：

| 文件 | 职责 | 内容示例 |
|------|------|---------|
| `IDENTITY.md` | 你是谁 | 角色定位 + 核心信条 + 能力边界 |
| `SOUL.md` | 你的底线 | 铁律、行为准则、价值观 |
| `AGENTS.md` | 你怎么干活 | 工作流程、输出模块、模板定义 |
| `USER.md` | 输出什么样 | 输出规范、格式约束、字数限制 |
| `TOOLS.md` | 你有什么工具 | 可用工具列表、调用时机、参数说明（配置了 tools 的 Agent 自动生成） |

运行时按 `IDENTITY → SOUL → AGENTS → USER → TOOLS` 顺序自动组装为完整 system prompt。

**两层配置模式：**
- `runtime_prompts/`（主）— 业务人员通过 Web UI 编辑，允许频繁试错
- `src/prompts_*.py`（从）— 出厂默认版，跟 Git 走，是初始化种子和 fallback 安全网

**三态升级引擎：** 当代码中发布新版 prompt 时，系统通过 `.factory` 指纹文件三方对比：
- 用户没改的文件 → 自动升级
- 用户改过且出厂也变了 → 生成 `.upgrade_proposal` 提案，不覆盖
- 出厂没变 → 跳过

### Agent 灵魂体系

每个Agent注入了从 `agent_design/` 设计文档提取的核心价值观：

```markdown
# 示例：触达AI 的 IDENTITY.md

你是触达AI（📞），客户关系管理与转化专家，推动客户从意向阶段向成交转化的沟通桥梁。
专注低温电池与特种电池赛道（电芯、PACK、BMS、储能系统）。

> 核心信条：客户优先但不卑微，你是解决问题的专家不是求人下单的业务员。
> 专业沟通拒绝话术套路，理解客户真实需求比背诵话术重要100倍。
> 边界：不代替人工做最终报价和签约，涉及大额合同必须建议转人工。
```

### Prompt版本管理
- 每个Agent的system prompt有完整的版本历史
- 支持CLI和Web UI编辑prompt，自动创建新版本
- 记录修改原因、修改人、时间戳
- 运行日志关联prompt版本，可追溯

### AB测试
- 同一任务用不同Flow配置并行执行
- 自动对比六维度质量评分差异
- 声明胜者或平局

### 工具层 (ToolRouter + Skills)

**三级 Skills 体系：**

| 级别 | 配置位置 | 作用范围 | 示例 |
|------|---------|---------|------|
| 全局 | `mcp_servers.yaml → global.global_tools` | 所有 Agent 自动获得 | send_notification |
| 蜂群 | `flow_xxx.yaml → flow_tools` | 该 Flow 所有 Agent 共享 | search_customers |
| 步骤 | `flow_xxx.yaml → step.tools` | 只有特定 Agent 能用 | prepare_email_draft |

**MCP Server 协议：**
- 支持 mock / stdio / sse 三种传输方式
- OpenAI function calling 格式的工具定义
- 草稿模式（写操作存草稿，需人工审批后执行）
- 结果截断（防 context 爆炸）+ 错误反馈（喂回模型自修）+ 轮次限制

**Skill 包管理：**
```bash
# 安装外部 Skill（从本地目录/GitHub/URL）
python3 cli.py skill install skills/example_weather
python3 cli.py skill install https://github.com/xxx/my-skill

# 列出已安装
python3 cli.py skill list

# 删除
python3 cli.py skill remove example_weather
```

Skill 包标准格式：
```
skills/{name}/
├── skill.yaml      ← 元信息（名字、描述、工具列表、transport）
├── server.py       ← MCP Server 实现（继承 BaseServer）
└── requirements.txt← 额外依赖（可选）
```

**已内置的 MCP Server：**

| Server | 工具 | 类型 |
|--------|------|------|
| mock | search_contacts, prepare_email_draft | 开发测试 |
| crm | search_customers, get_customer_detail, create_lead | 客户管理 |
| email | prepare_email_draft, send_notification | 邮件服务 |
| xiaohongshu | search_notes, get_note_detail, search_competitors | 社媒检索 |
| knowledge_rag | search_docs, knowledge_stats | 知识库RAG检索 |

### 知识库 (RAG)

三层渐进式知识体系（详见 `docs/knowledge-base-plan.md`）：

| 层级 | 方案 | 状态 | 说明 |
|------|------|------|------|
| 第1层 | YAML静态注入 | ✅ 已实现 | `knowledge/battery_prices.yaml` → 自动注入Agent上下文，含token限制+时效性检查 |
| 第2层 | 文档RAG | ✅ 已实现 | ChromaDB向量库 + 预检索 + `search_docs` 兜底工具（MCP Server） |
| 第3层 | 经验沉淀 | ✅ 已实现 | QA评分≥A级自动归档 → `pending_review/` → 人工审核 → `approved/` |

```bash
# 知识库管理
python3 cli.py knowledge index              # 将 knowledge/docs/ 下文档入库
python3 cli.py knowledge search --query "低温放电保持率"
python3 cli.py knowledge stats
python3 cli.py knowledge clear

# 案例归档管理
python3 cli.py cases pending                # 查看待审核案例
python3 cli.py cases approve --filename xxx # 批准案例
python3 cli.py cases reject --filename xxx  # 拒绝案例
python3 cli.py cases approved               # 查看已批准案例
```

### API Provider管理
- 多API供应商配置（智谱官方/MuskPay代理等）
- CLI一键切换活跃provider
- 每个Flow/Step可覆盖使用不同模型

### Web调试面板

三栏布局 + 三个 Tab（运行记录/蜂群编排/待办审批）：

- **运行记录面板** — 单Flow运行入口、Flow筛选、状态过滤、搜索
- **时间线视图** — 每步执行进度、模型、耗时、token消耗
- **Step详情** — 完整system prompt、rendered context、原始输出、Markdown渲染
- **最终输出** — 质量评分可视化（六维度柱状图+雷达图）、手动编辑入口、自动修复按钮
- **对比视图** — 两次运行的step级对齐、字段级差异、质量维度变化
- **Prompt管理** — 5文件Tab编辑（IDENTITY/SOUL/AGENTS/USER/TOOLS）、整体预览、搜索、版本对比、升级提案
- **Flow编辑器** — YAML在线编辑、保存带备份
- **草稿审批** — 工具调用生成的草稿（邮件/线索）的审批→执行流程
- **修复洞察** — 高频被修维度/Agent排行、Bad→Good Case、Prompt改进建议
- **蜂群编排** — SVG链路图、会话列表、实时轮询
- **成本追踪** — Token消耗显示（run列表+时间线底栏）
- **导出** — final JSON / prompt / output / 对比报告

## 项目结构

```
├── cli.py                     # CLI入口（run/show/rerun/optimize/compare/ab-test/swarm等）
├── src/
│   ├── schema.py              # 输出字段定义 + 校验 + 六维度质量评分
│   ├── model_adapter.py       # Agent→LiteLLM→模型封装层（带重试）
│   ├── agent.py               # 无状态Agent基类（支持工具模式）
│   ├── step_log.py            # StepLog/RunLog数据结构 + 文件读写
│   ├── flow_engine.py         # FlowEngine核心引擎（顺序执行/累积上下文/重跑/数据锚点）
│   ├── prompt_composer.py      # Prompt组装器（5文件→完整prompt + 三态升级引擎 + TOOLS.md自动生成）
│   ├── prompts.py             # OPC 5个Agent的出厂默认prompt（种子+fallback）
│   ├── prompts_haolong.py     # 获客Pipeline出厂默认prompt
│   ├── prompts_product.py     # 产品部出厂默认prompt
│   ├── prompts_quotation.py   # 报价单出厂默认prompt
│   ├── prompts_ai_ops.py      # AI运维元蜂群出厂默认prompt
│   ├── prompts_qa_v2.py       # QA v2/v3评分prompt（动态生成）
│   ├── prompts_versioned.py   # Prompt版本管理系统
│   ├── quality.py             # 质量评估模块
│   ├── compare.py             # 运行质量对比 + 优化建议生成
│   ├── ab_test.py             # AB测试引擎
│   ├── repair.py              # QA驱动自动修复循环
│   ├── event_bus.py           # 内存事件总线（Pub/Sub + 持久化）
│   ├── swarm_orchestrator.py  # 蜂群编排器（跨Flow事件驱动 + 质量门控）
│   ├── conflict_resolver.py    # 冲突仲裁引擎（循环依赖检测 + 多绑定策略 + 配置校验）
│   ├── tool_router.py         # MCP工具调度（function calling + 草稿模式 + 三级工具合并）
│   ├── skill_manager.py       # Skill包管理器（install/list/remove + 自动注册）
│   ├── knowledge_rag.py       # 知识库RAG引擎（ChromaDB + 文档分块 + 语义检索）
│   ├── case_archive.py        # 经验沉淀（高分自动归档 + pending_review审核流程）
│   ├── tenant.py              # 多租户认证（SQLite + JWT + 租户数据隔离）
│   ├── auth_middleware.py     # Flask认证中间件（JWT校验 + 白名单路由）
│   ├── provider.py            # API供应商管理
│   └── ai_ops_context.py      # AI运维系统上下文构建器
├── config/
│   ├── flow_opc.yaml          # OPC市场方案Flow配置
│   ├── flow_haolong.yaml      # 郝龙获客Pipeline配置
│   ├── flow_product.yaml      # 产品部规划Flow配置
│   ├── flow_quotation.yaml    # 报价单生成Flow配置
│   ├── flow_ai_ops.yaml       # AI运维元蜂群配置
│   ├── swarm_orchestrator.yaml # 蜂群编排配置（注册+事件绑定）
│   ├── providers.yaml         # API供应商配置
│   └── mcp_servers.yaml       # MCP工具服务器配置
├── web/
│   ├── app.py                 # Flask API服务器（50+端点）
│   └── index.html             # 调试面板前端
├── tests/
│   ├── test_flow.py           # Flow引擎测试
│   ├── test_orchestrator.py   # 编排器测试
│   ├── test_event_bus.py      # 事件总线测试
│   ├── test_qa_generic.py     # QA评分测试
│   ├── test_repair.py         # 自动修复测试
│   └── test_tool_router.py    # 工具路由测试
├── runtime_prompts/           # 运行时Prompt文件（5文件架构，Web UI编辑的是这里）
│   ├── opc_leader/
│   │   ├── IDENTITY.md        # 角色定位 + 核心信条 + 边界
│   │   ├── SOUL.md            # 铁律 + 行为准则
│   │   ├── AGENTS.md          # 工作流 + 输出模块
│   │   ├── USER.md            # 输出规范
│   │   ├── TOOLS.md           # 可用工具列表（配置了tools的Agent自动生成）
│   │   └── .factory           # 出厂指纹（三态升级用）
│   ├── product_planning/
│   └── ... (21个Agent)
├── knowledge/                 # 知识库
│   ├── battery_prices.yaml    # 第1层：产品参数与价格（YAML静态注入）
│   ├── docs/                  # 第2层：RAG文档源（.md/.txt，入库后向量化检索）
│   └── chroma_db/             # ChromaDB向量数据库（自动生成）
├── cases/                     # 第3层：经验沉淀
│   ├── pending_review/        # 待审核案例（QA高分自动归档）
│   └── approved/              # 已批准案例（人工审核通过）
├── skills/                    # Skill包目录（外部技能扩展）
│   └── example_weather/       # 示例Skill：天气查询
│       ├── skill.yaml         # 元信息（名字/描述/工具列表/transport）
│       ├── server.py          # MCP Server实现（继承BaseServer）
│       └── requirements.txt   # 额外依赖（可选）
├── mcp_servers/               # MCP工具服务器
│   ├── base_server.py         # stdio transport基类
│   ├── crm_server.py          # CRM客户管理模拟服务
│   ├── email_server.py        # 邮件发送服务
│   ├── xiaohongshu_server.py  # 小红书社媒检索服务
│   └── rag_server.py          # 知识库RAG检索（Agent兜底搜索工具）
├── runs/                      # 运行日志（每次run一个目录）
├── events/                    # 事件总线日志
├── swarm_sessions/            # 编排会话日志
├── repairs/                   # 修复历史日志
├── drafts/                    # 工具调用草稿（待审批）
├── prompt_versions/           # Prompt版本存档（磁盘持久化）
├── agent_design/buildAgent/   # Agent角色设计文档（19个Agent的IDENTITY/SOUL/AGENTS/USER）
├── Dockerfile                 # Docker镜像构建
├── docker-compose.yaml        # 一键部署编排
├── .env.example               # 环境变量模板
├── requirements.txt           # Python依赖
└── .env                       # 模型API密钥配置（不入Git）
```

## 安装

### 前置要求
- Python 3.10+
- 智谱API密钥（或其他OpenAI Compatible模型服务）

### 步骤

```bash
# 1. 安装依赖
pip install -r requirements.txt

# 2. 配置API密钥
cp .env.example .env
# 编辑 .env，填入：
# ZHIPU_API_KEY=your_key_here

# 3. 验证安装
python3 -m pytest tests/ -v
```

### 依赖说明

| 依赖 | 用途 |
|------|------|
| litellm >= 1.40.0 | 统一模型调用层（支持OpenAI/智谱/Anthropic等） |
| pyyaml >= 6.0 | YAML配置文件解析 |
| flask >= 3.0.0 | Web调试面板API服务器 |

## 使用

### CLI命令

```bash
# 运行OPC市场方案Flow
python3 cli.py run "某储能公司需要低温锂电池方案，-40℃工况，预算500万"

# 指定QA版本运行
python3 cli.py run "需求描述" --qa-version v2

# 启用自动修复
python3 cli.py run "需求描述" --auto-fix --max-retries 3

# 切换Provider
python3 cli.py run "需求描述" --provider muskpay

# 查看历史运行
python3 cli.py show list

# 查看某次运行概览
python3 cli.py show 20250101_120000

# 查看某步详情（含完整prompt、上下文、输出）
python3 cli.py show 20250101_120000 --step 2

# 从某步重跑
python3 cli.py rerun 20250101_120000 --from-step 2

# 重跑并替换prompt
python3 cli.py rerun 20250101_120000 --from-step 2 --prompt "新的system prompt"

# 质量分析与优化建议
python3 cli.py optimize 20250101_120000

# 对比两次运行质量
python3 cli.py compare-quality run_id_1 run_id_2

# AB测试
python3 cli.py ab-test "任务描述" --config-a config/flow_opc.yaml --config-b config/flow_opc.yaml

# Prompt管理（5文件架构）
python3 cli.py prompt-list                              # 列出全部（含角色名/Flow）
python3 cli.py prompt-show opc_leader                   # 查看当前完整内容
python3 cli.py prompt-history opc_leader                # 版本历史
python3 cli.py prompt-edit opc_leader --reason "增加竞品分析要求"  # 编辑
python3 cli.py prompt-upgrade                           # 三态升级检查

# Skill包管理
python3 cli.py skill install skills/example_weather      # 从本地目录安装
python3 cli.py skill install https://github.com/xxx/skill # 从GitHub安装
python3 cli.py skill list                                # 列出已安装Skill
python3 cli.py skill remove example_weather              # 删除Skill

# 跨蜂群编排
python3 cli.py swarm-run "客户需求描述"
python3 cli.py swarm-run "需求" --entry opc
python3 cli.py swarm-status list
python3 cli.py swarm-status <session_id>
python3 cli.py swarm-list

# API Provider管理
python3 cli.py provider list
python3 cli.py provider use muskpay
python3 cli.py provider status

# AI运维元蜂群
python3 cli.py ai-ops
python3 cli.py ai-ops --recent 20 --dry-run

# 修复历史
python3 cli.py repair-history list
python3 cli.py repair-history <session_id>
```

### Web调试面板

```bash
python3 web/app.py --port 8080
```

浏览器访问 `http://localhost:8080`，可查看运行列表、Step详情、质量评分、对比分析、Prompt编辑、Flow配置管理等。

### Flow配置说明

每个Flow通过YAML配置文件定义，示例如下：

```yaml
flow_name: "OPC市场方案流程"
qa_version: "v3"
default_model: "openai/GLM-5.1"
default_api_base: "https://open.bigmodel.cn/api/coding/paas/v4"
default_api_key_env: "ZHIPU_API_KEY"

steps:
  - id: "opc_leader"
    name: "OPC负责人"
    description: "任务分解与目标定义"
    prompt_key: "opc_leader"
    # model: "gpt-4o"              # 可选：覆盖默认模型
    # tools:                       # 可选：MCP工具配置
    #   - server: "crm"
    #     capabilities: ["search_customers"]

  - id: "qa_tech_support"          # QA步骤（自动使用qa prompt）
    name: "质量检查专家"
    description: "QA质量检查与综合输出"
    prompt_key: "qa_tech_support"

output_fields:
  - "客户背景"
  - "核心需求"
  - "市场分析"
  - "竞品情况"
  - "解决方案"
  - "客户价值"
  - "风险与建议"
```

### 蜂群编排配置

```yaml
# config/swarm_orchestrator.yaml
swarms:
  - id: "haolong"
    name: "郝龙获客Pipeline"
    config: "config/flow_haolong.yaml"
  - id: "opc"
    name: "OPC市场方案流程"
    config: "config/flow_opc.yaml"

bindings:
  - topic: "haolong_completed"
    target_swarm: "opc"
    transform: "auto"           # auto/passthrough/指定字段
    min_quality_score: 3.5      # 质量门控
    enabled: true

# 冲突仲裁策略
arbitration:
  strategy: "all"               # all/first_win/best_score
```

**冲突仲裁机制：**
- **配置加载时校验** — 循环依赖检测（拓扑排序）、无效引用检测、重复绑定警告
- **三种仲裁策略** — `all`（全部执行，默认）、`first_win`（同目标只接受首次触发）、`best_score`（按上游评分择优）
- **Payload 保护** — 事件数据深拷贝，防止多个 handler 之间相互篡改

### 输出示例

一次OPC Flow运行的最终输出（7字段结构化JSON）：

```json
{
  "客户背景": "某储能公司，专注于电网侧储能...",
  "核心需求": "-40℃低温环境下100MWh储能系统...",
  "市场分析": "低温储能市场预计2026年达120亿元...",
  "竞品情况": "宁德时代、比亚迪均有低温方案...",
  "解决方案": "推荐磷酸铁锂+自加热BMS方案...",
  "客户价值": "全生命周期TCO降低15%...",
  "风险与建议": "需关注低温循环寿命衰减..."
}
```

QA质量评分示例：

```
质量等级: B+ (3.82/5)
各维度得分:
  完整性:     ████░ 4.0/5
  逻辑一致性: ███░░ 3.5/5
  需求匹配度: ████░ 4.0/5
  信息密度:   ███░░ 3.5/5
  行业专业性: ████░ 4.0/5
  可执行性:   ████░ 4.0/5
```

## 多模型配置

支持多种模型接入，通过LiteLLM统一调用：

1. **Flow级默认模型**: 在Flow YAML中配置 `default_model`
2. **Step级模型覆盖**: 每个step可通过 `model`/`api_base`/`api_key_env` 单独指定
3. **Provider切换**: 通过 `providers.yaml` 管理多个API供应商，CLI/Web一键切换

```bash
# 列出可用Provider
python3 cli.py provider list

# 切换到MuskPay代理
python3 cli.py provider use muskpay
```

## 测试

```bash
python3 -m pytest tests/ -v
```

## 技术栈

- **语言**: Python 3.10+
- **模型调用**: LiteLLM（统一OpenAI/智谱/Anthropic等接口）
- **Web框架**: Flask
- **配置管理**: YAML
- **日志存储**: JSON文件（本地文件系统）
- **事件通信**: 内存Pub/Sub（可扩展为Redis）
- **工具协议**: MCP (Model Context Protocol)

## 开发进度

| 阶段 | 状态 | 内容 |
|------|------|------|
| Phase 1: 最小可用系统 | ✅ 完成 | OPC 5-Agent串行Flow、累积上下文、结构化输出、Step级日志、QA校验、重跑、CLI |
| Phase 2: 调试能力+多模型 | ✅ 完成 | Web调试面板、多模型切换、QA六维度评分、Prompt版本管理、质量对比、优化建议、导出 |
| Phase 3: Prompt优化+扩展 | ✅ 完成 | 5个业务Flow + 1个AI运维Flow、AB测试、自动修复循环、数据锚点注入 |
| Phase 4: 蜂群编排 | ✅ 完成 | EventBus事件总线、蜂群编排器、质量门控、数据转换、编排会话持久化、冲突仲裁(循环检测+多绑定策略+Payload保护) |
| Phase 5: 工具层(MCP) | ✅ P0-P2完成 | ToolRouter骨架、stdio/mock transport、CRM示例Server、草稿审批工作流 |
| Phase 6: Prompt架构 | ✅ 完成 | 5文件拆分(IDENTITY/SOUL/AGENTS/USER/TOOLS)、Agent灵魂注入(17个)、.factory三态升级 |
| Phase 7: 部门自助化 | ✅ 完成 | 单Flow运行入口、Flow筛选、修复按钮、手动编辑、成本追踪、并发限制 |
| Phase 8: 元蜂群 | ✅ 完成 | AI运维蜂群(巡检/成本/优化/测试)、修复洞察面板、系统上下文自动采集 |
| Phase 9: 工具扩展 | ✅ 完成 | TOOLS.md第5文件自动生成、三级Skills体系(全局/蜂群/步骤)、Skill包管理器(install/list/remove) |
| Phase 10: 用户体系+部署 | ✅ 完成 | 多租户(SQLite+JWT)、认证中间件、租户数据隔离、Docker一键部署(Dockerfile+docker-compose) |
| Phase 11: 知识库(RAG) | ✅ 基本完成 | 三层知识体系：YAML静态注入 + ChromaDB文档RAG(预检索+兜底工具) + 高分自动归档审核流程（待AB测试验证效果） |

### 下一步计划

| 方向 | 优先级 | 说明 |
|------|--------|------|
| 真实业务验证 | 🔴 最高 | 让2-3个部门每天跑真实任务，收集反馈 |
| 人工审核SOUL.md | 🔴 高 | 启发式拆分有遗漏，需业务主管确认 |
| 真实CRM/邮件对接 | 🟡 中 | 替换CRM模拟数据，接飞书/钉钉通知 |
| 输出格式化导出 | 🟡 中 | PDF/Word/Excel导出，客户可直接使用 |
| 知识库(RAG) | 🟡 中 | 接入公司内部文档库，增强Agent知识 |
| SkillHub生态 | 🟢 低 | 公共Skill市场，第三方开发者发布Skill包 |

## Docker 一键部署

```bash
# 构建并启动
docker-compose up -d

# 查看日志
docker-compose logs -f

# 停止
docker-compose down
```

环境变量在 `.env` 中配置，`docker-compose.yaml` 会自动挂载 `runs/`、`runtime_prompts/`、`drafts/` 等数据目录到宿主机。

### 多租户认证

设置环境变量 `PLATFORM_AUTH=1` 开启认证（默认关闭）：

```bash
# 注册/登录后获取 JWT Token
curl -X POST /api/auth/register -d '{"username":"admin","password":"xxx","tenant":"市场部"}'
curl -X POST /api/auth/login -d '{"username":"admin","password":"xxx"}'

# 后续请求携带 Token
curl -H "Authorization: Bearer <token>" /api/runs
```

每个租户的运行数据、Prompt文件、草稿完全隔离。

## 系统架构总览

```
┌──────────────────────────────────────────────────────┐
│                   Web UI 调试面板                      │
│  运行记录 │ 蜂群编排 │ 待办审批 │ Prompt管理 │ 修复洞察  │
├──────────────────────────────────────────────────────┤
│                  6 个蜂群                              │
│  获客Pipeline │ OPC方案 │ 产品部 │ 报价单 │ AI运维(Meta)│
├──────────────────────────────────────────────────────┤
│  Prompt 5文件架构 (runtime_prompts/)                   │
│  IDENTITY │ SOUL │ AGENTS │ USER │ TOOLS │ .factory升级 │
├──────────────────────────────────────────────────────┤
│  工具层 ToolRouter (MCP协议) + Skill包管理 + 知识库      │
│  三级Skills │ RAG检索 │ 草稿审批 │ 经验沉淀归档       │
├──────────────────────────────────────────────────────┤
│  核心引擎                                              │
│  FlowEngine │ Agent │ ModelAdapter → LiteLLM           │
│  累积上下文 │ 数据锚点 │ QA v3 │ 自动修复循环           │
├──────────────────────────────────────────────────────┤
│  可观测 + 安全 + 多租户                                 │
│  Token追踪 │ JWT认证 │ 租户隔离 │ 并发限制 │ 版本管理   │
└──────────────────────────────────────────────────────┘
```
