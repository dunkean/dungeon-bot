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
/** About 20 s of audio: the socket rides out a stall instead of dropping frames for good. */
export const MAX_BUFFERED_BYTES = 640000;
/** Above this, an align or a sync would wait behind audio and report a stale time. */
export const BACKED_UP_BYTES = 8000;
/**
 * Silence after which a socket counts as lost: one that stalls without closing is otherwise only
 * noticed when TCP gives up. Acks come about every 0.5 s while audio flows; muted or paused, only
 * the sync every 10 s answers. The short limit applies once the stream is confirmed: until then the
 * server may be busy opening the worker link.
 */
export const SILENT_SOCKET_MS = 6000;
export const QUIET_SOCKET_MS = 15000;
const SENDING_WITHIN_MS = 2000;
const WATCHDOG_INTERVAL_MS = 1000;
/** 500 ms doubling up to 2 s, a quarter of it left to chance so that phones do not retry in lockstep. */
export function reconnectDelay(attempt: number, random = Math.random()) {
  return Math.min(2000, 500 * 2 ** attempt) * (0.75 + 0.25 * random);
}
/** The server closes the stream above 2000 ms: such a sample only measures a stalled uplink. */
export const MAX_SYNC_RTT_MS = 1800;
/** `window.DungeonBotAndroid`, injected by the Android app on its own origin only. */
export type AndroidBridge = {
  startMic(sessionId: string, deviceId: string): void;
  stopMic(): void;
  setMuted(muted: boolean): void;
  getState(): string;
};
declare global {
  interface Window {
    DungeonBotAndroid?: AndroidBridge;
    dungeonbotNativeMic?: (state: string) => void;
  }
}
export function androidBridge(): AndroidBridge | undefined {
  return typeof window === "undefined" ? undefined : window.DungeonBotAndroid;
}
export type NativeMicState = CaptureState & { running: boolean };
/** State pushed by the Android service, or null when it has nothing to say yet. */
export function parseNativeState(json: string): NativeMicState | null {
  try {
    const native = JSON.parse(json);
    if (typeof native?.status !== "string") return null;
    return {
      running: !!native.running,
      status: native.status,
      level: Number(native.level) || 0,
      warning: native.warning ?? null,
      muted: !!native.muted,
      ...(native.mode ? { mode: native.mode } : {}),
    };
  } catch {
    return null;
  }
}
type WorkletFrame = {
  pcm: ArrayBuffer;
  sample_index: number;
  audio_time: number;
  rms: number;
};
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
/** Worst case for the server to release a dead socket: about 40 s to notice it, then the worker flush. */
const DEVICE_RELEASE_MS = 90_000;

