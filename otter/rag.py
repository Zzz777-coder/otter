"""RAG 向量检索(2026-09-29 P5; 2026-12-25 生产级重构):
结构感知分片 + 指令型 Embedding + sqlite-vec 向量列 + 真混合检索 + 索引生命周期同步。

四层结构:
- chunk_text / chunk_document:中文友好与结构感知分片(Markdown 标题链注入、
  CSV/TSV 每片保留表头、同节跨块滑动重叠、补全中文标点断句);
- RagIndex:单 SQLite 承载向量列(sqlite-vec vec0 cosine)与词法列(FTS5 trigram);
  meta 同时记录 dim + embed_model(换同维模型自动重建防混表)、stale 双检向量存在性
  (修降级半入库盲区)、prune 同步清理删除文件的僵尸分片;sqlite-vec 加载失败自动降级纯词法;
- _extract_lexical_terms + fts:零依赖中文去虚词 2/3-gram + 英文/编号整词拆词 + FTS5 引号转义,
  解决中文自然语言长问句在 trigram 精确短语模式下几乎失明的问题;
- rrf_fuse:支持加权 RRF(原查询优先于改写变体,向量/词法互补融合),可选 Rerank 与 Query Rewrite。

Embedding 接入:任意 OpenAI 兼容 /embeddings 端点(OTTER_EMBED_BASE_URL +
OTTER_EMBED_MODEL,如 Ollama bge-m3 / qwen3-embedding / Qwen text-embedding-v3);
拆分 embed_documents / embed_queries 支持指令型检索模型;未配置时向量分支静默关闭(纯词法)。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from otter.tools.base import Tool

logger = logging.getLogger("otter.rag")

# sqlite-vec 可选:加载失败只丢向量分支,词法检索不受影响
try:
    import sqlite_vec as _sqlite_vec  # 2026-09-29 P5:向量列扩展(可降级依赖)

    _VEC_OK = True
except ImportError:  # pragma: no cover - 环境相关
    _sqlite_vec = None
    _VEC_OK = False


# ── 分片(Embedding 前置:基础分片 + 结构感知文档分片)──────────────────

# 2026-12-25 修:补全中文问号/叹号/分号(原正则写重英文分号导致中文长段断句失效)
_SENT_SPLIT = re.compile(r"(?<=[。！？!?；;\n])")
_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_TABLE_SUFFIXES = {".csv", ".tsv"}

# 2026-12-25 放宽工具返回片段截断上限(结构化分片带标题/表头前缀,400 字会腰斩正文)
SNIPPET_MAX_CHARS = 800

# 2026-12-25 索引版本标记:分片格式或索引结构演进时递增,触发旧索引平滑重建
_INDEX_SCHEMA_VER = "2"

# 2026-12-25 扫描忽略目录(用精确防爆黑名单替代原 [:60] 静默硬截断)
_IGNORED_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__",
    ".venv", "venv", "dist", "build", ".pytest_cache", ".mypy_cache",
}
DEFAULT_MAX_SCAN_FILES = 500


def chunk_text(text: str, size: int = 400, overlap: int = 60) -> list[str]:
    """通用文本分片:段落聚合到 ~size 字;超长段按句子切;句子仍超长按定宽回退。

    保留原签名与段落级无重复语义,兼容已有调用方与测试;文档检索统一走结构感知 chunk_document。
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
                step = max(1, size - overlap)
                sent = sent[step:]
            if len(buf) + len(sent) + 1 <= size:
                buf = f"{buf}{sent}".strip()
            else:
                if buf:
                    chunks.append(buf)
                buf = sent
    if buf:
        chunks.append(buf)
    return chunks


def _split_with_overlap(body: str, size: int, overlap: int) -> list[str]:
    """2026-12-25 新增:带真实滑动重叠的段内切分(块间保留末尾 ~overlap 字防止跨块语义断裂)。"""
    body = (body or "").strip()
    if not body:
        return []
    if len(body) <= size:
        return [body]

    # 先按双换行拆段,单段超长再按中文/英文句号拆句
    units: list[str] = []
    for para in re.split(r"\n{2,}", body):
        para = para.strip()
        if not para:
            continue
        if len(para) <= size:
            units.append(para)
        else:
            for sent in _SENT_SPLIT.split(para):
                sent = sent.strip()
                if not sent:
                    continue
                while len(sent) > size:
                    units.append(sent[:size])
                    sent = sent[max(1, size - overlap):]
                if sent:
                    units.append(sent)

    chunks: list[str] = []
    buf = ""
    for u in units:
        sep = "\n" if buf else ""
        if len(buf) + len(sep) + len(u) <= size:
            buf = f"{buf}{sep}{u}"
        else:
            if buf:
                chunks.append(buf)
                # 真正生效的块间重叠:取上一块末尾 overlap 字作为下一块上下文衔接
                tail = buf[-overlap:].strip() if overlap > 0 and len(buf) > overlap else ""
                buf = f"{tail}\n{u}".strip() if tail and len(tail) + len(u) + 1 <= size else u
            else:
                buf = u
    if buf:
        chunks.append(buf)
    return chunks


