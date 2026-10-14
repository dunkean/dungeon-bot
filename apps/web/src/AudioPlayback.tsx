import { useEffect, useRef, useState } from "react";
import { pcmWav } from "./pcm";

/** One private clip in memory; clear native player and Blob on scope removal. */
export function AudioPlayback({
  path,
  label,
  expiresAt,
}: {
  path: string;
  label: string;
  expiresAt?: string;
}) {
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const controller = useRef<AbortController | null>(null);
  const blob = useRef("");
  const player = useRef<HTMLAudioElement>(null);
  useEffect(() => {
    const audio = player.current;
    return () => {
      controller.current?.abort();
      audio?.pause();
      audio?.removeAttribute("src");
      audio?.load();
      if (blob.current) URL.revokeObjectURL(blob.current);
    };
  }, [path]);
  useEffect(() => {
    if (!expiresAt) return;
    let timer: ReturnType<typeof setTimeout>;
    function expire() {
      const remaining = new Date(expiresAt!).getTime() - Date.now();
      if (remaining > 0) {
        timer = setTimeout(expire, Math.min(remaining, 86_400_000));
        return;
      }
      controller.current?.abort();
      player.current?.pause();
      if (blob.current) URL.revokeObjectURL(blob.current);
      blob.current = "";
      setUrl("");
      setError("Extrait expiré.");
    }
    expire();
    return () => clearTimeout(timer);
  }, [expiresAt]);
  async function load() {
    if (expiresAt && !(new Date(expiresAt).getTime() > Date.now())) {
      setError("Extrait expiré.");
      return;
    }
    const pending = new AbortController();
    controller.current?.abort();
    controller.current = pending;
    player.current?.pause();
    if (blob.current) URL.revokeObjectURL(blob.current);
    blob.current = "";
    setUrl("");
    setError("");
    setBusy(true);
    try {
      const response = await fetch("/api/v1" + path, {
        credentials: "same-origin",
        signal: pending.signal,
      });
      if (!response.ok)
        throw new Error("Extrait indisponible ou accès expiré.");
      if (
        response.headers.get("X-Audio-Format") !==
        "pcm16le;rate=16000;channels=1"
      )
        throw new Error("Format audio inattendu.");
      const pcm = await response.arrayBuffer();
      if (!pcm.byteLength || pcm.byteLength % 2 || pcm.byteLength > 2_000_000)
        throw new Error("Extrait audio invalide.");
      if (pending.signal.aborted) return;
      blob.current = URL.createObjectURL(pcmWav(pcm));
      setUrl(blob.current);
    } catch (failure) {
      if (!pending.signal.aborted) setError((failure as Error).message);
    } finally {
      if (!pending.signal.aborted) setBusy(false);
    }
  }
  return (
    <div>
      <button className="subtle" disabled={busy} onClick={load}>
        {busy ? "Chargement…" : label}
      </button>
      {error && <p role="alert">{error}</p>}
      <audio
        ref={player}
        hidden={!url}
        controls
        src={url || undefined}
        aria-label={label}
        style={{ width: "100%" }}
      />
    </div>
  );
}
