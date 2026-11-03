// Details of a transcript line from the table pipeline: raw vs curated text, phone alternatives and speaker
// candidates (utterance metadata, all optional: legacy lines simply show nothing).
import type { Session, Utterance } from "./api";
import {
  fmtNum,
  isDiscarded,
  utteranceMeta,
  type UtteranceAlternative,
} from "./tableTypes";

const ATTRIBUTION_LABELS: Record<string, string> = {
  presence: "présence",
  voiceprint: "empreinte vocale",
  "presence+voiceprint": "présence + empreinte",
  owner: "propriétaire du téléphone",
  calibration: "calibration",
};

export function hasTableDetails(u: Utterance): boolean {
  const meta = utteranceMeta(u);
  return (
    !!meta.alternatives?.length ||
    !!meta.speakers?.length ||
    !!meta.curation ||
    (!!u.raw_text && u.raw_text !== u.text)
  );
}

export function UtteranceDetails({
  u,
  session,
}: {
  u: Utterance;
  session: Session;
}) {
  const meta = utteranceMeta(u);
  const personName = (personId: string | null | undefined) =>
    personId
      ? session.participants.find((p) => p.person.id === personId)?.person
          .display_name || personId.slice(0, 6)
      : "Non attribué";
  const phoneName = (streamId: string | undefined) =>
    streamId
      ? session.devices.find((d) => d.id === streamId)?.name ||
        `Tél. ${streamId.slice(0, 5)}`
      : "?";
  if (!hasTableDetails(u)) return null;
  const rawDiffers = !!u.raw_text && u.raw_text !== u.text;
  const discarded = isDiscarded(u);
  return (
    <div
      className="utterance-table-details"
      aria-label="Détails de la transcription"
    >
      {discarded && (
        <p className="tc-discard-note">
          Écartée par la curation (doublon, bruit ou inutilisable) — le brut
          reste consultable.
        </p>
      )}
      {rawDiffers && (
        <p>
          <strong>Brut :</strong> {u.raw_text}
        </p>
      )}
      {meta.curation && (
        <p className="muted">
          Curation {meta.curation.model ? `· ${meta.curation.model} ` : ""}
          {meta.curation.speaker_changed ? "· locuteur corrigé " : ""}
          {meta.curation.latency_ms !== undefined
            ? `· ${fmtNum(meta.curation.latency_ms, 0, "ms")}`
            : ""}
        </p>
      )}
      {!!meta.speakers?.length && (
        <div className="ud-block">
          <strong>
            Locuteur possible
            {meta.attribution
              ? ` — décision : ${ATTRIBUTION_LABELS[meta.attribution] || meta.attribution}`
              : ""}
          </strong>
          <ul className="ud-speakers">
            {meta.speakers.map((speaker, index) => (
              <li key={`${speaker.person_id ?? "none"}-${index}`}>
                <span>{personName(speaker.person_id)}</span>
                <span
                  className="tc-bar ud-bar"
                  role="meter"
                  aria-valuemin={0}
                  aria-valuemax={1}
                  aria-valuenow={speaker.probability ?? 0}
                  aria-label={`Probabilité ${personName(speaker.person_id)}`}
                >
                  <span
                    style={{
                      width: `${Math.round((speaker.probability ?? 0) * 100)}%`,
                    }}
                  />
                </span>
                <span>{Math.round((speaker.probability ?? 0) * 100)} %</span>
                {speaker.source && (
                  <small className="muted">
                    {ATTRIBUTION_LABELS[speaker.source] || speaker.source}
                  </small>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
      {!!meta.alternatives?.length && (
        <div className="ud-block">
          <strong>Variantes par téléphone</strong>
          <ul className="ud-alternatives">
            {meta.alternatives.map((alt: UtteranceAlternative, index) => (
              <li
                key={`${alt.stream_id ?? "?"}-${index}`}
                className={
                  (alt.stream_id && alt.stream_id === u.primary_stream_id
                    ? "primary "
                    : "") + (alt.filtered ? "filtered" : "")
                }
              >
                <span className="ud-alt-head">
                  {phoneName(alt.stream_id)}
                  {alt.stream_id && alt.stream_id === u.primary_stream_id
                    ? " · retenu"
                    : ""}
                  <small className="muted">
                    {" "}
                    niveau {fmtNum(alt.level_db, 0, "dB")} · SNR{" "}
                    {fmtNum(alt.snr_db, 0, "dB")} · logprob{" "}
                    {fmtNum(alt.avg_logprob, 2)}
                    {alt.no_speech_prob !== null &&
                    alt.no_speech_prob !== undefined
                      ? ` · pas-de-parole ${fmtNum(alt.no_speech_prob, 2)}`
                      : ""}
                  </small>
                </span>
                <span className="ud-alt-text">
                  {alt.filtered
                    ? `(filtré : ${alt.filtered})`
                    : alt.text || "(vide)"}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}
      {meta.timing && (
        <p className="muted">
          Délais : fin de parole → brut{" "}
          {fmtNum(meta.timing.speech_end_lag_ms, 0, "ms")} (file{" "}
          {fmtNum(meta.timing.asr_queue_ms, 0, "ms")}, calcul{" "}
          {fmtNum(meta.timing.asr_run_ms, 0, "ms")})
        </p>
      )}
    </div>
  );
}
