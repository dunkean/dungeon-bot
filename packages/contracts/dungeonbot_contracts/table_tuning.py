"""Runtime tuning of the multi-phone "table" pipeline, shared by the worker, the API and the UI.

One TableTuning per lobby. The API persists it in session.settings_json["table_tuning"], sends it
in the worker hello and pushes live changes; the worker clamps/validates it and applies it. The UI
builds its controls from tuning_schema() (group order = the order the GM tunes things in a game:
capture -> transcription -> presence/diarization -> segmentation -> identity -> curation -> RAG).

Field metadata (json_schema_extra):
  group  : UI section key (see GROUPS)
  label  : short French label
  help   : one-line French explanation of the effect / trade-off
  unit   : display unit ("ms", "dB", "s", "$/h"...)
  step   : slider step for numbers
  live   : True  -> applied on the next tick, no reconnection
           False -> needs a stream reconnection (worker closes the lobby streams with code 1012 and
                    the site reconnects them automatically) or a model reload (reported in status)
  client : True  -> applied by the phones (browser capture constraints), read by the web app
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

GROUPS: list[dict[str, str]] = [
    {"key": "pipeline", "label": "Chaîne", "help": "Mode de traitement et préréglages."},
    {"key": "capture", "label": "Capture", "help": "Micros des téléphones, synchronisation."},
    {"key": "transcription", "label": "Transcription", "help": "Whisper : qualité, latence, charge GPU."},
    {"key": "presence", "label": "Présence / diarisation", "help": "Qui parle près de quel téléphone."},
    {"key": "segmentation", "label": "Découpage", "help": "Début, fin et longueur des répliques."},
    {"key": "identity", "label": "Identité", "help": "Empreintes vocales et attribution."},
    {"key": "curation", "label": "Curation LLM", "help": "Correction, tri jeu / hors-jeu (Haiku)."},
    {"key": "rag", "label": "Règles / RAG", "help": "Questions de règles et agent documentaire."},
    {"key": "calibration", "label": "Calibration", "help": "Tour de présentation en début de partie."},
    {"key": "archive", "label": "Archive", "help": "Enregistrement de la partie sur le PC de calcul."},
    {"key": "debug", "label": "Diagnostic", "help": "Traces pour l'analyse hors ligne."},
]


def meta(group: str, label: str, help: str, *, unit: str = "", step: float | None = None,
         live: bool = True, client: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {"group": group, "label": label, "help": help, "live": live, "client": client}
    if unit:
        data["unit"] = unit
    if step is not None:
        data["step"] = step
    return data


class TableTuning(BaseModel):
    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    # --- pipeline -------------------------------------------------------------------------------
    pipeline_mode: Literal["table", "legacy"] = Field("table", json_schema_extra=meta(
        "pipeline", "Mode", "table = modèle de présence + 2-3 meilleurs téléphones transcrits ; "
        "legacy = ancien traitement téléphone par téléphone (secours).", live=False))

    # --- capture ----------------------------------------------------------------------------------
    capture_echo_cancellation: bool = Field(False, json_schema_extra=meta(
        "capture", "Annulation d'écho (navigateur)", "À couper : fausse les niveaux entre téléphones.",
        live=False, client=True))
    capture_noise_suppression: bool = Field(False, json_schema_extra=meta(
        "capture", "Réduction de bruit (navigateur)", "À couper : efface les voix lointaines utiles à la "
        "présence.", live=False, client=True))
    capture_auto_gain: bool = Field(False, json_schema_extra=meta(
        "capture", "Gain automatique (navigateur)", "À couper : rend les niveaux incomparables.",
        live=False, client=True))
    max_phone_lag_ms: int = Field(400, ge=100, le=2000, json_schema_extra=meta(
        "capture", "Retard max d'un téléphone", "Au-delà, le téléphone en retard est ignoré pour l'instant "
        "courant (il ne bloque pas les autres).", unit="ms", step=50))
    ring_seconds: int = Field(45, ge=20, le=120, json_schema_extra=meta(
        "capture", "Mémoire audio par téléphone", "Fenêtre glissante conservée en RAM (jamais sur disque).",
        unit="s", step=5))

    # --- transcription ----------------------------------------------------------------------------
    asr_model: Literal["large-v3-turbo", "large-v3", "medium", "small"] = Field("large-v3-turbo",
        json_schema_extra=meta("transcription", "Modèle Whisper", "turbo = meilleur compromis ; large-v3 = "
                               "un peu plus précis, ~2× plus lent.", live=False))
    asr_compute_type: Literal["float16", "int8_float16"] = Field("float16", json_schema_extra=meta(
        "transcription", "Précision de calcul", "int8_float16 = moins de VRAM, un peu plus rapide, "
        "légère perte.", live=False))
    asr_concurrency: int = Field(2, ge=1, le=4, json_schema_extra=meta(
        "transcription", "Transcriptions en parallèle", "Flux Whisper simultanés sur le GPU (plus = moins de "
        "file d'attente, plus de chaleur).", step=1, live=False))
    asr_streams: int = Field(2, ge=1, le=3, json_schema_extra=meta(
        "transcription", "Téléphones transcrits par réplique", "1 = le meilleur seulement ; 2-3 = variantes "
        "envoyées à la curation.", step=1))
    asr_alt_max_gap_db: float = Field(6.0, ge=0, le=30, json_schema_extra=meta(
        "transcription", "Écart max pour une variante", "Un 2e/3e téléphone n'est transcrit que s'il est à "
        "moins de X dB du meilleur.", unit="dB", step=0.5))
    asr_beam_size: int = Field(1, ge=1, le=5, json_schema_extra=meta(
        "transcription", "Faisceau (beam)", "1 = rapide ; 5 = ~3-5× plus lent pour un gain faible mesuré.",
        step=1))
    asr_prompt: Literal["off", "disfluency", "campaign", "both"] = Field("off", json_schema_extra=meta(
        "transcription", "Amorce Whisper", "off mesuré meilleur sur téléphone (−2 à −4 pts d'erreurs vs campaign). "
        "campaign = noms de la table et lexique ; disfluency = « euh, ben » (aide au micro-casque seulement)."))
    asr_speaker_context: bool = Field(False, json_schema_extra=meta(
        "transcription", "Contexte du locuteur", "Ajoute la dernière réplique du même joueur à l'amorce."))
    asr_temperature_fallback: bool = Field(False, json_schema_extra=meta(
        "transcription", "Repli en température", "Relance si la sortie est douteuse (plus lent, parfois mieux)."))
    asr_hallucination_filter: bool = Field(True, json_schema_extra=meta(
        "transcription", "Filtre d'hallucinations", "Écarte « Sous-titrage… », répétitions, silence transcrit."))
    asr_no_speech_drop: float = Field(0.6, ge=0, le=1, json_schema_extra=meta(
        "transcription", "Seuil « pas de parole »", "Avec la confiance ci-dessous, écarte la sortie.", step=0.05))
    asr_logprob_drop: float = Field(-1.0, ge=-5, le=0, json_schema_extra=meta(
        "transcription", "Confiance minimale", "Log-probabilité moyenne sous laquelle une sortie « sans "
        "parole » est écartée.", step=0.1))
    asr_partials_ms: int = Field(1500, ge=0, le=5000, json_schema_extra=meta(
        "transcription", "Transcription provisoire", "Intervalle des partiels sur le meilleur téléphone "
        "(0 = coupé).", unit="ms", step=250))
    asr_max_backlog_ms: int = Field(4000, ge=500, le=20000, json_schema_extra=meta(
        "transcription", "File d'attente max", "Au-delà : on coupe les partiels puis les variantes pour "
        "garder le direct.", unit="ms", step=250))

    # --- presence ---------------------------------------------------------------------------------
    presence_enabled: bool = Field(True, json_schema_extra=meta(
        "presence", "Modèle de présence", "Coupé : attribution par empreinte vocale et propriétaire seulement."))
    vad_mode: Literal["silero", "energy"] = Field("silero", json_schema_extra=meta(
        "presence", "Détection de parole", "silero = fiable (CPU léger) ; energy = plus léger, moins fiable."))
    vad_threshold: float = Field(0.5, gt=0, lt=1, json_schema_extra=meta(
        "presence", "Seuil de parole (silero)", "Plus haut = moins de bruits pris pour de la parole.", step=0.05))
    energy_vad_db: float = Field(9.0, ge=0, le=40, json_schema_extra=meta(
        "presence", "Seuil de parole (énergie)", "Niveau au-dessus du bruit de fond.", unit="dB", step=0.5))
    noise_window_s: int = Field(20, ge=5, le=120, json_schema_extra=meta(
        "presence", "Fenêtre bruit de fond", "Durée pour estimer le bruit de fond de chaque téléphone.",
        unit="s", step=5))
    presence_method: Literal["profile", "fit"] = Field("profile", json_schema_extra=meta(
        "presence", "Méthode", "profile = profil de niveaux sur une fenêtre glissante comparé aux profils "
        "calibrés (robuste, un locuteur à la fois) ; fit = décomposition trame par trame (détecte les "
        "chevauchements, plus instable)."))
    presence_window_frames: int = Field(25, ge=5, le=100, json_schema_extra=meta(
        "presence", "Fenêtre du profil", "Trames de 20 ms (méthode profile) : plus long = plus fiable, "
        "plus lent à suivre un changement de locuteur.", step=5))
    presence_learn_calibrated: bool = Field(False, json_schema_extra=meta(
        "presence", "Adapter les joueurs calibrés", "Coupé : les profils mesurés au tour de présentation "
        "restent figés (l'apprentissage en partie dérivait sur ses propres erreurs)."))
    presence_smoothing_frames: int = Field(5, ge=1, le=25, json_schema_extra=meta(
        "presence", "Lissage", "Trames de 20 ms moyennées avant d'estimer qui parle.", step=1))
    presence_active_share: float = Field(0.3, ge=0.05, le=0.9, json_schema_extra=meta(
        "presence", "Part minimale d'un locuteur", "Part de l'énergie expliquée pour déclarer quelqu'un actif "
        "(plus bas = plus de chevauchements détectés).", step=0.05))
    presence_min_snr_db: float = Field(6.0, ge=0, le=30, json_schema_extra=meta(
        "presence", "Niveau minimal d'un locuteur", "Au-dessus du bruit, sur son meilleur téléphone.",
        unit="dB", step=0.5))
    presence_l1: float = Field(0.05, ge=0, le=1, json_schema_extra=meta(
        "presence", "Parcimonie", "Pousse vers « une seule personne parle » (plus haut = moins de "
        "chevauchements fantômes).", step=0.01))
    presence_prior_other_db: float = Field(-9.0, ge=-30, le=0, json_schema_extra=meta(
        "presence", "A priori hors de son téléphone", "Niveau supposé d'un joueur sur les autres téléphones "
        "avant apprentissage.", unit="dB", step=0.5))
    presence_prior_strength: int = Field(50, ge=1, le=1000, json_schema_extra=meta(
        "presence", "Force de l'a priori", "En trames : plus haut = le modèle s'écarte plus lentement de "
        "« chacun devant son téléphone ».", step=10))
    presence_learning_rate: float = Field(0.02, ge=0, le=0.5, json_schema_extra=meta(
        "presence", "Vitesse d'adaptation", "Suivi des déplacements (téléphone poussé, joueur penché).",
        step=0.005))
    presence_learn_min_conf: float = Field(0.8, ge=0.5, le=1, json_schema_extra=meta(
        "presence", "Confiance pour apprendre", "Seules les répliques attribuées au-dessus de ce seuil "
        "mettent à jour le modèle.", step=0.05))

    # --- segmentation -----------------------------------------------------------------------------
    seg_min_speech_ms: int = Field(200, ge=60, le=1000, json_schema_extra=meta(
        "segmentation", "Parole min pour ouvrir", "Évite d'ouvrir une réplique sur un claquement.", unit="ms",
        step=20))
    seg_silence_ms: int = Field(500, ge=150, le=2000, json_schema_extra=meta(
        "segmentation", "Silence de fin", "Silence du locuteur (pas des autres) qui clôt sa réplique : plus "
        "court = moins de latence, plus de coupures.", unit="ms", step=50))
    seg_pad_ms: int = Field(200, ge=0, le=600, json_schema_extra=meta(
        "segmentation", "Marge audio", "Ajoutée avant/après pour ne pas couper les syllabes.", unit="ms",
        step=20))
    seg_max_s: float = Field(12.0, ge=3, le=25, json_schema_extra=meta(
        "segmentation", "Réplique max", "Au-delà, coupure sur la pause la plus marquée.", unit="s", step=0.5))
    seg_split_search_ms: int = Field(2500, ge=500, le=6000, json_schema_extra=meta(
        "segmentation", "Recherche de coupure", "Fenêtre où chercher la pause avant la limite.", unit="ms",
        step=250))
    seg_split_overlap_ms: int = Field(300, ge=0, le=1000, json_schema_extra=meta(
        "segmentation", "Recouvrement aux coupures", "Audio partagé entre deux morceaux (doublons de mots "
        "retirés).", unit="ms", step=50))
    seg_min_keep_ms: int = Field(300, ge=100, le=2000, json_schema_extra=meta(
        "segmentation", "Réplique min conservée", "Plus court = rires, « ouais » gardés (la curation filtre).",
        unit="ms", step=50))
    seg_anonymous: bool = Field(True, json_schema_extra=meta(
        "segmentation", "Parole non attribuée", "Transcrire aussi la parole que la présence n'attribue à "
        "personne (attribuée ensuite par empreinte/curation)."))

    # --- identity ---------------------------------------------------------------------------------
    id_voiceprint_min_cosine: float = Field(0.55, ge=0, le=1, json_schema_extra=meta(
        "identity", "Score min empreinte", "0,55 mesuré : 0 erreur sur table simulée.", step=0.01))
    id_voiceprint_margin: float = Field(0.10, ge=0, le=1, json_schema_extra=meta(
        "identity", "Marge empreinte", "Écart minimal avec la 2e voix la plus proche.", step=0.01))
    id_min_embedding_s: float = Field(1.5, ge=0.5, le=10, json_schema_extra=meta(
        "identity", "Parole min pour l'empreinte", "Plus court = plus d'identifications, moins sûres.",
        unit="s", step=0.25))
    id_voiceprint_weight: float = Field(1.0, ge=0, le=5, json_schema_extra=meta(
        "identity", "Poids de l'empreinte", "Dans la décision combinée empreinte × présence.", step=0.1))
    id_presence_weight: float = Field(1.0, ge=0, le=5, json_schema_extra=meta(
        "identity", "Poids de la présence", "Dans la décision combinée empreinte × présence.", step=0.1))
    id_always_attribute: bool = Field(True, json_schema_extra=meta(
        "identity", "Toujours attribuer", "Pas d'inconnu à la table : une réplique douteuse va au joueur le "
        "plus probable (confiance basse affichée) au lieu de rester anonyme."))
    id_session_styles: bool = Field(True, json_schema_extra=meta(
        "identity", "Voix de calibration", "Utilise les voix joueur/personnage enregistrées au tour de "
        "présentation (en mémoire, effacées en fin de partie)."))
    presence_profile_temp_db: float = Field(3.0, ge=0.3, le=6.0, json_schema_extra=meta(
        "presence", "Netteté du profil (dB)", "Écart de profil de niveaux (dB RMS) qui départage deux joueurs : "
        "plus petit = décision par réplique plus tranchée.", step=0.1))
    trust_enabled: bool = Field(False, json_schema_extra=meta(
        "identity", "Cache de confiance", "Garde les répliques validées par deux sources (voix + niveaux, ou "
        "calibration) comme exemples de position. Mesuré : neutre sur table propre, −2 à −15 pts sur table en "
        "vrac (désactivé par défaut, à tester en vrai)."))
    trust_validate_count: int = Field(3, ge=1, le=10, json_schema_extra=meta(
        "identity", "Validation après N accords", "Accords voix + niveaux consécutifs pour valider un joueur."))
    trust_horizon_s: float = Field(600.0, ge=30, le=7200, json_schema_extra=meta(
        "identity", "Mémoire des exemples (s)", "Âge maximal d'une réplique validée utilisée comme exemple.",
        step=30))
    id_learn_from_voiceprint: bool = Field(True, json_schema_extra=meta(
        "identity", "Apprendre des empreintes sûres", "Une réplique identifiée sûrement met à jour la présence."))

    # --- curation ---------------------------------------------------------------------------------
    cur_mode: Literal["batch", "per_utterance", "off"] = Field("batch", json_schema_extra=meta(
        "curation", "Mode de curation", "batch = une conversation corrigée par petits lots (variantes, "
        "locuteur, jeu/hors-jeu) ; per_utterance = ancien appel par réplique ; off = texte brut."))
    cur_tier: Literal["fast", "smart"] = Field("fast", json_schema_extra=meta(
        "curation", "Modèle", "fast = Haiku ; smart = Sonnet (plus cher, plus lent)."))
    cur_max_wait_ms: int = Field(2500, ge=300, le=15000, json_schema_extra=meta(
        "curation", "Attente max", "Délai max entre une réplique brute et l'envoi au LLM.", unit="ms", step=100))
    cur_idle_ms: int = Field(800, ge=100, le=5000, json_schema_extra=meta(
        "curation", "Envoi après silence", "Envoie dès que la table se tait ce temps-là.", unit="ms", step=100))
    cur_batch_max: int = Field(6, ge=1, le=30, json_schema_extra=meta(
        "curation", "Répliques par lot", "Envoi immédiat à ce nombre.", step=1))
    cur_context_lines: int = Field(12, ge=0, le=60, json_schema_extra=meta(
        "curation", "Contexte", "Répliques corrigées précédentes renvoyées comme contexte.", step=1))
    cur_alternatives: int = Field(2, ge=1, le=3, json_schema_extra=meta(
        "curation", "Variantes envoyées", "Transcriptions de téléphones différents par réplique.", step=1))
    cur_allow_speaker_change: bool = Field(True, json_schema_extra=meta(
        "curation", "Le LLM peut corriger le locuteur", "Parmi les candidats proposés seulement."))
    cur_drop_noise: bool = Field(True, json_schema_extra=meta(
        "curation", "Marquer le bruit", "Doublons/bruits marqués « écartés » (le brut reste consultable)."))
    cur_summary_every_s: int = Field(120, ge=0, le=1800, json_schema_extra=meta(
        "curation", "Résumé de séance", "Toutes les N s, Haiku met à jour un résumé de la séance (scène, PNJ, noms) "
        "renvoyé au correcteur pour mieux reconnaître les noms et le fil (0 = désactivé, ~0,002 $ par résumé).",
        unit="s", step=30))
    cur_budget_usd_per_hour: float = Field(3.0, ge=0, le=50, json_schema_extra=meta(
        "curation", "Budget", "Au-delà, la curation se met en pause (0 = illimité).", unit="$/h", step=0.5))

    # --- rag --------------------------------------------------------------------------------------
    rag_voice_tier: Literal["fast", "smart"] = Field("fast", json_schema_extra=meta(
        "rag", "Modèle des questions vocales", "Bouton « question de règle » : fast = Haiku, smart = Sonnet."))
    rag_voice_max_s: int = Field(15, ge=3, le=30, json_schema_extra=meta(
        "rag", "Durée max d'une question vocale", "Appui long sur le bouton.", unit="s", step=1, client=True))

    # --- calibration ------------------------------------------------------------------------------
    cal_seconds_per_style: int = Field(12, ge=5, le=40, json_schema_extra=meta(
        "calibration", "Durée par voix", "Temps de parole demandé à chaque joueur et par voix.", unit="s",
        step=1))
    cal_styles: Literal["player", "player_character"] = Field("player_character", json_schema_extra=meta(
        "calibration", "Voix demandées", "player_character = voix du joueur puis voix du personnage."))

    # --- archive ----------------------------------------------------------------------------------
    archive_enabled: bool = Field(True, json_schema_extra=meta(
        "archive", "Archiver la partie", "Garde sur le PC de calcul les transcriptions brutes et corrigées, les "
        "décisions de locuteur et (si activé) le son. Annoncé aux joueurs dans le lobby.", live=False, client=True))
    archive_audio: bool = Field(True, json_schema_extra=meta(
        "archive", "Enregistrer le son", "Un fichier WAV par téléphone (~115 Mo par heure et par téléphone), pour "
        "une analyse ou une passe de transcription ultérieure.", live=False, client=True))
    archive_decisions: bool = Field(True, json_schema_extra=meta(
        "archive", "Archiver les décisions", "Scores de présence, empreinte vocale et choix du locuteur pour chaque "
        "réplique, plus un instantané du modèle de présence toutes les 10 s (quelques Mo par partie)."))

    # --- debug ------------------------------------------------------------------------------------
    debug_trace: bool = Field(False, json_schema_extra=meta(
        "debug", "Trace de diagnostic", "Garde en RAM les niveaux, présences et décisions (sans audio ni "
        "texte) pour export JSON."))


PRESETS: dict[str, dict[str, Any]] = {
    "equilibre": {
        "label": "Équilibré", "help": "Point de départ : 2 téléphones transcrits, partiels 1,5 s, Haiku par lots.",
        "values": {},
    },
    "latence": {
        "label": "Latence minimale", "help": "Répliques courtes, 1 téléphone, partiels rapides, curation vite.",
        "values": {"asr_streams": 1, "asr_partials_ms": 1000, "seg_silence_ms": 350, "seg_max_s": 8.0,
                   "cur_max_wait_ms": 1500, "cur_idle_ms": 500, "cur_batch_max": 3, "asr_beam_size": 1},
    },
    "qualite": {
        "label": "Qualité", "help": "Faisceau 5 (−1 pt d'erreurs mesuré, +25 % GPU), 2 téléphones (le 3e "
        "n'apporte rien mesuré), sans amorce, Haiku attend un peu plus pour fusionner.",
        "values": {"asr_streams": 2, "asr_alt_max_gap_db": 10.0, "asr_beam_size": 5, "asr_prompt": "off",
                   "asr_partials_ms": 2500, "cur_alternatives": 3, "cur_max_wait_ms": 3500},
    },
    "eco": {
        "label": "Silencieux", "help": "GPU au minimum : 1 téléphone, pas de partiels, 1 transcription à la fois.",
        "values": {"asr_streams": 1, "asr_partials_ms": 0, "asr_concurrency": 1, "asr_beam_size": 1,
                   "cur_alternatives": 1, "vad_mode": "energy"},
    },
    "secours": {
        "label": "Secours (ancien mode)", "help": "Ancien traitement par téléphone : à utiliser si le mode table "
        "déraille. Limiter le nombre de téléphones.",
        "values": {"pipeline_mode": "legacy"},
    },
}


def apply_patch(current: dict[str, Any] | None, patch: dict[str, Any] | None = None,
                preset: str | None = None) -> TableTuning:
    """current (persisted) + preset values + patch -> validated tuning. Unknown keys are ignored.

    Raises pydantic.ValidationError on out-of-range values (the API returns 422).
    """
    data = dict(current or {})
    if preset:
        if preset not in PRESETS:
            raise ValueError(f"unknown preset {preset!r}")
        data = {**TableTuning().model_dump(), **PRESETS[preset]["values"]} if preset != "equilibre" else {}
    data.update(patch or {})
    return TableTuning.model_validate(data)


def field_meta(key: str) -> dict[str, Any]:
    """UI/behaviour metadata of a tuning field (see the module docstring)."""
    extra = TableTuning.model_fields[key].json_schema_extra
    return dict(extra) if isinstance(extra, dict) else {}


def changed_keys(old: TableTuning, new: TableTuning) -> set[str]:
    a, b = old.model_dump(), new.model_dump()
    return {key for key in b if a.get(key) != b[key]}


def needs_reconnect(old: TableTuning, new: TableTuning) -> bool:
    """True when a changed field is not live (stream reconnection / model reload needed)."""
    return any(not field_meta(key).get("live", True) for key in changed_keys(old, new))


def tuning_schema() -> dict[str, Any]:
    """UI description: groups (ordered) with their fields, plus presets."""
    schema = TableTuning.model_json_schema()
    props = schema.get("properties", {})
    defaults = TableTuning().model_dump()
    groups = []
    for group in GROUPS:
        fields = []
        for key, prop in props.items():
            info = field_meta(key)
            if info.get("group") != group["key"]:
                continue
            kind = prop.get("type")
            options = prop.get("enum")
            if options is None and "anyOf" in prop:
                options = next((p.get("enum") for p in prop["anyOf"] if "enum" in p), None)
            fields.append({
                "key": key,
                "type": "select" if options else {"boolean": "bool", "integer": "int", "number": "float"}.get(
                    kind, "str"),
                "options": options,
                "default": defaults[key],
                "min": prop.get("minimum", prop.get("exclusiveMinimum")),
                "max": prop.get("maximum", prop.get("exclusiveMaximum")),
                "label": info.get("label", key), "help": info.get("help", ""), "unit": info.get("unit", ""),
                "step": info.get("step"), "live": info.get("live", True), "client": info.get("client", False),
            })
        groups.append({**group, "fields": fields})
    return {"groups": groups,
            "presets": [{"key": key, "label": value["label"], "help": value["help"], "values": value["values"]}
                        for key, value in PRESETS.items()]}
