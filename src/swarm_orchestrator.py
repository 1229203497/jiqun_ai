"""SwarmOrchestrator: 蜂群编排器 — 通过 EventBus 连接多个独立 Flow。

核心职责：
1. 管理多个蜂群（Flow）的注册与生命周期
2. 通过事件总线实现蜂群间的异步通信
3. 质量门控：上游蜂群输出达标后才触发下游
4. 数据转换：将上游 Flow 的输出转为下游 Flow 的输入
5. 全局状态追踪：记录跨蜂群执行链路
6. 冲突仲裁：循环依赖检测 + 多绑定冲突策略 + 配置校验

架构：
    SwarmOrchestrator
    ├── EventBus（事件总线）
    ├── ConflictResolver（冲突仲裁器）
    ├── Swarm Registry（蜂群注册表）
    ├── Binding Rules（事件绑定规则）
    └── Session State（会话状态）
"""

from __future__ import annotations

import copy
import json
import logging
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import yaml

from src.conflict_resolver import (
    ConflictResolver,
    ConfigIssue,
    safe_payload,
    validate_orchestrator_config,
)
from src.event_bus import Event, EventBus
from src.flow_engine import FlowEngine
from src.step_log import RunLog

logger = logging.getLogger(__name__)


SESSIONS_DIR = Path(__file__).resolve().parent.parent / "swarm_sessions"


# ── 数据结构 ─────────────────────────────────────────────────────────

@dataclass
class SwarmDef:
    """蜂群定义。"""

    swarm_id: str           # 唯一标识，如 "haolong", "opc", "product"
    name: str               # 显示名称
    config_path: str        # Flow 配置文件路径
    qa_version: str = "v3"


@dataclass
class EventBinding:
    """事件绑定规则：当 topic 触发时，启动 target_swarm。"""

    topic: str                          # 监听的事件主题
    target_swarm: str                   # 要触发的蜂群 ID
    transform: str = "auto"             # 数据转换方式: "auto" | "passthrough" | 自定义 key
    min_quality_score: float = 0.0      # 质量门控：上游总分 >= 此值才触发
    enabled: bool = True


@dataclass
class SwarmRunRecord:
    """单个蜂群的运行记录。"""

    swarm_id: str
    run_id: str
    task_input: str
    status: str = "pending"     # pending | running | completed | failed | skipped
    triggered_by: str = ""      # 触发来源：事件 ID 或 "manual"
    quality_score: float | None = None
    start_time: str = ""
    end_time: str = ""
    error: str = ""


@dataclass
class OrchestratorSession:
    """编排器会话：一次完整的跨蜂群执行。"""

    session_id: str
    task_input: str             # 原始输入
    swarm_runs: list[SwarmRunRecord] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    status: str = "running"     # running | completed | failed
    start_time: str = ""
    end_time: str = ""


# ── 数据转换 ─────────────────────────────────────────────────────────

def _transform_output_to_input(
    source_run: RunLog,
    source_swarm: SwarmDef,
    target_swarm: SwarmDef,
    transform: str,
) -> str:
    """将上游 Flow 的输出转为下游 Flow 的输入文本。

    策略：
    - "passthrough": 直接传递原始 task_input
    - "auto": 将 final_output 的各字段拼成结构化文本
    - 其他: 从 final_output 中提取指定 key
    """
    if transform == "passthrough":
        return source_run.task_input

    if not source_run.final_output:
        # 没有结构化输出，用最后一步的原始输出
        if source_run.steps:
            return source_run.steps[-1].output
        return source_run.task_input

    if transform == "auto":
        # 将 final_output dict 渲染为人类可读文本
        parts = [f"## 来自「{source_swarm.name}」的分析结果\n"]
        for key, value in source_run.final_output.items():
            parts.append(f"### {key}\n{value}\n")
        return "\n".join(parts)

    # 自定义 key：提取指定字段
    value = source_run.final_output.get(transform, "")
    if value:
        return f"## 来自「{source_swarm.name}」— {transform}\n{value}"
    return source_run.task_input


# ── 编排器主体 ────────────────────────────────────────────────────────

