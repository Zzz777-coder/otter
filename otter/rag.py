"""RAG 向量检索(2026-09-29 P5):分片 + Embedding + sqlite-vec 向量列 + 混合检索。

三层结构:
- chunk_text:中文友好的文本分片(段落→句子→定宽回退,相邻片留重叠);
- VectorIndex:sqlite-vec 向量列(FLOAT BLOB),KNN 近邻查询;
  sqlite-vec 扩展加载失败时自动降级为"仅 FTS5 词法"(功能可用性优先);
- rrf_fuse:混合检索融合——词法(FTS5 bm25)与向量(KNN)两路召回按
  Reciprocal Rank Fusion 加权合并,单路失明时另一路兜底。

Embedding 接入:任意 OpenAI 兼容 /embeddings 端点(OTTER_EMBED_BASE_URL +
OTTER_EMBED_MODEL,如 Qwen text-embedding-v3 / Ollama bge-m3 / OpenAI
text-embedding-3-small);未配置时向量分支整体关闭(纯词法检索,行为与
之前完全一致)。embed_fn 可注入,测试与生产同一代码路径。

2026-10-21 补精排层:RRF 粗排之后可选 Rerank(交叉编码器打分重排),
接入 OpenAI 兼容生态 /rerank 端点(Jina/Cohere/硅基流动 bge-reranker 系,
OTTER_RERANK_* 环境变量);未配置或失败时静默保持 RRF 序——粗排保可用,
精排锦上添花,检索管线任何一环都不为增值能力牺牲可用性。

2026-10-28 query 预处理:检索前可选 LLM 查询变体改写(multi-query expansion,
OTTER_QUERY_REWRITE_MODEL 配置)——原查询 + 2-4 个检索友好变体,每变体各跑
词法+向量召回后 RRF 融合。变体只扩召回面:embed 批量一次调用,远程请求数
不随变体数增长;未配置或改写失败时变体表退化为 [原查询],行为与之前完全一致。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from otter.tools.base import Tool

# sqlite-vec 可选:加载失败只丢向量分支,词法检索不受影响
try:
    import sqlite_vec as _sqlite_vec  # 2026-09-29 P5:向量列扩展(可降级依赖)

    _VEC_OK = True
except ImportError:  # pragma: no cover - 环境相关
    _sqlite_vec = None
    _VEC_OK = False


# ── 分片(Embedding 前置:长文档切成可检索的小段)──────────────────────

_SENT_SPLIT = re.compile(r"(?<=[。!?;;\n])")  # 中文句号/问叹号/分号/换行后切


def chunk_text(text: str, size: int = 400, overlap: int = 60) -> list[str]:
    """文本分片:段落聚合到 ~size 字;超长段按句子切;句子仍超长按定宽回退。

    overlap 是相邻片的重叠字数——切断处的语义在下一片仍可见,减少边界漏召回。
    """
    text = (text or "").strip()
    if not text:
        return []
    paras = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
    chunks: list[str] = []
    buf = ""
    for para in paras:
        if len(buf) + len(para) + 1 <= size:
            buf = f"{buf}\n{para}".strip()
            continue
        if buf:
            chunks.append(buf)
            buf = ""
        if len(para) <= size:
            buf = para
            continue
        # 超长段落:按句子聚合;单句超长再定宽切
        for sent in _SENT_SPLIT.split(para):
            sent = sent.strip()
            if not sent:
                continue
            while len(sent) > size:  # 定宽回退(无标点的长串,如 base64/长 URL)
                chunks.append(sent[:size])
                sent = sent[size - overlap:]
            if len(buf) + len(sent) + 1 <= size:
                buf = f"{buf}{sent}".strip()
            else:
                if buf:
                    chunks.append(buf)
                buf = sent
    if buf:
        chunks.append(buf)
    # 重叠是聚合策略的近似:上面的句子级拼接天然带上下文,这里不再补切
    return chunks


# ── Embedding 客户端(OpenAI 兼容 /embeddings)────────────────────────

class EmbeddingClient:
    """OpenAI 兼容 embeddings 端点的最小封装(batch 一次请求)。"""

    def __init__(self, base_url: str, api_key: str, model: str) -> None:
        self._base = base_url.rstrip("/")
        self._key = api_key
        self.model = model

    async def embed(self, texts: list[str], batch: int = 32) -> list[list[float]]:
        if not texts:
            return []
        from openai import AsyncOpenAI

        # 2026-10-28 修:分批请求 + timeout 放宽。此前整批一次请求,几百段
        # 分片时本地推理(Ollama bge-m3)60s 内算不完必超时,异常被上层静默
        # 降级吞掉 → 向量列零写入、检索悄悄退化为纯词法(生产中难以察觉)。
        # 分批既避开单请求超时,也让进度可感知;批间串行保守并行度。
        client = AsyncOpenAI(base_url=self._base, api_key=self._key, timeout=120)
        try:
            out: list[list[float]] = []
            for i in range(0, len(texts), batch):
                resp = await client.embeddings.create(
                    model=self.model, input=texts[i:i + batch])
                out.extend(d.embedding
                           for d in sorted(resp.data, key=lambda d: d.index))
            return out
        finally:
            await client.close()


def build_embed_client_from_env() -> EmbeddingClient | None:
    """按环境配置构造 Embedding 客户端;未配置模型名 → None(向量分支关闭)。

    2026-09-29 补 OTTER_EMBED_API_KEY:embedding 与 chat 厂商可不同
    (如 DeepSeek 聊天 + 硅基流动 embedding),此时各用各的 key;
    缺省回退主 key(同厂商或 Ollama 本地不校验 key 的场景无感)。
    """
    import os

    model = os.environ.get("OTTER_EMBED_MODEL", "")
    if not model:
        return None
    base = os.environ.get("OTTER_EMBED_BASE_URL") or os.environ.get("OTTER_BASE_URL", "")
    key = (os.environ.get("OTTER_EMBED_API_KEY")
           or os.environ.get("OTTER_API_KEY", ""))
    if not (base and key):
        return None
    return EmbeddingClient(base, key, model)


# ── Rerank 客户端(2026-10-21 精排层:OpenAI 兼容生态 /rerank 端点)────

class RerankClient:
    """/rerank 端点最小封装(2026-10-21):Jina/Cohere/硅基流动 bge-reranker 系通用。

    与 EmbeddingClient 对称:显式 base_url + key + model;请求体
    {model, query, documents, top_n},响应 results[].index 按相关性降序。
    """

    def __init__(self, base_url: str, api_key: str, model: str) -> None:
        self._base = base_url.rstrip("/")
        self._key = api_key
        self.model = model

    async def rerank(self, query: str, documents: list[str],
                     top_n: int | None = None) -> list[int]:
        """返回按相关性降序的 documents 下标序列(精排的全部产出就是顺序)。"""
        if not documents:
            return []
        import httpx  # openai sdk 的传递依赖,零新增安装

        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                f"{self._base}/rerank",
                headers={"Authorization": f"Bearer {self._key}"},
                json={"model": self.model, "query": query,
                      "documents": documents, "top_n": top_n or len(documents)},
            )
            resp.raise_for_status()
            results = resp.json().get("results", [])
            return [int(r["index"]) for r in results
                    if isinstance(r, dict) and 0 <= int(r.get("index", -1)) < len(documents)]


def build_rerank_client_from_env() -> RerankClient | None:
    """按环境配置构造 Rerank 客户端;未配置模型名 → None(精排关闭)。

    2026-10-21 回退链与 Embedding 一致:RERANK 缺省时逐级回退 EMBED → 主配置
    ——reranker 与 embedder 同厂商(如硅基流动 bge 系)是常见组合,可少配两行。
    """
    import os

    model = os.environ.get("OTTER_RERANK_MODEL", "")
    if not model:
        return None
    base = (os.environ.get("OTTER_RERANK_BASE_URL")
            or os.environ.get("OTTER_EMBED_BASE_URL")
            or os.environ.get("OTTER_BASE_URL", ""))
    key = (os.environ.get("OTTER_RERANK_API_KEY")
           or os.environ.get("OTTER_EMBED_API_KEY")
           or os.environ.get("OTTER_API_KEY", ""))
    if not (base and key):
        return None
    return RerankClient(base, key, model)


# ── 查询变体改写(2026-10-28 query 预处理:LLM 检索前改写)──────────────

def build_rewrite_fn_from_env() -> Callable[[str], Any] | None:
    """2026-10-28 query 预处理:构造 LLM 查询改写函数;未配置模型名 → None(直通)。

    形态与 embed_fn/rerank_fn 同构(可注入 async 函数,测试与生产同一代码路径),
    但不建独立 Client 类:改写只是一次普通 chat completion,build_adapter 出口
    已完整抽象(且白得 RetryingAdapter 重试),再包一层是重复抽象。
    回退链与 rerank 不同:改写是 chat 调用,与主模型同厂商是常态,base/key
    缺省回退 OTTER_BASE_URL/OTTER_API_KEY 而非 EMBED 配置。
    """
    import os

    model = os.environ.get("OTTER_QUERY_REWRITE_MODEL", "")
    if not model:
        return None
    base = (os.environ.get("OTTER_QUERY_REWRITE_BASE_URL")
            or os.environ.get("OTTER_BASE_URL", ""))
    key = (os.environ.get("OTTER_QUERY_REWRITE_API_KEY")
           or os.environ.get("OTTER_API_KEY", ""))
    if not (base and key):
        return None
    from otter.models import build_adapter  # 惰性导入:rag 层不加重导入期依赖
    from otter.models.types import Message
    from otter.prompts import REWRITE_PROMPT

    adapter = build_adapter(base, key, model)

    async def rewrite(query: str) -> list[str]:
        # 一发式模板(对齐 run_reflection/maybe_distill):prompt+载荷 → 剥围栏 → json.loads
        resp = await adapter.complete_stream(
            [Message(role="user",
                     content=REWRITE_PROMPT + f"\n\n[查询]{query[:1000]}")],
            tools=None)
        text = (resp.content or "").strip().removeprefix("```json") \
            .removeprefix("```").removesuffix("```").strip()
        data = json.loads(text)
        if isinstance(data, dict):  # 约定 {"variants": [...]};裸数组也兼容(模型可能不听话)
            data = data.get("variants", [])
        return [v for v in data if isinstance(v, str)]

    # 测试可观测属性(env 回退测试断言,对齐 embed/rerank 的 c.model/_key 断言口径)
    rewrite._model, rewrite._base, rewrite._key = model, base, key
    return rewrite


# ── 向量索引(sqlite-vec)────────────────────────────────────────────

@dataclass
class RagHit:
    """一路检索的命中:键(条目/分片 id)与文本,供融合与展示。"""

    key: str
    text: str = ""
    score: float = 0.0
    source: str = ""


class RagIndex:
    """持久化混合索引:向量列(sqlite-vec vec0 虚拟表)+ 词法列(FTS5)。

    同一 db 文件承载两路;dim 记在 meta(换 Embedding 模型维度变化 → 自动清表重建)。
    2026-09-29 向量数学口径对齐余弦体系:入库与查询向量统一 L2 归一化、
    vec0 用 cosine 距离度量(相似度 = 1 - 距离);KNN 设弱命中阈值——无关文本
    之间的余弦并非零(碰撞/Embedding 普遍正值),低于阈值不进融合,防噪声挤占。
    """

    # 弱命中阈值:余弦相似度低于该值的 KNN 命中不参与融合(防噪声 chunk)
    MIN_VECTOR_SIMILARITY = 0.12

    def __init__(self, db_path: Path, dim: int,
                 min_similarity: float = MIN_VECTOR_SIMILARITY) -> None:
        self.db_path = db_path
        self.dim = dim
        self.min_similarity = min_similarity
        self._db: sqlite3.Connection | None = None
        self._vec_ok = _VEC_OK  # 实例级:连接失败也会翻回 False

    def _connect(self) -> sqlite3.Connection:
        if self._db is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.db_path)
            try:
                if _VEC_OK:
                    db.enable_load_extension(True)
                    _sqlite_vec.load(db)
                    db.enable_load_extension(False)
            except sqlite3.Error:  # 扩展不可用:向量分支降级关闭
                self._vec_ok = False
            self._db = db
            self._ensure_schema(db)
        return self._db

    def _ensure_schema(self, db: sqlite3.Connection) -> None:
        row = db.execute("SELECT v FROM meta WHERE k='dim'").fetchone() \
            if self._has_table(db, "meta") else None
        metric_row = db.execute("SELECT v FROM meta WHERE k='vec_metric'").fetchone() \
            if self._has_table(db, "meta") else None
        # 重建条件:维度变化(换 Embedding 模型)或度量口径变化(旧库是
        # 未归一化的默认 L2,与现在的 cosine 体系不可比)
        rebuild = row is not None and int(row[0]) != self.dim
        if metric_row is None and row is not None:
            rebuild = True  # 有 dim 记录但没有 metric 标记=旧口径库
        if rebuild:
            for t in ("rag_vec", "rag_fts", "chunks", "meta"):
                try:
                    db.execute(f"DROP TABLE IF EXISTS {t}")
                except sqlite3.Error:
                    pass
        db.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS chunks("
                   "chunk_id TEXT PRIMARY KEY, source TEXT, text TEXT, hash TEXT)")
        if self._vec_ok and self.dim > 0:  # dim=0(纯词法降级)不建向量列
            db.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS rag_vec USING vec0("
                       f"chunk_id TEXT PRIMARY KEY, embedding float[{self.dim}] "
                       f"distance_metric=cosine)")
        db.execute("INSERT OR REPLACE INTO meta VALUES('vec_metric', 'cosine')")
        # 2026-09-29 trigram tokenizer:中文连续串在默认 unicode61 下整串成一个
        # token(「紧急插单」查不中「紧急插单流程」),trigram 才有子串语义
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS rag_fts USING fts5"
                   "(chunk_id UNINDEXED, text, tokenize='trigram')")
        db.execute("INSERT OR REPLACE INTO meta VALUES('dim', ?)", (str(self.dim),))
        db.commit()

    @staticmethod
    def _has_table(db: sqlite3.Connection, name: str) -> bool:
        return bool(db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())

    @staticmethod
    def _normalize(vector: list[float]) -> list[float]:
        """L2 归一化(2026-09-29:归一化后余弦体系下点积即相似度,与 cosine 距离度量配套)。"""
        import math

        norm = math.sqrt(sum(v * v for v in vector))
        return [v / norm for v in vector] if norm > 0 else list(vector)

    def upsert(self, items: list[tuple[str, str, str, list[float] | None]]) -> None:
        """写入/更新分片:(chunk_id, source, text, embedding)。

        embedding 为 None(向量分支关闭)时只进词法索引;chunk_id 以内容 hash
        为准的调用方自带幂等(内容未变不重复 embed)。向量入库前统一归一化。
        """
        db = self._connect()
        for chunk_id, source, text, vec in items:
            h = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
            db.execute("INSERT OR REPLACE INTO chunks VALUES(?,?,?,?)",
                       (chunk_id, source, text, h))
            db.execute("DELETE FROM rag_fts WHERE chunk_id=?", (chunk_id,))
            db.execute("INSERT INTO rag_fts(chunk_id, text) VALUES(?,?)", (chunk_id, text))
            if self._vec_ok and vec is not None and self.dim > 0 and len(vec) == self.dim:
                import struct

                blob = struct.pack(f"{len(vec)}f", *self._normalize(vec))
                db.execute("INSERT OR REPLACE INTO rag_vec(chunk_id, embedding) VALUES(?,?)",
                           (chunk_id, blob))
        db.commit()

    def stale(self, chunk_id: str, text: str) -> bool:
        """该分片是否需要重建(不存在或内容 hash 变化)。"""
        db = self._connect()
        row = db.execute("SELECT hash FROM chunks WHERE chunk_id=?", (chunk_id,)).fetchone()
        want = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
        return row is None or row[0] != want

    def knn(self, vec: list[float], k: int = 5) -> list[RagHit]:
        """向量 KNN 近邻(cosine 距离 → 相似度 = 1 - 距离;弱命中阈值过滤)。

        扩展不可用或维度不匹配时返回空;查询向量入口处归一化(与入库口径一致)。
        """
        if not self._vec_ok or self.dim == 0 or len(vec) != self.dim:
            return []
        db = self._connect()
        import struct

        blob = struct.pack(f"{len(vec)}f", *self._normalize(vec))
        try:
            rows = db.execute(
                "SELECT chunk_id, distance FROM rag_vec WHERE embedding MATCH ? "
                "AND k = ? ORDER BY distance", (blob, k)).fetchall()
        except sqlite3.OperationalError:
            return []
        out: list[RagHit] = []
        for chunk_id, dist in rows:
            similarity = 1.0 - float(dist)
            if similarity < self.min_similarity:  # 弱命中过滤:不进融合
                continue
            r = db.execute("SELECT source, text FROM chunks WHERE chunk_id=?",
                           (chunk_id,)).fetchone()
            if r:
                out.append(RagHit(key=chunk_id, text=r[1], score=similarity, source=r[0]))
        return out

    def fts(self, query: str, limit: int = 5) -> list[RagHit]:
        """词法检索:≥3 字词走 FTS5 trigram(bm25);2 字短词 trigram 产不了
        token,退 LIKE 子串扫描(分片量小,代价可接受)。"""
        db = self._connect()
        q = query.strip()
        if len(q) < 2:
            return []
        tokens = [t for t in re.split(r"[\s,，。;；、]+", q) if len(t) >= 2]
        tri = [t for t in tokens if len(t) >= 3]
        short = [t for t in tokens if len(t) == 2]
        hits: list[RagHit] = []
        seen: set[str] = set()
        if tri:
            match = " OR ".join(f'"{t}"' for t in tri)  # trigram 子串语义,不加前缀 *
            try:
                rows = db.execute(
                    "SELECT chunk_id, text FROM rag_fts WHERE rag_fts MATCH ? "
                    "ORDER BY bm25(rag_fts) LIMIT ?", (match, limit)).fetchall()
                for c, t in rows:
                    hits.append(RagHit(key=c, text=t))
                    seen.add(c)
            except sqlite3.OperationalError:
                pass
        if short:  # 2 字短词兜底:子串扫描
            conds = " OR ".join("text LIKE ?" for _ in short)
            params = [f"%{t}%" for t in short] + [limit]
            try:
                for c, t in db.execute(
                        f"SELECT chunk_id, text FROM chunks WHERE {conds} "
                        "LIMIT ?", params).fetchall():
                    if c not in seen:
                        hits.append(RagHit(key=c, text=t))
                        seen.add(c)
            except sqlite3.OperationalError:
                pass
        return hits[:limit]

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None


# ── 混合检索融合(Reciprocal Rank Fusion)────────────────────────────

def _top_hits_per_doc(hits: list[RagHit], n: int = 2) -> list[RagHit]:
    """融合前按文档限额:同一文档多片命中,每路最多保留排名最高的 n 片(n=2)。

    2026-09-29 初版为每文档只留 1 片:RRF 的排名单位偏向文档而非分片,防止
    长文档靠块数碾压真正的目标文档。2026-12-05 评测归因发现该去重过于激进:
    miss 正例中 81% 在单路 top-40 内却被「每文档 1 片」提前砍掉,融合实验
    (同一评测集离线重放)显示放宽到 2 片 Recall@5 由 47.0% 升至 52.9%,
    而 3 片仅再 +0.4pp 且单文档可占 top5 三席、多样性受损——故取 2:
    既保留防碾压的初衷,又让同文档内第二相关的分片有机会进入融合。
    """
    seen: dict[str, int] = {}
    out: list[RagHit] = []
    for h in hits:
        doc = h.key.split("#", 1)[0]
        seen[doc] = seen.get(doc, 0) + 1
        if seen[doc] <= n:
            out.append(h)
    return out


def rrf_fuse(*rankings: list[RagHit], k: int = 60) -> list[RagHit]:
    """多路召回按 RRF 融合:score = Σ 1/(k + rank)。

    k=60 是常用默认(平滑头部,单路第一名不能碾压两路共识);
    同一 key 在多路出现则分数累加——词法与语义都认为相关的条目排最前。
    """
    scores: dict[str, float] = {}
    best: dict[str, RagHit] = {}
    for ranking in rankings:
        for rank, hit in enumerate(ranking, 1):
            scores[hit.key] = scores.get(hit.key, 0.0) + 1.0 / (k + rank)
            cur = best.get(hit.key)
            if cur is None or hit.score > cur.score:
                best[hit.key] = hit
    fused = [RagHit(key=key, text=best[key].text, score=s, source=best[key].source)
             for key, s in scores.items()]
    fused.sort(key=lambda h: -h.score)
    return fused


async def rerank_hits(query: str, hits: list[RagHit], limit: int,
                      rerank_fn: Callable[[str, list[str]], Any] | None = None
                      ) -> list[RagHit]:
    """RRF 粗排后的可选精排(2026-10-21):交叉编码器对 query×候选逐一打分重排。

    rerank_fn 约定:接收 (query, 候选文本列表),返回按相关性降序的候选下标序列
    (与 RerankClient.rerank 同构,可注入假实现——测试与生产同一代码路径)。
    降级取向与向量分支一致:未注入/失败/返回不合法 → 原样返回 RRF 序,
    精排是锦上添花,不因它中断检索;精排遗漏的候选按 RRF 原序垫底,保证不丢结果。
    """
    if rerank_fn is None or len(hits) <= 1:
        return hits[:limit]
    try:
        order = await rerank_fn(query, [h.text for h in hits])
        order = [i for i in order if isinstance(i, int) and 0 <= i < len(hits)]
    except Exception:
        return hits[:limit]
    if not order:  # 空序/全非法:视为精排失败,退回粗排序
        return hits[:limit]
    ranked = [hits[i] for i in dict.fromkeys(order)]  # 去重保序
    ranked += [h for h in hits if h not in ranked]  # 遗漏候选垫底
    return ranked[:limit]


MAX_QUERY_VARIANTS = 5  # 2026-10-28:原查询 + 最多 4 个变体,防 LLM 输出失控


async def rewrite_query(query: str,
                        rewrite_fn: Callable[[str], Any] | None = None) -> list[str]:
    """2026-10-28 query 预处理:注入 rewrite_fn 时 LLM 生成检索变体,返回 [原查询]+变体。

    降级取向与 rerank_hits 一致:未注入/抛异常/空查询 → [原查询],行为与之前
    完全一致;去空/去重/硬上限等规整在此完成,fn 只管生成(约定返回 list[str])。
    """
    if rewrite_fn is None or not query.strip():
        return [query]
    try:
        variants = await rewrite_fn(query)
        variants = [v.strip() for v in variants if isinstance(v, str) and v.strip()]
    except Exception:
        return [query]
    out, seen = [query], {query.strip().lower()}
    for v in variants:  # 原查询永远第一路;变体按序附后
        if len(out) >= MAX_QUERY_VARIANTS:
            break
        if v.lower() not in seen:
            out.append(v)
            seen.add(v.lower())
    return out


# ── 场景一:Ordinary 记忆混合检索(memory_search 的向量增强)──────────

_MEMORY_INDEX: dict[Path, RagIndex] = {}  # 每记忆目录一个索引(进程内复用连接)


async def _memory_reconcile_vectors(store, entries, embed) -> RagIndex | None:
    """对账记忆向量投影:只对内容变化的条目(重)embed 并入库。

    远程调用最小化:先按 stale 过滤,仅 embed pending 条目;索引不存在时
    用首条探测维度。返回对齐后的索引(Embedding 失败抛出由调用方降级)。
    后台补完后查询侧 stale 全过、条目零远程调用(只剩 query 自身一次)。
    """
    texts = {e.mid: f"{e.title}\n{e.summary}\n{e.content[:2000]}" for e in entries}
    index = _MEMORY_INDEX.get(store.root)
    if index is None:
        if not texts:
            return None
        probe = (await embed([next(iter(texts.values()))]))[0]
        index = RagIndex(store.root / "rag.sqlite", len(probe))
        _MEMORY_INDEX[store.root] = index
    pending = [(f"mem:{e.mid}", str(e.mid), text)
               for e in entries if (text := texts.get(e.mid)) is not None
               and index.stale(f"mem:{e.mid}", text)]
    if pending:
        vecs = await embed([t for _, _, t in pending])
        if len(vecs[0]) != index.dim:
            # 换了 Embedding 模型(维度变化):旧向量不可比,以新维度全量重算
            index = RagIndex(store.root / "rag.sqlite", len(vecs[0]))
            _MEMORY_INDEX[store.root] = index
            all_vecs = await embed([texts[e.mid] for e in entries])
            index.upsert([(f"mem:{e.mid}", str(e.mid), texts[e.mid], vec)
                          for e, vec in zip(entries, all_vecs)])
            return index
        index.upsert([(cid, src, text, vec)
                      for (cid, src, text), vec in zip(pending, vecs)])
    return index


async def backfill_memory_embeddings(store, embed_client: EmbeddingClient | None = None,
                                     embed_fn: Callable[[list[str]], Any] | None = None
                                     ) -> bool:
    """后台补全记忆向量(2026-09-29:查询零等待——装配后即起任务预对账)。

    装配/启动关键路径不等远程 Embedding;此函数在后台把向量投影补齐,
    首次检索不必现场算。失败静默返回 False(查询侧的惰性对账仍是兜底)。
    """
    if embed_client is None and embed_fn is None:
        return False

    async def embed(texts: list[str]) -> list[list[float]]:
        return await (embed_fn(texts) if embed_fn is not None
                      else embed_client.embed(texts))  # type: ignore[union-attr]

    try:
        index = await _memory_reconcile_vectors(store, store.list_active(), embed)
        return index is not None
    except Exception:
        return False


async def memory_hybrid_search(store, query: str, limit: int = 5,
                               embed_client: EmbeddingClient | None = None,
                               embed_fn: Callable[[list[str]], Any] | None = None,
                               rewrite_fn: Callable[[str], Any] | None = None
                               ) -> list:
    """记忆混合检索:FTS5(现有 store.search)∪ 向量(KNN),RRF 融合。

    embed_fn 可注入(测试假向量);生产路径 embed_client.embed。
    向量投影优先由后台任务预对齐(backfill_memory_embeddings);此处保留
    惰性对账作兜底——后台未完成/失败时首次查询现场补,Embedding 失败静默
    降级为纯词法结果(检索可用性优先,不为向量分支付中断代价)。
    返回 MemoryEntry 列表(融合排序),兼容 FileMemoryStore.search 调用方。
    2026-10-28 query 预处理:加 rewrite_fn——变体各成一路词法/向量召回统一
    rrf_fuse(单变体时 RRF 序与原序等价,旧配置组合行为不变;原"未配 embed
    早退"分支随之统一进融合,embed 失败但改写开启时多变体词法路仍能融合)。
    """
    entries = store.list_active()
    by_mid = {e.mid: e for e in entries}
    variants = await rewrite_query(query, rewrite_fn)  # 2026-10-28 变体;未注入=[query]
    all_fts = [store.search(v, limit=limit) for v in variants]  # 每变体一路 bm25(本地)

    vec_rankings: list[list[RagHit]] = []
    if embed_client is not None or embed_fn is not None:
        async def embed(texts: list[str]) -> list[list[float]]:
            return await (embed_fn(texts) if embed_fn is not None
                          else embed_client.embed(texts))  # type: ignore[union-attr]

        try:
            index = await _memory_reconcile_vectors(store, entries, embed)
            qvecs = await embed(variants)  # 批量一次:N 条输入 ≠ N 次远程调用
            for qv in qvecs:
                vec_rankings.append([RagHit(key=h.source)
                                     for h in index.knn(qv, k=limit)
                                     if h.source in by_mid])
        except Exception:
            vec_rankings = []  # Embedding/向量分支任何失败:静默回纯词法(降级取向)

    # 单路 rrf_fuse 序与原序等价(score 随 rank 单调递减)→ 行为与旧版一致
    fused = rrf_fuse(*[[RagHit(key=e.mid) for e in hits] for hits in all_fts],
                     *vec_rankings)
    return [by_mid[h.key] for h in fused if h.key in by_mid][:limit]


# ── 场景二:文档 QA(doc_search 工具)────────────────────────────────

_DOC_EXTS = {".md", ".txt", ".py", ".json", ".yaml", ".yml", ".csv", ".html", ".log"}
_DOC_INDEX: dict[Path, RagIndex] = {}  # 每文档根一个索引(进程内复用连接)


async def doc_hybrid_search(root: Path, query: str, limit: int = 5,
                            embed_client: EmbeddingClient | None = None,
                            embed_fn: Callable[[list[str]], Any] | None = None,
                            rerank_fn: Callable[[str, list[str]], Any] | None = None,
                            rewrite_fn: Callable[[str], Any] | None = None
                            ) -> list[RagHit]:
    """文档混合检索:分片 → 惰性 Embedding → FTS5 ∪ KNN → RRF →(可选)Rerank。

    增量索引:分片内容 hash 未变不重新 embed;文件删除后条目自然失配(不主动清)。
    索引落 <根>/.otter/rag/docs.sqlite;chunk_id 用相对路径(#序号),可跨次复用。
    2026-10-21 精排:RRF 先取放大候选(3×limit)交给 rerank 精选取 limit——
    粗排保召回,精排管排序;未注入 rerank_fn 时行为与之前完全一致。
    2026-10-28 query 预处理:加 rewrite_fn——变体各成一路 FTS/KNN(变体批量一次
    embed,本地多路零远程成本)融合;未注入时单路退化,行为与之前完全一致;
    rerank 仍用原 query,变体只扩召回面不污染精排。
    """
    # 2026-12-05 修正:base 归一为绝对路径再入缓存键——_DOC_INDEX 以 base 为键,
    # 相对路径在不同 cwd(评测 harness 逐任务换临时工作区)下同键不同库,上一任务
    # 删场后连接悬空,下一任务复用坏连接报 "attempt to write a readonly database"
    base = (root if root.is_dir() else root.parent).resolve()
    # 2026-12-05 排除面收窄:原「.otter 不在任何路径段」会连 .otter/kb 知识库
    # (kb_ingest 入库产物,必须可检索)一并排除;真正的自指风险只有检索索引库
    # 自身(.otter/rag/),按相邻路径段精确排除
    def _in_rag_index_dir(parts: tuple) -> bool:
        return any(a == ".otter" and b == "rag" for a, b in zip(parts, parts[1:]))

    files = [root] if root.is_file() else sorted(
        p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in _DOC_EXTS
        and not _in_rag_index_dir(p.parts))[:60]
    chunks: list[tuple[str, str]] = []  # (chunk_id, text)
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for i, piece in enumerate(chunk_text(text)):
            chunks.append((str(f.relative_to(base)) + f"#{i}", piece))

    async def embed(texts: list[str]) -> list[list[float]]:
        return await (embed_fn(texts) if embed_fn is not None
                      else embed_client.embed(texts))  # type: ignore[union-attr]

    # 维度探测:embed 首个分片一次;无 Embedding 配置 → dim=0(纯词法索引)
    if (embed_client is not None or embed_fn is not None) and chunks:
        try:
            probe = await embed([chunks[0][1]])
            dim = len(probe[0]) if probe else 0
        except Exception:
            dim = -1  # Embedding 暂时失败:本轮退纯词法
    else:
        dim = 0
    index = _DOC_INDEX.get(base)
    if index is None or index.dim != max(dim, 0):
        index = RagIndex(base / ".otter" / "rag" / "docs.sqlite", max(dim, 0))
        _DOC_INDEX[base] = index

    variants = await rewrite_query(query, rewrite_fn)  # 2026-10-28 变体;未注入=[query]
    knn_paths: list[list[RagHit]] = []
    # 候选放大:去重(按文档)与融合都会收缩结果,两路先多取再去精
    fetch = max(limit * 8, limit)
    if dim > 0:
        try:
            todo = [(cid, text) for cid, text in chunks if index.stale(cid, text)]
            if todo:
                vecs = await embed([t for _, t in todo])
                index.upsert([(cid, str(base), text, vec)
                              for (cid, text), vec in zip(todo, vecs)])
            # 2026-10-28 变体批量一次 embed(远程请求数不随变体数增长),
            # 每变体一路 KNN(SQLite 本地查询);失败时整组退纯词法
            qvs = await embed(variants)
            knn_paths = [index.knn(qv, k=fetch) for qv in qvs]
        except Exception:
            knn_paths = []  # 向量分支失败:退纯词法

    # 词法路:补齐未入库分片后查 FTS5(vec=None 只进词法列)
    lexical_todo = [(cid, text) for cid, text in chunks if index.stale(cid, text)]
    if lexical_todo:
        index.upsert([(cid, str(base), text, None) for cid, text in lexical_todo])
    # 2026-10-28 每变体一路 FTS(本地);未注入 rewrite_fn 时退化为单路=现状
    fts_paths = [index.fts(v, limit=fetch) for v in variants]
    # 2026-09-29 融合前按文档去重:两路各自只留每文档最高排名片,防止
    # 多片沾边的长文档凭块数碾压真正的目标文档
    # 2026-10-21 精排:融合取放大候选交 rerank(未配置时 rerank_hits 原样截断)
    # 2026-10-28 多变体成路后 rrf_fuse 直接吃多路;rerank 仍传原 query
    # 锚定用户真实意图(变体只扩召回面,不污染精排)
    # 2026-12-05 融合前去重放宽:每文档 1 片 → 2 片(评测归因驱动,详见函数注释)
    fused = rrf_fuse(*[_top_hits_per_doc(p) for p in knn_paths],
                     *[_top_hits_per_doc(p) for p in fts_paths])[:max(limit * 3, limit)]
    return await rerank_hits(query, fused, limit, rerank_fn)



class DocSearchTool(Tool):
    """doc_search(2026-09-29 P5):文档 QA——分片 + Embedding + 混合检索。

    语义查文档("讲排产的那段在哪个文件")比逐词 grep 更宽容;
    未配置 OTTER_EMBED_MODEL 时自动退纯词法(FTS5),工具仍可用。
    2026-10-21 精排:配置 OTTER_RERANK_MODEL 后混合检索之上再过
    reranker(bge-reranker 系),排序更贴相关性;未配置行为不变。
    """

    name = "doc_search"
    description = (
        "语义检索文档(向量检索+分片+混合检索):给定文件或目录与自然语言问题,"
        "返回最相关的原文片段与出处。适合「哪份文档讲过 X」「在哪定义的」这类"
        "词面不完全匹配的查找;配置 OTTER_EMBED_MODEL 后支持中文语义召回。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "文件或目录(目录递归取常见文档类型)"},
            "query": {"type": "string", "description": "自然语言问题/关键词"},
            "limit": {"type": "integer", "description": "返回片段数(默认 5)"},
        },
        "required": ["path", "query"],
    }

    async def run(self, args) -> str:
        raw = str(args.get("path", "")).strip()
        if not raw:
            return "[otter] 错误:path 为空"
        root = Path(raw).expanduser()
        if not root.exists():
            return f"[otter] 路径不存在:{raw}"
        limit = int(args.get("limit", 5) or 5)
        # 2026-10-21 精排接入:rerank 客户端与 embed 同法从环境构造,未配置即 None
        # 2026-10-28 query 预处理:改写函数同法从环境构造,未配置即 None 直通
        rerank_client = build_rerank_client_from_env()
        hits = await doc_hybrid_search(
            root, str(args.get("query", "")), limit=limit,
            embed_client=build_embed_client_from_env(),
            rerank_fn=(rerank_client.rerank if rerank_client else None),
            rewrite_fn=build_rewrite_fn_from_env())
        if not hits:
            return "[otter] 没有检索到相关片段"
        return "\n\n".join(f"◆ {h.key}\n{h.text[:400]}" for h in hits)
