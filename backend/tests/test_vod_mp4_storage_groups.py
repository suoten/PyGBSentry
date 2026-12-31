from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, mock


class DummyDB:
    async def execute(self, *args, **kwargs):
        raise RuntimeError("database query intentionally skipped")


def _node(node_id, storage_group=None):
    return SimpleNamespace(id=node_id, mp4_storage_group=storage_group)


class TestMp4StorageGroupFilter:
    def test_runtime_node_preserves_storage_group(self):
        from app.core.media_nodes_db import _to_runtime

        source = SimpleNamespace(
            id="node-a",
            ip="127.0.0.1",
            public_ip="127.0.0.1",
            stream_ip="127.0.0.1",
            http_port=8080,
            rtp_proxy_port=30000,
            decrypted_secret="plain-secret",
            mp4_storage_group="shared-a",
            is_online=True,
        )
        runtime = _to_runtime(source)
        assert runtime.mp4_storage_group == "shared-a"

    def test_explicit_group_matches_only_exactly_assigned_nodes(self):
        from app.core.media_nodes_db import filter_mp4_storage_nodes

        nodes = [_node("a", "shared-a"), _node("b", "shared-b"), _node("c", None)]
        result = filter_mp4_storage_nodes(nodes, "shared-a")
        assert [node.id for node in result] == ["a"]

    def test_legacy_fallback_allows_only_one_ungrouped_node(self):
        from app.core.media_nodes_db import filter_mp4_storage_nodes

        single = [_node("single")]
        multiple = [_node("one"), _node("two")]
        assert [node.id for node in filter_mp4_storage_nodes(single, None)] == ["single"]
        assert filter_mp4_storage_nodes(multiple, None) == []

    def test_explicit_group_does_not_fall_back_to_ungrouped_node(self):
        from app.core.media_nodes_db import filter_mp4_storage_nodes

        assert filter_mp4_storage_nodes([_node("legacy")], "shared") == []


class TestMp4CandidateNodeScheduling(IsolatedAsyncioTestCase):
    async def test_scheduler_only_checks_candidate_nodes(self):
        from app.core import media_nodes_db as mod

        node_a = mod.RuntimeMediaNode("a", "127.0.0.1", 80, 30000, "127.0.0.1", 80, "secret")
        node_b = mod.RuntimeMediaNode("b", "127.0.0.2", 81, 30001, "127.0.0.2", 81, "secret")

        async def fake_health(node):
            return node, 1 if node.id == "b" else 0, True

        with mock.patch.object(mod, "list_db_media_nodes", new=mock.AsyncMock(return_value=[node_a, node_b])):
            with mock.patch.object(mod, "_async_get_stream_count", side_effect=fake_health):
                selected = await mod.select_best_db_node(DummyDB(), candidate_node_ids=["b"])

        self.assertIsNotNone(selected)
        self.assertEqual(selected.id, "b")

    async def test_scheduler_keeps_embedded_candidate_when_external_nodes_are_filtered(self):
        from app.core import media_nodes_db as mod

        embedded = mod.RuntimeMediaNode("embedded", "127.0.0.1", 80, 30000, "127.0.0.1", 80, "secret")
        external_db_node = SimpleNamespace(id="external")

        class CandidateDB:
            async def execute(self, *args, **kwargs):
                return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [external_db_node]))

        async def fake_health(node):
            return node, 0, True

        with mock.patch.object(mod, "list_db_media_nodes", new=mock.AsyncMock(return_value=[embedded])):
            with mock.patch.object(mod, "_async_get_stream_count", side_effect=fake_health):
                selected = await mod.select_best_db_node(CandidateDB(), candidate_node_ids=["embedded"])

        self.assertIsNotNone(selected)
        self.assertEqual(selected.id, "embedded")

    async def test_scheduler_fallback_cannot_reintroduce_out_of_group_node(self):
        from app.core import media_nodes_db as mod

        node_a = mod.RuntimeMediaNode("a", "127.0.0.1", 80, 30000, "127.0.0.1", 80, "secret")
        node_b = mod.RuntimeMediaNode("b", "127.0.0.2", 81, 30001, "127.0.0.2", 81, "secret")
        list_nodes = mock.AsyncMock(side_effect=[[node_a], [node_a, node_b]])

        async def fake_health(node):
            if node.id == "a":
                return node, 999999, False
            return node, 0, True

        with mock.patch.object(mod, "list_db_media_nodes", new=list_nodes):
            with mock.patch.object(mod, "_async_get_stream_count", side_effect=fake_health):
                selected = await mod.select_best_db_node(DummyDB(), candidate_node_ids=["a"])

        self.assertIsNone(selected)


if __name__ == "__main__":
    import unittest

    unittest.main()


class TestMp4PreferredNodeFailover(IsolatedAsyncioTestCase):
    async def test_healthy_active_node_is_preferred(self):
        from app.core import media_nodes_db as mod

        active = mod.RuntimeMediaNode("active", "127.0.0.1", 80, 30000, "127.0.0.1", 80, "secret")
        scheduler = mock.AsyncMock(return_value=active)
        with mock.patch.object(mod, "select_best_db_node", new=scheduler):
            selected = await mod.select_mp4_storage_node(
                DummyDB(),
                candidate_node_ids=["active", "standby"],
                preferred_node_id="active",
            )

        self.assertIs(selected, active)
        scheduler.assert_awaited_once_with(mock.ANY, candidate_node_ids=["active"])

    async def test_unhealthy_active_node_fails_over_within_storage_group(self):
        from app.core import media_nodes_db as mod

        standby = mod.RuntimeMediaNode("standby", "127.0.0.2", 81, 30001, "127.0.0.2", 81, "secret")
        scheduler = mock.AsyncMock(side_effect=[None, standby])
        db = DummyDB()
        with mock.patch.object(mod, "select_best_db_node", new=scheduler):
            selected = await mod.select_mp4_storage_node(
                db,
                candidate_node_ids=["active", "standby"],
                preferred_node_id="active",
            )

        self.assertIs(selected, standby)
        self.assertEqual(scheduler.await_args_list[0].kwargs["candidate_node_ids"], ["active"])
        self.assertEqual(scheduler.await_args_list[1].kwargs["candidate_node_ids"], ["active", "standby"])

    async def test_preferred_node_outside_storage_group_is_never_probed(self):
        from app.core import media_nodes_db as mod

        standby = mod.RuntimeMediaNode("standby", "127.0.0.2", 81, 30001, "127.0.0.2", 81, "secret")
        scheduler = mock.AsyncMock(return_value=standby)
        with mock.patch.object(mod, "select_best_db_node", new=scheduler):
            selected = await mod.select_mp4_storage_node(
                DummyDB(),
                candidate_node_ids=["standby"],
                preferred_node_id="outside-group",
            )

        self.assertIs(selected, standby)
        scheduler.assert_awaited_once_with(mock.ANY, candidate_node_ids=["standby"])