def _chunk_table_document(text: str, rel_path: str, size: int) -> list[str]:
    """2026-12-25 新增:CSV/TSV 表格感知分片——每片自动保留首行表头与文件名,防长表格后半段丢列名。"""
    lines = [ln.rstrip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return []
    header = lines[0]
    prefix = f"[表格:{rel_path}]\n{header}\n"
    if len(lines) == 1:
        return [prefix.strip()]
    max_body = max(120, size - len(prefix))
    chunks: list[str] = []
    buf_lines: list[str] = []
    buf_len = 0
    for ln in lines[1:]:
        add_len = len(ln) + 1
        if buf_lines and buf_len + add_len > max_body:
            chunks.append(prefix + "\n".join(buf_lines))
            buf_lines = [ln]
            buf_len = len(ln)
        else:
            buf_lines.append(ln)
            buf_len += add_len
    if buf_lines:
        chunks.append(prefix + "\n".join(buf_lines))
    return chunks


def _chunk_markdown_document(text: str, rel_path: str, size: int, overlap: int) -> list[str]:
    """2026-12-25 新增:Markdown 标题链感知分片——按标题边界切分并在每片头注入文档与章节路径。"""
    lines = (text or "").splitlines()
    # 维护各级标题栈 [(level, title)]
    heading_stack: list[tuple[int, str]] = []
    sections: list[tuple[str, str]] = []  # (heading_chain, body)
    cur_lines: list[str] = []

    def _flush() -> None:
        body = "\n".join(cur_lines).strip()
        if body:
            chain = " > ".join(h for _, h in heading_stack)
            sections.append((chain, body))

    for ln in lines:
        m = _MD_HEADING_RE.match(ln.strip())
        if m:
            _flush()
            cur_lines = []
            lvl = len(m.group(1))
            title = m.group(2).strip()
            # 弹出同级或更深级旧标题,保持准确父子层级链
            heading_stack = [(l, t) for l, t in heading_stack if l < lvl]
            heading_stack.append((lvl, title))
        else:
            cur_lines.append(ln)
    _flush()

    if not sections:
        return []

    out: list[str] = []
    for chain, body in sections:
        prefix = f"[文档:{rel_path} | 章节:{chain}]\n" if chain else f"[文档:{rel_path}]\n"
        budget = max(160, size - len(prefix))
        for piece in _split_with_overlap(body, size=budget, overlap=overlap):
            out.append(prefix + piece)
    return out


def chunk_document(text: str, rel_path: str, size: int = 440, overlap: int = 60) -> list[str]:
    """2026-12-25 新增:按文件扩展名路由的结构感知文档分片入口。

    - .csv/.tsv:逐片注入表头;
    - .md:按标题层级切分并注入文档名+章节链,防止深层小节丢失项目/主题主语;
    - .txt 独立段落集合(如多条独立问答文本):保持段落边界避免跨主题稀释;
    - 代码/YAML/JSON/其他:带文件路径头 + 真实滑动 overlap。
    """
    text = (text or "").strip()
    if not text:
        return []
    suffix = Path(rel_path).suffix.lower()
    if suffix in _TABLE_SUFFIXES:
        return _chunk_table_document(text, rel_path, size=size)
    if suffix == ".md":
        # 仅当 Markdown 含标题时走章节分片,无标题的短 md 走带路径头的轻量切分
        if any(_MD_HEADING_RE.match(ln.strip()) for ln in text.splitlines()):
            return _chunk_markdown_document(text, rel_path, size=size, overlap=overlap)
        prefix = f"[文档:{rel_path}]\n"
        return [prefix + p for p in _split_with_overlap(text, size=max(160, size - len(prefix)), overlap=overlap)]
    if suffix == ".txt":
        # 2026-12-25:纯 .txt 多段落文件(常见于公开检索语料与纯文本日志)保持独立段落不强拼跨主题块
        paras = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
        if len(paras) >= 4:
            out: list[str] = []
            for p in paras:
                if len(p) <= size:
                    out.append(p)
                else:
                    out.extend(_split_with_overlap(p, size=size, overlap=overlap))
            return out
        return _split_with_overlap(text, size=size, overlap=overlap)
    # 代码 / YAML / JSON / HTML / log:保留文件路径上下文头 + 滑动重叠
    prefix = f"[文件:{rel_path}]\n"
    return [prefix + p for p in _split_with_overlap(text, size=max(160, size - len(prefix)), overlap=overlap)]


# ── Embedding 客户端(OpenAI 兼容 /embeddings,支持指令型模型与退避重试)────

# 2026-12-25:主流指令型 Embedding 模型的默认检索指令(仅作用于 query 侧,doc 侧保持原文)
_DEFAULT_QUERY_INSTRUCTIONS: tuple[tuple[str, str], ...] = (
    ("qwen3-embedding", "Instruct: Given a user search query, retrieve relevant passages that answer the query\nQuery: "),
    ("bge-large-zh", "为这个句子生成表示以用于检索相关文章："),
    ("bge-base-zh", "为这个句子生成表示以用于检索相关文章："),
)


def _infer_query_instruction(model: str, explicit: str | None = None) -> str:
    """推断模型查询指令前缀:显式配置优先,其次按已知指令型模型族匹配,其余返回空串。"""
    if explicit is not None:
        return explicit
    ml = (model or "").lower()
    for prefix, inst in _DEFAULT_QUERY_INSTRUCTIONS:
        if prefix in ml:
            return inst
    return ""


class EmbeddingClient:
    """OpenAI 兼容 embeddings 端点封装(2026-12-25 升级:分批、瞬断重试、区分 query/doc 指令)。"""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        query_instruction: str | None = None,
        max_retries: int = 2,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._key = api_key
        self.model = model
        self.query_instruction = _infer_query_instruction(model, query_instruction)
        self._max_retries = max_retries

    async def embed(self, texts: list[str], batch: int = 32) -> list[list[float]]:
        """基础批量向量化(用于文档入库或自定义文本,不附加查询指令)。"""
        if not texts:
            return []
        from openai import AsyncOpenAI

        client = AsyncOpenAI(base_url=self._base, api_key=self._key, timeout=120)
        try:
            out: list[list[float]] = []
            for i in range(0, len(texts), batch):
                chunk_batch = texts[i:i + batch]
                # 2026-12-25 补:批级指数退避重试,避免本地/云端偶发抖动导致整批静默降级
                last_exc: Exception | None = None
                for attempt in range(self._max_retries + 1):
                    try:
                        resp = await client.embeddings.create(model=self.model, input=chunk_batch)
                        out.extend(d.embedding for d in sorted(resp.data, key=lambda d: d.index))
                        last_exc = None
                        break
                    except Exception as exc:
                        last_exc = exc
                        if attempt < self._max_retries:
                            await asyncio.sleep(min(1.5 * (2 ** attempt), 6.0))
                if last_exc is not None:
                    raise last_exc
            return out
        finally:
            await client.close()

    async def embed_documents(self, texts: list[str], batch: int = 32) -> list[list[float]]:
        """文档侧向量化(显式语义入口,不加查询指令前缀)。"""
        return await self.embed(texts, batch=batch)

    async def embed_queries(self, queries: list[str], batch: int = 32) -> list[list[float]]:
        """查询侧批量向量化(若模型为指令型如 qwen3-embedding,自动拼接 query_instruction)。"""
        if not queries:
            return []
        if self.query_instruction:
            inputs = [f"{self.query_instruction}{q}" for q in queries]
        else:
            inputs = queries
        return await self.embed(inputs, batch=batch)

    async def embed_query(self, query: str) -> list[float]:
        """单条查询向量化便捷入口。"""
        return (await self.embed_queries([query]))[0]


def build_embed_client_from_env() -> EmbeddingClient | None:
    """按环境配置构造 Embedding 客户端;未配置模型名 → None(向量分支关闭)。"""
    model = os.environ.get("OTTER_EMBED_MODEL", "")
    if not model:
        return None
    base = os.environ.get("OTTER_EMBED_BASE_URL") or os.environ.get("OTTER_BASE_URL", "")
    key = (os.environ.get("OTTER_EMBED_API_KEY")
           or os.environ.get("OTTER_API_KEY", ""))
    if not (base and key):
        return None
    explicit_inst = os.environ.get("OTTER_EMBED_QUERY_INSTRUCTION")
    return EmbeddingClient(base, key, model, query_instruction=explicit_inst)


# ── Rerank 客户端(2026-10-21 精排层:OpenAI 兼容生态 /rerank 端点)────

class RerankClient:
    """/rerank 端点最小封装(Jina/Cohere/硅基流动 bge-reranker 系通用)。"""

    def __init__(self, base_url: str, api_key: str, model: str) -> None:
        self._base = base_url.rstrip("/")
        self._key = api_key
        self.model = model

    async def rerank(self, query: str, documents: list[str],
                     top_n: int | None = None) -> list[int]:
        """返回按相关性降序的 documents 下标序列。"""
        if not documents:
            return []
        import httpx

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
    """按环境配置构造 Rerank 客户端;未配置模型名 → None(精排关闭)。"""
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
    """构造 LLM 查询改写函数;未配置模型名 → None(直通)。"""
    model = os.environ.get("OTTER_QUERY_REWRITE_MODEL", "")
    if not model:
        return None
    base = (os.environ.get("OTTER_QUERY_REWRITE_BASE_URL")
            or os.environ.get("OTTER_BASE_URL", ""))
    key = (os.environ.get("OTTER_QUERY_REWRITE_API_KEY")
           or os.environ.get("OTTER_API_KEY", ""))
    if not (base and key):
        return None
    from otter.models import build_adapter
    from otter.models.types import Message
    from otter.prompts import REWRITE_PROMPT

    adapter = build_adapter(base, key, model)

    async def rewrite(query: str) -> list[str]:
        resp = await adapter.complete_stream(
            [Message(role="user",
                     content=REWRITE_PROMPT + f"\n\n[查询]{query[:1000]}")],
            tools=None)
        text = (resp.content or "").strip().removeprefix("```json") \
            .removeprefix("```").removesuffix("```").strip()
        data = json.loads(text)
        if isinstance(data, dict):
            data = data.get("variants", [])
        return [v for v in data if isinstance(v, str)]

    rewrite._model, rewrite._base, rewrite._key = model, base, key
    return rewrite


# ── 零依赖中文/中英词法切词器(2026-12-25 救活 FTS5 词法路)──────────────

# 常见中文疑问词/口语虚词分隔模式:在不引入重型分词库的前提下,把整句问法拆成干净的实词片段
_ZH_STOP_SPLIT = re.compile(
    r"(?:请问|想知道|能不能|可不可以|为什么|怎么办|怎么样|怎么|什么|多少|哪些|哪个|哪位|哪家|哪天|几点|几分|"
    r"分别是|分别|目前|现在|以后|平时|如果|要是|但是|可是|还是|或者|以及|并且|因为|所以|关于|属于|"
    r"就是|不是|没有|已经|一般|一直|经常|最近|今年|去年|明年|这个|那个|这些|那些|我的|你的|他的|她的|我们|家里|"
    r"的|了|吗|呢|吧|啊|呀|哦|在|是|有|和|与|给|把|被|向|从|到|对|里|中|上|下)"
)
_EN_CODE_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:-]{1,}")
_ZH_SPAN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


