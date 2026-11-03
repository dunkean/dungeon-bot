import { api, APIError } from "./api";
import {
  getCaptureConstraints,
  rememberCaptureConstraints,
  type CaptureConstraints,
} from "./tableTypes";
export type CaptureState = {
  status: string;
  level: number;
  warning: string | null;
  mode?: string;
  muted?: boolean;
};
export const RESTART_NOTICE = "Redémarrez le micro pour appliquer";
export function encodePacket(
  sequence: number,
  sampleIndex: number,
  pcm: ArrayBuffer,
): ArrayBuffer {
  const packet = new ArrayBuffer(18 + pcm.byteLength);
  const view = new DataView(packet);
  new Uint8Array(packet, 0, 4).set([68, 66, 79, 84]);
  view.setUint8(4, 1);
  view.setUint32(6, sequence, true);
  view.setBigUint64(10, BigInt(sampleIndex), true);
  new Uint8Array(packet, 18).set(new Uint8Array(pcm));
  return packet;
}
export class Microphone {
  context: AudioContext | null = null;
  media: MediaStream | null = null;
  node: AudioWorkletNode | null = null;
  source: MediaStreamAudioSourceNode | null = null;
  socket: WebSocket | null = null;
  sequence = 0;
  enabled = false;
  streamConfirmed = false;
  muted = false;
  aligned = false;
  anchored = false;
  needsAlignment = false;
  disposed = false;
  sessionId: string | null = null;
  deviceId: string | null = null;
  state: CaptureState = {
    status: "Microphone arrêté",
    level: 0,
    warning: null,
  };
  lastLevelUpdate = 0;
  retry = 0;
  reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  syncTimer: ReturnType<typeof setInterval> | null = null;
  wake: WakeLockSentinel | null = null;
  /** Browser processing wanted by the session tuning (client fields); defaults are all off. */
  constraints: CaptureConstraints = getCaptureConstraints();
  appliedConstraints: CaptureConstraints | null = null;
  constructor(private listener: (state: CaptureState) => void) {}
  update(partial: Partial<CaptureState>) {
    this.state = { ...this.state, ...partial };
    this.listener(this.state);
  }
  control(type: string) {
    if (this.socket?.readyState === WebSocket.OPEN)
      this.socket.send(JSON.stringify({ type }));
  }
  visibility = () => {
    if (document.hidden) {
      this.update({
        status: "Capture suspendue",
        warning:
          "Capture susceptible d’être suspendue. Gardez cette page active et l’écran allumé.",
      });
      this.control("mute");
    } else {
      this.needsAlignment = true;
      this.context?.resume().catch(() => {});
      if (!this.muted) this.control("unmute");
    }
  };
  deviceChanged = () => {
    this.update({
      warning:
        "La liste des microphones a changé. Vérifiez le microphone actif.",
    });
  };
  /** Releases the capture graph (not the socket) so that prepare() can rebuild it with new constraints. */
  async teardownMedia() {
    document.removeEventListener("visibilitychange", this.visibility);
    navigator.mediaDevices.removeEventListener(
      "devicechange",
      this.deviceChanged,
    );
    if (this.node) this.node.port.onmessage = null;
    if (this.media)
      this.media.getAudioTracks().forEach((track) => (track.onended = null));
    this.media?.getTracks().forEach((track) => track.stop());
    this.node?.disconnect();
    this.source?.disconnect();
    const context = this.context;
    if (context) context.onstatechange = null;
    this.media = null;
    this.node = null;
    this.source = null;
    this.context = null;
    this.appliedConstraints = null;
    this.aligned = false;
    this.anchored = false;
    await context?.close().catch(() => {});
    await this.wake?.release().catch(() => {});
    this.wake = null;
  }
  async prepare() {
    if (this.context) {
      const a = this.appliedConstraints;
      const b = this.constraints;
      const stale =
        !!a &&
        (a.echoCancellation !== b.echoCancellation ||
          a.noiseSuppression !== b.noiseSuppression ||
          a.autoGainControl !== b.autoGainControl);
      if (!stale) return;
      await this.teardownMedia(); // capture settings changed: reopen the microphone
    }
    if (!window.isSecureContext)
      throw new Error("HTTPS requis pour accéder au microphone.");
    this.media = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        ...this.constraints,
      },
      video: false,
    });
    this.appliedConstraints = { ...this.constraints };
    this.context = new AudioContext();
    await this.context.resume();
    await this.context.audioWorklet.addModule("/audio/pcm-worklet.js");
    this.source = this.context.createMediaStreamSource(this.media);
    this.node = new AudioWorkletNode(this.context, "dungeonbot-pcm");
    const gain = this.context.createGain();
    gain.gain.value = 0;
    this.source.connect(this.node);
    this.node.connect(gain);
    gain.connect(this.context.destination);
    this.context.onstatechange = () => {
      if (this.context?.state === "suspended") {
        this.control("mute");
        this.needsAlignment = true;
        this.update({
          status: "Capture suspendue",
          warning: "Touchez « Reprendre le micro » pour réactiver l’audio.",
        });
      }
    };
    this.media.getAudioTracks()[0].onended = () => {
      this.pause();
      this.update({
        status: "Microphone perdu",
        warning: "Le navigateur a arrêté le microphone.",
      });
    };
    document.addEventListener("visibilitychange", this.visibility);
    navigator.mediaDevices.addEventListener("devicechange", this.deviceChanged);
    this.node.port.onmessage = ({ data }) => {
      if (performance.now() - this.lastLevelUpdate > 150) {
        this.lastLevelUpdate = performance.now();
        this.update({ level: data.rms });
      }
      if (
        this.enabled &&
        this.socket?.readyState === WebSocket.OPEN &&
        this.aligned &&
        !this.muted &&
        !document.hidden
      ) {
        if (!this.anchored || this.needsAlignment) {
          const clientTime =
            performance.now() -
            Math.max(0, this.context!.currentTime - data.audio_time) * 1000;
          this.socket.send(
            JSON.stringify({
              type: this.anchored ? "align" : "start",
              client_time: clientTime,
              sample_index: data.sample_index,
            }),
          );
          this.anchored = true;
          this.needsAlignment = false;
        }
        if (this.socket.bufferedAmount > 64000) {
          this.sequence = (this.sequence + 1) >>> 0;
          this.update({ warning: "Réseau saturé : fragment audio perdu." });
          return;
        }
        this.socket.send(
          encodePacket(this.sequence, data.sample_index, data.pcm),
        );
        this.sequence = (this.sequence + 1) >>> 0;
        if (this.streamConfirmed && this.state.status !== "CAPTURE EN COURS")
          this.update({ status: "CAPTURE EN COURS" });
      }
    };
    this.update({ status: "Microphone prêt", warning: null });
    try {
      if (navigator.wakeLock)
        this.wake = await navigator.wakeLock.request("screen");
    } catch {}
  }
  /**
   * New capture constraints from the session tuning (`table.tuning` event). Tries to apply them to the live
   * track; when the browser cannot, asks the user to restart the microphone.
   */
  async setConstraints(next: CaptureConstraints) {
    const same = (a: CaptureConstraints | null, b: CaptureConstraints) =>
      !!a &&
      a.echoCancellation === b.echoCancellation &&
      a.noiseSuppression === b.noiseSuppression &&
      a.autoGainControl === b.autoGainControl;
    if (same(this.constraints, next) && same(this.appliedConstraints, next))
      return;
    this.constraints = { ...next };
    rememberCaptureConstraints(this.constraints);
    const track = this.media?.getAudioTracks()[0];
    if (!track || same(this.appliedConstraints, next)) return;
    try {
      await track.applyConstraints(next);
      const got = track.getSettings();
      const matches =
        (got.echoCancellation ?? next.echoCancellation) ===
          next.echoCancellation &&
        (got.noiseSuppression ?? next.noiseSuppression) ===
          next.noiseSuppression &&
        (got.autoGainControl ?? next.autoGainControl) === next.autoGainControl;
      if (matches) {
        this.appliedConstraints = { ...next };
        if (this.state.warning?.startsWith(RESTART_NOTICE))
          this.update({ warning: null });
        return;
      }
    } catch {}
    this.update({
      warning: `${RESTART_NOTICE} : les réglages de capture de la table ont changé (Arrêter ce microphone, puis Autoriser et tester mon microphone).`,
    });
  }
  async connect(sessionId: string, deviceId: string) {
    this.enabled = true;
    if (
      this.sessionId === sessionId &&
      this.deviceId === deviceId &&
      this.socket?.readyState === WebSocket.OPEN
    ) {
      this.needsAlignment = true;
      this.control("resume");
      if (this.muted) this.control("mute");
      this.update({
        status: this.muted
          ? "Mon enregistrement en pause"
          : "Reprise du microphone…",
      });
      return;
    }
    this.sessionId = sessionId;
    this.deviceId = deviceId;
    await this.open();
  }
  async open() {
    if (this.disposed || !this.enabled || !this.sessionId) return;
    this.update({ status: "Connexion audio…" });
    try {
      const { ticket } = await api<{ ticket: string }>(
        `/sessions/${this.sessionId}/tickets`,
        "POST",
        { purpose: "audio", device_id: this.deviceId },
      );
      if (!this.enabled || this.disposed) return;
      const ws = new WebSocket(
        `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/v1/sessions/${this.sessionId}/audio?ticket=${encodeURIComponent(ticket)}`,
      );
      this.socket = ws;
      this.streamConfirmed = false;
      this.aligned = false;
      this.anchored = false;
      let syncCount = 0;
      const sync = () =>
        ws.readyState === WebSocket.OPEN &&
        ws.send(
          JSON.stringify({
            type: "sync",
            id: crypto.randomUUID(),
            client_send: performance.now(),
          }),
        );
      ws.onmessage = ({ data }) => {
        const event = JSON.parse(data);
        switch (event.type) {
          case "hello":
            sync();
            break;
          case "sync":
            ws.send(
              JSON.stringify({
                type: "sync_result",
                id: event.id,
                client_recv: performance.now(),
              }),
            );
            break;
          case "sync_ack":
            if (!event.reliable && syncCount++ < 8) {
              sync();
            } else if (event.reliable) {
              this.aligned = true;
              this.needsAlignment = true;
              if (!this.syncTimer) this.syncTimer = setInterval(sync, 10000);
            } else {
              this.update({
                warning: "Synchronisation incertaine : flux interrompu.",
              });
              ws.close();
            }
            break;
          case "connected":
            this.streamConfirmed = true;
            this.retry = 0;
            if (this.muted || document.hidden) this.control("mute");
            this.update({
              status: this.muted
                ? "Mon enregistrement en pause"
                : "CAPTURE EN COURS",
              muted: this.muted,
              warning: null,
              mode: event.mode,
            });
            break;
          case "gap":
            this.update({ warning: `Fragment audio perdu : ${event.reason}` });
            break;
          case "error":
            this.update({ warning: event.detail });
            break;
          case "flow_control":
            this.update({ warning: "Worker saturé : fragment perdu." });
            break;
        }
      };
      ws.onclose = (event) => {
        if (this.socket !== ws) return;
        this.streamConfirmed = false;
        this.aligned = false;
        this.anchored = false;
        if (this.syncTimer) {
          clearInterval(this.syncTimer);
          this.syncTimer = null;
        }
        if ([4400, 4401, 4403].includes(event.code)) {
          this.enabled = false;
          this.update({
            status: "Capture arrêtée",
            warning:
              "Flux refusé ou accès expiré. Vérifiez vos consentements et préparez à nouveau le microphone.",
          });
          return;
        }
        if (this.enabled && !this.disposed) {
          this.update({
            status: "Audio déconnecté",
            warning:
              "La capture est interrompue. Les fragments perdus ne seront pas récupérés.",
          });
          this.reconnectTimer = setTimeout(
            () => this.open(),
            Math.min(5000, 500 * 2 ** this.retry++),
          );
        }
      };
    } catch (error) {
      this.update({
        status: "Audio indisponible",
        warning: (error as Error).message,
      });
      if (
        error instanceof APIError &&
        [401, 403, 404, 409].includes(error.status)
      )
        this.enabled = false;
      if (this.enabled && !this.disposed)
        this.reconnectTimer = setTimeout(() => this.open(), 5000);
    }
  }
  setMuted(muted: boolean) {
    this.muted = muted;
    this.media?.getAudioTracks().forEach((track) => {
      track.enabled = !muted;
    });
    if (!muted) this.needsAlignment = true;
    if (this.socket?.readyState === WebSocket.OPEN)
      this.socket.send(JSON.stringify({ type: muted ? "mute" : "unmute" }));
    this.update({
      status: muted
        ? "Mon enregistrement en pause"
        : this.enabled
          ? "Reprise du microphone…"
          : "Microphone prêt",
      muted,
    });
  }
  pause() {
    this.enabled = false;
    this.socket?.close();
    this.socket = null;
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    if (this.syncTimer) {
      clearInterval(this.syncTimer);
      this.syncTimer = null;
    }
    this.update({ status: "Capture arrêtée" });
  }
  suspendSession() {
    this.enabled = false;
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    this.control("pause");
    this.update({ status: "Partie en pause · capture suspendue" });
  }
  async resumeContext() {
    await this.context?.resume();
    this.needsAlignment = true;
    if (!this.muted) this.control("unmute");
  }
  async dispose() {
    this.disposed = true;
    this.pause();
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    if (this.syncTimer) clearInterval(this.syncTimer);
    document.removeEventListener("visibilitychange", this.visibility);
    navigator.mediaDevices.removeEventListener(
      "devicechange",
      this.deviceChanged,
    );
    this.media?.getTracks().forEach((track) => track.stop());
    this.node?.disconnect();
    this.source?.disconnect();
    await this.context?.close();
    await this.wake?.release();
  }
}
