"""跨任务共享记忆层。

设计原则：
- 历史不作为线性上下文塞进 prompt，而是存成可检索、可追溯的事实条目。
- 信任来自来源，不靠逐条人工审批：
    observed  工具/命令直接观测（产出账本、执行结果） → 直接 confirmed
    derived   同一事实被独立来源重复观测或复核          → 自动升为 confirmed
    claimed   Agent 自述或推断                          → provisional，可用但不冒充事实
- 追加式 journal 同时充当记忆库与审计日志：不静默覆盖、不直接删除，
  冲突时新观测把旧条目标为 superseded，保留完整版本链。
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
VALID_STATUS = frozenset({"confirmed", "provisional", "superseded"})

MAX_BODY = 200
MAX_SUBJECT = 120
MAX_INJECT_CHARS = 1500
DEFAULT_LIMIT = 8
MAX_AUTO_ENTRIES = 20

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

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> MemoryEntry:
        known = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in data.items() if k in known})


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
            elif op in ("supersede", "promote", "observe") and isinstance(data, dict):
                eid = data.get("id")
                entry = entries.get(eid)
                if entry is None:
                    continue
                for key in ("status", "trust", "supersedes", "observations", "body", "source"):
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
                        "id": exact.id, "status": "confirmed", "trust": "observed"}})
                    exact.status = "confirmed"
                    exact.trust = "observed"
                    return exact
                distinct_origin = bool(source) and _origin(exact.source) != _origin(source)
                if distinct_origin and source:
                    exact.observations += 1
                    if exact.trust == "claimed" and exact.observations >= 2:
                        self._append({"op": "promote", "entry": {
                            "id": exact.id, "status": "confirmed", "trust": "derived"}})
                        exact.status = "confirmed"
                        exact.trust = "derived"
                    else:
                        self._append({"op": "observe", "entry": {
                            "id": exact.id, "observations": exact.observations}})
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
            )
            self._append({"op": "put", "entry": entry.to_dict()})
            return entry

    # ── 检索 ──

    def search(self, query: str = "", *, scope: str | None = None,
               include_provisional: bool = False, limit: int = DEFAULT_LIMIT,
               max_chars: int = MAX_INJECT_CHARS) -> list[MemoryEntry]:
        """硬过滤 scope/status，再按关键词相关性排序并受预算截断。"""
        candidates = [
            e for e in self._replay().values()
            if e.status == "confirmed" or (include_provisional and e.status == "provisional")
        ]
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
