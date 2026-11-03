// GM admin console of the multi-phone table pipeline (docs/TABLE_PIPELINE.md §9, §11, §12):
// presets, grouped tuning controls (built from the server schema) and a 1 Hz live dashboard.
import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, APIError, type Session } from "./api";
import { CalibrationWizard } from "./Calibration";
import {
  clamp,
  decimalsOf,
  fmtMs,
  fmtNum,
  roundTo,
  usePageVisible,
  type PhoneStatus,
  type TableStatus,
  type TuningField,
  type TuningGroup,
  type TuningPreset,
  type TuningSchema,
  type TuningState,
  type TuningUpdate,
  type TuningValue,
  type TuningValues,
} from "./tableTypes";
import "./tableConsole.css";

export const tableStatusKey = (sessionId: string) => [
  "table-status",
  sessionId,
];
export const tableTuningKey = (sessionId: string) => [
  "table-tuning",
  sessionId,
];

/** Polls the worker status every second, only while enabled (console open, tab visible). */
export function useTableStatus(sessionId: string, enabled: boolean) {
  const visible = usePageVisible();
  return useQuery<TableStatus>({
    queryKey: tableStatusKey(sessionId),
    queryFn: () => api<TableStatus>(`/sessions/${sessionId}/table/status`),
    enabled,
    refetchInterval: enabled && visible ? 1000 : false,
    retry: false,
    gcTime: 30000,
  });
}

function sameValue(a: TuningValue | undefined, b: TuningValue | undefined) {
  if (typeof a === "number" && typeof b === "number")
    return Math.abs(a - b) < 1e-9;
  return a === b;
}
function showValue(field: TuningField, value: TuningValue | undefined) {
  if (value === null || value === undefined) return "—";
  if (typeof value === "boolean") return value ? "oui" : "non";
  return `${value}${field.unit ? " " + field.unit : ""}`;
}

/* ============================== tuning controls ============================== */

function NumberField({
  id,
  field,
  value,
  onChange,
}: {
  id: string;
  field: TuningField;
  value: number;
  onChange: (value: number) => void;
}) {
  const [text, setText] = useState(String(value));
  useEffect(() => {
    if (Number(text) !== value) setText(String(value));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value]);
  const decimals =
    field.type === "int" ? 0 : Math.max(decimalsOf(field.step), 2);
  function commit(raw: string) {
    const parsed = parseFloat(raw.replace(",", "."));
    if (!Number.isFinite(parsed)) return;
    onChange(field.type === "int" ? Math.round(parsed) : parsed);
  }
  return (
    <input
      id={id}
      className="tc-number"
      type="number"
      inputMode={field.type === "int" ? "numeric" : "decimal"}
      value={text}
      min={field.min ?? undefined}
      max={field.max ?? undefined}
      step={field.step ?? (field.type === "int" ? 1 : "any")}
      aria-label={`${field.label}${field.unit ? ` (${field.unit})` : ""}`}
      onChange={(event) => {
        setText(event.target.value);
        commit(event.target.value);
      }}
      onBlur={() => {
        let next = parseFloat(text.replace(",", "."));
        if (!Number.isFinite(next)) next = value;
        if (field.min !== null) next = Math.max(field.min, next);
        if (field.max !== null) next = Math.min(field.max, next);
        next =
          field.type === "int" ? Math.round(next) : roundTo(next, decimals);
        setText(String(next));
        if (next !== value) onChange(next);
      }}
    />
  );
}

function FieldControl({
  field,
  value,
  onChange,
}: {
  field: TuningField;
  value: TuningValue;
  onChange: (value: TuningValue) => void;
}) {
  const id = `tc-${field.key}`;
  if (field.type === "bool")
    return (
      <label className="tc-switch" htmlFor={id}>
        <input
          id={id}
          type="checkbox"
          role="switch"
          checked={value === true}
          onChange={(event) => onChange(event.target.checked)}
        />
        <span>{value === true ? "activé" : "désactivé"}</span>
      </label>
    );
  if (field.type === "select")
    return (
      <select
        id={id}
        className="tc-select"
        value={String(value ?? "")}
        aria-label={field.label}
        onChange={(event) => onChange(event.target.value)}
      >
        {(field.options || []).map((option) => (
          <option key={option} value={option}>
            {option}
          </option>
        ))}
      </select>
    );
  if (field.type === "int" || field.type === "float") {
    const number = typeof value === "number" ? value : Number(value) || 0;
    const step = field.step ?? (field.type === "int" ? 1 : 0.01);
    const hasRange = field.min !== null && field.max !== null;
    return (
      <div className="tc-numeric">
        {hasRange && (
          <input
            className="tc-range"
            type="range"
            min={field.min as number}
            max={field.max as number}
            step={step}
            value={clamp(number, field.min as number, field.max as number)}
            aria-label={`${field.label} (curseur)`}
            onChange={(event) =>
              onChange(
                roundTo(
                  Number(event.target.value),
                  Math.max(decimalsOf(step), 0),
                ),
              )
            }
          />
        )}
        <NumberField
          id={id}
          field={field}
          value={number}
          onChange={(next) => onChange(next)}
        />
        {field.unit && <span className="tc-unit">{field.unit}</span>}
      </div>
    );
  }
  return (
    <input
      id={id}
      className="tc-text"
      type="text"
      value={String(value ?? "")}
      aria-label={field.label}
      onChange={(event) => onChange(event.target.value)}
    />
  );
}