def _extract_lexical_terms(query: str) -> tuple[list[str], list[str]]:
    """2026-12-25 新增:把自然语言查询拆分为 (trigram_terms, short2_terms)。

    解决旧版按空白/逗号切词后,中文无空格长问句变成 30+ 字整句精确短语匹配导致 FTS5 失明(3.1%)的问题:
    1. 保留完整英文/数字/错误码/IP/路径标识(如 ERR_4092, 192.168.50.10, backoff_base_ms),
       并补充下划线/连字符子词;
    2. 中文连续串按常见虚词/疑问词切开,短实词(2-5字)整词保留,较长实词补 3-gram(走 FTS5 BM25)
       与 2-gram(走短词多命中打分),零外部依赖且高召回。
    """
    q = (query or "").strip()
    if len(q) < 2:
        return [], []

    tri: list[str] = []
    short2: list[str] = []
    seen_tri: set[str] = set()
    seen_short: set[str] = set()

    def _add_tri(t: str) -> None:
        tl = t.strip()
        if len(tl) >= 3 and tl.lower() not in seen_tri:
            seen_tri.add(tl.lower())
            tri.append(tl)

    def _add_short(t: str) -> None:
        tl = t.strip()
        if len(tl) == 2 and tl.lower() not in seen_short:
            seen_short.add(tl.lower())
            short2.append(tl)

    # 1. 英文/编号/IP/路径/标识符(精确编号是词法路相对纯向量的核心优势)
    for tok in _EN_CODE_TOKEN_RE.findall(q):
        tok = tok.strip(".:/-")
        if len(tok) >= 3:
            _add_tri(tok)
            # 对带下划线/连字符/斜杠的复合标识符同时拆出子词(如 backoff_base_ms -> backoff, base)
            for sub in re.split(r"[_/\-.:]+", tok):
                if len(sub) >= 3 and sub.lower() != tok.lower():
                    _add_tri(sub)
        elif len(tok) == 2:
            _add_short(tok)

    # 2. 中文自然语言串:按标点+常见虚词拆分出实词片段,再补充 3-gram/2-gram 覆盖复合词
    for span in _ZH_SPAN_RE.findall(q):
        for piece in _ZH_STOP_SPLIT.split(span):
            piece = piece.strip()
            if len(piece) == 2:
                _add_short(piece)
            elif len(piece) == 3:
                _add_tri(piece)
                _add_short(piece[:2])
                _add_short(piece[1:])
            elif len(piece) >= 4:
                # 4 字以上中文块既保 3-gram 走 FTS5 BM25,也保相邻 2-gram 兜底双字词(如"尿酸""泳帽""软管")
                if len(piece) <= 6:
                    _add_tri(piece)
                for i in range(len(piece) - 2):
                    _add_tri(piece[i:i + 3])
                for i in range(0, len(piece) - 1):
                    _add_short(piece[i:i + 2])

    # 控制词项上限,防止极长查询拖慢 SQLite 查询
    return tri[:32], short2[:24]


