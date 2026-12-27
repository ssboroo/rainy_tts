# RAINY Voice Mini • Монгол хэлний туршилт

Run in a fresh Linux GPU notebook with internet, Python 3.11/3.12, PyTorch 2.6+, git and a C compiler. Use a disposable environment.

    cd mini
    CLIPS=512 EPOCHS=10 bash run.sh

A first pipeline trial, not a release. Increase the clip and epoch budgets only after reviewing samples. Use a new working directory for each run. No secrets, paid APIs or publication. A push to mini runs CPU checks only. No changes to the ElevenLabs service.

Data credit: [Google FLEURS mn_mn](https://huggingface.co/datasets/google/fleurs), filtered by [btsee](https://huggingface.co/datasets/btsee/fleurs-mn), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Train split only. Additional filtering, deduplication, Cyrillic normalization and 22.05 kHz resampling. Multiple readers pooled for a generic experimental voice. No named speaker targeting. Preserve source.json with derivatives. Training uses [Piper v1.4.1](https://github.com/OHF-Voice/piper1-gpl/tree/v1.4.1) under GPL-3.0. No MongolianTTS teacher weights.

Inspect attempt/report.json, source.json, fit checkpoints and three pairs of WAVs. Target 50,000,000 bytes for weights alone. INT8 only targets compatible matrix operations and may not reduce size. Keep FP32 if it sounds better. RTF below 1 means synthesis faster than playback on that CPU. Automated signal checks cannot verify spoken content. Listen for missing words, vowels, pauses and speaker drift before deployment.

Offline playback with numpy and onnxruntime installed, using the custom character map in voice.py (not the standard Piper frontend):

    python voice.py attempt/mini.onnx "Сайн байна уу?" demo.wav

Spell numbers and foreign terms in Cyrillic. Tests use synthetic signals and never benchmark voice quality.

## Private releases

After a successful Kaggle run, run publish.py from a separate Python cell via %run with the attempt folder argument and HF_TOKEN attached. Each distinct eligible model creates a private Hub commit and a content-derived tag. Only seven explicitly named artifacts are eligible. Prefer full precision if both variants pass. Run python -m unittest test_mini test_publish with huggingface_hub installed. Never attach a write token to an unreviewed notebook.