function FieldRow({
  field,
  value,
  serverValue,
  dirty,
  onChange,
}: {
  field: TuningField;
  value: TuningValue;
  serverValue: TuningValue | undefined;
  dirty: boolean;
  onChange: (value: TuningValue) => void;
}) {
  const modified = !sameValue(value, field.default);
  return (
    <div
      className={
        "tc-field" + (modified ? " modified" : "") + (dirty ? " dirty" : "")
      }
      data-field={field.key}
    >
      <div className="tc-field-head">
        <label htmlFor={`tc-${field.key}`}>{field.label}</label>
        <span className="tc-badges">
          {field.live ? (
            <span
              className="badge tc-badge live"
              title="Appliqué tout de suite, sans coupure"
            >
              direct
            </span>
          ) : (
            <span
              className="badge tc-badge reconnect"
              title="Demande de reconnecter les micros ou de recharger un modèle"
            >
              reconnexion
            </span>
          )}
          {field.client && (
            <span
              className="badge tc-badge phones"
              title="Appliqué par les navigateurs des téléphones"
            >
              téléphones
            </span>
          )}
          {modified && (
            <span
              className="badge tc-badge changed"
              title="Différent du défaut"
            >
              modifié
            </span>
          )}
          {dirty && (
            <span className="badge tc-badge pending">
              {field.live ? "envoi…" : "en attente"}
            </span>
          )}
        </span>
      </div>
      <FieldControl field={field} value={value} onChange={onChange} />
      <p className="tc-help">{field.help}</p>
      {(modified || dirty) && (
        <p className="tc-field-foot">
          <span>
            défaut : {showValue(field, field.default)}
            {dirty && !sameValue(serverValue, value)
              ? ` · en cours : ${showValue(field, serverValue)}`
              : ""}
          </span>
          {modified && (
            <button
              type="button"
              className="subtle tc-mini"
              onClick={() => onChange(field.default)}
              aria-label={`Remettre « ${field.label} » à la valeur par défaut`}
            >
              ↺ défaut
            </button>
          )}
        </p>
      )}
    </div>
  );
}

function resultMessage(result: TuningUpdate) {
  const worker =
    result.worker === "applied"
      ? "Appliqué au worker."
      : result.worker === "offline"
        ? "Enregistré ; le calcul est hors ligne, les réglages seront envoyés à sa connexion."
        : "Enregistré, mais le worker n’a pas confirmé (erreur) : vérifiez le tableau de bord.";
  return result.reconnect
    ? `${worker} Les micros se reconnectent avec les nouveaux réglages.`
    : worker;
}

