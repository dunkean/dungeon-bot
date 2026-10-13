# Preuves matérielles (14 octobre 2026)

Machine WSL2 : RTX 4090 24 Go et RTX 5090 32 Go. D'autres processus utilisent déjà les deux GPU ; aucun n'a été arrêté.

## Exécuté réellement

- PyTorch 2.14.1+cu130 détecte CUDA et les deux GPU.
- ONNX Runtime 1.31.0 charge l'artefact officiel WeSpeaker `voxceleb_ECAPA512_LM.onnx`, modèle/revision `Wespeaker/wespeaker-ecapa-tdnn512-LM@a2f3dcb1c8702caccc7a55ceb57f5e8d1842112b`.
- SHA256 ONNX : `d71b85d9b48058ef68004f04f1b78acebefb9dfcf542e19b976a12a5ad1f10b0`.
- Extraction réelle sur un signal synthétique de 2 s : vecteur de dimension **192**, normalisé. Exécution ONNX CPU et prétraitement officiel fbank/CMN. Ce résultat ne valide pas la reconnaissance de personnes.
- Transformers 5.19.0 charge `nvidia/Nemotron-3-Diarization` sur **cuda:0 / RTX 4090**. Un premier essai a révélé une dépendance `librosa` manquante ; ajoutée au manifeste et au lockfile, puis test réexécuté avec succès.
- Warmup puis streaming d'un signal synthétique de 2 s avec `ultra_low_latency` et cache par flux. Sorties `(start_sample, nombre échantillons, shape probabilités)` :

```text
(0, 3840, (24, 8))
(3840, 3840, (24, 8))
(7680, 3840, (24, 8))
(11520, 3840, (24, 8))
(15360, 3840, (24, 8))
(19200, 3840, (24, 8))
(23040, 3840, (24, 8))
(26880, 5120, (32, 8))
```

La dernière sortie flushe les frames restantes. Les 32 000 échantillons sont couverts ; aucune assertion de précision DER/JER n'est déduite de ce signal.

## Pas encore validé

Voxtral/vLLM (runtime en cours d'installation), Qwen isolé, faster-whisper CUDA, Silero sur paroles réelles, LLM local, identification biométrique française, fusion de véritables micros, latence p50/p95 et charge 8–12 micros, Safari/iPhone/Android physiques.

## Références d'intégration

- [Voxtral officiel](https://huggingface.co/mistralai/Voxtral-Mini-4B-Realtime-2602), Apache 2.0 ; le délai de 480 ms est configuré dans le tokenizer, pas par un champ WS inventé.
- [Exemple realtime vLLM](https://github.com/vllm-project/vllm/blob/main/examples/speech_to_text/realtime/openai_realtime_client.py) et [protocole](https://github.com/vllm-project/vllm/blob/main/vllm/entrypoints/speech_to_text/realtime/protocol.py).
- [Streaming Nemotron dans Transformers](https://huggingface.co/docs/transformers/en/model_doc/nemotron3_diarization), modèle OpenMDW 1.1.
- [Streaming Qwen officiel](https://github.com/QwenLM/Qwen3-ASR/blob/main/examples/example_qwen3_asr_vllm_streaming.py). `qwen-asr==0.0.6` impose Transformers 4.57.6 : processus isolé pour préserver la compatibilité Nemotron 5.x.
- [WeSpeaker ONNX officiel](https://github.com/wenet-e2e/wespeaker/blob/master/wespeaker/bin/infer_onnx.py).
