"""Plugin API v1. Pure registry: no HTTP, database, GPU or framework imports."""
import importlib
import logging
import re
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, dataclass
from importlib.metadata import entry_points

API_VERSION = 1


def resolve(reference):
    if not isinstance(reference, str):
        return reference
    module, attribute = reference.split(":", 1)
    return getattr(importlib.import_module(module), attribute)


def check_routes(existing, additions):
    occupied = {(row.path, method) for row in existing for method in (getattr(row, "methods", None) or ())}
    for row in additions:
        if not getattr(row, "methods", None):
            raise ValueError("Plugin API v1 supports HTTP routes only")
        for method in getattr(row, "methods", None) or ():
            key = (row.path, method)
            if key in occupied:
                raise ValueError("Plugin route collides with an existing route: " + method + " " + row.path)
            occupied.add(key)


@dataclass(frozen=True)
class Plugin:
    id: str
    name: str
    version: str = "1.0.0"
    api_version: int = API_VERSION
    description: str = ""
    default_enabled: bool = True
    requires: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    panels: tuple[str, ...] = ()
    routers: tuple[str, ...] = ()
    transcript_hook: str | None = None
    lifespan: str | None = None
    knowledge_roots: tuple[str, ...] = ()

    def public(self):
        data = asdict(self)
        # Paths and Python imports are operator details, not client controls.
        for key in ("routers", "transcript_hook", "lifespan", "knowledge_roots"):
            data.pop(key)
        return data


class Registry:
    def __init__(self, plugins):
        self.plugins: dict[str, Plugin] = {}
        for plugin in plugins:
            if not isinstance(plugin, Plugin) or plugin.api_version != API_VERSION:
                raise ValueError("Unsupported DungeonBot plugin API")
            if not re.fullmatch(r"[a-z][a-z0-9.-]{0,79}", plugin.id) or plugin.id in self.plugins:
                raise ValueError("Invalid or duplicate plugin identifier")
            self.plugins[plugin.id] = plugin
        self.order: list[str] = []
        visiting = set()

        def visit(identifier):
            if identifier in visiting:
                raise ValueError("Cyclic plugin dependencies")
            if identifier in self.order:
                return
            if identifier not in self.plugins:
                raise ValueError("Missing plugin dependency: " + identifier)
            visiting.add(identifier)
            for dependency in self.plugins[identifier].requires:
                visit(dependency)
            visiting.remove(identifier)
            self.order.append(identifier)
        for identifier in self.plugins:
            visit(identifier)
        self.validate({})

    def enabled(self, identifier, settings):
        plugin = self.plugins.get(identifier)
        if not plugin:
            return False
        configured = settings.get("plugins", {}).get(identifier, plugin.default_enabled)
        return configured is True and all(self.enabled(dep, settings) for dep in plugin.requires)

    def validate(self, overrides):
        if any(key not in self.plugins or type(value) is not bool for key, value in overrides.items()):
            raise ValueError("Plugin inconnu ou drapeau d’activation invalide")
        settings = {"plugins": overrides}
        for identifier, plugin in self.plugins.items():
            requested = overrides.get(identifier, plugin.default_enabled)
            if requested and any(not self.enabled(dep, settings) for dep in plugin.requires):
                raise ValueError("Activez les plugins requis ou désactivez d’abord : " + plugin.name)

    def describe(self, settings):
        return [{**self.plugins[key].public(), "enabled": self.enabled(key, settings)} for key in self.order]

    @property
    def knowledge_roots(self):
        return tuple(path for key in self.order for path in self.plugins[key].knowledge_roots)

    @asynccontextmanager
    async def running(self, app):
        async with AsyncExitStack() as stack:
            for key in self.order:
                if self.plugins[key].lifespan:
                    await stack.enter_async_context(resolve(self.plugins[key].lifespan)(app))
            yield

    async def transcript(self, db, session, utterance):
        for key in self.order:
            hook = self.plugins[key].transcript_hook
            if not hook or not self.enabled(key, session.settings_json):
                continue
            # A broken extension cannot roll back the accepted transcript.
            try:
                async with db.begin_nested():
                    await resolve(hook)(db, session, utterance.text or utterance.raw_text, utterance=utterance)
            except Exception as error:
                logging.getLogger(__name__).warning("Plugin %s hook failed (%s)", key, type(error).__name__)


def discover(builtins, points=None):
    plugins = list(builtins)
    points = entry_points(group="dungeonbot.plugins") if points is None else points
    for point in sorted(points, key=lambda p: p.name):
        plugins.append(point.load()())
    return Registry(plugins)