function TuningPanel({
  session,
  schema,
  server,
}: {
  session: Session;
  schema: TuningSchema;
  server: TuningValues;
}) {
  const client = useQueryClient();
  const id = session.id;
  const fields = useMemo(
    () => schema.groups.flatMap((group) => group.fields),
    [schema],
  );
  const byKey = useMemo(
    () => new Map(fields.map((field) => [field.key, field])),
    [fields],
  );
  const [draft, setDraft] = useState<TuningValues>({});
  const [result, setResult] = useState<TuningUpdate | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const draftRef = useRef(draft);
  draftRef.current = draft;
  const serverRef = useRef(server);
  serverRef.current = server;
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const chain = useRef<Promise<unknown>>(Promise.resolve());
  useEffect(
    () => () => {
      if (timer.current) clearTimeout(timer.current);
    },
    [],
  );
  const valueOf = (field: TuningField): TuningValue =>
    field.key in draft
      ? draft[field.key]
      : (server[field.key] ?? field.default);
  const dirtyKeys = Object.keys(draft).filter((key) => {
    const field = byKey.get(key);
    return field && !sameValue(draft[key], server[key] ?? field.default);
  });
  const pendingNonLive = dirtyKeys.filter((key) => !byKey.get(key)!.live);

  function send(
    body: Record<string, unknown>,
    sent: TuningValues,
  ): Promise<void> {
    const run = async () => {
      setBusy(true);
      setError("");
      try {
        const response = await api<TuningUpdate>(
          `/sessions/${id}/table/tuning`,
          "PUT",
          body,
        );
        setResult(response);
        client.setQueryData<TuningState>(tableTuningKey(id), (old) => ({
          ...(old || { tuning: {} }),
          tuning: response.tuning,
        }));
        setDraft((current) => {
          const next = { ...current };
          for (const key of Object.keys(sent))
            if (key in next && sameValue(next[key], sent[key]))
              delete next[key];
          return next;
        });
        client.invalidateQueries({ queryKey: tableStatusKey(id) });
      } catch (failure) {
        setError(
          failure instanceof APIError && failure.status === 422
            ? "Valeur refusée par le serveur (hors limites)."
            : (failure as Error).message,
        );
      } finally {
        setBusy(false);
      }
    };
    const next = chain.current.then(run, run);
    chain.current = next;
    return next as Promise<void>;
  }
  function liveFlush() {
    timer.current = null;
    const patch: TuningValues = {};
    for (const [key, value] of Object.entries(draftRef.current)) {
      const field = byKey.get(key);
      if (
        field?.live &&
        !sameValue(value, serverRef.current[key] ?? field.default)
      )
        patch[key] = value;
    }
    if (Object.keys(patch).length) void send({ patch, preset: null }, patch);
  }
  function setValue(field: TuningField, value: TuningValue) {
    setDraft((current) => ({ ...current, [field.key]: value }));
    if (field.live) {
      if (timer.current) clearTimeout(timer.current);
      timer.current = setTimeout(liveFlush, 400);
    }
  }
  function applyAll() {
    if (timer.current) clearTimeout(timer.current);
    timer.current = null;
    const patch: TuningValues = {};
    for (const key of dirtyKeys) patch[key] = draftRef.current[key];
    if (Object.keys(patch).length) void send({ patch, preset: null }, patch);
  }
  function discard() {
    if (timer.current) clearTimeout(timer.current);
    timer.current = null;
    setDraft({});
    setError("");
  }
  function applyPreset(preset: TuningPreset) {
    const reconnects = Object.entries(preset.values).some(([key, value]) => {
      const field = byKey.get(key);
      return (
        field && !field.live && !sameValue(value, server[key] ?? field.default)
      );
    });
    if (
      reconnects &&
      !window.confirm(
        `« ${preset.label} » change des réglages qui reconnectent les micros. Continuer ?`,
      )
    )
      return;
    discard();
    void send({ patch: {}, preset: preset.key }, {});
  }
  function resetGroup(group: TuningGroup) {
    const patch: TuningValues = {};
    for (const field of group.fields) {
      if (!sameValue(valueOf(field), field.default))
        patch[field.key] = field.default;
    }
    if (!Object.keys(patch).length) return;
    setDraft((current) => ({ ...current, ...patch }));
    if (group.fields.some((field) => field.key in patch && field.live)) {
      if (timer.current) clearTimeout(timer.current);
      timer.current = setTimeout(liveFlush, 400);
    }
  }
  const changed = fields.filter(
    (field) => !sameValue(valueOf(field), field.default),
  );
  const presetActive = (preset: TuningPreset) =>
    fields.every((field) => {
      const wanted =
        preset.key === "equilibre"
          ? field.default
          : (preset.values[field.key] ?? undefined);
      return wanted === undefined || sameValue(valueOf(field), wanted);
    });
  return (
    <div className="tc-tuning">
      <h3>Préréglages</h3>
      <div className="tc-presets" role="group" aria-label="Préréglages">
        {schema.presets.map((preset) => (
          <button
            key={preset.key}
            type="button"
            className={
              presetActive(preset) ? "tc-preset active" : "tc-preset subtle"
            }
            title={preset.help}
            aria-pressed={presetActive(preset)}
            disabled={busy}
            onClick={() => applyPreset(preset)}
          >
            {preset.label}
          </button>
        ))}
      </div>
      <p className="muted">
        {changed.length
          ? `${changed.length} réglage(s) différent(s) du défaut.`
          : "Tous les réglages sont aux valeurs par défaut."}
      </p>
      {changed.length > 0 && (
        <details className="tc-diff">
          <summary>Voir les écarts avec les valeurs par défaut</summary>
          <ul>
            {changed.map((field) => (
              <li key={field.key}>
                <strong>{field.label}</strong> :{" "}
                {showValue(field, valueOf(field))}{" "}
                <span className="muted">
                  (défaut {showValue(field, field.default)})
                </span>
              </li>
            ))}
          </ul>
        </details>
      )}
      <div className="tc-statusline" role="status" aria-live="polite">
        {error && <p className="alert">{error}</p>}
        {!error && result && (
          <p className="tc-result">{resultMessage(result)}</p>
        )}
        {busy && <p className="muted">Envoi…</p>}
      </div>
      {dirtyKeys.length > 0 && (
        <div className="tc-applybar">
          <span>
            {pendingNonLive.length > 0
              ? `${pendingNonLive.length} réglage(s) à appliquer — reconnexion des micros.`
              : `${dirtyKeys.length} réglage(s) en attente d’envoi.`}
          </span>
          <button type="button" disabled={busy} onClick={applyAll}>
            {pendingNonLive.length > 0
              ? "Appliquer (reconnecte les micros)"
              : "Réessayer l’envoi"}
          </button>
          <button type="button" className="subtle" onClick={discard}>
            Annuler les modifications
          </button>
        </div>
      )}
      {schema.groups.map((group) => {
        const groupChanged = group.fields.filter(
          (field) => !sameValue(valueOf(field), field.default),
        ).length;
        const groupDirty = group.fields.filter((field) =>
          dirtyKeys.includes(field.key),
        ).length;
        return (
          <details
            key={group.key}
            className="tc-group"
            open={["capture", "transcription"].includes(group.key)}
          >
            <summary>
              <span className="tc-group-title">{group.label}</span>
              {groupChanged > 0 && (
                <span className="badge tc-badge changed">
                  {groupChanged} modifié(s)
                </span>
              )}
              {groupDirty > 0 && (
                <span className="badge tc-badge pending">
                  {groupDirty} en attente
                </span>
              )}
            </summary>
            <p className="muted">{group.help}</p>
            <div className="tc-fields">
              {group.fields.map((field) => (
                <FieldRow
                  key={field.key}
                  field={field}
                  value={valueOf(field)}
                  serverValue={server[field.key]}
                  dirty={dirtyKeys.includes(field.key)}
                  onChange={(value) => setValue(field, value)}
                />
              ))}
            </div>
            {groupChanged > 0 && (
              <button
                type="button"
                className="subtle tc-mini"
                onClick={() => resetGroup(group)}
              >
                ↺ Remettre le groupe « {group.label} » par défaut
              </button>
            )}
          </details>
        );
      })}
    </div>
  );
}

