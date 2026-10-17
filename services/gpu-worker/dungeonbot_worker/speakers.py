"""Transient anonymous speaker refinement per microphone, never personal identity.

Streaming segmentation can reuse a slot for two short voices. Final turns are
checked against the already-computed WeSpeaker vectors. Only a clear acoustic
separation creates another anonymous label; ambiguous turns remain reviewable.
"""
import numpy as np

from .adapters.voice import normalize


class AnonymousSpeakers:
    def __init__(self, match=0.78, separate=0.65, maximum=8):
        self.match, self.separate, self.maximum = match, separate, maximum
        self.centroids = []
        self.native = {}

    def assign(self, native, embedding):
        vector = normalize(embedding)
        scored = sorted(((float(np.dot(vector, centre)), index) for index, centre in enumerate(self.centroids)), reverse=True)
        top = scored[0][0] if scored else None
        margin = top - scored[1][0] if len(scored) > 1 else 1.0
        if scored and top >= self.match and margin >= 0.08:
            label = scored[0][1]
            self.centroids[label] = normalize(0.9 * self.centroids[label] + 0.1 * vector)
            uncertain = False
        elif (not scored or top < self.separate) and len(self.centroids) < self.maximum:
            label = len(self.centroids)
            self.centroids.append(vector.copy())
            uncertain = False
        else:
            label = self.native.get(native, scored[0][1] if scored else 0)
            uncertain = True
        self.native[native] = label
        return label, {"method": "anonymous_embedding_refinement", "native_speaker_id": str(native),
                       "speaker_id": str(label), "cosine_to_previous_best": top,
                       "needs_review": uncertain, "identity_claim": False}

    def clear(self):
        for vector in self.centroids:
            vector.fill(0)
        self.centroids.clear()
        self.native.clear()
