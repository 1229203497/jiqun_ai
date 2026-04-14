"""知识库 RAG 引擎 — 文档向量化检索。

第2层知识库：将公司内部非结构化文档（白皮书、标准、历史方案）
通过 Embedding 向量化存储到 ChromaDB，支持语义检索。

技术选型：
    - 向量库: ChromaDB（纯 Python、零运维、本地文件存储）
    - Embedding: 智谱 embedding-3（中文优化）/ 本地 fallback
    - 分块策略: 按章节切分，保留标题和来源

用法：
    rag = KnowledgeRAG()
    rag.add_document("path/to/doc.md", source="产品手册v2")
    results = rag.search("低温电池循环寿命", top_k=3)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_DIR = PROJECT_ROOT / "knowledge" / "chroma_db"
DOCS_DIR = PROJECT_ROOT / "knowledge" / "docs"


class _LocalEmbeddingFunction:
    """离线字符 n-gram embedding — 无需网络，无需额外依赖。

    用字符 bigram + trigram 哈希到固定维度向量，L2 归一化。
    精度不及语义模型，但完全离线，适合内网部署环境。
    """
    DIM = 512

    def __call__(self, input: list[str]) -> list[list[float]]:
        return [self._embed(t) for t in input]

    def _embed(self, text: str) -> list[float]:
        vec = [0.0] * self.DIM
        for n in (2, 3):
            for i in range(max(0, len(text) - n + 1)):
                gram = text[i : i + n]
                h = int(hashlib.md5(gram.encode("utf-8", errors="replace")).hexdigest(), 16)
                vec[h % self.DIM] += 1.0
        norm = sum(x * x for x in vec) ** 0.5
        if norm > 0:
            vec = [x / norm for x in vec]
        return vec

    # ChromaDB EmbeddingFunction 协议所需方法
    def name(self) -> str:
        return "local_ngram"

    def get_config(self) -> dict:
        return {"dim": self.DIM}

    @classmethod
    def build_from_config(cls, config: dict) -> "_LocalEmbeddingFunction":
        return cls()

    def is_legacy(self) -> bool:
        return False


class _ZhipuEmbeddingFunction:
    """智谱 embedding-3 API embedding，中文语义效果好。"""

    def __call__(self, input: list[str]) -> list[list[float]]:
        import httpx
        api_key = os.environ.get("ZHIPU_API_KEY", "")
        if not api_key:
            raise RuntimeError("ZHIPU_API_KEY 未设置，无法使用智谱 Embedding")
        embeddings = []
        for text in input:
            resp = httpx.post(
                "https://open.bigmodel.cn/api/paas/v4/embeddings",
                json={"model": "embedding-3", "input": text},
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=30,
            )
            resp.raise_for_status()
            data = resp.json()
            embeddings.append(data["data"][0]["embedding"])
        return embeddings

    # ChromaDB EmbeddingFunction 协议所需方法
    def name(self) -> str:
        return "zhipu_embedding3"

    def get_config(self) -> dict:
        return {"model": "embedding-3"}

    @classmethod
    def build_from_config(cls, config: dict) -> "_ZhipuEmbeddingFunction":
        return cls()

    def is_legacy(self) -> bool:
        return False


def _get_embedding_fn():
    """选择最佳 embedding 函数（优先智谱 API，fallback 本地离线）。"""
    if os.environ.get("ZHIPU_API_KEY"):
        logger.info("使用智谱 embedding-3 API")
        return _ZhipuEmbeddingFunction()
    logger.warning(
        "ZHIPU_API_KEY 未设置，使用本地离线 embedding（字符 n-gram，精度较低）。"
        "设置 ZHIPU_API_KEY 可获得更好的中文语义检索效果。"
    )
    return _LocalEmbeddingFunction()


class KnowledgeRAG:
    """文档 RAG 引擎，基于 ChromaDB。"""

    def __init__(
        self,
        db_dir: str | Path | None = None,
        collection_name: str = "platform_knowledge",
    ):
        import chromadb

        self._db_dir = Path(db_dir) if db_dir else DEFAULT_DB_DIR
        self._db_dir.mkdir(parents=True, exist_ok=True)

        self._client = chromadb.PersistentClient(path=str(self._db_dir))
        self._embedding_fn = _get_embedding_fn()
        self._collection = self._client.get_or_create_collection(
            name=collection_name,
            embedding_function=self._embedding_fn,
            metadata={"hnsw:space": "cosine"},
        )
        logger.info(
            "RAG 引擎初始化: db=%s, collection=%s, docs=%d",
            self._db_dir, collection_name, self._collection.count(),
        )

    # ─── 文档入库 ─────────────────────────────────────

    def add_document(
        self,
        file_path: str | Path,
        source: str | None = None,
        chunk_max_chars: int = 800,
    ) -> int:
        """将文档分块后入库。

        Args:
            file_path: 文档路径（支持 .md / .txt）
            source: 来源标注（如"产品手册v2"）
            chunk_max_chars: 每块最大字符数

        Returns:
            入库的块数
        """
        file_path = Path(file_path)
        if not file_path.exists():
            raise FileNotFoundError(f"文档不存在: {file_path}")

        text = file_path.read_text(encoding="utf-8")
        source = source or file_path.name

        chunks = self._split_into_chunks(text, chunk_max_chars)
        if not chunks:
            logger.warning("文档为空或无法分块: %s", file_path)
            return 0

        ids = []
        documents = []
        metadatas = []

        for i, chunk in enumerate(chunks):
            # 用内容哈希作为 ID，避免重复入库
            chunk_id = hashlib.md5(
                f"{source}:{i}:{chunk[:100]}".encode()
            ).hexdigest()
            ids.append(chunk_id)
            documents.append(chunk)
            metadatas.append({
                "source": source,
                "file": str(file_path.name),
                "chunk_index": i,
                "total_chunks": len(chunks),
                "indexed_at": datetime.now().isoformat(),
            })

        # upsert 避免重复
        self._collection.upsert(
            ids=ids,
            documents=documents,
            metadatas=metadatas,
        )

        logger.info("入库完成: %s → %d 块", source, len(chunks))
        return len(chunks)

    def add_directory(
        self, dir_path: str | Path | None = None, extensions: tuple = (".md", ".txt")
    ) -> dict:
        """批量入库目录下所有文档。

        Returns:
            {"total_files": N, "total_chunks": M, "files": [...]}
        """
        dir_path = Path(dir_path) if dir_path else DOCS_DIR
        if not dir_path.exists():
            return {"total_files": 0, "total_chunks": 0, "files": []}

        results = {"total_files": 0, "total_chunks": 0, "files": []}
        for fp in sorted(dir_path.iterdir()):
            if fp.is_file() and fp.suffix.lower() in extensions:
                chunks = self.add_document(fp, source=fp.stem)
                results["total_files"] += 1
                results["total_chunks"] += chunks
                results["files"].append({"file": fp.name, "chunks": chunks})

        return results

    # ─── 检索 ─────────────────────────────────────────

    @staticmethod
    def _keyword_score(query: str, text: str) -> float:
        """简单关键词重叠分数（BM25-lite）。用于与向量分数混合排序。"""
        import re as _re2
        q_words = set(_re2.findall(r'\w+', query.lower()))
        t_words = set(_re2.findall(r'\w+', text.lower()))
        if not q_words or not t_words:
            return 0.0
        overlap = len(q_words & t_words)
        return overlap / ((len(q_words) ** 0.5) * (len(t_words) ** 0.5) + 1e-9)

    def search(
        self,
        query: str,
        top_k: int = 3,
        max_tokens: int = 1500,
        source_filter: str | None = None,
        hybrid_alpha: float = 0.7,
    ) -> list[dict]:
        """混合检索（向量 + 关键词）文档片段。

        Args:
            query: 搜索查询
            top_k: 返回最相关的 K 个片段
            max_tokens: 结果总 token 上限（粗估）
            source_filter: 按来源过滤（可选）
            hybrid_alpha: 向量分数权重（0~1，1=纯向量，0=纯关键词）

        Returns:
            [{"content": "...", "source": "...", "score": 0.85, ...}, ...]
        """
        if self._collection.count() == 0:
            return []

        where = {"source": source_filter} if source_filter else None

        try:
            results = self._collection.query(
                query_texts=[query],
                n_results=min(top_k, self._collection.count()),
                where=where,
            )
        except Exception as e:
            logger.error("RAG 检索失败: %s", e)
            return []

        # 混合排序：向量分 * alpha + 关键词分 * (1 - alpha)
        candidates = []
        for i in range(len(results["ids"][0])):
            doc = results["documents"][0][i]
            meta = results["metadatas"][0][i]
            distance = results["distances"][0][i] if results.get("distances") else 0
            vector_score = round(1 - distance, 4) if distance else 0.0
            kw_score = self._keyword_score(query, doc)
            combined = hybrid_alpha * vector_score + (1 - hybrid_alpha) * kw_score
            candidates.append({
                "content": doc,
                "source": meta.get("source", "?"),
                "file": meta.get("file", "?"),
                "chunk_index": meta.get("chunk_index", 0),
                "vector_score": vector_score,
                "keyword_score": round(kw_score, 4),
                "score": round(combined, 4),
            })

        # 按混合分重新排序
        candidates.sort(key=lambda x: x["score"], reverse=True)

        items = []
        total_chars = 0
        max_chars = int(max_tokens / 1.5)
        for c in candidates[:top_k]:
            if total_chars + len(c["content"]) > max_chars:
                break
            total_chars += len(c["content"])
            items.append(c)

        return items

    def search_as_text(
        self, query: str, top_k: int = 3, max_tokens: int = 1500
    ) -> str:
        """检索并格式化为可注入上下文的文本。"""
        results = self.search(query, top_k=top_k, max_tokens=max_tokens)
        if not results:
            return ""

        parts = []
        for r in results:
            parts.append(
                f"【来源: {r['source']}】(相关度: {r['score']:.0%})\n{r['content']}"
            )
        return "\n\n---\n\n".join(parts)

    # ─── 管理 ─────────────────────────────────────────

    def stats(self) -> dict:
        """返回知识库统计信息。"""
        count = self._collection.count()
        sources = set()
        if count > 0:
            all_meta = self._collection.get(limit=count)
            for m in all_meta.get("metadatas", []):
                sources.add(m.get("source", "?"))
        return {
            "total_chunks": count,
            "sources": sorted(sources),
            "db_dir": str(self._db_dir),
        }

    def clear(self):
        """清空知识库。"""
        self._client.delete_collection(self._collection.name)
        self._collection = self._client.get_or_create_collection(
            name=self._collection.name,
            embedding_function=self._embedding_fn,
            metadata={"hnsw:space": "cosine"},
        )

    # ─── 分块 ─────────────────────────────────────────

    @staticmethod
    def _split_into_chunks(text: str, max_chars: int = 800) -> list[str]:
        """按章节标题切分文档，保留标题上下文。

        优先按 Markdown 标题（## / ###）切分，超长段落再按段落切。
        """
        # 按 Markdown 标题切分
        sections = re.split(r'\n(?=#{1,3}\s)', text)

        chunks = []
        for section in sections:
            section = section.strip()
            if not section:
                continue

            if len(section) <= max_chars:
                chunks.append(section)
            else:
                # 超长段落按双换行切分
                paragraphs = section.split("\n\n")
                current = ""
                for para in paragraphs:
                    para = para.strip()
                    if not para:
                        continue
                    if len(current) + len(para) + 2 > max_chars:
                        if current:
                            chunks.append(current)
                        current = para
                    else:
                        current = f"{current}\n\n{para}" if current else para
                if current:
                    chunks.append(current)

        return chunks


# ─── 预检索辅助函数 ─────────────────────────────────

_rag_instance: KnowledgeRAG | None = None


def get_rag() -> KnowledgeRAG:
    """获取全局 RAG 实例（懒加载单例）。"""
    global _rag_instance
    if _rag_instance is None:
        _rag_instance = KnowledgeRAG()
    return _rag_instance


def pre_retrieve(task_input: str, top_k: int = 3, max_tokens: int = 1500) -> str:
    """预检索：根据任务描述检索相关文档片段。

    用于 FlowEngine 启动前，将检索结果注入上下文。

    Args:
        task_input: 客户需求描述
        top_k: 检索 Top-K
        max_tokens: 结果 token 上限

    Returns:
        格式化的检索结果文本，空字符串表示无结果
    """
    rag = get_rag()
    if rag.stats()["total_chunks"] == 0:
        return ""
    return rag.search_as_text(task_input, top_k=top_k, max_tokens=max_tokens)
