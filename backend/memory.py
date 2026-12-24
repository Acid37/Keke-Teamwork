"""跨任务共享记忆层。

设计原则：
- 历史不作为线性上下文塞进 prompt，而是存成可检索、可追溯的事实条目。
- 信任来自来源，不靠逐条人工审批：
    observed  工具/命令直接观测（产出账本、执行结果） → 直接 confirmed
    derived   同一事实被独立来源重复观测或复核          → 自动升为 confirmed
    claimed   Agent 自述或推断                          → provisional，可用但不冒充事实
- 追加式 journal 同时充当记忆库与审计日志：不静默覆盖、不直接删除，
  冲突时新观测把旧条目标为 superseded，保留完整版本链。
- 事实有保质期：超过 DEFAULT_MAX_AGE 未复核的 confirmed 条目不再默认注入，
  由 Agent 用真实证据重验（confirmed / stale / contradicted），避免旧观测冒充现状。
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

VALID_KINDS = frozenset({"fact", "decision", "procedure"})
VALID_TRUST = frozenset({"observed", "derived", "claimed"})
VALID_STATUS = frozenset({"confirmed", "provisional", "superseded", "stale"})
VALID_REVERIFY_OUTCOMES = frozenset({"confirmed", "stale", "contradicted"})

MAX_BODY = 200
MAX_SUBJECT = 120
MAX_INJECT_CHARS = 1500
DEFAULT_LIMIT = 8
MAX_AUTO_ENTRIES = 20
DEFAULT_MAX_AGE = 24 * 3600  # 24 小时未复核即需要重验

_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9_./:-]+", re.IGNORECASE)


@dataclass
class MemoryEntry:
    id: str
    kind: str
    scope: str
    subject: str
    body: str
    source: str
    trust: str
    status: str
    author: str
    created_at: float
    supersedes: str = ""
    observations: int = 1
    verified_at: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> MemoryEntry:
        known = {f.name for f in cls.__dataclass_fields__.values()}
        entry = cls(**{k: v for k, v in data.items() if k in known})
        if not entry.verified_at:
            entry.verified_at = entry.created_at
        return entry


def _origin(source: str) -> str:
    """来源的独立任务标识：取前两段（如 task:abc123），忽略任务内细分。"""
    parts = (source or "").split(":")
    return ":".join(parts[:2])


def _tokenize(text: str) -> list[str]:
    """中英文混合分词：中文取 2-gram，英文/路径按词切。"""
    tokens: list[str] = []
    for part in _TOKEN_RE.findall(text.lower()):
        if "\u4e00" <= part[0] <= "\u9fff":
            if len(part) == 1:
                tokens.append(part)
            else:
                tokens.extend(part[i:i + 2] for i in range(len(part) - 1))
        else:
            tokens.append(part)
    return tokens


class MemoryStore:
    """基于 append-only JSONL journal 的共享记忆存储。"""

    def __init__(self, data_dir: Path):
        self._path = Path(data_dir) / "memory" / "journal.jsonl"
        self._lock = threading.RLock()

    @property
    def journal_path(self) -> Path:
        return self._path

    # ── 底层 journal ──

    def _read_events(self) -> list[dict]:
        if not self._path.exists():
            return []
        events: list[dict] = []
        for line in self._path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
                if isinstance(ev, dict) and "op" in ev:
                    events.append(ev)
            except json.JSONDecodeError:
                continue
        return events

    def _append(self, event: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        event.setdefault("at", time.time())
        line = json.dumps(event, ensure_ascii=False) + "\n"
        with self._lock:
            with self._path.open("a", encoding="utf-8") as f:
                f.write(line)
                f.flush()

    def _replay(self) -> dict[str, MemoryEntry]:
        entries: dict[str, MemoryEntry] = {}
        for ev in self._read_events():
            op = ev["op"]
            data = ev.get("entry")
            if op == "put" and isinstance(data, dict):
                entry = MemoryEntry.from_dict(data)
                entries[entry.id] = entry
            elif op in ("supersede", "promote", "observe", "reverify") and isinstance(data, dict):
                eid = data.get("id")
                entry = entries.get(eid)
                if entry is None:
                    continue
                for key in ("status", "trust", "supersedes", "observations",
                            "body", "source", "verified_at"):
                    if key in data:
                        setattr(entry, key, data[key])
        return entries

    def journal(self) -> list[dict]:
        """返回完整审计事件流（按时间顺序）。"""
        return self._read_events()

    def get(self, entry_id: str) -> MemoryEntry | None:
        return self._replay().get(entry_id)

    def list_entries(self, *, include_superseded: bool = False) -> list[MemoryEntry]:
        items = list(self._replay().values())
        if not include_superseded:
            items = [e for e in items if e.status != "superseded"]
        return sorted(items, key=lambda e: e.created_at, reverse=True)

    # ── 写入与信任判定 ──

    def put(self, *, subject: str, body: str, scope: str = "global",
            kind: str = "fact", trust: str = "claimed", source: str = "",
            author: str = "agent") -> MemoryEntry:
        """写入一条记忆，按来源自动定信任、处理重复与冲突。"""
        subject = (subject or "").strip()[:MAX_SUBJECT]
        body = (body or "").strip()[:MAX_BODY]
        scope = (scope or "global").strip() or "global"
        source = (source or "").strip()
        if not subject or not body:
            raise ValueError("subject 与 body 不能为空")
        if kind not in VALID_KINDS:
            raise ValueError(f"未知 kind: {kind}")
        if trust not in VALID_TRUST:
            raise ValueError(f"未知 trust: {trust}")

        with self._lock:
            entries = self._replay()
            same = [
                e for e in entries.values()
                if e.status != "superseded" and e.scope == scope
                and e.subject.lower() == subject.lower()
            ]
            now = time.time()

            # 精确重复：只累计来自不同任务的独立观测，同来源幂等
            exact = next((e for e in same if e.body.strip() == body), None)
            if exact is not None:
                if trust == "observed" and exact.trust != "observed":
                    self._append({"op": "promote", "entry": {
                        "id": exact.id, "status": "confirmed", "trust": "observed",
                        "verified_at": now}})
                    exact.status = "confirmed"
                    exact.trust = "observed"
                    exact.verified_at = now
                    return exact
                distinct_origin = bool(source) and _origin(exact.source) != _origin(source)
                if distinct_origin and source:
                    exact.observations += 1
                    if exact.trust == "claimed" and exact.observations >= 2:
                        self._append({"op": "promote", "entry": {
                            "id": exact.id, "status": "confirmed", "trust": "derived",
                            "observations": exact.observations, "verified_at": now}})
                        exact.status = "confirmed"
                        exact.trust = "derived"
                    else:
                        self._append({"op": "observe", "entry": {
                            "id": exact.id, "observations": exact.observations,
                            "verified_at": now}})
                    exact.verified_at = now
                return exact

            # 内容冲突：观测级直接取代旧条目；声称级不覆盖，留 provisional
            conflict = same[0] if same else None
            if conflict is not None and trust == "observed":
                self._append({"op": "supersede", "entry": {
                    "id": conflict.id, "status": "superseded"}})
                conflict.status = "superseded"
            elif conflict is not None and trust == "claimed":
                self._append({"op": "conflict", "entry": {
                    "id": conflict.id, "subject": subject, "scope": scope,
                    "proposed_body": body, "source": source}})

            entry = MemoryEntry(
                id=uuid4().hex[:12],
                kind=kind,
                scope=scope,
                subject=subject,
                body=body,
                source=source,
                trust=trust,
                status="confirmed" if trust == "observed" else "provisional",
                author=author,
                created_at=now,
                supersedes=conflict.id if (conflict and trust == "observed") else "",
                verified_at=now,
            )
            self._append({"op": "put", "entry": entry.to_dict()})
            return entry

    # ── 重验 ──

    @staticmethod
    def is_stale(entry: MemoryEntry, now: float | None = None) -> bool:
        """判断条目是否已失效或超过复核期限。"""
        now = time.time() if now is None else now
        return entry.status == "stale" or (
            entry.status == "confirmed" and now - entry.verified_at > DEFAULT_MAX_AGE
        )

    def stale_entries(self, *, limit: int = 20) -> list[MemoryEntry]:
        """列出待重验条目（已标 stale 或超期未复核），按最久未复核排序。"""
        now = time.time()
        items = [
            e for e in self._replay().values()
            if e.status != "superseded" and self.is_stale(e, now)
        ]
        return sorted(items, key=lambda e: e.verified_at)[:max(limit, 0)]

    def reverify(self, entry_id: str, *, outcome: str, evidence: str = "",
                 source: str = "", author: str = "agent") -> MemoryEntry | None:
        """用真实证据复核一条记忆：confirmed 刷新时效，stale 待复核，contradicted 作废。"""
        if outcome not in VALID_REVERIFY_OUTCOMES:
            raise ValueError(f"未知重验结果: {outcome}")
        evidence = (evidence or "").strip()[:MAX_BODY]
        if outcome != "confirmed" and not evidence:
            raise ValueError("标记 stale/contradicted 必须提供 evidence")
        source = (source or "").strip()
        with self._lock:
            entries = self._replay()
            entry = entries.get(entry_id)
            if entry is None or entry.status == "superseded":
                return None
            # stale 不是终态：复核后可恢复 confirmed，或作废为 superseded
            if entry.status == "stale" and outcome == "stale":
                return entry
            now = time.time()
            patch: dict = {"id": entry_id}
            if outcome == "confirmed":
                patch.update({"status": "confirmed", "verified_at": now})
                distinct = bool(source) and _origin(entry.source) != _origin(source)
                if distinct:
                    entry.observations += 1
                    patch["observations"] = entry.observations
                    if entry.trust == "claimed":
                        entry.trust = "derived"
                        patch["trust"] = "derived"
            elif outcome == "stale":
                patch["status"] = "stale"
            else:
                patch["status"] = "superseded"
            self._append({
                "op": "reverify", "outcome": outcome, "evidence": evidence,
                "source": source, "author": author, "entry": patch,
            })
            for key, value in patch.items():
                if key != "id":
                    setattr(entry, key, value)
            return entry

    # ── 检索 ──

    def search(self, query: str = "", *, scope: str | None = None,
               include_provisional: bool = False, include_stale: bool = False,
               limit: int = DEFAULT_LIMIT, max_chars: int = MAX_INJECT_CHARS) -> list[MemoryEntry]:
        """硬过滤 scope/status 与复核时效，再按关键词相关性排序并受预算截断。"""
        now = time.time()
        candidates: list[MemoryEntry] = []
        for e in self._replay().values():
            if e.status == "confirmed":
                if self.is_stale(e, now) and not include_stale:
                    continue
                candidates.append(e)
            elif e.status == "provisional":
                if include_provisional:
                    candidates.append(e)
            elif e.status == "stale":
                if include_stale:
                    candidates.append(e)
        if scope:
            candidates = [e for e in candidates if e.scope == scope or e.scope == "global"]

        q_tokens = _tokenize(query or "")
        if not q_tokens:
            ranked = sorted(candidates, key=lambda e: e.created_at, reverse=True)
        else:
            q_set = set(q_tokens)
            df = Counter()
            for e in candidates:
                doc_set = set(_tokenize(f"{e.subject} {e.body} {e.scope}"))
                for tok in q_set & doc_set:
                    df[tok] += 1
            n = max(len(candidates), 1)
            scored: list[tuple[float, float, MemoryEntry]] = []
            for e in candidates:
                subj_tokens = _tokenize(e.subject)
                body_tokens = _tokenize(f"{e.body} {e.scope}")
                score = 0.0
                for tok in q_set:
                    idf = math.log((n + 1) / (df.get(tok, 0) + 1)) + 1.0
                    score += (subj_tokens.count(tok) * 2.0 + body_tokens.count(tok)) * idf
                if score > 0:
                    norm = math.sqrt(max(len(subj_tokens) + len(body_tokens), 1))
                    scored.append((score / norm, e.created_at, e))
            scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
            ranked = [x[2] for x in scored]

        out: list[MemoryEntry] = []
        used = 0
        for e in ranked[:max(limit, 0)]:
            size = len(e.subject) + len(e.body) + 12
            if out and used + size > max_chars:
                break
            out.append(e)
            used += size
        return out

    # ── 自动提炼 ──

    def observe_commit(self, session_id: str, commit) -> list[MemoryEntry]:
        """把产出账本（工具直接观测到的文件变更）提炼为 observed 记忆。"""
        entries: list[MemoryEntry] = []
        for diff in list(getattr(commit, "diffs", []))[:MAX_AUTO_ENTRIES]:
            path = Path(diff.path)
            entries.append(self.put(
                subject=f"产出 {path.name}",
                body=f"{diff.action} {path}（任务 {session_id}）",
                scope=str(path.parent),
                kind="fact",
                trust="observed",
                source=f"task:{session_id}:files.changed",
                author="system",
            ))
        return entries