def _escape_fts5_phrase(term: str) -> str:
    """2026-12-25 修:转义 FTS5 短语中的双引号,避免含引号查询触发 OperationalError 被吞。"""
    return '"' + term.replace('"', '""') + '"'


# ── 向量索引(sqlite-vec + FTS5)────────────────────────────────────────

@dataclass
class RagHit:
    """一路检索的命中:键(条目/分片 id)与文本,供融合与展示。"""

    key: str
    text: str = ""
    score: float = 0.0
    source: str = ""


class RagIndex:
    """持久化混合索引:向量列(sqlite-vec vec0 虚拟表)+ 词法列(FTS5)。

    2026-12-25 工程加固:
    - meta 同时记录 dim + embed_model + schema_ver(换同维度模型自动重建防混表);
    - stale(require_vec=True) 双检 chunks.hash 与 rag_vec 向量存在性(修降级半入库盲区);
    - prune(valid_ids) 同步清理已删除/改短文件残留的僵尸分片;
    - peek_meta() 允许调用方直接读取已持久化维度与模型,避免每次查询发多余远程 probe。
    """

    MIN_VECTOR_SIMILARITY = 0.12

    def __init__(
        self,
        db_path: Path,
        dim: int,
        min_similarity: float = MIN_VECTOR_SIMILARITY,
        model: str = "",
    ) -> None:
        self.db_path = db_path
        self.dim = dim
        self.model = model
        self.min_similarity = min_similarity
        self._db: sqlite3.Connection | None = None
        self._vec_ok = _VEC_OK

    @staticmethod
    def peek_meta(db_path: Path) -> dict[str, str]:
        """2026-12-25 新增:轻量读取既有索引库的 meta(不触发建表/重建),供查询路径跳过重复 probe。"""
        if not db_path.exists():
            return {}
        try:
            db = sqlite3.connect(db_path)
            try:
                has_meta = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
                ).fetchone()
                if not has_meta:
                    return {}
                return dict(db.execute("SELECT k, v FROM meta").fetchall())
            finally:
                db.close()
        except sqlite3.Error:
            return {}

    def _connect(self) -> sqlite3.Connection:
        if self._db is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.db_path)
            try:
                if _VEC_OK:
                    db.enable_load_extension(True)
                    _sqlite_vec.load(db)
                    db.enable_load_extension(False)
            except sqlite3.Error:
                self._vec_ok = False
            self._db = db
            self._ensure_schema(db)
        return self._db

    def _ensure_schema(self, db: sqlite3.Connection) -> None:
        meta = dict(db.execute("SELECT k, v FROM meta").fetchall()) \
            if self._has_table(db, "meta") else {}
        old_dim = int(meta["dim"]) if "dim" in meta else None
        old_metric = meta.get("vec_metric")
        old_model = meta.get("embed_model", "")
        old_ver = meta.get("schema_ver", "")

        # 2026-12-25 完善重建条件:维度变化 / 旧无 metric 标记 / 同维度切换不同模型 / schema 版本升级
        rebuild = False
        if old_dim is not None and old_dim != self.dim:
            rebuild = True
        if old_dim is not None and old_metric is None:
            rebuild = True
        if old_dim is not None and old_ver != _INDEX_SCHEMA_VER:
            rebuild = True
        if self.dim > 0 and self.model and old_model and old_model != self.model:
            rebuild = True

        if rebuild:
            for t in ("rag_vec", "rag_fts", "chunks", "meta"):
                try:
                    db.execute(f"DROP TABLE IF EXISTS {t}")
                except sqlite3.Error:
                    pass

        db.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS chunks("
                   "chunk_id TEXT PRIMARY KEY, source TEXT, text TEXT, hash TEXT)")
        if self._vec_ok and self.dim > 0:
            db.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS rag_vec USING vec0("
                       f"chunk_id TEXT PRIMARY KEY, embedding float[{self.dim}] "
                       f"distance_metric=cosine)")
        db.execute("INSERT OR REPLACE INTO meta VALUES('vec_metric', 'cosine')")
        db.execute("INSERT OR REPLACE INTO meta VALUES('schema_ver', ?)", (_INDEX_SCHEMA_VER,))
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS rag_fts USING fts5"
                   "(chunk_id UNINDEXED, text, tokenize='trigram')")
        db.execute("INSERT OR REPLACE INTO meta VALUES('dim', ?)", (str(self.dim),))
        if self.model:
            db.execute("INSERT OR REPLACE INTO meta VALUES('embed_model', ?)", (self.model,))
        db.commit()

    @staticmethod
    def _has_table(db: sqlite3.Connection, name: str) -> bool:
        return bool(db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())

    @staticmethod
    def _normalize(vector: list[float]) -> list[float]:
        """L2 归一化(余弦体系下点积即相似度,与 cosine 距离度量配套)。"""
        norm = math.sqrt(sum(v * v for v in vector))
        return [v / norm for v in vector] if norm > 0 else list(vector)

    def upsert(self, items: list[tuple[str, str, str, list[float] | None]]) -> None:
        """写入/更新分片:(chunk_id, source, text, embedding)。"""
        db = self._connect()
        for chunk_id, source, text, vec in items:
            h = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
            db.execute("INSERT OR REPLACE INTO chunks VALUES(?,?,?,?)",
                       (chunk_id, source, text, h))
            db.execute("DELETE FROM rag_fts WHERE chunk_id=?", (chunk_id,))
            db.execute("INSERT INTO rag_fts(chunk_id, text) VALUES(?,?)", (chunk_id, text))
            if self._vec_ok and vec is not None and self.dim > 0 and len(vec) == self.dim:
                blob = struct.pack(f"{len(vec)}f", *self._normalize(vec))
                db.execute("INSERT OR REPLACE INTO rag_vec(chunk_id, embedding) VALUES(?,?)",
                           (chunk_id, blob))
        db.commit()

    def stale(self, chunk_id: str, text: str, require_vec: bool = False) -> bool:
        """该分片是否需要重建(不存在 / 内容 hash 变化 / 要求向量但 rag_vec 缺失)。

        2026-12-25 修半入库盲区:此前仅查 chunks.hash,一旦某轮降级纯词法写入了 chunks(vec=None),
        恢复 Embedding 后 stale 返回 False 导致向量永远不补写;加 require_vec 双检根治。
        """
        db = self._connect()
        row = db.execute("SELECT hash FROM chunks WHERE chunk_id=?", (chunk_id,)).fetchone()
        want = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
        if row is None or row[0] != want:
            return True
        if require_vec and self._vec_ok and self.dim > 0:
            try:
                vrow = db.execute(
                    "SELECT 1 FROM rag_vec WHERE chunk_id=?", (chunk_id,)
                ).fetchone()
                if vrow is None:
                    return True
            except sqlite3.Error:
                return True
        return False

    def prune(self, valid_ids: set[str]) -> int:
        """2026-12-25 新增:清理磁盘已删除或改短后残留的僵尸分片(同步清理 chunks/rag_fts/rag_vec)。"""
        db = self._connect()
        existing = {r[0] for r in db.execute("SELECT chunk_id FROM chunks").fetchall()}
        dead = existing - valid_ids
        if not dead:
            return 0
        for cid in dead:
            db.execute("DELETE FROM chunks WHERE chunk_id=?", (cid,))
            db.execute("DELETE FROM rag_fts WHERE chunk_id=?", (cid,))
            if self._vec_ok and self.dim > 0:
                try:
                    db.execute("DELETE FROM rag_vec WHERE chunk_id=?", (cid,))
                except sqlite3.Error:
                    pass
        db.commit()
        return len(dead)

    def knn(self, vec: list[float], k: int = 5) -> list[RagHit]:
        """向量 KNN 近邻(cosine 距离 → 相似度 = 1 - 距离;弱命中阈值过滤)。"""
        if not self._vec_ok or self.dim == 0 or len(vec) != self.dim:
            return []
        db = self._connect()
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
            if similarity < self.min_similarity:
                continue
            r = db.execute("SELECT source, text FROM chunks WHERE chunk_id=?",
                           (chunk_id,)).fetchone()
            if r:
                out.append(RagHit(key=chunk_id, text=r[1], score=similarity, source=r[0]))
        return out

    def fts(self, query: str, limit: int = 5) -> list[RagHit]:
        """2026-12-25 重构词法检索:零依赖中文 2/3-gram + 英文/编号整词 + 引号转义 + BM25/命中数排序。"""
        db = self._connect()
        q = (query or "").strip()
        if len(q) < 2:
            return []

        tri, short = _extract_lexical_terms(q)
        hits: list[RagHit] = []
        seen: set[str] = set()

        if tri:
            match = " OR ".join(_escape_fts5_phrase(t) for t in tri)
            try:
                rows = db.execute(
                    "SELECT chunk_id, text, bm25(rag_fts) FROM rag_fts WHERE rag_fts MATCH ? "
                    "ORDER BY bm25(rag_fts) LIMIT ?", (match, limit)).fetchall()
                for c, t, bm in rows:
                    hits.append(RagHit(key=c, text=t, score=-float(bm)))
                    seen.add(c)
            except sqlite3.OperationalError as exc:
                logger.warning("FTS5 trigram 查询降级: %s", exc)

        # 2 字中文/英文短词补充(按命中短词数降序,不再按表扫描随机取前 N 条)
        if short and len(hits) < limit:
            conds = " OR ".join("text LIKE ?" for _ in short)
            params = [f"%{t}%" for t in short]
            try:
                cand_rows = db.execute(
                    f"SELECT chunk_id, text FROM chunks WHERE {conds}", params
                ).fetchall()
                scored: list[tuple[int, str, str]] = []
                short_l = [s.lower() for s in short]
                for c, t in cand_rows:
                    if c in seen:
                        continue
                    tl = t.lower()
                    cnt = sum(1 for s in short_l if s in tl)
                    if cnt > 0:
                        scored.append((cnt, c, t))
                scored.sort(key=lambda x: (-x[0], x[1]))
                for cnt, c, t in scored[: max(0, limit - len(hits))]:
                    hits.append(RagHit(key=c, text=t, score=float(cnt)))
                    seen.add(c)
            except sqlite3.OperationalError as exc:
                logger.warning("短词子串检索降级: %s", exc)
        return hits[:limit]

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None


