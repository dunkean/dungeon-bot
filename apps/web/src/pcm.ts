export function pcmWav(pcm: ArrayBuffer) {
  const raw = new ArrayBuffer(44 + pcm.byteLength);
  const v = new DataView(raw);
  const u = new Uint8Array(raw);
  const text = (offset: number, s: string) => {
    for (let i = 0; i < s.length; i++) v.setUint8(offset + i, s.charCodeAt(i));
  };
  text(0, "RIFF");
  v.setUint32(4, 36 + pcm.byteLength, true);
  text(8, "WAVE");
  text(12, "fmt ");
  v.setUint32(16, 16, true);
  v.setUint16(20, 1, true);
  v.setUint16(22, 1, true);
  v.setUint32(24, 16000, true);
  v.setUint32(28, 32000, true);
  v.setUint16(32, 2, true);
  v.setUint16(34, 16, true);
  text(36, "data");
  v.setUint32(40, pcm.byteLength, true);
  u.set(new Uint8Array(pcm), 44);
  return new Blob([raw], { type: "audio/wav" });
}