class SwarmOrchestrator:
    """蜂群编排器：管理多个 Flow，通过事件总线实现跨蜂群协作。

    用法:
        orch = SwarmOrchestrator("config/swarm_orchestrator.yaml")
        session = orch.run("低温锂电池储能系统方案")  # 自动触发整条链路
    """

    def __init__(self, config_path: str | None = None, provider: str | None = None):
        self.swarms: dict[str, SwarmDef] = {}
        self.bindings: list[EventBinding] = []
        self.bus = EventBus()
        self._engines: dict[str, FlowEngine] = {}
        self._session: OrchestratorSession | None = None
        self._on_swarm_start: Callable | None = None
        self._on_swarm_done: Callable | None = None
        self._on_step_done: Callable | None = None
        self._provider: str | None = provider
        self._resolver: ConflictResolver = ConflictResolver(strategy="all")
        self._config_issues: list[ConfigIssue] = []
        self._parallel_workers: int = 1   # 1 = sequential (default), >1 = parallel
        self._threads: list[threading.Thread] = []
        self._threads_lock = threading.Lock()

        if config_path:
            self._load_config(config_path)

    def _load_config(self, config_path: str) -> None:
        """从 YAML 加载编排器配置（含冲突检测）。"""
        with open(config_path, encoding="utf-8") as f:
            config = yaml.safe_load(f)

        # 注册蜂群
        for s in config.get("swarms", []):
            self.register_swarm(SwarmDef(
                swarm_id=s["id"],
                name=s["name"],
                config_path=s["config"],
                qa_version=s.get("qa_version", "v3"),
            ))

        # 注册事件绑定
        raw_bindings = config.get("bindings", [])
        for b in raw_bindings:
            self.add_binding(EventBinding(
                topic=b["topic"],
                target_swarm=b["target_swarm"],
                transform=b.get("transform", "auto"),
                min_quality_score=b.get("min_quality_score", 0.0),
                enabled=b.get("enabled", True),
            ))

        # 仲裁策略（可在配置中指定，默认 "all" 兼容现有行为）
        arbitration = config.get("arbitration", {})
        strategy = arbitration.get("strategy", "all")
        self._resolver = ConflictResolver(strategy=strategy)

        # 并行执行配置
        execution = config.get("execution", {})
        self._parallel_workers = execution.get("parallel_workers", 1)

        # 配置校验（循环依赖 + 重复绑定 + 无效引用）
        self._config_issues = validate_orchestrator_config(
            swarm_ids=list(self.swarms.keys()),
            bindings=raw_bindings,
        )
        for issue in self._config_issues:
            if issue.level == "error":
                logger.error("编排配置错误: %s", issue)
            else:
                logger.warning("编排配置警告: %s", issue)

        # 循环依赖是致命错误，直接抛异常
        errors = [i for i in self._config_issues if i.level == "error"]
        if errors:
            msg = "; ".join(str(e) for e in errors)
            raise ValueError(f"编排配置存在致命错误，无法启动: {msg}")

    def register_swarm(self, swarm_def: SwarmDef) -> None:
        """注册一个蜂群。"""
        self.swarms[swarm_def.swarm_id] = swarm_def

    def add_binding(self, binding: EventBinding) -> None:
        """添加事件绑定规则。"""
        self.bindings.append(binding)

    @property
    def config_issues(self) -> list[ConfigIssue]:
        """返回配置校验发现的问题列表。"""
        return self._config_issues

    def _get_engine(self, swarm_id: str) -> FlowEngine:
        """获取或创建蜂群的 FlowEngine（懒加载）。"""
        if swarm_id not in self._engines:
            swarm_def = self.swarms[swarm_id]
            self._engines[swarm_id] = FlowEngine(
                config_path=swarm_def.config_path,
                qa_version=swarm_def.qa_version,
                provider=self._provider,
            )
        return self._engines[swarm_id]

    def _setup_bindings(self) -> None:
        """根据绑定规则设置 EventBus 订阅。"""
        for binding in self.bindings:
            if not binding.enabled:
                continue

            # 用闭包捕获 binding
            def _make_handler(b: EventBinding):
                def handler(event: Event):
                    self._handle_triggered_swarm(event, b)
                return handler

            self.bus.subscribe(binding.topic, _make_handler(binding))

    def _handle_triggered_swarm(self, event: Event, binding: EventBinding) -> None:
        """事件触发的蜂群执行（含冲突仲裁）。"""
        if not self._session:
            return

        target_id = binding.target_swarm
        if target_id not in self.swarms:
            return

        # 深拷贝 payload，防止多个 handler 间相互篡改
        payload = safe_payload(event.payload)

        # 质量门控（quality_score 可能为 None，不能直接链式 .get）
        qs = payload.get("quality_score") or {}
        source_score = qs.get("total_score", 0)
        if binding.min_quality_score > 0 and source_score < binding.min_quality_score:
            record = SwarmRunRecord(
                swarm_id=target_id,
                run_id="",
                task_input="",
                status="skipped",
                triggered_by=event.event_id,
                start_time=datetime.now().isoformat(),
                end_time=datetime.now().isoformat(),
                error=f"质量门控未通过: {source_score:.2f} < {binding.min_quality_score}",
            )
            self._session.swarm_runs.append(record)
            return

        # 构造下游输入
        task_input = payload.get("transformed_input", "")
        if not task_input:
            task_input = payload.get("task_input", self._session.task_input)

        source_swarm_id = payload.get("swarm_id", "")

        # 冲突仲裁：决定是否执行
        result = self._resolver.arbitrate(
            target_swarm=target_id,
            source_swarm=source_swarm_id,
            quality_score=source_score,
            task_input=task_input,
            event_topic=event.topic,
        )

        if result.action == "skip":
            record = SwarmRunRecord(
                swarm_id=target_id,
                run_id="",
                task_input=task_input[:200],
                status="skipped",
                triggered_by=event.event_id,
                start_time=datetime.now().isoformat(),
                end_time=datetime.now().isoformat(),
                error=f"仲裁跳过: {result.reason}",
            )
            self._session.swarm_runs.append(record)
            logger.info("仲裁跳过 %s: %s", target_id, result.reason)
            return

        # 执行下游蜂群
        if self._parallel_workers > 1:
            t = threading.Thread(
                target=self._run_single_swarm,
                args=(target_id, task_input),
                kwargs={"triggered_by": event.event_id},
                daemon=True,
            )
            with self._threads_lock:
                self._threads.append(t)
            t.start()
        else:
            self._run_single_swarm(
                target_id,
                task_input,
                triggered_by=event.event_id,
            )

    def _run_single_swarm(
        self,
        swarm_id: str,
        task_input: str,
        triggered_by: str = "manual",
    ) -> RunLog | None:
        """执行单个蜂群并发布完成事件。"""
        swarm_def = self.swarms[swarm_id]
        engine = self._get_engine(swarm_id)

        record = SwarmRunRecord(
            swarm_id=swarm_id,
            run_id="",
            task_input=task_input,
            status="running",
            triggered_by=triggered_by,
            start_time=datetime.now().isoformat(),
        )
        if self._session:
            self._session.swarm_runs.append(record)

        if self._on_swarm_start:
            self._on_swarm_start(swarm_id, swarm_def.name)

        # 第一阶段：执行本蜂群 Flow
        try:
            run_log = engine.run(task_input, on_step_done=self._on_step_done)
            record.run_id = run_log.run_id
            record.status = "completed"
            record.end_time = datetime.now().isoformat()

            # 提取质量分
            if run_log.quality_score:
                record.quality_score = run_log.quality_score.get("total_score")

            if self._on_swarm_done:
                self._on_swarm_done(swarm_id, swarm_def.name, run_log)

            # 每个蜂群完成后保存会话，供外部轮询查看进度
            self._save_session()

        except Exception as e:
            record.status = "failed"
            record.end_time = datetime.now().isoformat()
            record.error = str(e)

            if self._on_swarm_done:
                self._on_swarm_done(swarm_id, swarm_def.name, None)

            # 发布失败事件
            self.bus.publish(
                topic=f"{swarm_id}_failed",
                source=swarm_id,
                payload={
                    "swarm_id": swarm_id,
                    "error": str(e),
                    "status": "failed",
                },
            )
            return None

        # 第二阶段：发布完成事件（触发下游蜂群）
        # 与 Flow 执行分离，下游异常不会污染本蜂群状态
        transformed_input = _transform_output_to_input(
            run_log, swarm_def, swarm_def, "auto"
        )
        self.bus.publish(
            topic=f"{swarm_id}_completed",
            source=swarm_id,
            payload={
                "swarm_id": swarm_id,
                "swarm_name": swarm_def.name,
                "run_id": run_log.run_id,
                "task_input": task_input,
                "transformed_input": transformed_input,
                "final_output": run_log.final_output,
                "quality_score": run_log.quality_score,
                "status": "completed",
            },
        )

        return run_log

    def run(
        self,
        task_input: str,
        entry_swarm: str | None = None,
        session_id: str | None = None,
        on_swarm_start: Callable | None = None,
        on_swarm_done: Callable | None = None,
        on_step_done: Callable | None = None,
    ) -> OrchestratorSession:
        """执行跨蜂群编排。

        Args:
            task_input: 原始任务输入。
            entry_swarm: 入口蜂群 ID（默认用配置中第一个）。
            session_id: 外部指定的会话 ID（不传则自动生成）。
            on_swarm_start: 蜂群开始回调 (swarm_id, name)。
            on_swarm_done: 蜂群完成回调 (swarm_id, name, run_log | None)。
            on_step_done: 步骤完成回调（透传给 FlowEngine）。

        Returns:
            OrchestratorSession: 完整会话记录。
        """
        self._on_swarm_start = on_swarm_start
        self._on_swarm_done = on_swarm_done
        self._on_step_done = on_step_done

        # 创建会话（重置仲裁器状态）
        self._resolver.reset()
        self._threads = []
        if not session_id:
            session_id = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.bus = EventBus(session_id=session_id)
        self._session = OrchestratorSession(
            session_id=session_id,
            task_input=task_input,
            start_time=datetime.now().isoformat(),
        )

        # 设置事件绑定
        self._setup_bindings()

        # 确定入口蜂群
        if not entry_swarm:
            # 默认用第一个注册的蜂群
            entry_swarm = next(iter(self.swarms))

        # 先持久化一次，让外部轮询可以发现此会话（状态 running）
        self._save_session()

        # 执行入口蜂群（后续蜂群通过事件自动触发）
        self._run_single_swarm(entry_swarm, task_input, triggered_by="manual")

        # 等待所有并行子蜂群完成
        if self._parallel_workers > 1:
            while True:
                with self._threads_lock:
                    alive = [t for t in self._threads if t.is_alive()]
                if not alive:
                    break
                for t in alive:
                    t.join(timeout=1.0)

        # 记录事件历史
        self._session.events = [
            asdict(e) for e in self.bus.get_history()
        ]
        self._session.end_time = datetime.now().isoformat()

        # 判断整体状态
        has_failed = any(r.status == "failed" for r in self._session.swarm_runs)
        self._session.status = "failed" if has_failed else "completed"

        # 持久化会话
        self._save_session()

        return self._session

    def run_single(
        self,
        swarm_id: str,
        task_input: str,
        on_step_done: Callable | None = None,
    ) -> RunLog | None:
        """独立运行单个蜂群（不触发事件链）。"""
        self._on_step_done = on_step_done
        session_id = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.bus = EventBus(session_id=session_id)
        self._session = OrchestratorSession(
            session_id=session_id,
            task_input=task_input,
            start_time=datetime.now().isoformat(),
        )

        # 不设置绑定，纯独立运行
        run_log = self._run_single_swarm(swarm_id, task_input)

        self._session.end_time = datetime.now().isoformat()
        self._session.status = "completed" if run_log else "failed"
        self._save_session()

        return run_log

    def _save_session(self) -> Path:
        """持久化会话到 swarm_sessions/{session_id}.json。"""
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        path = SESSIONS_DIR / f"{self._session.session_id}.json"

        data = {
            "session_id": self._session.session_id,
            "task_input": self._session.task_input,
            "status": self._session.status,
            "start_time": self._session.start_time,
            "end_time": self._session.end_time,
            "swarm_runs": [asdict(r) for r in self._session.swarm_runs],
            "events": self._session.events,
        }
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return path


def load_session(session_id: str) -> dict | None:
    """加载编排会话。"""
    path = SESSIONS_DIR / f"{session_id}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def list_sessions() -> list[str]:
    """列出所有编排会话（按时间倒序）。"""
    if not SESSIONS_DIR.exists():
        return []
    return sorted(
        [f.stem for f in SESSIONS_DIR.glob("*.json")],
        reverse=True,
    )