# ── 混合检索融合(加权 Reciprocal Rank Fusion + 精排 + 改写)────────────

def _top_hits_per_doc(hits: list[RagHit], n: int = 2) -> list[RagHit]:
    """融合前按文档限额:同一文档多片命中,每路最多保留排名最高的 n 片(n=2)。"""
    seen: dict[str, int] = {}
    out: list[RagHit] = []
    for h in hits:
        doc = h.key.split("#", 1)[0]
        seen[doc] = seen.get(doc, 0) + 1
        if seen[doc] <= n:
            out.append(h)
    return out


def rrf_fuse(
    *rankings: list[RagHit],
    k: int = 60,
    weights: list[float] | None = None,
) -> list[RagHit]:
    """多路召回按(可选加权)RRF 融合:score = Σ w_i / (k + rank)。

    2026-12-25 扩展 weights 参数(缺省全 1.0 完全向后兼容):允许原查询权重高于改写变体,
    或微调向量/词法融合占比,避免弱路或漂移变体稀释核心信号。
    """
    if weights is not None and len(weights) != len(rankings):
        raise ValueError("weights 长度必须与 rankings 数量一致")
    w_list = weights if weights is not None else [1.0] * len(rankings)

    scores: dict[str, float] = {}
    best: dict[str, RagHit] = {}
    for ranking, w in zip(rankings, w_list):
        if w <= 0:
            continue
        for rank, hit in enumerate(ranking, 1):
            scores[hit.key] = scores.get(hit.key, 0.0) + w / (k + rank)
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
    """RRF 粗排后的可选精排:交叉编码器打分重排,失败降级保持 RRF 序并记录告警。"""
    if rerank_fn is None or len(hits) <= 1:
        return hits[:limit]
    try:
        order = await rerank_fn(query, [h.text for h in hits])
        order = [i for i in order if isinstance(i, int) and 0 <= i < len(hits)]
    except Exception as exc:
        logger.warning("Rerank 精排失败,降级返回 RRF 序: %s", exc)
        return hits[:limit]
    if not order:
        return hits[:limit]
    ranked = [hits[i] for i in dict.fromkeys(order)]
    ranked += [h for h in hits if h not in ranked]
    return ranked[:limit]


