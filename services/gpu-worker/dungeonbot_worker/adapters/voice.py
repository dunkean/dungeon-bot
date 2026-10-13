import hashlib
import threading
from pathlib import Path

import numpy as np


def normalize(vector):
    vector = np.asarray(vector, dtype=np.float32)
    norm = np.linalg.norm(vector)
    if not np.isfinite(vector).all() or norm < 1e-8:
        raise ValueError("invalid speaker embedding")
    return vector / norm


class WeSpeakerONNX:
    def __init__(self, config):
        import onnxruntime as ort
        import torch
        import torchaudio.compliance.kaldi as kaldi

        self.torch, self.kaldi = torch, kaldi
        path = Path(config.embedding_onnx_path)
        if not path.is_file():
            raise RuntimeError("WeSpeaker ONNX file missing; download/export the official ECAPA model first")
        actual_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        if not config.embedding_sha256 or actual_hash != config.embedding_sha256:
            raise RuntimeError("Set EMBEDDING_SHA256 to the verified ONNX artifact hash")
        options = ort.SessionOptions()
        options.inter_op_num_threads = 1
        options.intra_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(path), sess_options=options, providers=["CPUExecutionProvider"]
        )
        self.model_id = config.embedding_model + ":onnx:" + actual_hash[:16]
        inputs, outputs = self.session.get_inputs(), self.session.get_outputs()
        if inputs[0].name != "feats" or outputs[0].name != "embs":
            raise RuntimeError("Expected official WeSpeaker ONNX feats/embs contract")
        self.extract(np.random.default_rng(0).normal(0, 0.02, 32000).astype(np.float32))

    def extract(self, audio):
        # Follow official WeSpeaker fbank/CMN preprocessing; raw PCM magnitude must be 16-bit scale.
        waveform = self.torch.from_numpy(np.array(audio, dtype=np.float32)).unsqueeze(0) * 32768
        features = self.kaldi.fbank(
            waveform,
            num_mel_bins=80,
            frame_length=25,
            frame_shift=10,
            dither=0.0,
            sample_frequency=16000,
            window_type="hamming",
            use_energy=False,
        )
        features -= features.mean(dim=0)
        vector = self.session.run(["embs"], {"feats": features.unsqueeze(0).numpy()})[0][0]
        return normalize(vector)


class TitaNetEmbedding:
    def __init__(self, config):
        import torch
        from nemo.collections.asr.models import EncDecSpeakerLabelModel

        self.torch = torch
        self.model_id = "nvidia/speakerverification_en_titanet_large"
        self.model = EncDecSpeakerLabelModel.from_pretrained(self.model_id).to(config.embedding_device).eval()
        self.lock = threading.Lock()
        self.extract(np.zeros(32000, dtype=np.float32))

    def extract(self, audio):
        signal = self.torch.tensor(audio, dtype=self.torch.float32, device=self.model.device)[None]
        length = self.torch.tensor([len(audio)], device=self.model.device)
        with self.lock, self.torch.inference_mode():
            _, embeddings = self.model(input_signal=signal, input_signal_length=length)
        return normalize(embeddings[0].float().cpu().numpy())


class MockEmbedding:
    model_id = "DEMO-spectral-fixture-not-biometric"

    def extract(self, audio):
        # Only useful for deterministic synthetic tones in tests; never claim human identification.
        spectrum = np.abs(np.fft.rfft(audio, n=16000))
        bins = np.array([spectrum[i : i + 200].sum() for i in range(0, 8000, 200)])
        return normalize(bins)


class SileroBackend:
    model_id = "silero-vad-v6"

    def open(self):
        from silero_vad import load_silero_vad

        # Separate stateful model per device; shared model state would mix microphones.
        return SileroStream(load_silero_vad(onnx=True))


class SileroStream:
    def __init__(self, model):
        import torch

        self.torch, self.model = torch, model
        self.pending = np.empty(0, dtype=np.float32)
        self.last = 0.0

    def probability(self, audio):
        self.pending = np.concatenate((self.pending, audio))
        while len(self.pending) >= 512:
            self.last = float(self.model(self.torch.from_numpy(self.pending[:512]), 16000))
            self.pending = self.pending[512:]
        return self.last


class MockVAD:
    def probability(self, audio):
        return 0.9 if np.sqrt(np.mean(audio**2)) > 0.01 else 0.0


def quality(audio, speech_mask=None):
    if not len(audio):
        return {"rms": 0, "clipping": 1, "snr_estimate": 0}
    rms = float(np.sqrt(np.mean(audio**2)))
    clipping = float(np.mean(np.abs(audio) >= 0.995))
    # Robust noise-floor estimate, not a laboratory SNR measurement.
    amplitudes = np.abs(audio)
    noise = float(np.percentile(amplitudes, 10))
    signal = max(float(np.percentile(amplitudes, 80)), 1e-8)
    snr = float(20 * np.log10(signal / max(noise, 1e-6)))
    return {
        "rms": rms,
        "clipping": clipping,
        "snr_estimate": snr,
        "snr_method": "amplitude_percentile_estimate",
    }


def match_speaker(vector, candidates, min_cosine, min_margin):
    vector = normalize(vector)
    scores = []
    for candidate in candidates:
        references = [normalize(ref) for ref in candidate["embeddings"]]
        if not references or any(ref.shape != vector.shape for ref in references):
            continue
        # Several references account for within-person/device variability.
        score = float(np.mean(sorted(float(vector @ ref) for ref in references)[-2:]))
        scores.append((score, candidate["person_id"]))
    scores.sort(reverse=True)
    if not scores:
        return None, 0.0, 0.0
    best = scores[0]
    second = scores[1][0] if len(scores) > 1 else 0.0
    margin = best[0] - second
    if best[0] < min_cosine or margin < min_margin:
        return None, max(0.0, best[0]), margin
    return best[1], max(0.0, best[0]), margin
