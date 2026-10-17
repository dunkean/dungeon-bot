"""Game-independent turn order. Equal scores use explicit tie-break then ID."""


def ordered(entries):
    return sorted(entries, key=lambda e: (-e["initiative"], -e.get("tie_break", 0), e["id"]))


def advance(entries, active_id, round_number, direction=1):
    rows = ordered(entries)
    if not rows:
        raise ValueError("Ajoutez au moins un combattant")
    ids = [row["id"] for row in rows]
    if active_id not in ids:
        return ids[0], max(1, round_number)
    position = ids.index(active_id) + direction
    if position >= len(ids):
        return ids[0], round_number + 1
    if position < 0:
        return (ids[-1], round_number - 1) if round_number > 1 else (ids[0], 1)
    return ids[position], round_number


def public_state(entries, active_id, round_number, *, manager):
    rows = ordered(entries)
    visible = rows if manager else [row for row in rows if not row.get("hidden")]
    # Do not reveal hidden IDs, scores, names, or even their count to players.
    return {"entries": visible, "active_entry_id": active_id if active_id in {r["id"] for r in visible} else None,
            "round": round_number, "waiting_for_md": bool(active_id and active_id not in {r["id"] for r in visible})}