MAX_QUERY_VARIANTS = 5


async def rewrite_query(query: str,
                        rewrite_fn: Callable[[str], Any] | None = None) -> list[str]:
    """query 预处理:注入 rewrite_fn 时生成检索变体,返回 [原查询]+变体;失败降级直通。"""
    if rewrite_fn is None or not query.strip():
        return [query]
    try:
        variants = await rewrite_fn(query)
        variants = [v.strip() for v in variants if isinstance(v, str) and v.strip()]
    except Exception as exc:
        logger.warning("Query rewrite 失败,降级使用原查询: %s", exc)
        return [query]
    out, seen = [query], {query.strip().lower()}
    for v in variants:
        if len(out) >= MAX_QUERY_VARIANTS:
            break
        if v.lower() not in seen:
            out.append(v)
            seen.add(v.lower())
    return out


# ── 场景一:Ordinary 记忆混合检索(memory_search 的向量增强)──────────

_MEMORY_INDEX: dict[Path, RagIndex] = {}


def _embed_model_name(embed_client: EmbeddingClient | None) -> str:
    """提取 Embedding 模型标识(用于 meta 防混表校验)。"""
    return str(getattr(embed_client, "model", "") or "")


async def _embed_docs_call(
    texts: list[str],
    embed_client: EmbeddingClient | None,
    embed_fn: Callable[[list[str]], Any] | None,
) -> list[list[float]]:
    """统一文档侧向量化调用(优先 embed_fn 注入,其次 embed_client.embed_documents)。"""
    if embed_fn is not None:
        return await embed_fn(texts)
    if hasattr(embed_client, "embed_documents"):
        return await embed_client.embed_documents(texts)  # type: ignore[union-attr]
    return await embed_client.embed(texts)  # type: ignore[union-attr]


async def _embed_queries_call(
    queries: list[str],
    embed_client: EmbeddingClient | None,
    embed_fn: Callable[[list[str]], Any] | None,
) -> list[list[float]]:
    """统一查询侧向量化调用(指令型模型经 embed_queries 自动附加指令前缀)。"""
    if embed_fn is not None:
        return await embed_fn(queries)
    if hasattr(embed_client, "embed_queries"):
        return await embed_client.embed_queries(queries)  # type: ignore[union-attr]
    return await embed_client.embed(queries)  # type: ignore[union-attr]


async def _memory_reconcile_vectors(
    store,
    entries,
    embed_docs: Callable[[list[str]], Any],
    model_name: str = "",
) -> RagIndex | None:
    """对账记忆向量投影:只对内容变化或缺失向量的条目(重)embed 并入库,并清理已删除记忆。"""
    texts = {e.mid: f"{e.title}\n{e.summary}\n{e.content[:2000]}" for e in entries}
    if not texts:
        return None
    db_path = store.root / "rag.sqlite"
    index = _MEMORY_INDEX.get(store.root)
    # 2026-12-25 优化:若磁盘索引已存在且模型未变,直接复用持久化的 dim 避免多余 probe
    if index is None or (model_name and index.model and index.model != model_name):
        meta = RagIndex.peek_meta(db_path)
        meta_dim = int(meta.get("dim", "0") or "0")
        meta_model = meta.get("embed_model", "")
        meta_ver = meta.get("schema_ver", "")
        if meta_dim > 0 and meta_ver == _INDEX_SCHEMA_VER and (not model_name or not meta_model or meta_model == model_name):
            index = RagIndex(db_path, meta_dim, model=model_name or meta_model)
            _MEMORY_INDEX[store.root] = index
        else:
            all_items = [(f"mem:{e.mid}", str(e.mid), texts[e.mid]) for e in entries]
            all_vecs = await embed_docs([t for _, _, t in all_items])
            index = RagIndex(db_path, len(all_vecs[0]), model=model_name)
            _MEMORY_INDEX[store.root] = index
            index.upsert([(cid, src, text, vec) for (cid, src, text), vec in zip(all_items, all_vecs)])
            return index

    valid_ids = {f"mem:{e.mid}" for e in entries}
    index.prune(valid_ids)
    pending = [(f"mem:{e.mid}", str(e.mid), text)
               for e in entries if (text := texts.get(e.mid)) is not None
               and index.stale(f"mem:{e.mid}", text, require_vec=True)]
    if pending:
        vecs = await embed_docs([t for _, _, t in pending])
        if len(vecs[0]) != index.dim:
            index.close()
            index = RagIndex(db_path, len(vecs[0]), model=model_name)
            _MEMORY_INDEX[store.root] = index
            all_vecs = await embed_docs([texts[e.mid] for e in entries])
            index.upsert([(f"mem:{e.mid}", str(e.mid), texts[e.mid], vec)
                          for e, vec in zip(entries, all_vecs)])
            return index
        index.upsert([(cid, src, text, vec)
                      for (cid, src, text), vec in zip(pending, vecs)])
    return index