/* ============================== live dashboard ============================== */

type Tone = "" | "ok" | "warn" | "bad";
function toneHigh(value: number | undefined, warn: number, bad: number): Tone {
  if (value === undefined || !Number.isFinite(value)) return "";
  return value >= bad ? "bad" : value >= warn ? "warn" : "ok";
}
function Kpi({
  label,
  value,
  sub,
  tone = "",
}: {
  label: string;
  value: string;
  sub?: string;
  tone?: Tone;
}) {
  return (
    <div className={"tc-kpi " + tone}>
      <span className="tc-kpi-label">{label}</span>
      <strong>{value}</strong>
      {sub && <small>{sub}</small>}
    </div>
  );
}

const DB_MIN = -90;
function LevelMeter({
  level,
  noise,
  clipping,
}: {
  level: number | null | undefined;
  noise: number | null | undefined;
  clipping?: number;
}) {
  const x = (db: number) => clamp(((db - DB_MIN) / -DB_MIN) * 200, 0, 200);
  const hasLevel = typeof level === "number" && Number.isFinite(level);
  const hasNoise = typeof noise === "number" && Number.isFinite(noise);
  return (
    <svg
      className="tc-meter"
      viewBox="0 0 200 14"
      preserveAspectRatio="none"
      role="img"
      aria-label={`Niveau ${hasLevel ? Math.round(level as number) : "?"} dB, bruit de fond ${hasNoise ? Math.round(noise as number) : "?"} dB`}
    >
      <rect
        x="0"
        y="0"
        width="200"
        height="14"
        rx="3"
        className="tc-meter-bg"
      />
      {hasNoise && (
        <rect
          x="0"
          y="0"
          width={x(noise as number)}
          height="14"
          rx="3"
          className="tc-meter-noise"
        />
      )}
      {hasLevel && (
        <rect
          x="0"
          y="3"
          width={x(level as number)}
          height="8"
          rx="2"
          className={
            "tc-meter-level" + ((clipping || 0) > 0.005 ? " clip" : "")
          }
        />
      )}
      {hasNoise && (
        <line
          x1={x(noise as number)}
          x2={x(noise as number)}
          y1="0"
          y2="14"
          className="tc-meter-mark"
        />
      )}
    </svg>
  );
}

