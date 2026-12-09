"""Engine Mixin: Addition Pipeline."""

import logging
import time
import contextvars
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import numpy as np

from ...types import PRIORITY_MULTIPLIER, Memory, MemoryPriority, MemoryTier, MemoryType
from ..brain.classify import auto_classify_multi
from ..brain.importance import estimate_importance, estimate_priority
from ..brain.ingestion import apply_ingest_to_memory, ingest_experience
from ..brain.noise_gate import check_noise
from ..utils.concurrency import WriteContext
from ..utils.metrics import metrics
from .utils import _DEDUP_THRESHOLD, _TOKENIZER, _fast_hash, _token_hash

logger = logging.getLogger(__name__)

# Per-call side channel so ``add()`` keeps returning a plain id while ``add_ex()`` can report why.
_ADD_INFO: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar("omem_add_info", default=None)


@dataclass(frozen=True)
class AddResult:
    """Outcome of ``add_ex``: the id plus an explicit duplicate / near-duplicate signal."""

    id: str
    deduplicated: bool = False
    existing_id: Optional[str] = None
    near_dup_of: Optional[str] = None


def _note(**kw: Any) -> None:
    info = _ADD_INFO.get()
    if info is not None:
        info.update(kw)


def _scoped_memory_id(namespace: str, content: str) -> str:
    """Content-hash scoped by org + namespace so identical text never collides.

    See omem-cloud ``docs/MIGRATION_MEMORY_IDS.md`` for upgrade notes.
    """
    try:
        from omem.backends.pg_session import resolve_pg_session

        org = resolve_pg_session(fallback_namespace=namespace or "default").org_id or ""
    except Exception:
        org = ""
    ns = namespace or "default"
    return _fast_hash(f"{org}\0{ns}\0{content}")