async def backfill_memory_embeddings(store, embed_client: EmbeddingClient | None = None,
                                     embed_fn: Callable[[list[str]], Any] | None = None
                                     ) -> bool:
    """后台补全记忆向量(查询零等待)。"""
    if embed_client is None and embed_fn is None:
        return False

    async def embed_docs(texts: list[str]) -> list[list[float]]:
        return await _embed_docs_call(texts, embed_client, embed_fn)

    try:
        index = await _memory_reconcile_vectors(
            store, store.list_active(), embed_docs, model_name=_embed_model_name(embed_client)
        )
        return index is not None
    except Exception as exc:
        logger.warning("记忆向量后台预热失败(查询侧兜底): %s", exc)
        return False


async def memory_hybrid_search(store, query: str, limit: int = 5,
                               embed_client: EmbeddingClient | None = None,
                               embed_fn: Callable[[list[str]], Any] | None = None,
                               rewrite_fn: Callable[[str], Any] | None = None
                               ) -> list:
    """记忆混合检索:FTS5(store.search)∪ 向量(KNN),加权 RRF 融合。"""
    entries = store.list_active()
    by_mid = {e.mid: e for e in entries}
    variants = await rewrite_query(query, rewrite_fn)
    all_fts = [store.search(v, limit=limit) for v in variants]

    vec_rankings: list[list[RagHit]] = []
    if embed_client is not None or embed_fn is not None:
        async def embed_docs(texts: list[str]) -> list[list[float]]:
            return await _embed_docs_call(texts, embed_client, embed_fn)

        try:
            index = await _memory_reconcile_vectors(
                store, entries, embed_docs, model_name=_embed_model_name(embed_client)
            )
            if index is not None:
                qvecs = await _embed_queries_call(variants, embed_client, embed_fn)
                for qv in qvecs:
                    vec_rankings.append([RagHit(key=h.source)
                                         for h in index.knn(qv, k=limit)
                                         if h.source in by_mid])
        except Exception as exc:
            logger.warning("记忆向量检索降级为纯词法: %s", exc)
            vec_rankings = []

    # 2026-12-25:原查询权重 1.0,LLM 改写变体权重 0.5,避免变体漂移稀释原意图
    fts_rankings = [[RagHit(key=e.mid) for e in hits] for hits in all_fts]
    fts_weights = [1.0 if i == 0 else 0.5 for i in range(len(fts_rankings))]
    vec_weights = [1.0 if i == 0 else 0.5 for i in range(len(vec_rankings))]
    fused = rrf_fuse(*fts_rankings, *vec_rankings, weights=fts_weights + vec_weights)
    return [by_mid[h.key] for h in fused if h.key in by_mid][:limit]


# ── 场景二:文档 QA(doc_search 工具)────────────────────────────────

_DOC_EXTS = {".md", ".txt", ".py", ".json", ".yaml", ".yml", ".csv", ".tsv", ".html", ".log"}
_DOC_INDEX: dict[Path, RagIndex] = {}


def _scan_doc_files(resolved_root: Path, max_files: int) -> list[Path]:
    """2026-12-25 新增:安全扫描目标文档(已 resolve 防软链崩溃,跳过无关构建目录,超限显式告警)。"""
    if resolved_root.is_file():
        return [resolved_root]

    def _skip(parts: tuple[str, ...]) -> bool:
        if any(a == ".otter" and b == "rag" for a, b in zip(parts, parts[1:])):
            return True
        return any(seg in _IGNORED_DIRS for seg in parts)

    all_files = sorted(
        p for p in resolved_root.rglob("*")
        if p.is_file() and p.suffix.lower() in _DOC_EXTS and not _skip(p.parts)
    )
    if len(all_files) > max_files:
        logger.warning(
            "目录 %s 下可检索文档数(%d)超过上限 %d,仅索引前 %d 个(可通过 OTTER_RAG_MAX_FILES 调大)",
            resolved_root, len(all_files), max_files, max_files,
        )
        return all_files[:max_files]
    return all_files


