"""Built-in extensions use exactly the same contract as installed plugins."""
from functools import lru_cache
from pathlib import Path

from .plugin_registry import Plugin, discover


def builtins():
    return (
        Plugin("gm-assistant", "Assistant du MD", description="Mémoire sourcée, briefing, lexique et bilans privés à valider.",
            capabilities=("gm.assistant", "gm.memory.manage", "person.memory.read"), panels=("lobby",),
            routers=("dungeonbot.copilot:router",)),
        Plugin("scenario", "Suivi de scénario", description="Documents privés, scènes et préparatifs du MD.",
            capabilities=("gm.scenario",), panels=("lobby",), routers=("dungeonbot.scenarios:router",)),
        Plugin("private-messages", "Messages privés", description="Échanges privés entre un joueur et le MD, avec accusés de lecture.",
            capabilities=("gm.message.send", "person.message.send", "person.message.read"), panels=("lobby",), routers=("dungeonbot.messages:router",)),
        Plugin("knowledge", "Références documentaires", description="Agents documentaires parallèles à la transcription.",
            capabilities=("session.transcript.read", "session.references.publish"), panels=("lobby", "timeline"),
            routers=("dungeonbot.knowledge:router",), transcript_hook="dungeonbot.knowledge:on_transcript",
            lifespan="dungeonbot.knowledge:running_agents"),
        Plugin("system.dnd5e", "D&D 5e · SRD", description="Bases SRD 5.2.1 et 2014, citations et recherche.",
            capabilities=("knowledge.bases",),
            knowledge_roots=(str(Path(__file__).resolve().parents[3] / "knowledge/systems"),)),
        Plugin("initiative", "Initiative", description="Ordre des tours, rounds et combattants masqués.",
            capabilities=("gm.combat.manage", "session.combat.read"), panels=("lobby",), routers=("dungeonbot.initiative:router",)),
        Plugin("character-sheets", "Fiches de personnage", description="Fiches privées du joueur et du MD.",
            capabilities=("person.sheet.read", "gm.sheet.read"), panels=("lobby",), routers=("dungeonbot.sheets:router",)),
        Plugin("import.fightclub", "Import Fight Club 5e", description="Importer un personnage XML exporté depuis Fight Club 5e.",
            requires=("character-sheets", "system.dnd5e"), capabilities=("person.sheet.import",),
            routers=("dungeonbot.sheets:import_router",)),
    )


@lru_cache(maxsize=1)
def installed():
    return discover(builtins())


def registry_for(db):
    return db.info.get("plugins") or installed()


@lru_cache(maxsize=1)
def game_catalog():
    from dungeonbot_knowledge import Catalog
    return Catalog(roots=installed().knowledge_roots)


def catalog_for(db):
    from dungeonbot_knowledge import Catalog
    registry = registry_for(db)
    return game_catalog() if registry is installed() else Catalog(roots=registry.knowledge_roots)


def base_plugin(registry, base_id):
    """Resolve a data provider by its directories, with no game-name switch."""
    from dungeonbot_knowledge import Catalog
    for identifier in registry.order:
        plugin = registry.plugins[identifier]
        if plugin.knowledge_roots and base_id in Catalog(roots=plugin.knowledge_roots).bases:
            return identifier
    return None


def knowledge_active(db, session):
    registry = registry_for(db)
    owner = base_plugin(registry, session.knowledge_base_id) if session.knowledge_base_id else None
    return registry.enabled("knowledge", session.settings_json) and bool(owner and registry.enabled(owner, session.settings_json))
