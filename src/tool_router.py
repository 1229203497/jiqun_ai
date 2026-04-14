"""ToolRouter: Agent 工具调度中间件。

职责：
1. 从 mcp_servers.yaml 加载工具定义
2. 将工具 schema 转换为 LiteLLM/OpenAI function calling 格式
3. 解析模型的 tool_calls → 路由到对应 MCP Server → 返回结果
4. 结果截断（防 context 爆炸）
5. 错误反馈（喂回模型让它自修）
6. 草稿模式（写操作存草稿，不直接执行）
7. 轮次限制（防无限循环）

设计原则：
- 没有 tools 配置的 Agent 完全不受影响（向后兼容）
- 所有工具调用记录到 StepLog，可审计
- 写操作走"草稿-确认"模式，不做线程挂起
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import yaml

# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

DRAFTS_DIR = Path(__file__).resolve().parent.parent / "drafts"


@dataclass
class ToolDef:
    """单个工具的定义。"""
    name: str
    description: str
    parameters: dict  # JSON Schema
    server: str  # 所属 MCP Server ID
    approval_level: str = "none"  # "none" | "draft"

    def to_openai_schema(self) -> dict:
        """转换为 OpenAI function calling 格式。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass
class ToolCall:
    """一次工具调用的完整记录。"""
    round: int
    tool_name: str
    arguments: dict
    server: str
    approval_level: str
    result: str
    status: str  # "success" | "error" | "draft_created" | "truncated"
    draft_id: str | None = None
    elapsed_ms: int = 0


@dataclass
class ToolCallLog:
    """一个 Agent 步骤中的全部工具调用记录。"""
    calls: list[ToolCall] = field(default_factory=list)
    total_rounds: int = 0

    def to_dict(self) -> dict:
        return {
            "calls": [asdict(c) for c in self.calls],
            "total_rounds": self.total_rounds,
        }


# ---------------------------------------------------------------------------
# Mock Server（内置，开发测试用）
# ---------------------------------------------------------------------------


class MockToolServer:
    """内置 Mock 服务器，模拟外部工具的响应。"""

    def call_tool(self, name: str, arguments: dict) -> str:
        """模拟工具执行。"""
        if name == "search_contacts":
            query = arguments.get("query", "")
            limit = arguments.get("limit", 3)
            # 返回模拟数据
            contacts = []
            for i in range(min(limit, 5)):
                contacts.append({
                    "name": f"联系人_{query}_{i+1}",
                    "company": f"{query}科技有限公司",
                    "phone": f"138-0000-{1000+i}",
                    "email": f"contact{i+1}@{query.lower()}.com",
                    "industry": "新能源/储能",
                })
            return json.dumps(contacts, ensure_ascii=False, indent=2)

        elif name == "prepare_email_draft":
            # 草稿模式：返回确认信息（实际存储在 ToolRouter 层处理）
            return json.dumps({
                "status": "draft_created",
                "to": arguments.get("to", ""),
                "subject": arguments.get("subject", ""),
                "preview": arguments.get("body", "")[:100] + "...",
            }, ensure_ascii=False)

        else:
            return json.dumps({"error": f"Unknown tool: {name}"})


# ---------------------------------------------------------------------------
# ToolRouter 核心
# ---------------------------------------------------------------------------

# Server 实例缓存（懒加载，不预置 mock）
_SERVER_REGISTRY: dict[str, Any] = {}


