"""经验沉淀 — 高质量运行结果自动归档。

第3层知识库：将 QA 评分达标的运行结果自动归档为知识资产。
归档的 (input, output) 配对可用于：
- Few-Shot 示例注入
- RAG 检索相似历史方案
- Prompt 优化参考素材

归档流程：
    quality.py 评分 ≥ 阈值 → pending_review/ → 人工审核 → cases/
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CASES_DIR = PROJECT_ROOT / "cases"
PENDING_DIR = CASES_DIR / "pending_review"
APPROVED_DIR = CASES_DIR / "approved"

# 归档阈值（total_score ≥ 此值才自动归档）
DEFAULT_ARCHIVE_THRESHOLD = 4.0  # A 级


def auto_archive(
    run_id: str,
    task_input: str,
    final_output: dict,
    quality_score: dict,
    flow_name: str,
    config_path: str = "",
    threshold: float = DEFAULT_ARCHIVE_THRESHOLD,
) -> str | None:
    """高质量运行结果自动归档到 pending_review/。

    Args:
        run_id: 运行ID
        task_input: 原始任务输入
        final_output: 最终结构化输出
        quality_score: QA 质量评分 dict
        flow_name: Flow 名称
        config_path: Flow 配置文件路径
        threshold: 归档阈值

    Returns:
        归档文件路径（归档成功）或 None（不满足条件）
    """
    total_score = quality_score.get("total_score", 0)
    if not total_score or total_score < threshold:
        return None

    grade = quality_score.get("grade", "?")

    # 构建归档记录
    record = {
        "run_id": run_id,
        "task_input": task_input,
        "final_output": final_output,
        "quality_score": {
            "total_score": total_score,
            "grade": grade,
            "scores": quality_score.get("scores", {}),
        },
        "flow_name": flow_name,
        "flow_config": config_path,
        "archived_at": datetime.now().isoformat(),
        "status": "pending_review",
    }

    # 写入 pending_review/
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{run_id}_{grade}.json"
    filepath = PENDING_DIR / filename
    filepath.write_text(
        json.dumps(record, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    logger.info(
        "运行 %s 已归档到待审核（评分: %s/%s）: %s",
        run_id, total_score, grade, filepath,
    )
    return str(filepath)


def list_pending() -> list[dict]:
    """列出待审核的归档记录。"""
    if not PENDING_DIR.exists():
        return []
    results = []
    for fp in sorted(PENDING_DIR.glob("*.json")):
        try:
            record = json.loads(fp.read_text(encoding="utf-8"))
            record["_file"] = fp.name
            results.append(record)
        except (json.JSONDecodeError, OSError):
            continue
    return results


def list_approved() -> list[dict]:
    """列出已批准的归档记录。"""
    if not APPROVED_DIR.exists():
        return []
    results = []
    for fp in sorted(APPROVED_DIR.glob("*.json")):
        try:
            record = json.loads(fp.read_text(encoding="utf-8"))
            record["_file"] = fp.name
            results.append(record)
        except (json.JSONDecodeError, OSError):
            continue
    return results


def approve_case(filename: str) -> bool:
    """批准一条待审核记录，移入 approved/。"""
    src = PENDING_DIR / filename
    if not src.exists():
        return False

    APPROVED_DIR.mkdir(parents=True, exist_ok=True)
    dst = APPROVED_DIR / filename

    # 更新状态
    record = json.loads(src.read_text(encoding="utf-8"))
    record["status"] = "approved"
    record["approved_at"] = datetime.now().isoformat()
    dst.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    src.unlink()

    logger.info("案例已批准: %s → %s", src, dst)
    return True


def reject_case(filename: str, reason: str = "") -> bool:
    """拒绝一条待审核记录（直接删除）。"""
    src = PENDING_DIR / filename
    if not src.exists():
        return False
    src.unlink()
    logger.info("案例已拒绝: %s (原因: %s)", filename, reason or "未说明")
    return True


def get_approved_cases_for_rag() -> list[dict]:
    """获取已批准的案例，用于 RAG 入库。

    Returns:
        [{"task_input": "...", "output_summary": "...", "score": 4.2, ...}]
    """
    cases = list_approved()
    results = []
    for c in cases:
        # 生成摘要文本（用于 RAG 检索）
        output = c.get("final_output", {})
        summary_parts = []
        for key in ["客户背景", "核心需求", "解决方案"]:
            if output.get(key):
                summary_parts.append(f"**{key}**: {output[key][:200]}")

        results.append({
            "task_input": c.get("task_input", ""),
            "output_summary": "\n".join(summary_parts),
            "score": c.get("quality_score", {}).get("total_score", 0),
            "grade": c.get("quality_score", {}).get("grade", "?"),
            "flow_name": c.get("flow_name", ""),
            "run_id": c.get("run_id", ""),
        })
    return results
