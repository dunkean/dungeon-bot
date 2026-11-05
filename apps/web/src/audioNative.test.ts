import { afterEach, describe, expect, it, vi } from "vitest";
import {
  BACKED_UP_BYTES,
  encodePacket,
  MAX_BUFFERED_BYTES,
  Microphone,
  parseNativeState,
  QUIET_SOCKET_MS,
  reconnectDelay,
  SILENT_SOCKET_MS,
  type AndroidBridge,
} from "./audio";

function hex(buffer: ArrayBuffer) {
  return Array.from(new Uint8Array(buffer), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
}

function fakeBridge(state = "{}") {
  const bridge: AndroidBridge = {
    startMic: vi.fn(),
    stopMic: vi.fn(),
    setMuted: vi.fn(),
    getState: () => state,
  };
  vi.stubGlobal("window", { DungeonBotAndroid: bridge });
  return bridge;
}

const live = JSON.stringify({
  running: true,
  status: "CAPTURE EN COURS",
  level: 0.25,
  warning: null,
  muted: false,
  mode: "demo",
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("audio packet", () => {
  // The same vectors are asserted in apps/android: PacketTest.matchesTheBrowserEncoder.
  it("encodes the bytes the Android client sends", () => {
    expect(
      hex(encodePacket(7, 1234567890123, new Uint8Array([1, 2, 3, 4]).buffer)),
    ).toBe("44424f54010007000000cb04fb711f01000001020304");
    expect(
      hex(encodePacket(4294967294, 320, new Uint8Array([255, 127]).buffer)),
    ).toBe("44424f540100feffffff4001000000000000ff7f");
  });
});

describe("Android bridge", () => {
  it("maps native state into CaptureState", () => {
    expect(parseNativeState(live)).toEqual({
      running: true,
      status: "CAPTURE EN COURS",
      level: 0.25,
      warning: null,
      muted: false,
      mode: "demo",
    });
    expect(parseNativeState("{}")).toBeNull();
    expect(parseNativeState("not json")).toBeNull();
  });

  it("delegates capture and sends the mute state before starting", async () => {
    const bridge = fakeBridge();
    const mic = new Microphone(vi.fn());
    mic.muted = true;
    await mic.prepare();
    expect(mic.state.status).toBe("Microphone prêt");
    await mic.connect("session", "device");
    expect(bridge.startMic).toHaveBeenCalledWith("session", "device");
    expect(vi.mocked(bridge.setMuted).mock.invocationCallOrder[0]).toBeLessThan(
      vi.mocked(bridge.startMic).mock.invocationCallOrder[0],
    );
    mic.pause();
    expect(bridge.stopMic).toHaveBeenCalledOnce();
  });

  it("adopts a capture already running after a page reload", () => {
    fakeBridge(live);
    const listener = vi.fn();
    const mic = new Microphone(listener);
    expect(mic.enabled).toBe(true);
    expect(mic.state.status).toBe("CAPTURE EN COURS");
    expect(listener).toHaveBeenCalled();
  });

  it("follows mute and final stops decided by the service", () => {
    fakeBridge();
    const mic = new Microphone(vi.fn());
    window.dungeonbotNativeMic!(
      JSON.stringify({ running: true, status: "x", muted: true }),
    );
    expect(mic.muted).toBe(true);
    window.dungeonbotNativeMic!(
      JSON.stringify({
        running: false,
        status: "Capture arrêtée",
        warning: "Flux refusé",
      }),
    );
    expect(mic.enabled).toBe(false);
    expect(mic.state.warning).toBe("Flux refusé");
  });

  it("keeps the native stream through a session pause", async () => {
    const bridge = fakeBridge(live);
    const mic = new Microphone(vi.fn());
    mic.suspendSession();
    expect(bridge.stopMic).not.toHaveBeenCalled();
    expect(mic.enabled).toBe(false);
    window.dungeonbotNativeMic!(live);
    expect(mic.enabled).toBe(false);
    expect(mic.state.status).toBe("Partie en pause · capture suspendue");
    await mic.connect("session", "device");
    expect(mic.enabled).toBe(true);
    expect(mic.state.status).toBe("CAPTURE EN COURS");
  });
});

describe("browser capture", () => {
  function streaming(bufferedAmount: number) {
    vi.stubGlobal("WebSocket", { OPEN: 1 });
    vi.stubGlobal("document", { hidden: false });
    const mic = new Microphone(vi.fn());
    const send = vi.fn();
    mic.socket = {
      readyState: 1,
      send,
      bufferedAmount,
    } as unknown as WebSocket;
    mic.context = { currentTime: 1 } as AudioContext;
    mic.enabled = true;
    mic.aligned = true;
    mic.anchored = true;
    mic.needsAlignment = true;
    return { mic, send };
  }

  const frame = (sampleIndex: number) => ({
    pcm: new ArrayBuffer(640),
    sample_index: sampleIndex,
    audio_time: 1,
    rms: 0,
  });

  it("sends the align right before the frame it describes", () => {
    const { mic, send } = streaming(0);
    mic.onWorkletFrame(frame(320));
    expect(JSON.parse(send.mock.calls[0][0])).toMatchObject({
      type: "align",
      sample_index: 320,
    });
    expect(send.mock.calls[1][0]).toBeInstanceOf(ArrayBuffer);
    expect(mic.needsAlignment).toBe(false);
  });

  it("holds the align while the socket is backed up, without dropping audio", () => {
    const { mic, send } = streaming(BACKED_UP_BYTES + 1);
    mic.onWorkletFrame(frame(320));
    expect(send).toHaveBeenCalledOnce();
    expect(send.mock.calls[0][0]).toBeInstanceOf(ArrayBuffer);
    expect(mic.needsAlignment).toBe(true);
  });

  it("only drops audio past about 20 s of buffer", () => {
    expect(MAX_BUFFERED_BYTES).toBe(640000);
    expect(streaming(MAX_BUFFERED_BYTES).mic.state.warning).toBeNull();
    const { mic, send } = streaming(MAX_BUFFERED_BYTES + 1);
    mic.onWorkletFrame(frame(320));
    expect(send).not.toHaveBeenCalled();
    expect(mic.state.warning).toContain("Réseau saturé");
  });

  it("keeps the sample index growing across a rebuilt worklet", () => {
    const { mic, send } = streaming(0);
    mic.needsAlignment = false;
    mic.onWorkletFrame(frame(16000));
    mic.sampleBase = mic.sampleEnd; // What prepare() does with a new worklet.
    mic.onWorkletFrame(frame(0));
    const index = (packet: ArrayBuffer) =>
      Number(new DataView(packet).getBigUint64(10, true));
    expect(index(send.mock.calls[0][0])).toBe(16000);
    expect(index(send.mock.calls[1][0])).toBe(16320);
  });
});

describe("silent socket watchdog", () => {
  type FakeSocket = {
    readyState: number;
    bufferedAmount: number;
    send: ReturnType<typeof vi.fn>;
    close: ReturnType<typeof vi.fn>;
    onmessage: ((event: { data: string }) => void) | null;
    onclose: ((event: { code: number }) => void) | null;
  };

  async function streaming() {
    vi.useFakeTimers();
    const sockets: FakeSocket[] = [];
    vi.stubGlobal(
      "WebSocket",
      Object.assign(
        function () {
          const socket: FakeSocket = {
            readyState: 1,
            bufferedAmount: 0,
            send: vi.fn(),
            close: vi.fn(), // Never fires onclose, like a socket on a dead network.
            onmessage: null,
            onclose: null,
          };
          sockets.push(socket);
          return socket;
        },
        { OPEN: 1 },
      ),
    );
    vi.stubGlobal("document", { hidden: false, cookie: "" });
    vi.stubGlobal("location", { protocol: "https:", host: "test" });
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({
        ok: true,
        status: 200,
        json: async () => ({ ticket: "ticket" }),
      })),
    );
    const mic = new Microphone(vi.fn());
    await mic.connect("session", "device");
    mic.context = { currentTime: 1 } as AudioContext;
    const receive = (event: object) =>
      sockets.at(-1)!.onmessage?.({ data: JSON.stringify(event) });
    receive({ type: "sync_ack", reliable: true });
    receive({ type: "connected", mode: "demo" });
    let index = 0;
    /** Runs the capture for this long, with no answer from the server. */
    const capture = async (ms: number) => {
      for (let elapsed = 0; elapsed < ms; elapsed += 100) {
        mic.onWorkletFrame({
          pcm: new ArrayBuffer(640),
          sample_index: (index += 320),
          audio_time: 1,
          rms: 0,
        });
        await vi.advanceTimersByTimeAsync(100);
      }
    };
    return { mic, sockets, receive, capture };
  }

  it("reconnects at once after 6 s of silence, without waiting for onclose", async () => {
    const { sockets, capture } = await streaming();
    await capture(SILENT_SOCKET_MS - 1000);
    expect(sockets).toHaveLength(1);
    await capture(1500);
    expect(sockets).toHaveLength(2);
    expect(sockets[0].close).toHaveBeenCalledOnce();
    expect(sockets[0].onclose).toBeNull();
    expect(sockets[0].onmessage).toBeNull();
  });

  it("keeps a socket the server answers on", async () => {
    const { sockets, receive, capture } = await streaming();
    for (let i = 0; i < 40; i++) {
      await capture(500);
      receive({ type: "ack", sequence: i });
    }
    expect(sockets).toHaveLength(1);
  });

  it("gives a muted socket 15 s, which the sync every 10 s fills", async () => {
    const { mic, sockets, receive } = await streaming();
    mic.setMuted(true);
    await vi.advanceTimersByTimeAsync(10000);
    receive({ type: "sync_ack", reliable: true });
    await vi.advanceTimersByTimeAsync(QUIET_SOCKET_MS - 1000);
    expect(sockets).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(2000);
    expect(sockets).toHaveLength(2);
  });

  it("does not trip on the silence of a mute when unmuting", async () => {
    const { mic, sockets, capture } = await streaming();
    mic.setMuted(true);
    await vi.advanceTimersByTimeAsync(9000);
    mic.setMuted(false);
    await capture(2000);
    expect(sockets).toHaveLength(1);
  });

  it("stops watching once the capture is paused", async () => {
    const { mic, sockets, capture } = await streaming();
    await capture(1000);
    mic.pause();
    await vi.advanceTimersByTimeAsync(60000);
    expect(sockets).toHaveLength(1);
  });

  it("caps the backoff at 2 s, with jitter below the cap", () => {
    expect([0, 1, 2, 3, 9].map((n) => reconnectDelay(n, 1))).toEqual([
      500, 1000, 2000, 2000, 2000,
    ]);
    expect(reconnectDelay(9, 0)).toBe(1500);
    expect(reconnectDelay(9)).toBeLessThanOrEqual(2000);
  });

  it("retries a failed ticket within the 2 s cap", async () => {
    const { mic, sockets } = await streaming();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("network");
      }),
    );
    mic.socketClosed(sockets[0] as unknown as WebSocket, 1013);
    await vi.advanceTimersByTimeAsync(500);
    expect(fetch).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(2000);
    expect(vi.mocked(fetch).mock.calls.length).toBeGreaterThan(1);
    mic.pause();
  });
});
