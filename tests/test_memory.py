"""共享记忆层与记忆工具测试。"""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.agent_store import AgentStore
from backend.memory import MemoryStore
from backend.prompt_builder import build_system_prompt
from backend.tools.memory import MemoryNoteTool, MemorySearchTool
from backend.types import AgentDefinition, Phase, Session, ToolContext


def _make_store(tmp: TemporaryDirectory) -> MemoryStore:
    return MemoryStore(Path(tmp.name))


def _make_session(session_id: str = "s1", message: str = "") -> Session:
    return Session(
        id=session_id,
        work_dir=Path("/tmp"),
        phase=Phase.READY,
        messages=[{"role": "user", "content": message}] if message else [],
    )


class MemoryStoreTrustTests(unittest.TestCase):
    """按来源定信任：observed 直接生效，claimed 靠独立观测升格，冲突靠新观测自愈。"""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self._store = _make_store(self._tmp)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_observed_entry_is_confirmed_and_persists(self) -> None:
        e = self._store.put(
            subject="443 网关", body="网关监听 443", scope="host:hk",
            trust="observed", source="task:1:files.changed", author="system",
        )
        self.assertEqual(e.status, "confirmed")
        self.assertEqual(e.trust, "observed")
        reloaded = MemoryStore(Path(self._tmp.name)).get(e.id)
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.body, "网关监听 443")
        self.assertEqual(reloaded.status, "confirmed")

    def test_claimed_stays_provisional_until_independent_observation(self) -> None:
        e1 = self._store.put(
            subject="暗号", body="星穹979", trust="claimed",
            source="task:1:agent", author="agent",
        )
        self.assertEqual(e1.status, "provisional")
        # 同一任务重复记录不升格
        e1b = self._store.put(
            subject="暗号", body="星穹979", trust="claimed",
            source="task:1:other", author="agent",
        )
        self.assertEqual(e1b.id, e1.id)
        self.assertEqual(e1b.status, "provisional")
        self.assertEqual(e1b.observations, 1)
        # 独立任务的相同观测自动升格
        e2 = self._store.put(
            subject="暗号", body="星穹979", trust="claimed",
            source="task:2:agent", author="agent",
        )
        self.assertEqual(e2.id, e1.id)
        self.assertEqual(e2.status, "confirmed")
        self.assertEqual(e2.trust, "derived")
        self.assertEqual(e2.observations, 2)

    def test_observed_conflict_supersedes_old_and_keeps_chain(self) -> None:
        old = self._store.put(
            subject="网关端口", body="监听 8443", scope="host:hk",
            trust="observed", source="task:1", author="system",
        )
        new = self._store.put(
            subject="网关端口", body="监听 443", scope="host:hk",
            trust="observed", source="task:2", author="system",
        )
        self.assertEqual(new.status, "confirmed")
        self.assertEqual(new.supersedes, old.id)
        self.assertEqual(self._store.get(old.id).status, "superseded")
        ops = [ev["op"] for ev in self._store.journal()]
        self.assertIn("supersede", ops)
        self.assertEqual(len(self._store.list_entries()), 1)
        self.assertEqual(len(self._store.list_entries(include_superseded=True)), 2)

    def test_claimed_conflict_does_not_overwrite_confirmed(self) -> None:
        confirmed = self._store.put(
            subject="网关端口", body="监听 443", scope="host:hk",
            trust="observed", source="task:1", author="system",
        )
        claimed = self._store.put(
            subject="网关端口", body="监听 9999", scope="host:hk",
            trust="claimed", source="task:2", author="agent",
        )
        self.assertEqual(claimed.status, "provisional")
        self.assertEqual(self._store.get(confirmed.id).status, "confirmed")
        self.assertTrue(any(ev["op"] == "conflict" for ev in self._store.journal()))


class MemoryStoreSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self._store = _make_store(self._tmp)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_scope_and_status_hard_filter(self) -> None:
        self._store.put(subject="443 网关", body="HTTPS 443", scope="host:hk",
                        trust="observed", source="t1")
        self._store.put(subject="443 网关", body="另一台机器", scope="host:other",
                        trust="observed", source="t2")
        self._store.put(subject="443 猜测", body="可能没放通", scope="host:hk",
                        trust="claimed", source="t3")
        confirmed = self._store.search("443", scope="host:hk")
        self.assertEqual(len(confirmed), 1)
        self.assertEqual(confirmed[0].body, "HTTPS 443")
        all_hk = self._store.search("443", scope="host:hk", include_provisional=True)
        self.assertEqual(len(all_hk), 2)
        self.assertEqual(len(self._store.search("443", scope="host:other")), 1)

    def test_keyword_ranking_and_budget(self) -> None:
        self._store.put(subject="证书", body="Let's Encrypt 签至 2027-03-24",
                        trust="observed", source="t1")
        self._store.put(subject="无关条目", body="今天天气不错",
                        trust="observed", source="t2")
        ranked = self._store.search("证书 2027")
        self.assertEqual(ranked[0].subject, "证书")
        self.assertEqual(len(self._store.search("", max_chars=20)), 1)

    def test_observe_commit_extracts_observed_entries(self) -> None:
        class _Diff:
            def __init__(self, path, action):
                self.path = Path(path)
                self.action = action

        class _Commit:
            diffs = [_Diff("/tmp/a.txt", "create"), _Diff("/tmp/b.txt", "modify")]

        self._store.observe_commit("sess1", _Commit())
        entries = self._store.list_entries()
        self.assertEqual(len(entries), 2)
        self.assertTrue(all(e.trust == "observed" and e.status == "confirmed" for e in entries))
        self.assertEqual(entries[0].source, "task:sess1:files.changed")


class MemoryToolsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self._store = _make_store(self._tmp)
        self._ctx = ToolContext(session=_make_session("sess-abc"), work_dir=Path("/tmp"),
                                memory_store=self._store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_note_then_search(self) -> None:
        note = MemoryNoteTool(self._ctx)
        ok, msg = await note.execute(subject="部署方式", body="网关跑在 443", kind="decision")
        self.assertTrue(ok)
        self.assertIn("provisional", msg)
        ok, msg = await MemorySearchTool(self._ctx).execute(query="部署", include_provisional=True)
        self.assertTrue(ok)
        self.assertIn("网关跑在 443", msg)
        # 默认注入不含 provisional
        ok, msg = await MemorySearchTool(self._ctx).execute(query="部署")
        self.assertIn("没有相关记忆", msg)

    async def test_note_source_bound_to_task(self) -> None:
        await MemoryNoteTool(self._ctx).execute(subject="暗号", body="星穹979")
        await MemoryNoteTool(self._ctx).execute(subject="暗号", body="星穹979", source="fake-other")
        self.assertEqual(self._store.list_entries()[0].status, "provisional")
        self.assertEqual(self._store.list_entries()[0].observations, 1)
        other_ctx = ToolContext(session=_make_session("sess-xyz"), work_dir=Path("/tmp"),
                                memory_store=self._store)
        await MemoryNoteTool(other_ctx).execute(subject="暗号", body="星穹979")
        self.assertEqual(self._store.list_entries()[0].status, "confirmed")


class MemoryPromptInjectionTests(unittest.TestCase):
    def test_prompt_injects_relevant_confirmed_memory_only(self) -> None:
        with TemporaryDirectory() as d:
            store = MemoryStore(Path(d))
            store.put(subject="证书到期", body="Let's Encrypt 2027-03-24", scope="host:hk",
                      trust="observed", source="t1")
            store.put(subject="待核实", body="网关可能改过端口", trust="claimed", source="t2")
            session = _make_session("s1", "证书什么时候到期")
            agent_def = AgentDefinition(agent_id="main", name="main", role="assistant",
                                        tools=["memory_search", "memory_note"])
            prompt = build_system_prompt(session, agent_def, store)
            self.assertIn("相关记忆", prompt)
            self.assertIn("2027-03-24", prompt)
            self.assertIn("memory_search", prompt)
            self.assertNotIn("待核实", prompt)
            # 无记忆时不产生空块
            empty = build_system_prompt(_make_session("s2", "无关任务"), agent_def, MemoryStore(Path(d) / "empty"))
            self.assertNotIn("相关记忆", empty)


class AgentStoreMemoryMigrationTests(unittest.TestCase):
    def test_existing_main_gets_memory_tools(self) -> None:
        with TemporaryDirectory() as d:
            data_dir = Path(d)
            (data_dir / "agents.json").write_text(
                '[{"agent_id":"main","name":"通用助手","role":"assistant",'
                '"tools":["read_file","write_file"]}]',
                encoding="utf-8",
            )
            store = AgentStore(data_dir)
            main = store.get_agent("main")
            self.assertIn("memory_search", main.tools)
            self.assertIn("memory_note", main.tools)
            self.assertIn("read_file", main.tools)


if __name__ == "__main__":
    unittest.main()
