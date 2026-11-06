import { useEffect, useState, useRef } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, APIError, type Event, type Utterance } from "./api";
import type {
  TimelineCursor,
  TimelineSnapshot,
} from "../../../packages/contracts/generated";
import {
  applyEvent,
  matchesFilters,
  snapshotParameters,
  type TimelineFilters,
} from "./timeline";
import {
  calibrationKey,
  clientTuningKey,
  normalizeCalibration,
  pickClientTuning,
} from "./tableTypes";

/** Atomic snapshot then sequenced replay; never rebuild a long session from event zero. */
export function useTimeline(id: string, filters: TimelineFilters) {
  const client = useQueryClient();
  const parameters = snapshotParameters(filters);
  const queryKey = ["timeline", id, parameters];
  const scope = useRef(0);
  const query = useQuery<Utterance[]>({
    queryKey,
    queryFn: async () =>
      (await api<TimelineSnapshot>(`/sessions/${id}/snapshot?${parameters}`))
        .utterances,
    enabled: false,
  });
  const [connection, setConnection] = useState("Connexion…");
  const [gap, setGap] = useState("");
  const [cursor, setCursor] = useState<TimelineCursor | null>(null);
  const [total, setTotal] = useState(0);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [privacyEpoch, setPrivacyEpoch] = useState(0);
  const [privacySeq, setPrivacySeq] = useState(0);
  useEffect(() => {
    scope.current++;
    setCursor(null);
    setLoadingOlder(false);
    let cancelled = false;
    let socket: WebSocket | null = null;
    let retry: ReturnType<typeof setTimeout> | null = null;
    let lastSeq = 0;
    let needSnapshot = true;
    async function connect() {
      try {
        if (needSnapshot) {
          const snapshot = await api<TimelineSnapshot>(
            `/sessions/${id}/snapshot?${parameters}`,
          );
          if (cancelled) return;
          client.setQueryData(queryKey, snapshot.utterances);
          setCursor(snapshot.older_cursor);
          setTotal(snapshot.total_visible);
          lastSeq = snapshot.session_seq;
          needSnapshot = false;
        }
        const { ticket } = await api<{ ticket: string }>(
          `/sessions/${id}/tickets`,
          "POST",
          { purpose: "events" },
        );
        if (cancelled) return;
        const ws = new WebSocket(
          `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/v1/sessions/${id}/events?ticket=${ticket}&after_seq=${lastSeq}`,
        );
        socket = ws;
        ws.onopen = () => setConnection("Transcription connectée");
        ws.onmessage = ({ data }) => {
          if (cancelled) return;
          try {
            const message = JSON.parse(data);
            if (message.type === "heartbeat") return;
            if (message.type === "resync_required") {
              needSnapshot = true;
              ws.close();
              return;
            }
            const event = message as Event;
            if (
              event.schema_version !== 1 ||
              !Number.isSafeInteger(event.session_seq) ||
              event.session_id !== id ||
              !event.payload
            )
              throw new Error("Événement incompatible");
            if (event.session_seq <= lastSeq) return;
            if (event.session_seq !== lastSeq + 1) {
              needSnapshot = true;
              setConnection("Relecture du journal…");
              ws.close();
              return;
            }
            lastSeq = event.session_seq;
            if (event.event_type === "table.tuning") {
              // Live tuning change: phones pick up their capture / voice-question fields.
              const payload = event.payload as Record<string, unknown>;
              client.setQueryData(
                clientTuningKey(id),
                pickClientTuning(payload.client ?? payload.tuning),
              );
              client.invalidateQueries({ queryKey: ["table-tuning", id] });
              client.invalidateQueries({ queryKey: ["table-status", id] });
            }
            if (event.event_type === "table.calibration") {
              client.setQueryData(
                calibrationKey(id),
                normalizeCalibration(event.payload),
              );
            }
            // Lobby chat: the event carries no content (whispers must not leak); refetch instead.
            if (event.event_type === "chat.message")
              client.invalidateQueries({ queryKey: ["chat", id] });
            if (event.event_type === "roster.changed")
              client.invalidateQueries({ queryKey: ["roster", id] });
            if (event.event_type.startsWith("knowledge.")) {
              client.invalidateQueries({ queryKey: ["knowledge", id] });
            }
            if (event.event_type.startsWith("utterance")) {
              client.invalidateQueries({ queryKey: ["copilot", id] });
              client.invalidateQueries({ queryKey: ["memories", id] });
            }
            if (
              event.event_type === "audio.deleted" ||
              (event.event_type === "consent.withdrawn" &&
                ["capture", "session_audio"].includes(
                  String(event.payload.scope),
                ))
            ) {
              client.removeQueries({ queryKey: ["retained-audio", id] });
              client.removeQueries({ queryKey: ["copilot", id] });
              client.removeQueries({ queryKey: ["memories", id] });
              setPrivacySeq(event.session_seq);
              setPrivacyEpoch((epoch) => epoch + 1);
            }
            if (event.event_type === "privacy.erased") {
              client.removeQueries({ queryKey: ["knowledge", id] });
              client.removeQueries({ queryKey: ["copilot", id] });
              client.removeQueries({ queryKey: ["memories", id] });
              needSnapshot = true;
              scope.current++;
              setCursor(null);
              setLoadingOlder(false);
              setPrivacySeq(event.session_seq);
              client.setQueryData(queryKey, []);
              client.removeQueries({ queryKey: ["revisions", id] });
              client.invalidateQueries({ queryKey: ["session", id] });
              setPrivacyEpoch((epoch) => epoch + 1);
              ws.close();
              return;
            }
            client.setQueryData<Utterance[]>(queryKey, (rows) => {
              const before = rows || [];
              return applyEvent(before, event).filter((row) =>
                matchesFilters(row, filters),
              );
            });
            if (event.event_type === "audio.gap")
              setGap(
                "Trou audio connu : " +
                  (event.payload.reason || "interruption du worker"),
              );
            // Events come in bursts: restarting the fetch on each one would discard every response
            // until the burst ends, and the status on screen would stay stale for seconds.
            if (
              !event.event_type.startsWith("utterance") &&
              event.event_type !== "chat.message"
            )
              client.invalidateQueries(
                { queryKey: ["session", id] },
                { cancelRefetch: false },
              );
          } catch {
            needSnapshot = true;
            setConnection("Flux incompatible · nouvelle vue demandée");
            ws.close();
          }
        };
        ws.onclose = (event) => {
          if (cancelled) return;
          if ([4401, 4403].includes(event.code)) {
            client.removeQueries({ queryKey: ["timeline", id] });
            setConnection("Accès révoqué ou connexion expirée");
            return;
          }
          setConnection("Déconnecté · relecture à la reconnexion");
          retry = setTimeout(connect, 1000);
        };
      } catch (error) {
        if (cancelled) return;
        setConnection((error as Error).message);
        if (
          error instanceof APIError &&
          [401, 403, 404].includes(error.status)
        ) {
          client.removeQueries({ queryKey: ["timeline", id] });
          return;
        }
        retry = setTimeout(connect, 2000);
      }
    }
    connect();
    return () => {
      cancelled = true;
      scope.current++;
      socket?.close();
      if (retry) clearTimeout(retry);
      client.removeQueries({
        queryKey,
        exact: true,
        predicate: (entry) => entry.getObserversCount() === 0,
      });
    };
  }, [id, client, parameters]);
  async function loadOlder() {
    if (!cursor || loadingOlder) return;
    setLoadingOlder(true);
    const epoch = scope.current;
    try {
      const page = await api<TimelineSnapshot>(
        `/sessions/${id}/snapshot?${parameters}&before_ms=${cursor.start_ms}&before_id=${cursor.utterance_id}`,
      );
      if (epoch !== scope.current) return;
      client.setQueryData<Utterance[]>(queryKey, (rows) => {
        const merged = new Map(
          (rows || []).map((row) => [row.utterance_id, row]),
        );
        for (const row of page.utterances) {
          const old = merged.get(row.utterance_id);
          if (!old || old.revision < row.revision)
            merged.set(row.utterance_id, row);
        }
        return [...merged.values()].sort(
          (a, b) =>
            a.start_ms - b.start_ms ||
            a.utterance_id.localeCompare(b.utterance_id),
        );
      });
      setCursor(page.older_cursor);
      setTotal(page.total_visible);
    } finally {
      if (epoch === scope.current) setLoadingOlder(false);
    }
  }
  return {
    data: query.data,
    connection,
    gap,
    hasOlder: !!cursor,
    total,
    loadOlder,
    loadingOlder,
    privacyEpoch,
    privacySeq,
  };
}