class AddMixin:
    """Methods for adding and indexing memories."""

    def add(
        self,
        content: str,
        mem_type: Optional[MemoryType] = None,
        metadata: Optional[Dict] = None,
        importance: Optional[float] = None,
        namespace: str = "default",
        source: str = "user",
        force: bool = False,
        memory_id: Optional[str] = None,
        confidence: Optional[float] = None,
    ) -> str:
        with metrics.timer("add"):
            imp = importance if importance is not None else estimate_importance(content)
            if self._noise_gate_enabled and not force:
                gate = check_noise(content, imp)
                if not gate.passed:
                    metrics.increment("noise_rejected")
                    return ""

            mem_id = memory_id if memory_id else _scoped_memory_id(namespace, content)
            type_scores = auto_classify_multi(content)
            primary_type = mem_type or type_scores[0][0]
            vector = self.embedder.encode(content)
            priority = estimate_priority(content)
            now = time.time()
            conf = confidence if confidence is not None else 1.0

            near_of: Optional[str] = None
            if self._dedup_enabled and not force:
                dedup_id, near_of = self._check_dedup(vector, content, namespace)
                if dedup_id:
                    _note(deduplicated=True, existing_id=dedup_id)
                    return dedup_id

            current_size = self.kv.size
            if current_size >= self.quota.max_total:
                self.compress()
            elif current_size >= self.quota.max_active:
                self.forget()

            with WriteContext(self._lock):
                if mem_id in self.kv:
                    existing = self.kv.get(mem_id)
                    if existing is not None and self._same_memory(existing, content, namespace):
                        _note(deduplicated=True, existing_id=mem_id)
                        return mem_id  # true duplicate: same content, same namespace
                    # id hit with different content/namespace: never drop the new memory
                    new_id = self._collision_free_id(mem_id, namespace, content)
                    if new_id in self.kv:  # an earlier collision already stored this exact content
                        _note(deduplicated=True, existing_id=new_id)
                        return new_id
                    self._on_id_collision(mem_id, new_id, namespace)
                    mem_id = new_id
                tokens = set(_TOKENIZER.findall(content.lower()))
                token_hashes = np.array(
                    [_token_hash(t) for t in tokens], dtype=np.uint64
                )
                tier = (
                    MemoryTier.CORE
                    if priority == MemoryPriority.CORE
                    else MemoryTier.ACTIVE
                )

                base_score = float(imp * PRIORITY_MULTIPLIER.get(priority, 1.0))
                t_mask = 0
                for t, _ in type_scores:
                    t_mask |= 1 << t.value

                memory = Memory(
                    id=mem_id,
                    type=primary_type,
                    content=content,
                    vector=vector,
                    timestamp=now,
                    metadata=({**(metadata or {}), "near_dup_of": near_of} if near_of else (metadata or {})),
                    importance=imp,
                    initial_importance=imp,
                    namespace=namespace,
                    source=source,
                    tokens=tokens,
                    token_hashes=token_hashes,
                    priority=priority,
                    tier=tier,
                    base_score=base_score,
                    type_mask=t_mask,
                    confidence_score=conf,
                    type_confidence=(
                        1.0
                        if mem_type is not None
                        else (float(type_scores[0][1]) if type_scores else 0.35)
                    ),
                    provenance=source,
                    freshness=now,
                    level="working",
                    valid_from=now,
                )

                self.vector_index.add(vector)
                self._id_order.append(mem_id)
                self.kv.set(mem_id, memory)

                if hasattr(self, "tms"):
                    self.tms.check_and_mark_conflicts(memory)

                self.working_memory.clear()

            if near_of:
                _note(near_dup_of=near_of)
            ingest = ingest_experience(
                self.knowledge_graph,
                memory_id=mem_id,
                content=content,
                source=source,
                confidence=conf,
                namespace=namespace,
            )
            apply_ingest_to_memory(memory, ingest)
            self.kv.set(mem_id, memory)

            persist = getattr(self, "persist_graph", None)
            if callable(persist):
                persist(namespace)

            self.prefetcher.observe(content)
            self.write_buffer.enqueue(memory)
            metrics.increment("memories_added")
            return mem_id

    def add_experience(
        self,
        content: str,
        namespace: str = "default",
        source: str = "experience",
        confidence: float = 1.0,
        importance: Optional[float] = None,
        metadata: Optional[Dict] = None,
        force: bool = False,
    ) -> str:
        """Graph-first ingestion entrypoint for unstructured experience text."""
        return self.add(
            content,
            namespace=namespace,
            source=source,
            confidence=confidence,
            importance=importance,
            metadata=metadata,
            force=force,
        )

    @staticmethod
    def _same_memory(existing: Any, content: str, namespace: str) -> bool:
        return existing.content == content and (existing.namespace or "default") == (namespace or "default")

    def _collision_free_id(self, base_id: str, namespace: str, content: str) -> str:
        """Deterministic id for a colliding memory: re-hash with a counter until free or same memory."""
        for n in range(1, 1000):
            cand = _fast_hash(f"{base_id}\0{namespace or 'default'}\0{content}\0{n}")
            existing = self.kv.get(cand) if cand in self.kv else None
            if existing is None or self._same_memory(existing, content, namespace):
                return cand
        raise RuntimeError("could not derive a collision-free memory id")

    def _on_id_collision(self, old_id: str, new_id: str, namespace: str) -> None:
        """Hook: a different memory already owns ``old_id``. Phase 2 routes this to the ledger
        as an evidence event; until then it is logged and counted (never silent)."""
        metrics.increment("id_collision")
        logger.warning("memory id collision on %s in namespace %r; stored as %s", old_id, namespace, new_id)

    def add_ex(self, content: str, **kwargs: Any) -> AddResult:
        """Like ``add`` but reports whether the memory was a duplicate or a linked near-duplicate."""
        info: Dict[str, Any] = {}
        token = _ADD_INFO.set(info)
        try:
            mem_id = self.add(content, **kwargs)
        finally:
            _ADD_INFO.reset(token)
        return AddResult(
            id=mem_id,
            deduplicated=bool(info.get("deduplicated")),
            existing_id=info.get("existing_id"),
            near_dup_of=info.get("near_dup_of"),
        )

    def _check_dedup(self, vector: np.ndarray, content: str, namespace: str = "default"):
        """Return ``(exact_duplicate_id, near_duplicate_id)`` within the namespace."""
        near: Optional[str] = None
        if self.vector_index.size == 0:
            return None, None
        # Namespace-scoped: look at several candidates and only accept one from the same namespace.
        # LIMIT: only the 32 nearest candidates (any namespace) are inspected; a same-namespace
        # duplicate ranked below 32 other-namespace near-matches is missed (stored as a new memory).
        k = min(self.vector_index.size, 32)
        scores, indices = self.vector_index.search(vector, k)
        ns = namespace or "default"
        for top_score, top_idx in zip(scores, indices):
            top_score, top_idx = float(top_score), int(top_idx)
            if top_score > self.dedup_threshold and 0 <= top_idx < len(self._id_order):
                existing_id = self._id_order[top_idx]
                existing = self.kv.get(existing_id)
                if existing and (existing.namespace or "default") == ns and existing.active:
                    if existing.content != content:
                        near = near or existing_id  # similar but different: keep both, link them
                        continue
                    existing.access_count += 1
                    existing.last_accessed = time.time()
                    existing.evidence_count += 1
                    existing.freshness = time.time()
                    return existing_id, None
        return None, near

    def add_batch(
        self,
        contents: List[str],
        mem_types: Optional[List[MemoryType]] = None,
        namespaces: Optional[List[str]] = None,
        sources: Optional[List[str]] = None,
    ) -> List[str]:
        """High-throughput batch add. Encodes markers in parallel."""
        if not contents:
            return []

        m_ids = []
        for i, content in enumerate(contents):
            m_type = mem_types[i] if mem_types and i < len(mem_types) else None
            ns = namespaces[i] if namespaces and i < len(namespaces) else "default"
            src = sources[i] if sources and i < len(sources) else "user"
            m_ids.append(self.add(content, mem_type=m_type, namespace=ns, source=src))
        return m_ids
