import type { Event, Utterance } from "./api";
export type TimelineFilters = {
  query: string;
  category: string;
  person: string;
};
export function snapshotParameters(filters: TimelineFilters) {
  const params = new URLSearchParams();
  if (filters.query.trim()) params.set("q", filters.query.trim());
  if (filters.category !== "ALL") params.set("category", filters.category);
  if (filters.person === "UNKNOWN") params.set("unknown_person", "true");
  else if (filters.person !== "ALL") params.set("person_id", filters.person);
  return params.toString();
}
export function matchesFilters(row: Utterance, filters: TimelineFilters) {
  const query = filters.query.trim().toLocaleLowerCase("fr");
  return (
    !row.superseded_by &&
    (filters.category === "ALL" || row.category === filters.category) &&
    (filters.person === "ALL" ||
      (filters.person === "UNKNOWN"
        ? !row.person_id
        : row.person_id === filters.person)) &&
    (row.text.toLocaleLowerCase("fr").includes(query) ||
      row.raw_text.toLocaleLowerCase("fr").includes(query))
  );
}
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
