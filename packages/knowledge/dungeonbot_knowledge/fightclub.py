"""Import a user's Fight Club 5 character export, not a compendium database.

Format references: exported-character projects linked in docs/PLUGINS.md.
Unknown fields are preserved as data; no imported command or URI is executed.
"""
import hashlib
import re
from xml.etree import ElementTree as ET


def parse_fightclub(raw):
    if not raw or len(raw) > 1_000_000:
        raise ValueError("La fiche XML doit contenir entre 1 octet et 1 Mo")
    try:
        text = raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig")
    except UnicodeError:
        raise ValueError("Exportez la fiche en XML UTF-8 ou UTF-16") from None
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", text, re.I):
        raise ValueError("DTD et entités XML interdites")
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise ValueError("XML Fight Club illisible") from None
    if root.tag not in {"pc", "character", "characters"} or root.get("version", "5") != "5":
        raise ValueError("Un export de personnage Fight Club 5e est requis")
    stack = [(root, 0)]
    count = 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if depth > 30 or count > 10000:
            raise ValueError("Structure XML trop complexe")
        stack.extend((child, depth + 1) for child in node)
    characters = [root] if root.tag == "character" else root.findall("character")
    if len(characters) != 1:
        raise ValueError("Importez une seule fiche de personnage à la fois")
    char = characters[0]
    name = (char.findtext("name") or "").strip()
    if not name or len(name) > 100:
        raise ValueError("Nom du personnage absent ou supérieur à 100 caractères")

    def integer(value, field, minimum=-1000, maximum=10000):
        try:
            number = int(value)
        except (ValueError, TypeError):
            raise ValueError("Valeur numérique invalide : " + field) from None
        if not minimum <= number <= maximum:
            raise ValueError("Valeur hors limites : " + field)
        return number

    abilities = {}
    ability_text = char.findtext("abilities")
    if ability_text:
        parts = ability_text.split(",")
        if len(parts) != 6:
            raise ValueError("La fiche doit déclarer six caractéristiques")
        abilities = dict(zip(("str", "dex", "con", "int", "wis", "cha"),
            [integer(p.strip(), "caractéristique", 0, 100) for p in parts], strict=True))
    explicit = char.findtext("initiativeBonus") or char.findtext("initiative")
    warnings = ["Les champs spécifiques à Fight Club sont conservés. Vérifiez les bonus conditionnels et les effets d’équipement."]
    initiative = integer(explicit, "initiative", -100, 100) if explicit else None
    if initiative is None and "dex" in abilities:
        warnings.append("Le bonus d’initiative proposé est estimé depuis la Dextérité de base ; confirmez-le avant un jet.")
        initiative = (abilities["dex"] - 10) // 2

    def tree(node):
        return {"tag": node.tag, "attributes": dict(node.attrib), "text": (node.text or "").strip(),
                "children": [tree(child) for child in node]}

    classes = [{"name": (c.findtext("name") or "").strip(),
                "level": integer(c.findtext("level") or "1", "niveau", 1, 100)} for c in char.findall("class")]
    return {"schema_version": 1, "format": "fightclub5", "system": "dnd5e", "name": name,
            "race": char.findtext("race/name") or char.findtext("race") or "",
            "background": char.findtext("background/name") or "", "classes": classes,
            "abilities_base": abilities, "initiative_bonus": initiative, "initiative_estimated": not bool(explicit),
            "hp_max": integer(char.findtext("hpMax"), "PV maximum", 0) if char.findtext("hpMax") else None,
            "fields": tree(char), "warnings": warnings,
            "source_sha256": hashlib.sha256(raw).hexdigest()}
