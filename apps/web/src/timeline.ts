import type { Event, Utterance } from "./api";
export function applyEvent(rows: Utterance[], event: Event): Utterance[] {
  const incoming = event.payload.utterance;
  if (!incoming) return rows;
  const existing = rows.find(
    (row) => row.utterance_id === incoming.utterance_id,
  );
  if (existing && existing.revision >= incoming.revision) return rows;
  return [
    ...rows.filter((row) => row.utterance_id !== incoming.utterance_id),
    incoming,
  ].sort(
    (a, b) =>
      a.start_ms - b.start_ms || a.utterance_id.localeCompare(b.utterance_id),
  );
}