function cellStyle(db: number, confidence: number, ref: number) {
  const t = clamp((db + 30) / 30, 0, 1);
  const hue = 210 - 170 * t;
  const alpha = 0.3 + 0.7 * clamp(confidence / ref, 0, 1);
  return {
    background: `hsla(${hue.toFixed(0)}, 65%, ${(22 + 30 * t).toFixed(0)}%, ${alpha.toFixed(2)})`,
  };
}

function useNamer(session: Session, status: TableStatus | undefined) {
  const person = (personId: string | null | undefined) => {
    if (!personId) return "Non attribué";
    return (
      status?.people?.find((p) => p.person_id === personId)?.name ||
      session.participants.find((p) => p.person.id === personId)?.person
        .display_name ||
      personId.slice(0, 6)
    );
  };
  const phone = (streamId: string) => {
    const device = session.devices.find((d) => d.id === streamId);
    const owner = status?.phones?.find(
      (p) => p.stream_id === streamId,
    )?.owner_person_id;
    if (device?.name) return device.name;
    if (owner) return `Téléphone de ${person(owner)}`;
    return `Tél. ${streamId.slice(0, 5)}`;
  };
  return { person, phone };
}

function PhoneCard({
  phone,
  label,
  maxLagMs,
}: {
  phone: PhoneStatus;
  label: string;
  maxLagMs: number | undefined;
}) {
  const offline = phone.connected === false;
  const lagTone: Tone =
    phone.lag_ms !== undefined && phone.lag_ms !== null && maxLagMs
      ? toneHigh(phone.lag_ms, maxLagMs * 0.6, maxLagMs)
      : "";
  return (
    <li className={"tc-phone" + (offline ? " offline" : "")}>
      <div className="tc-phone-head">
        <span
          className={"tc-dot" + (phone.speech ? " on" : "")}
          role="img"
          aria-label={phone.speech ? "parole détectée" : "silence"}
        />
        <strong>{label}</strong>
        {offline && <span className="badge tc-badge bad">déconnecté</span>}
        {phone.muted && <span className="badge tc-badge pending">muet</span>}
      </div>
      <LevelMeter
        level={phone.level_db}
        noise={phone.noise_db}
        clipping={phone.clipping}
      />
      <dl className="tc-phone-stats">
        <div>
          <dt>Niveau</dt>
          <dd>{fmtNum(phone.level_db, 0, "dB")}</dd>
        </div>
        <div>
          <dt>Bruit</dt>
          <dd>{fmtNum(phone.noise_db, 0, "dB")}</dd>
        </div>
        <div>
          <dt>SNR</dt>
          <dd
            className={
              typeof phone.snr_db === "number" && phone.snr_db < 6
                ? "tc-warn"
                : ""
            }
          >
            {fmtNum(phone.snr_db, 0, "dB")}
          </dd>
        </div>
        <div>
          <dt>Retard</dt>
          <dd className={lagTone ? "tc-" + lagTone : ""}>
            {fmtMs(phone.lag_ms)}
          </dd>
        </div>
        <div>
          <dt>Trous</dt>
          <dd className={(phone.gaps || 0) > 0 ? "tc-warn" : ""}>
            {phone.gaps ?? 0}
          </dd>
        </div>
        <div>
          <dt>Saturation</dt>
          <dd className={(phone.clipping || 0) > 0.005 ? "tc-bad" : ""}>
            {fmtNum((phone.clipping || 0) * 100, 1, "%")}
          </dd>
        </div>
      </dl>
    </li>
  );
}

function Counters({
  items,
}: {
  items: [string, number | string | undefined][];
}) {
  return (
    <dl className="tc-counters">
      {items.map(([label, value]) => (
        <div key={label}>
          <dt>{label}</dt>
          <dd>{value === undefined ? "—" : value}</dd>
        </div>
      ))}
    </dl>
  );
}