class StdioToolServer:
    """通过 stdio 与外部 MCP Server 子进程通信。"""

    def __init__(self, command: str):
        import subprocess
        self._command = command
        self._proc: subprocess.Popen | None = None

    def _ensure_started(self):
        import subprocess
        if self._proc is None or self._proc.poll() is not None:
            self._proc = subprocess.Popen(
                self._command.split(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )

    def call_tool(self, name: str, arguments: dict) -> str:
        self._ensure_started()
        request = json.dumps({
            "method": "call_tool",
            "params": {"name": name, "arguments": arguments},
        }, ensure_ascii=False)

        try:
            self._proc.stdin.write(request + "\n")
            self._proc.stdin.flush()
            response_line = self._proc.stdout.readline().strip()
            if not response_line:
                return "Error: MCP Server returned empty response"
            resp = json.loads(response_line)
            return resp.get("result", "No result")
        except Exception as e:
            return f"Error communicating with MCP Server: {e!s}"

    def list_tools(self) -> list[dict]:
        self._ensure_started()
        request = json.dumps({"method": "list_tools", "params": {}})
        try:
            self._proc.stdin.write(request + "\n")
            self._proc.stdin.flush()
            response_line = self._proc.stdout.readline().strip()
            if not response_line:
                return []
            resp = json.loads(response_line)
            return resp.get("result", [])
        except Exception:
            return []

    def __del__(self):
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()


def _get_server(server_id: str, server_config: dict | None = None) -> Any:
    """获取 MCP Server 实例（懒加载）。"""
    if server_id in _SERVER_REGISTRY:
        return _SERVER_REGISTRY[server_id]

    if not server_config:
        return None

    transport = server_config.get("transport", "")

    if transport == "mock":
        srv = MockToolServer()
        _SERVER_REGISTRY[server_id] = srv
        return srv

    if transport == "stdio":
        command = server_config.get("command", "")
        if not command:
            return None
        srv = StdioToolServer(command)
        _SERVER_REGISTRY[server_id] = srv
        return srv

    # sse transport 预留
    return None


class ToolRouter:
    """Agent 工具调度器。

    Usage:
        router = ToolRouter("config/mcp_servers.yaml")
        tools = router.get_tools_for_step(step_config)  # 从 YAML 解析
        result = router.call_with_tools(adapter, system, user, tools)
    """

    def __init__(self, config_path: str | None = None):
        self.config: dict = {}
        self.tools: dict[str, ToolDef] = {}  # name → ToolDef
        self.max_rounds: int = 5
        self.max_result_chars: int = 2000

        if config_path:
            path = Path(config_path)
            if path.exists():
                self.config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                self._load_tools()

                gbl = self.config.get("global", {})
                self.max_rounds = gbl.get("max_tool_rounds", 5)
                self.max_result_chars = gbl.get("result_max_chars", 2000)

    def _load_tools(self):
        """从配置加载所有工具定义。"""
        for server_id, server_cfg in self.config.get("servers", {}).items():
            if not isinstance(server_cfg, dict):
                continue
            for tool_cfg in server_cfg.get("tools", []):
                td = ToolDef(
                    name=tool_cfg["name"],
                    description=tool_cfg.get("description", ""),
                    parameters=tool_cfg.get("parameters", {"type": "object", "properties": {}}),
                    server=server_id,
                    approval_level=tool_cfg.get("approval_level", "none"),
                )
                self.tools[td.name] = td

    def get_global_tools(self) -> list[ToolDef]:
        """获取全局工具列表（所有 Agent 自动获得）。"""
        gbl = self.config.get("global", {})
        return self._resolve_tool_entries(gbl.get("global_tools", []))

    def get_flow_tools(self, flow_config: dict) -> list[ToolDef]:
        """获取蜂群级工具列表（该 Flow 所有 Agent 共享）。"""
        return self._resolve_tool_entries(flow_config.get("flow_tools", []))

    def get_tools_for_step(self, step_config: dict,
                           flow_config: dict | None = None) -> list[ToolDef]:
        """合并三级工具：global + flow + step，去重后返回。

        step_config 示例:
            tools:
              - server: "mock"
                capabilities: ["search_contacts", "prepare_email_draft"]
        """
        # 三级合并
        all_tools = []
        seen = set()

        # 全局
        for td in self.get_global_tools():
            if td.name not in seen:
                all_tools.append(td)
                seen.add(td.name)

        # 蜂群级
        if flow_config:
            for td in self.get_flow_tools(flow_config):
                if td.name not in seen:
                    all_tools.append(td)
                    seen.add(td.name)

        # 步骤级
        for td in self._resolve_tool_entries(step_config.get("tools", [])):
            if td.name not in seen:
                all_tools.append(td)
                seen.add(td.name)

        return all_tools

    def _resolve_tool_entries(self, entries: list[dict]) -> list[ToolDef]:
        """将 [{server, capabilities}] 格式的配置解析为 ToolDef 列表。"""
        result = []
        for entry in entries:
            server_id = entry.get("server", "")
            caps = entry.get("capabilities", [])
            for cap_name in caps:
                if cap_name in self.tools:
                    td = self.tools[cap_name]
                    if td.server == server_id:
                        result.append(td)
        return result

    def call_with_tools(
        self,
        adapter,
        system_prompt: str,
        user_input: str,
        available_tools: list[ToolDef],
        model: str | None = None,
        api_base: str | None = None,
        api_key: str | None = None,
        merge_system_to_user: bool = False,
    ) -> dict:
        """支持工具调用的模型交互循环。

        Returns:
            标准 Agent result dict + 额外的 "tool_calls_log" 字段。
        """
        import litellm

        actual_model = model or adapter.model
        actual_api_base = api_base or adapter.api_base
        actual_api_key = api_key or adapter.api_key

        if merge_system_to_user:
            messages = [
                {"role": "system", "content": "你是一个专业助手。"},
                {"role": "user", "content": system_prompt + "\n\n---\n\n" + user_input},
            ]
        else:
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_input},
            ]

        tools_param = [t.to_openai_schema() for t in available_tools]
        tool_log = ToolCallLog()

        kwargs: dict = {"model": actual_model, "messages": messages}
        if actual_api_base:
            kwargs["api_base"] = actual_api_base
        if actual_api_key:
            kwargs["api_key"] = actual_api_key
        if tools_param:
            kwargs["tools"] = tools_param
            kwargs["tool_choice"] = "auto"

        for round_num in range(1, self.max_rounds + 1):
            try:
                response = litellm.completion(**kwargs)
            except Exception as e:
                return {
                    "model": actual_model,
                    "prompt": system_prompt,
                    "output": f"[ERROR] model={actual_model}, error={e!s}",
                    "status": "error",
                    "raw_response": {"error": str(e)},
                    "tool_calls_log": tool_log.to_dict(),
                }

            msg = response.choices[0].message

            # 如果模型没有调用工具 → 直接返回文本
            tool_calls = getattr(msg, "tool_calls", None)
            if not tool_calls:
                tool_log.total_rounds = round_num
                return {
                    "model": actual_model,
                    "prompt": system_prompt,
                    "output": msg.content or "",
                    "status": "success",
                    "raw_response": response.model_dump(),
                    "tool_calls_log": tool_log.to_dict(),
                }

            # 有工具调用 → 逐个执行
            messages.append(msg.model_dump())

            for tc in tool_calls:
                fn_name = tc.function.name
                try:
                    fn_args = json.loads(tc.function.arguments) if isinstance(tc.function.arguments, str) else tc.function.arguments
                except json.JSONDecodeError:
                    fn_args = {}

                tool_def = self.tools.get(fn_name)
                t0 = time.time()

                if not tool_def:
                    result_str = f"Error: Tool '{fn_name}' not found. Available tools: {[t.name for t in available_tools]}"
                    status = "error"
                    draft_id = None
                else:
                    result_str, status, draft_id = self._execute_tool(
                        tool_def, fn_args
                    )

                elapsed_ms = int((time.time() - t0) * 1000)

                # 结果截断（防 context 爆炸）
                if len(result_str) > self.max_result_chars:
                    result_str = (
                        result_str[:self.max_result_chars]
                        + f"\n\n[截断提示] 结果超过{self.max_result_chars}字符已截断。"
                        "请使用更精确的参数过滤结果。"
                    )
                    if status == "success":
                        status = "truncated"

                tool_log.calls.append(ToolCall(
                    round=round_num,
                    tool_name=fn_name,
                    arguments=fn_args,
                    server=tool_def.server if tool_def else "unknown",
                    approval_level=tool_def.approval_level if tool_def else "none",
                    result=result_str[:500],  # log 中只存前 500 字
                    status=status,
                    draft_id=draft_id,
                    elapsed_ms=elapsed_ms,
                ))

                # 把结果喂回模型
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": result_str,
                })

        # 超过最大轮次
        tool_log.total_rounds = self.max_rounds
        # 最后一轮拿到的 content 可能有值
        last_content = ""
        for m in reversed(messages):
            if isinstance(m, dict) and m.get("role") == "assistant" and m.get("content"):
                last_content = m["content"]
                break

        return {
            "model": actual_model,
            "prompt": system_prompt,
            "output": last_content or "[WARNING] 工具调用达到最大轮次限制，已强制停止",
            "status": "warning",
            "raw_response": {},
            "tool_calls_log": tool_log.to_dict(),
        }

    def _execute_tool(
        self, tool_def: ToolDef, arguments: dict
    ) -> tuple[str, str, str | None]:
        """执行单个工具调用。

        Returns:
            (result_str, status, draft_id | None)
        """
        server_config = self.config.get("servers", {}).get(tool_def.server)
        server = _get_server(tool_def.server, server_config)
        if not server:
            return (
                f"Error: MCP Server '{tool_def.server}' not available. "
                "Please check server configuration.",
                "error",
                None,
            )

        # 草稿模式：写操作存草稿
        if tool_def.approval_level == "draft":
            draft_id = self._save_draft(tool_def, arguments)
            try:
                result = server.call_tool(tool_def.name, arguments)
            except Exception as e:
                result = f"Tool execution failed: {e!s}. Please correct your arguments and try again."
                return result, "error", draft_id
            return (
                f"{result}\n\n[草稿已创建] draft_id={draft_id}，需人工在 Web UI 确认后执行。",
                "draft_created",
                draft_id,
            )

        # 普通模式：直接执行
        try:
            result = server.call_tool(tool_def.name, arguments)
            return result, "success", None
        except Exception as e:
            # 错误反馈机制：把错误信息喂回模型
            error_msg = (
                f"Tool execution failed: {e!s}. "
                "Please correct your arguments and try again."
            )
            return error_msg, "error", None

    def _save_draft(self, tool_def: ToolDef, arguments: dict) -> str:
        """保存草稿到磁盘，返回 draft_id。"""
        DRAFTS_DIR.mkdir(parents=True, exist_ok=True)
        draft_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:20]
        draft = {
            "draft_id": draft_id,
            "tool_name": tool_def.name,
            "server": tool_def.server,
            "arguments": arguments,
            "status": "pending",  # pending → approved → executed / rejected
            "created_at": datetime.now().isoformat(),
        }
        path = DRAFTS_DIR / f"{draft_id}.json"
        path.write_text(json.dumps(draft, ensure_ascii=False, indent=2), encoding="utf-8")
        return draft_id


# ---------------------------------------------------------------------------
# 草稿管理
# ---------------------------------------------------------------------------


def list_drafts(status: str | None = None) -> list[dict]:
    """列出所有草稿。"""
    if not DRAFTS_DIR.exists():
        return []
    results = []
    for f in sorted(DRAFTS_DIR.glob("*.json"), reverse=True):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if status and data.get("status") != status:
                continue
            results.append(data)
        except (json.JSONDecodeError, KeyError):
            continue
    return results


def approve_draft(draft_id: str) -> dict | None:
    """审批通过草稿。"""
    path = DRAFTS_DIR / f"{draft_id}.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    data["status"] = "approved"
    data["approved_at"] = datetime.now().isoformat()
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def reject_draft(draft_id: str, reason: str = "") -> dict | None:
    """驳回草稿。"""
    path = DRAFTS_DIR / f"{draft_id}.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    data["status"] = "rejected"
    data["rejected_at"] = datetime.now().isoformat()
    data["reject_reason"] = reason
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data
