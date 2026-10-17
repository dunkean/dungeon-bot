import sys
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from types import ModuleType, SimpleNamespace

from dungeonbot.builtin_plugins import builtins
from dungeonbot.plugin_registry import Plugin, Registry, check_routes, discover
from dungeonbot_knowledge import Catalog


class RegistryTests(unittest.TestCase):
    def test_builtin_contract_and_legacy_lobby_defaults(self):
        registry = Registry(builtins())
        self.assertEqual(len(registry.plugins), 8)
        self.assertTrue(all(registry.enabled(identifier, {}) for identifier in registry.order))
        self.assertFalse(registry.enabled("missing", {}))
        self.assertFalse(registry.enabled("scenario", {"plugins": {"scenario": False}}))
        self.assertNotIn("knowledge_roots", registry.describe({})[0])
        self.assertNotIn("routers", registry.describe({})[0])

    def test_dependencies_cycles_duplicate_ids_api_versions_and_unknown_flags(self):
        first = Plugin("a", "A")
        second = Plugin("b", "B", requires=("a",))
        registry = Registry([second, first])
        self.assertEqual(registry.order, ["a", "b"])
        with self.assertRaises(ValueError):
            registry.validate({"a": False})
        registry.validate({"a": False, "b": False})
        self.assertFalse(registry.enabled("b", {"plugins": {"a": False}}))
        for plugins in [[first, first], [replace(first, api_version=2)], [replace(first, requires=("b",)), second], [second]]:
            with self.assertRaises(ValueError):
                Registry(plugins)
        for flags in ({"unknown": True}, {"a": "false"}, {"a": 1}):
            with self.assertRaises(ValueError):
                registry.validate(flags)

    def test_entrypoint_installs_extension_without_editing_builtins(self):
        point = SimpleNamespace(name="external", load=lambda: lambda: Plugin("external", "External", default_enabled=False))
        registry = discover([Plugin("core-addon", "Existing")], points=[point])
        self.assertIn("external", registry.plugins)
        self.assertFalse(registry.enabled("external", {}))
        self.assertTrue(registry.enabled("external", {"plugins": {"external": True}}))

    def test_data_provider_roots_and_no_game_installation(self):
        empty = Registry([Plugin("generic-feature", "Game independent")])
        self.assertEqual(Catalog(roots=empty.knowledge_roots).list(), [])
        installed = Registry(builtins())
        catalog = Catalog(roots=installed.knowledge_roots)
        self.assertEqual(catalog.default_id(), "dnd5e-srd-2024")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            Catalog(roots=installed.knowledge_roots * 2)

    def test_extension_routes_cannot_shadow_the_core_or_another_extension(self):
        row = SimpleNamespace(path="/api/v1/session", methods={"GET"})
        with self.assertRaises(ValueError):
            check_routes([row], [row])
        with self.assertRaises(ValueError):
            check_routes([], [row, row])
        check_routes([row], [SimpleNamespace(path=row.path, methods={"POST"})])


class LifecycleTests(unittest.TestCase):
    def test_ordered_startup_shutdown_and_hook_failure_isolation(self):
        # These fixture coroutines deliberately perform no I/O. Stepping them
        # also works in Windows sandboxes where asyncio's socketpair is denied.
        coroutine = self.exercise()
        try:
            coroutine.send(None)
        except StopIteration:
            pass
        else:
            self.fail("The pure lifecycle fixture unexpectedly suspended")
        finally:
            coroutine.close()

    async def exercise(self):
        module = ModuleType("dungeonbot_plugin_fixture")
        log = []
        @asynccontextmanager
        async def lifecycle(app):
            log.append("start")
            try:
                yield
            finally:
                log.append("stop")
        async def bad(db, session, text, **kwargs):
            db.ops.append("rollback-me")
            raise ValueError("must not roll back accepted transcript")
        async def good(db, session, text, **kwargs):
            db.ops.append(text)
        module.lifecycle, module.bad, module.good = lifecycle, bad, good
        sys.modules[module.__name__] = module
        class DB:
            ops = ["accepted-transcript"]
            @asynccontextmanager
            async def begin_nested(self):
                previous = list(self.ops)
                try:
                    yield
                except Exception:
                    self.ops = previous
                    raise
        try:
            registry = Registry([Plugin("bad", "Bad", transcript_hook=module.__name__ + ":bad"),
                Plugin("good", "Good", transcript_hook=module.__name__ + ":good", lifespan=module.__name__ + ":lifecycle")])
            db = DB()
            session = SimpleNamespace(settings_json={})
            utterance = SimpleNamespace(text="corrected text", raw_text="old text")
            async with registry.running(None):
                self.assertEqual(log, ["start"])
                await registry.transcript(db, session, utterance)
                self.assertEqual(db.ops, ["accepted-transcript", "corrected text"])
                session.settings_json = {"plugins": {"good": False, "bad": False}}
                await registry.transcript(db, session, utterance)
                self.assertEqual(len(db.ops), 2)
            self.assertEqual(log, ["start", "stop"])
        finally:
            del sys.modules[module.__name__]


if __name__ == "__main__":
    unittest.main()