function Dashboard({
  session,
  status,
  error,
  fetching,
}: {
  session: Session;
  status: TableStatus | undefined;
  error: unknown;
  fetching: boolean;
}) {
  const names = useNamer(session, status);
  const apiError = error instanceof APIError ? error : null;
  let notice = "";
  if (apiError?.status === 503)
    notice = "Le calcul (GPU) est hors ligne : pas de mesures pour l’instant.";
  else if (apiError?.status === 404 || apiError?.status === 409)
    notice =
      "Aucun traitement « table » actif (partie non démarrée, ou mode secours).";
  else if (error) notice = (error as Error).message;
  if (status && status.pipeline && status.pipeline !== "table")
    notice = `Chaîne active : « ${status.pipeline} » (ancien mode) — les mesures de la chaîne table ne s’appliquent pas.`;
  const t = status?.tuning;
  const asr = status?.asr;
  const gpu = status?.gpu;
  const lat = status?.latency;
  const cur = status?.curation;
  const maxBacklog =
    typeof t?.asr_max_backlog_ms === "number" ? t.asr_max_backlog_ms : 4000;
  const budget =
    typeof t?.cur_budget_usd_per_hour === "number"
      ? t.cur_budget_usd_per_hour
      : 0;
  const maxLag =
    typeof t?.max_phone_lag_ms === "number" ? t.max_phone_lag_ms : undefined;
  const presence = status?.presence;
  const confRef = Math.max(
    200,
    ...(presence?.confidence || []).flat().map((x) => Number(x) || 0),
  );
  return (
    <div className="tc-dashboard" aria-busy={fetching}>
      <h3>
        Tableau de bord{" "}
        <span
          className={"tc-pulse" + (fetching ? " on" : "")}
          aria-hidden="true"
        />
      </h3>
      {notice && (
        <p className="alert" role="status">
          {notice}
        </p>
      )}
      {!status && !notice && <p className="muted">Mesure en cours…</p>}
      {status && (
        <div className={error ? "tc-stale" : ""}>
          {error ? (
            <p className="muted">
              Dernières mesures connues (connexion perdue).
            </p>
          ) : null}
          <div className="tc-kpis">
            <Kpi
              label="Parole → texte brut"
              value={`${fmtMs(lat?.speech_end_to_raw_ms_p50)} / ${fmtMs(lat?.speech_end_to_raw_ms_p95)}`}
              sub="médiane / p95"
              tone={toneHigh(lat?.speech_end_to_raw_ms_p95, 3000, 6000)}
            />
            <Kpi
              label="Brut → corrigé"
              value={`${fmtMs(lat?.raw_to_curated_ms_p50)} / ${fmtMs(lat?.raw_to_curated_ms_p95)}`}
              sub="médiane / p95"
              tone={toneHigh(lat?.raw_to_curated_ms_p95, 5000, 10000)}
            />
            <Kpi
              label="File d’attente ASR"
              value={fmtMs(asr?.backlog_ms)}
              sub={`${asr?.queued ?? 0} en attente · ${asr?.running ?? 0} en cours (max ${fmtMs(maxBacklog)})`}
              tone={toneHigh(asr?.backlog_ms, maxBacklog * 0.5, maxBacklog)}
            />
            <Kpi
              label="Vitesse Whisper (RTF)"
              value={fmtNum(asr?.rtf_p50, 2)}
              sub={`calcul ${fmtMs(asr?.run_ms_p50)} · attente ${fmtMs(asr?.queue_ms_p50)} / ${fmtMs(asr?.queue_ms_p95)}`}
              tone={toneHigh(asr?.rtf_p50, 0.6, 0.9)}
            />
            <Kpi
              label="GPU"
              value={`${fmtNum(gpu?.util, 0, "%")} · ${fmtNum(gpu?.temp_c, 0, "°C")}`}
              sub={`VRAM ${fmtNum((gpu?.mem_used_mb ?? NaN) / 1024, 1)} / ${fmtNum((gpu?.mem_total_mb ?? NaN) / 1024, 0, "Go")} · ${fmtNum(gpu?.power_w, 0, "W")}`}
              tone={toneHigh(gpu?.temp_c, 75, 83)}
            />
            <Kpi
              label="Curation LLM"
              value={`${fmtNum(cur?.cost_usd_per_hour, 2, "$/h")}`}
              sub={
                cur?.paused_budget
                  ? "EN PAUSE (budget dépassé)"
                  : `${cur?.mode ?? "?"} · ${cur?.tier ?? "?"}${budget ? ` · budget ${budget} $/h` : ""}`
              }
              tone={
                cur?.paused_budget
                  ? "bad"
                  : budget
                    ? toneHigh(cur?.cost_usd_per_hour, budget * 0.7, budget)
                    : ""
              }
            />
            <Kpi
              label="Whisper"
              value={asr?.model ?? "—"}
              sub={`${asr?.compute_type ?? "?"} · ×${asr?.concurrency ?? "?"}${asr?.reloading ? " · rechargement…" : ""}`}
              tone={asr?.reloading ? "warn" : ""}
            />
            <Kpi
              label="Chaîne"
              value={`${status.uptime_s !== undefined ? fmtNum(Math.round(status.uptime_s / 60), 0, "min") : "—"}`}
              sub={
                status.reconnect_pending
                  ? "reconnexion des micros en cours"
                  : "en marche"
              }
              tone={status.reconnect_pending ? "warn" : ""}
            />
          </div>

          <h4>Téléphones</h4>
          {status.phones?.length ? (
            <ul className="tc-phones">
              {status.phones.map((phone) => (
                <PhoneCard
                  key={phone.stream_id}
                  phone={phone}
                  label={names.phone(phone.stream_id)}
                  maxLagMs={maxLag}
                />
              ))}
            </ul>
          ) : (
            <p className="muted">Aucun téléphone connecté.</p>
          )}
          <p className="muted tc-legend">
            Barre = niveau de parole ; zone grise = bruit de fond ; trait orange
            = limite du bruit. Rouge = saturation.
          </p>

          <h4>Présence (qui s’entend sur quel téléphone)</h4>
          {presence?.people?.length && presence.phones?.length ? (
            <div className="tc-heat-wrap">
              <table className="tc-heat">
                <caption className="sr-only">
                  Niveau de chaque personne sur chaque téléphone, en dB relatifs
                  ; l’opacité indique la confiance.
                </caption>
                <thead>
                  <tr>
                    <th scope="col">Personne</th>
                    {presence.phones.map((streamId) => (
                      <th
                        scope="col"
                        key={streamId}
                        title={names.phone(streamId)}
                      >
                        {names.phone(streamId)}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {presence.people.map((personId, row) => {
                    const speaking = status.people?.find(
                      (p) => p.person_id === personId,
                    )?.speaking;
                    return (
                      <tr key={personId} className={speaking ? "speaking" : ""}>
                        <th scope="row">{names.person(personId)}</th>
                        {presence.phones!.map((streamId, col) => {
                          const db = presence.matrix_db?.[row]?.[col];
                          const conf = presence.confidence?.[row]?.[col] ?? 0;
                          return (
                            <td key={streamId}>
                              {typeof db === "number" ? (
                                <span
                                  className="tc-cell"
                                  style={cellStyle(db, conf, confRef)}
                                  title={`${db.toFixed(1)} dB · confiance ${Math.round(conf)}`}
                                >
                                  {db.toFixed(0)}
                                </span>
                              ) : (
                                "—"
                              )}
                            </td>
                          );
                        })}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
              <p className="muted tc-legend">
                0 dB = le plus fort ; bleu = faible, ambre = fort ; plus la
                cellule est opaque, plus le modèle est sûr.
              </p>
            </div>
          ) : (
            <p className="muted">Pas encore de modèle de présence.</p>
          )}

          <h4>Qui parle</h4>
          {status.people?.length ? (
            <ul className="tc-speakers">
              {status.people.map((person) => (
                <li
                  key={person.person_id}
                  className={person.speaking ? "speaking" : ""}
                >
                  <span className="tc-speaker-name">
                    <span
                      className={"tc-dot" + (person.speaking ? " on" : "")}
                      aria-hidden="true"
                    />
                    {person.name || names.person(person.person_id)}
                    {person.character ? ` (${person.character})` : ""}
                  </span>
                  <span
                    className="tc-bar"
                    role="meter"
                    aria-valuemin={0}
                    aria-valuemax={1}
                    aria-valuenow={person.activity ?? 0}
                    aria-label={`Activité de ${person.name || "?"}`}
                  >
                    <span
                      style={{
                        width: `${clamp((person.activity ?? 0) * 100, 0, 100)}%`,
                      }}
                    />
                  </span>
                  <span className="tc-speaker-tags">
                    {person.voiceprint && (
                      <span className="badge tc-badge live">empreinte</span>
                    )}
                    {(person.calibrated || []).map((style) => (
                      <span key={style} className="badge tc-badge phones">
                        {style}
                      </span>
                    ))}
                    {!person.calibrated?.length && (
                      <span className="badge tc-badge pending">
                        non calibré
                      </span>
                    )}
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="muted">Personne n’est encore connu du modèle.</p>
          )}

          <h4>Pistes ouvertes ({status.tracks?.length ?? 0})</h4>
          {status.tracks?.length ? (
            <ul className="tc-tracks">
              {status.tracks.map((track) => (
                <li key={track.track_id}>
                  <strong>{names.person(track.person_id)}</strong>
                  <span>{fmtMs(track.duration_ms)}</span>
                  <span>
                    meilleur :{" "}
                    {track.best_stream_id
                      ? names.phone(track.best_stream_id)
                      : "—"}
                  </span>
                  {!!track.alt_stream_ids?.length && (
                    <span>+{track.alt_stream_ids.length} variante(s)</span>
                  )}
                  {track.overlap && (
                    <span className="badge tc-badge pending">
                      chevauchement
                    </span>
                  )}
                </li>
              ))}
            </ul>
          ) : (
            <p className="muted">Aucune réplique en cours.</p>
          )}

          <h4>Compteurs</h4>
          <div className="tc-counter-grid">
            <div>
              <h5>Transcription</h5>
              <Counters
                items={[
                  ["Jobs", asr?.jobs],
                  ["Finales", asr?.by_label?.final],
                  ["Variantes", asr?.by_label?.alt],
                  ["Provisoires", asr?.by_label?.partial],
                  ["Vocales", asr?.by_label?.voice],
                  ["Partiels abandonnés", asr?.dropped_partials],
                  ["Variantes abandonnées", asr?.dropped_alternatives],
                  ["Filtrées (hallucination)", asr?.filtered],
                ]}
              />
            </div>
            <div>
              <h5>Curation</h5>
              <Counters
                items={[
                  ["En attente", cur?.pending],
                  ["Lots", cur?.batches],
                  ["Répliques", cur?.items],
                  ["Échecs", cur?.failures],
                  ["Locuteur corrigé", cur?.speaker_changes],
                  ["Écartées", cur?.discarded],
                  ["Latence médiane", fmtMs(cur?.latency_ms_p50)],
                  [
                    "Jetons (entrée/sortie)",
                    `${cur?.input_tokens ?? 0} / ${cur?.output_tokens ?? 0}`,
                  ],
                  ["Coût cumulé", fmtNum(cur?.cost_usd, 3, "$")],
                  ["Résumés de séance", cur?.summaries],
                  ["Contexte MJ (caractères)", cur?.context_chars],
                ]}
              />
              {cur?.last_error && (
                <p className="muted tc-error-text">
                  Dernière erreur : {cur.last_error}
                </p>
              )}
            </div>
            <div>
              <h5>Table</h5>
              <Counters
                items={[
                  ["Répliques", status.counters?.utterances],
                  ["Chevauchements", status.counters?.overlaps],
                  ["Anonymes", status.counters?.anonymous],
                  ...Object.entries(status.counters?.by_attribution || {}).map(
                    ([key, value]) =>
                      [`Attrib. ${key}`, value] as [string, number],
                  ),
                ]}
              />
            </div>
          </div>
        </div>
      )}
      <p>
        <a
          className="tc-trace"
          href={`/api/v1/sessions/${session.id}/table/trace`}
          download
        >
          Télécharger la trace (JSON)
        </a>
        <span className="muted">
          {" "}
          · utile avec « Trace de diagnostic » activée (groupe Diagnostic) ;
          sans audio ni texte.
        </span>
      </p>
    </div>
  );
}

/* ============================== console shell ============================== */

export function TableConsole({
  session,
  active = true,
}: {
  session: Session;
  /** False while the page is on another workspace tab: pauses the polling. */
  active?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const schema = useQuery<TuningSchema>({
    queryKey: ["table-tuning-schema"],
    queryFn: () => api<TuningSchema>("/table/tuning/schema"),
    staleTime: Infinity,
    enabled: open,
  });
  const tuning = useQuery<TuningState>({
    queryKey: tableTuningKey(session.id),
    queryFn: () => api<TuningState>(`/sessions/${session.id}/table/tuning`),
    enabled: open,
  });
  const status = useTableStatus(session.id, open && active);
  return (
    <details
      className="panel table-console"
      onToggle={(event) =>
        setOpen((event.currentTarget as HTMLDetailsElement).open)
      }
    >
      <summary>
        <span className="tc-summary-title">Console de réglage (admin)</span>
        <span className="muted">
          {" "}
          — réglages en direct de la chaîne multi-téléphones
        </span>
      </summary>
      {open && (
        <div className="tc-layout">
          <div className="tc-col tc-col-live">
            <Dashboard
              session={session}
              status={status.data}
              error={status.error}
              fetching={status.isFetching}
            />
            <CalibrationWizard session={session} status={status.data} />
          </div>
          <div className="tc-col tc-col-tuning">
            {(schema.error || tuning.error) && (
              <p className="alert" role="alert">
                Impossible de charger les réglages :{" "}
                {((schema.error || tuning.error) as Error).message}
              </p>
            )}
            {(schema.isLoading || tuning.isLoading) && (
              <p className="muted">Chargement des réglages…</p>
            )}
            {schema.data && tuning.data && (
              <TuningPanel
                session={session}
                schema={schema.data}
                server={tuning.data.tuning || {}}
              />
            )}
          </div>
        </div>
      )}
    </details>
  );
}