async def doc_hybrid_search(root: Path, query: str, limit: int = 5,
                            embed_client: EmbeddingClient | None = None,
                            embed_fn: Callable[[list[str]], Any] | None = None,
                            rerank_fn: Callable[[str, list[str]], Any] | None = None,
                            rewrite_fn: Callable[[str], Any] | None = None,
                            vec_weight: float = 1.0,
                            fts_weight: float = 1.0,
                            ) -> list[RagHit]:
    """文档混合检索(2026-12-25 重构):结构分片 → 零多余 probe 增量索引 → 僵尸清理 →
    真混合检索(FTS5 ∪ KNN) → 加权 RRF →(可选)扩大候选池 Rerank。
    """
    # 2026-12-25 修 P5:先 resolve root 本身,杜绝 macOS /var 或软链接目录触发 relative_to ValueError
    resolved_root = root.resolve()
    base = resolved_root if resolved_root.is_dir() else resolved_root.parent
    max_files = int(os.environ.get("OTTER_RAG_MAX_FILES", str(DEFAULT_MAX_SCAN_FILES)) or DEFAULT_MAX_SCAN_FILES)
    files = _scan_doc_files(resolved_root, max_files=max_files)

    chunks: list[tuple[str, str]] = []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = f.relative_to(base).as_posix()
        for i, piece in enumerate(chunk_document(text, rel)):
            chunks.append((f"{rel}#{i}", piece))

    db_path = base / ".otter" / "rag" / "docs.sqlite"
    has_embed = (embed_client is not None or embed_fn is not None) and bool(chunks)
    model_name = _embed_model_name(embed_client)

    # 2026-12-25 消除每次查询的多余远程 probe:优先从内存缓存或磁盘 meta 复用 dim
    index = _DOC_INDEX.get(base)
    dim = 0
    if has_embed:
        if index is not None and index.dim > 0 and (not model_name or not index.model or index.model == model_name):
            dim = index.dim
        else:
            meta = RagIndex.peek_meta(db_path)
            meta_dim = int(meta.get("dim", "0") or "0")
            meta_model = meta.get("embed_model", "")
            meta_ver = meta.get("schema_ver", "")
            if (
                meta_dim > 0
                and meta_ver == _INDEX_SCHEMA_VER
                and (not model_name or not meta_model or meta_model == model_name)
            ):
                dim = meta_dim
            else:
                # 首次建库或换了模型:探一次首个分片维度(随后的全量写入若全部 todo 会复用其向量)
                try:
                    probe = await _embed_docs_call([chunks[0][1]], embed_client, embed_fn)
                    dim = len(probe[0]) if probe else 0
                except Exception as exc:
                    logger.warning("Embedding 维度探测失败,本轮降级纯词法: %s", exc)
                    dim = -1
                    probe = []
                # 若同维换模型/旧缓存维度不符,关闭旧连接再以新模型重建
                if index is not None:
                    index.close()
                    index = None
    else:
        dim = 0

    need_new_index = (
        index is None
        or (dim >= 0 and index.dim != dim)
        or (dim > 0 and model_name and index.model and index.model != model_name)
    )
    if need_new_index:
        if index is not None:
            index.close()
        target_dim = max(dim, 0)
        index = RagIndex(db_path, target_dim, model=(model_name if target_dim > 0 else ""))
        _DOC_INDEX[base] = index

    # 2026-12-25 修 P1:同步清理已删除或改短文件遗留的僵尸分片
    index.prune({cid for cid, _ in chunks})

    variants = await rewrite_query(query, rewrite_fn)
    knn_paths: list[list[RagHit]] = []
    fetch = max(limit * 8, 40)

    if dim > 0:
        try:
            # 2026-12-25 修 P2:require_vec=True 双检 rag_vec,彻底消除降级半入库死锁
            todo = [(cid, text) for cid, text in chunks if index.stale(cid, text, require_vec=True)]
            if todo:
                vecs = await _embed_docs_call([t for _, t in todo], embed_client, embed_fn)
                if vecs and len(vecs[0]) != index.dim:
                    # 注入型 embed_fn(无 model 名)运行时维度突变的兜底重建
                    index.close()
                    index = RagIndex(db_path, len(vecs[0]), model=model_name)
                    _DOC_INDEX[base] = index
                    all_vecs = await _embed_docs_call([t for _, t in chunks], embed_client, embed_fn)
                    index.upsert([(cid, str(base), text, vec) for (cid, text), vec in zip(chunks, all_vecs)])
                else:
                    index.upsert([(cid, str(base), text, vec) for (cid, text), vec in zip(todo, vecs)])
            qvs = await _embed_queries_call(variants, embed_client, embed_fn)
            knn_paths = [index.knn(qv, k=fetch) for qv in qvs]
        except Exception as exc:
            logger.warning("文档向量检索失败,本轮降级纯词法: %s", exc)
            knn_paths = []

    # 词法路:补齐尚未入库(如降级或 dim=0)的分片后查 FTS5
    lexical_todo = [(cid, text) for cid, text in chunks if index.stale(cid, text, require_vec=False)]
    if lexical_todo:
        index.upsert([(cid, str(base), text, None) for cid, text in lexical_todo])
    fts_paths = [index.fts(v, limit=fetch) for v in variants]

    # 2026-12-25:加权 RRF(原查询 1.0,改写变体 0.5;向量/词法独立配权),精排候选池扩大至 >=25
    knn_dedup = [_top_hits_per_doc(p) for p in knn_paths]
    fts_dedup = [_top_hits_per_doc(p) for p in fts_paths]
    knn_w = [vec_weight * (1.0 if i == 0 else 0.5) for i in range(len(knn_dedup))]
    fts_w = [fts_weight * (1.0 if i == 0 else 0.5) for i in range(len(fts_dedup))]

    pool_size = max(limit * 5, 25) if rerank_fn is not None else max(limit * 3, limit)
    fused = rrf_fuse(*knn_dedup, *fts_dedup, weights=knn_w + fts_w)[:pool_size]
    return await rerank_hits(query, fused, limit, rerank_fn)


class DocSearchTool(Tool):
    """doc_search:文档 QA——结构感知分片 + 指令型 Embedding + 真混合检索。"""

    name = "doc_search"
    description = (
        "语义检索文档(结构感知分片+向量与词法混合检索):给定文件或目录与自然语言问题,"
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
        rerank_client = build_rerank_client_from_env()
        hits = await doc_hybrid_search(
            root, str(args.get("query", "")), limit=limit,
            embed_client=build_embed_client_from_env(),
            rerank_fn=(rerank_client.rerank if rerank_client else None),
            rewrite_fn=build_rewrite_fn_from_env())
        if not hits:
            return "[otter] 没有检索到相关片段"
        return "\n\n".join(f"◆ {h.key}\n{h.text[:SNIPPET_MAX_CHARS]}" for h in hits)
