#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# LightningCLI calls ArgumentParser.add_instantiator, removed in jsonargparse 5.
python -m pip install -q 'piper-tts[train]==1.4.1' 'datasets>=3,<5' soundfile \
    'lightning==2.6.6' 'jsonargparse[signatures]==4.55.0'
git clone -q --depth 1 --branch v1.4.1 https://github.com/OHF-Voice/piper1-gpl "$work/src"
test "$(git -C "$work/src" rev-parse HEAD)" = 077c783a28a8eb31c269bf2fc79e1f834d265809
bash "$work/src/build_monotonic_align.sh"
# Use the wheel's compiled espeak bridge with the matching source trainer.
cp -r "$(python -c 'import piper; print(next(iter(piper.__path__)))')" "$work/piper"
cp -r "$work/src/src/piper/train/." "$work/piper/train/"
export PYTHONPATH="$work:${PYTHONPATH:-}"
sed -i '/torch.onnx.export($/a\        dynamo=False,' "$work/piper/train/export_onnx.py"
MINI_CHECK_TRAINER=1 python -m unittest -v test_mini
python train.py
