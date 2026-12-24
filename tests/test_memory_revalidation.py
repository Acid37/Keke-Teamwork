"""记忆重验与角色写入边界测试。"""

from __future__ import annotations

import asyncio
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.memory import DEFAULT_MAX_AGE, MemoryStore
from backend.prompt_builder import build_system_prompt
from backend.tools.memory import MemoryNoteTool, MemoryReverifyTool, MemorySearchTool
from backend.types import AgentDefinition, AgentPermissions, Phase, Session, ToolContext


def _make_store(tmp: TemporaryDirectory) -> MemoryStore:
    return MemoryStore(Path(tmp.name))


def _make_session(session_id: str = "s1", message: str = "") -> Session:
    return Session(
        id=session_id,
        work_dir=Path("/tmp"),
        phase=Phase.READY,
        messages=[{"role": "user", "content": message}] if message else [],
    )


def _make_ctx(store: MemoryStore, *, permissions: AgentPermissions | None = None,
              agent_id: str = "main", session_id: str = "s1") -> ToolContext:
    return ToolContext(
        session=_make_session(session_id), work_dir=Path("/tmp"),
        memory_store=store, agent_permissions=permissions, agent_id=agent_id,
    )


class MemoryRevalidationStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self._store = _make_store(self._tmp)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_confirmed_reverify_refreshes_timestamp_and_keeps_audit(self) -> None:
        e = self._store.put(
            subject="443 网关", body="网关监听 443", scope="host:hk",
            trust="observed", source="task:1:files.changed", author="system",
        )
        self.assertAlmostEqual(e.verified_at, e.created_at)
        old = e.verified_at
        time.sleep(0.01)
        updated = self._store.reverify(
            e.id, outcome="confirmed", evidence="ss -lntp | grep :443",
            source="task:2:console", author="agent:main@2",
        )
        self.assertIsNotNone(updated)
        self.assertGreater(updated.verified_at, old)
        self.assertEqual(updated.status, "confirmed")
        ev = self._store.journal()[-1]
        self.assertEqual(ev["op"], "reverify")
        self.assertEqual(ev["outcome"], "confirmed")
        self.assertEqual(ev["evidence"], "ss -lntp | grep :443")
        self.assertEqual(ev["author"], "agent:main@2")
        self.assertEqual(MemoryStore(Path(self._tmp.name)).get(e.id).verified_at, updated.verified_at)

    def test_stale_entry_hidden_by_default_but_searchable(self) -> None:
        e = self._store.put(
            subject="网关端口", body="监听 8443", scope="host:hk",
            trust="observed", source="task:1", author="system",
        )
        updated = self._store.reverify(
            e.id, outcome="stale", evidence="curl https://host:8443 超时",
            source="task:2", author="agent:main@2",
        )
        self.assertEqual(updated.status, "stale")
        self.assertTrue(MemoryStore.is_stale(updated))
        self.assertEqual(self._store.search("网关"), [])
        self.assertEqual(len(self._store.search("网关", include_stale=True)), 1)
        self.assertEqual([x.id for x in self._store.stale_entries()], [e.id])

    def test_stale_entry_can_be_archived_or_reconfirmed(self) -> None:
        """stale 不是终态：可作废归档，也可凭证据恢复 confirmed。"""
        e1 = self._store.put(subject="旧端口", body="8443", scope="host:hk",
                             trust="observed", source="task:1")
        e2 = self._store.put(subject="新端口", body="443", scope="host:hk",
                             trust="observed", source="task:1")
        self._store.reverify(e1.id, outcome="stale", evidence="临时不可达", source="task:2")
        self._store.reverify(e2.id, outcome="stale", evidence="临时不可达", source="task:2")
        self.assertEqual(len(self._store.stale_entries()), 2)

        archived = self._store.reverify(
            e1.id, outcome="contradicted", evidence="已被新条目取代，pid 已变化",
            source="task:3", author="agent:main@3",
        )
        self.assertEqual(archived.status, "superseded")
        self.assertEqual([x.id for x in self._store.stale_entries()], [e2.id])
        # superseded 是终态，不能再改
        self.assertIsNone(self._store.reverify(e1.id, outcome="confirmed", evidence="x"))

        restored = self._store.reverify(
            e2.id, outcome="confirmed", evidence="重新探测 443 返回 200",
            source="task:3", author="agent:main@3",
        )
        self.assertEqual(restored.status, "confirmed")
        self.assertIsNotNone(restored.verified_at)
        self.assertEqual([x.id for x in self._store.search("端口")], [e2.id])
        self.assertEqual(self._store.stale_entries(), [])
        outcomes = [ev["outcome"] for ev in self._store.journal() if "outcome" in ev]
        self.assertEqual(outcomes, ["stale", "stale", "contradicted", "confirmed"])

    def test_contradicted_entry_superseded_with_evidence(self) -> None:
        e = self._store.put(
            subject="网关端口", body="监听 8443", scope="host:hk",
            trust="observed", source="task:1", author="system",
        )
        updated = self._store.reverify(
            e.id, outcome="contradicted", evidence="安全组已删除 8443，443 已放通",
            source="task:2", author="agent:main@2",
        )
        self.assertEqual(updated.status, "superseded")
        self.assertEqual(self._store.list_entries(), [])
        self.assertEqual(len(self._store.list_entries(include_superseded=True)), 1)
        ev = self._store.journal()[-1]
        self.assertEqual(ev["outcome"], "contradicted")
        self.assertIn("8443", ev["evidence"])

    def test_expired_confirmed_needs_revalidation(self) -> None:
        e = self._store.put(
            subject="证书", body="Let's Encrypt 有效", scope="host:hk",
            trust="observed", source="task:1", author="system",
        )
        # 模拟超过复核期限
        self._store._append({"op": "reverify", "outcome": "confirmed", "entry": {
            "id": e.id, "status": "confirmed",
            "verified_at": time.time() - DEFAULT_MAX_AGE - 60,
        }})
        stale = self._store.get(e.id)
        self.assertTrue(MemoryStore.is_stale(stale))
        self.assertEqual(self._store.search("证书"), [])
        self.assertEqual([x.id for x in self._store.stale_entries()], [e.id])

    def test_reverify_requires_evidence_for_invalidating_outcomes(self) -> None:
        e = self._store.put(subject="端口", body="443", trust="observed", source="task:1")
        with self.assertRaises(ValueError):
            self._store.reverify(e.id, outcome="stale")
        with self.assertRaises(ValueError):
            self._store.reverify(e.id, outcome="contradicted")
        with self.assertRaises(ValueError):
            self._store.reverify(e.id, outcome="unknown", evidence="x")

    def test_independent_reverify_promotes_claimed(self) -> None:
        e = self._store.put(subject="暗号", body="星穹979", trust="claimed", source="task:1")
        self.assertEqual(e.status, "provisional")
        updated = self._store.reverify(
            e.id, outcome="confirmed", evidence="现场核对一致",
            source="task:2:console", author="agent:main@2",
        )
        self.assertEqual(updated.status, "confirmed")
        self.assertEqual(updated.trust, "derived")
        self.assertEqual(updated.observations, 2)


class MemoryRoleBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self._store = _make_store(self._tmp)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def _seed(self) -> str:
        e = self._store.put(
            subject="443 网关", body="网关监听 443", scope="host:hk",
            trust="observed", source="task:0:files.changed", author="system",
        )
        return e.id

    async def test_main_without_permissions_can_note_and_reverify(self) -> None:
        entry_id = await self._seed()
        ctx = _make_ctx(self._store, permissions=None, agent_id="main", session_id="s9")
        ok, _ = await MemoryNoteTool(ctx).execute(subject="巡检", body="网关正常", scope="host:hk")
        self.assertTrue(ok)
        ok, msg = await MemoryReverifyTool(ctx).execute(
            entry_id=entry_id, outcome="confirmed", evidence="curl -I https://keke.cuteacid.com",
        )
        self.assertTrue(ok, msg)
        note = self._store.search("巡检", scope="host:hk", include_provisional=True)[0]
        self.assertEqual(note.author, "agent:main@s9")
        self.assertTrue(note.source.startswith("task:s9:main"))

    async def test_read_only_role_cannot_write_or_reverify(self) -> None:
        entry_id = await self._seed()
        ctx = _make_ctx(self._store, permissions=AgentPermissions(memory_write="none"),
                        agent_id="auditor", session_id="s2")
        ok, msg = await MemoryNoteTool(ctx).execute(subject="猜测", body="端口可能关了")
        self.assertFalse(ok)
        self.assertIn("memory_write=none", msg)
        ok, msg = await MemoryReverifyTool(ctx).execute(
            entry_id=entry_id, outcome="stale", evidence="猜的",
        )
        self.assertFalse(ok)
        self.assertIn("memory_write=none", msg)
        self.assertEqual(len(self._store.list_entries()), 1)

    async def test_claimed_role_can_note_but_not_reverify(self) -> None:
        entry_id = await self._seed()
        ctx = _make_ctx(self._store, permissions=AgentPermissions(memory_write="claimed"),
                        agent_id="planner", session_id="s3")
        ok, _ = await MemoryNoteTool(ctx).execute(subject="方案", body="先备份", kind="decision")
        self.assertTrue(ok)
        ok, msg = await MemoryReverifyTool(ctx).execute(
            entry_id=entry_id, outcome="confirmed", evidence="ss -lntp",
        )
        self.assertFalse(ok)
        self.assertIn("memory_write=claimed", msg)
        self.assertEqual(self._store.get(entry_id).status, "confirmed")

    async def test_observed_role_and_scope_whitelist(self) -> None:
        entry_id = await self._seed()
        perms = AgentPermissions(memory_write="observed", memory_scopes=["host:hk"])
        ctx = _make_ctx(self._store, permissions=perms, agent_id="ops", session_id="s4")
        ok, msg = await MemoryReverifyTool(ctx).execute(
            entry_id=entry_id, outcome="confirmed", evidence="ss -lntp | grep 443",
        )
        self.assertTrue(ok, msg)
        ok, msg = await MemoryNoteTool(ctx).execute(subject="外部", body="另一台", scope="host:other")
        self.assertFalse(ok)
        self.assertIn("scope=host:other", msg)
        ok, _ = await MemoryNoteTool(ctx).execute(subject="本机", body="443 正常", scope="host:hk/app")
        self.assertTrue(ok)

    async def test_memory_search_can_list_stale(self) -> None:
        entry_id = await self._seed()
        ctx = _make_ctx(self._store, agent_id="main", session_id="s5")
        await MemoryReverifyTool(ctx).execute(
            entry_id=entry_id, outcome="stale", evidence="临时无法连通",
        )
        ok, msg = await MemorySearchTool(ctx).execute(only_stale=True)
        self.assertTrue(ok)
        self.assertIn("待重验", msg)
        self.assertIn(entry_id, msg)
        ok, msg = await MemorySearchTool(ctx).execute(query="443")
        self.assertIn("没有相关记忆", msg)
        ok, msg = await MemorySearchTool(ctx).execute(query="443", include_stale=True)
        self.assertIn("待重验", msg)


class MemoryReverifyPromptTests(unittest.TestCase):
    def test_reverify_hint_only_for_roles_with_tool(self) -> None:
        with TemporaryDirectory() as d:
            store = MemoryStore(Path(d))
            store.put(subject="证书", body="有效至 2027-03-24", trust="observed", source="t1")
            session = _make_session("s1", "证书状态")
            with_tool = AgentDefinition(agent_id="main", name="main", role="assistant",
                                        tools=["memory_search", "memory_note", "memory_reverify"])
            without_tool = AgentDefinition(agent_id="auditor", name="审查", role="reviewer",
                                           tools=["memory_search"])
            self.assertIn("memory_reverify", build_system_prompt(session, with_tool, store))
            self.assertNotIn("memory_reverify", build_system_prompt(session, without_tool, store))
            self.assertIn("复核于", build_system_prompt(session, without_tool, store))


if __name__ == "__main__":
    unittest.main()