export class Microphone {
  context: AudioContext | null = null;
  media: MediaStream | null = null;
  node: AudioWorkletNode | null = null;
  source: MediaStreamAudioSourceNode | null = null;
  socket: WebSocket | null = null;
  sequence = 0;
  enabled = false;
  /** The server accepted a socket of ours for this device, so a 4409 may be our own dead socket. */
  heldStream = false;
  /** First 4409 of the current wait for the server to release that socket. */
  deviceBusySince: number | null = null;
  streamConfirmed = false;
  muted = false;
  aligned = false;
  anchored = false;
  needsAlignment = false;
  disposed = false;
  sessionId: string | null = null;
  deviceId: string | null = null;
  /** The Android service captures and streams by itself; this class only mirrors its state. */
  bridge = androidBridge();
  suspended = false;
  /** A rebuilt worklet restarts at 0, but the server must never see the index go backwards. */
  sampleBase = 0;
  sampleEnd = 0;
  state: CaptureState = {
    status: "Microphone arrêté",
    level: 0,
    warning: null,
  };
  lastLevelUpdate = 0;
  retry = 0;
  reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  syncTimer: ReturnType<typeof setInterval> | null = null;
  watchdogTimer: ReturnType<typeof setInterval> | null = null;
  lastInbound = 0;
  lastSent = 0;
  wake: WakeLockSentinel | null = null;
  /** Browser processing wanted by the session tuning (client fields); defaults are all off. */
  constraints: CaptureConstraints = getCaptureConstraints();
  appliedConstraints: CaptureConstraints | null = null;
  constructor(private listener: (state: CaptureState) => void) {
    if (this.bridge) {
      window.dungeonbotNativeMic = this.onNative;
      this.onNative(this.bridge.getState());
    }
  }
  onNative = (json: string) => {
    const native = parseNativeState(json);
    if (!native) return;
    const { running, ...state } = native;
    this.enabled = running && !this.suspended;
    this.muted = !!state.muted;
    this.update(
      this.suspended
        ? { ...state, status: "Partie en pause · capture suspendue" }
        : state,
    );
  };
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
    if (this.bridge) {
      if (!this.enabled)
        this.update({ status: "Microphone prêt", warning: null });
      return;
    }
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
    this.sampleBase = this.sampleEnd;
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
    this.node.port.onmessage = ({ data }) => this.onWorkletFrame(data);
    this.update({ status: "Microphone prêt", warning: null });
    try {
      if (navigator.wakeLock)
        this.wake = await navigator.wakeLock.request("screen");
    } catch {}
  }
  onWorkletFrame(data: WorkletFrame) {
    const sampleIndex = this.sampleBase + data.sample_index;
    this.sampleEnd = sampleIndex + data.pcm.byteLength / 2;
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
      this.lastSent = performance.now();
      const backedUp = this.socket.bufferedAmount > BACKED_UP_BYTES;
      // An align states when the next frame was captured: behind a backlog it would arrive late.
      if (!this.anchored || (this.needsAlignment && !backedUp)) {
        const clientTime =
          performance.now() -
          Math.max(0, this.context!.currentTime - data.audio_time) * 1000;
        this.socket.send(
          JSON.stringify({
            type: this.anchored ? "align" : "start",
            client_time: clientTime,
            sample_index: sampleIndex,
          }),
        );
        this.anchored = true;
        this.needsAlignment = false;
      }
      if (this.socket.bufferedAmount > MAX_BUFFERED_BYTES) {
        this.sequence = (this.sequence + 1) >>> 0;
        this.update({ warning: "Réseau saturé : fragment audio perdu." });
        return;
      }
      this.socket.send(encodePacket(this.sequence, sampleIndex, data.pcm));
      this.sequence = (this.sequence + 1) >>> 0;
      if (this.streamConfirmed && this.state.status !== "CAPTURE EN COURS")
        this.update({ status: "CAPTURE EN COURS" });
    }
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
    if (this.bridge) {
      this.suspended = false;
      this.sessionId = sessionId;
      this.deviceId = deviceId;
      this.bridge.setMuted(this.muted); // First: the service must never start unmuted by mistake.
      this.bridge.startMic(sessionId, deviceId);
      this.onNative(this.bridge.getState());
      return;
    }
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
      this.lastInbound = performance.now();
      this.stopWatchdog();
      this.watchdogTimer = setInterval(
        () => this.checkSilence(ws),
        WATCHDOG_INTERVAL_MS,
      );
      let syncCount = 0;
      const onSync = (event: Record<string, number | string>) => {
        const received = performance.now();
        const rtt =
          received -
          Number(event.client_send) -
          (Number(event.server_send) - Number(event.server_recv));
        if (rtt > MAX_SYNC_RTT_MS) {
          if (syncCount++ < 8) sync();
          else if (!this.aligned) ws.close();
          return;
        }
        ws.send(
          JSON.stringify({
            type: "sync_result",
            id: event.id,
            client_recv: received,
          }),
        );
      };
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
        this.lastInbound = performance.now();
        const event = JSON.parse(data);
        switch (event.type) {
          case "hello":
            this.heldStream = true;
            this.deviceBusySince = null;
            sync();
            break;
          case "sync":
            onSync(event);
            break;
          case "sync_ack":
            if (!event.reliable && syncCount++ < 8) {
              sync();
            } else if (event.reliable) {
              syncCount = 0;
              this.aligned = true;
              this.needsAlignment = true;
              if (!this.syncTimer)
                this.syncTimer = setInterval(() => {
                  if (ws.bufferedAmount <= BACKED_UP_BYTES) sync();
                }, 10000);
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
      ws.onclose = (event) => this.socketClosed(ws, event.code);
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
        this.reconnectTimer = setTimeout(
          () => this.open(),
          reconnectDelay(this.retry++),
        );
    }
  }
  socketClosed(ws: WebSocket, code: number, immediately = false) {
    if (this.socket !== ws) return;
    this.streamConfirmed = false;
    this.aligned = false;
    this.anchored = false;
    if (this.syncTimer) {
      clearInterval(this.syncTimer);
      this.syncTimer = null;
    }
    this.stopWatchdog();
    if (code === 4409) {
      // Another tab streams on this device: stop quietly. After a network loss the server can
      // hold our own dead socket for a while, so only that case keeps trying, for a bounded time.
      const now = performance.now();
      this.deviceBusySince ??= now;
      if (!this.heldStream || now - this.deviceBusySince > DEVICE_RELEASE_MS) {
        this.enabled = false;
        this.deviceBusySince = null;
        this.update({
          status: "Micro déjà actif sur une autre connexion",
          warning: null,
        });
        return;
      }
    }
    if ([4400, 4401, 4403].includes(code)) {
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
        immediately ? 0 : reconnectDelay(this.retry++),
      );
    }
  }
  stopWatchdog() {
    if (this.watchdogTimer) clearInterval(this.watchdogTimer);
    this.watchdogTimer = null;
  }
  checkSilence(ws: WebSocket) {
    if (this.socket !== ws) return;
    const now = performance.now();
    const sending =
      this.streamConfirmed &&
      !this.muted &&
      now - this.lastSent < SENDING_WITHIN_MS;
    const allowed = sending ? SILENT_SOCKET_MS : QUIET_SOCKET_MS;
    if (now - this.lastInbound < allowed) return;
    // On a dead network onclose can take minutes to fire: don't wait for it.
    ws.onmessage = null;
    ws.onclose = null;
    ws.close();
    this.socketClosed(ws, 1006, true);
  }
  setMuted(muted: boolean) {
    this.muted = muted;
    this.lastInbound = performance.now(); // The silence allowed just changed: start counting anew.
    this.bridge?.setMuted(muted);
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
    this.heldStream = false;
    this.deviceBusySince = null;
    this.suspended = false;
    this.bridge?.stopMic();
    this.socket?.close();
    this.socket = null;
    this.stopWatchdog();
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    if (this.syncTimer) {
      clearInterval(this.syncTimer);
      this.syncTimer = null;
    }
    this.update({ status: "Capture arrêtée" });
  }
  suspendSession() {
    this.enabled = false;
    // The Android service learns of the pause from the server and stops sending by itself. It keeps
    // its socket, because a screen-off phone has no page to wake it when the GM resumes.
    this.suspended = !!this.bridge;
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
    if (this.bridge && window.dungeonbotNativeMic === this.onNative)
      delete window.dungeonbotNativeMic;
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
