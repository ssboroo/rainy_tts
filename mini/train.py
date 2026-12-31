"""Run from the mini directory. No credentials or remote writes."""
import hashlib
import io
import os
import subprocess
import sys
import json
from pathlib import Path
import numpy as np
from voice import MAP, RATE, ids, normalize, pcm16, save, check, session, synth

SOURCE = "btsee/fleurs-mn"
CREDIT = "Google FLEURS mn_mn via https://huggingface.co/datasets/btsee/fleurs-mn (btsee), https://creativecommons.org/licenses/by/4.0/ . Filtered, normalized, resampled and used for experimental training."
PROMPTS = ["Өглөөний мэнд.", "Өнөөдөр Улаанбаатарт цаг агаар ямар байна вэ?", "Таны хүссэн файлыг хадгаллаа."]
LIMIT = 50_000_000

def condition_audio(x, duration):
    """Reject bad alignment metadata and level voiced clips without clipping peaks."""
    check(x)
    if not 2 <= x.size / RATE <= 12 or abs(x.size / RATE - duration) > .25:
        raise ValueError("duration mismatch")
    x = x - x.mean()
    # Retain a short margin around speech, even for quiet starts and ends.
    frame = RATE // 50
    power = np.add.reduceat(x*x, np.arange(0, x.size, frame)) / frame
    active = np.flatnonzero(power > max(1e-6, power.max() * 1e-4))
    if len(active) < 25:
        raise ValueError("too little speech")
    start = max(0, (active[0] - 8) * frame)
    end = (active[-1] + 11) * frame
    x = x[start:end]
    if x.size < RATE:
        raise ValueError("short after trimming")
    gain = min(.08 / np.sqrt(np.mean(x*x)), .94 / np.abs(x).max(), 4.)
    y = x * gain
    check(y)
    return y

def transcript_key(text):
    # Compare words without sentence punctuation, retaining word boundaries.
    return " ".join(text.translate(str.maketrans(".,?!-", "     ")).split())

def prepare(rows, root, count, *, min_long_clips=0):
    import soundfile as sf
    from scipy.signal import resample_poly
    audio = root/"wav"
    audio.mkdir(parents=True,exist_ok=True)
    lines, seconds, long_clips = [], 0, 0
    seen = {transcript_key(normalize(t)) for t in PROMPTS}
    audio_seen = set()
    for row in rows:
        # The outer dataset partition also contains evaluation material.
        # Check the row label before decoding audio or reserving a duplicate.
        if row.get("split") != "train" or not isinstance(row.get("text"), str):
            continue
        try:
            cer, snr, duration = (float(row.get(k)) for k in ("cer","snr_db","duration_s"))
            if not (np.isfinite([cer,snr,duration]).all() and 0<=cer<=.06
                    and snr>=20 and 2<=duration<=12):
                continue
            t = normalize(row["text"])
            key = transcript_key(t)
            if key in seen or not 5 <= len(t) <= 200:
                continue
            # The runtime accepts 403 IDs (two per character plus BOS/pad/EOS).
            # Require explicit alignment evidence for the longer utterances.
            if len(t) > 160:
                alignment = row.get("align_score")
                if type(alignment) not in (int, float) or not .90 <= alignment <= 1:
                    continue
            audio_data = row.get("audio")
            if not isinstance(audio_data, dict) or not audio_data.get("bytes"):
                continue
            x, sr = sf.read(io.BytesIO(audio_data["bytes"]),dtype="float32")
            if x.ndim!=1:
                continue
            x = resample_poly(x,RATE,sr)
            x = condition_audio(x, duration)
            # Check the actual signal after trimming, not just the container
            # duration. Keep a margin above the one-frame-per-ID minimum.
            if len(t) > 160 and x.size // 256 < 2 * len(ids(t)):
                continue
            # The trainer sees the leveled PCM, not the original float samples.
            digest = hashlib.sha256(pcm16(x)).digest()
            if digest in audio_seen:
                continue
        except (ValueError, TypeError, sf.LibsndfileError):
            continue
        filename = f"{len(lines):06}.wav"
        save(audio/filename,x)
        lines.append(filename+"|"+t+"|"+" ".join(map(str,ids(t))))
        seen.add(key)
        audio_seen.add(digest)
        seconds += x.size/RATE
        long_clips += int(len(t) > 160)
        if len(lines)>=count:
            break
    if len(lines)<32:
        raise RuntimeError(f"Only {len(lines)} usable clips")
    if long_clips < min_long_clips:
        raise RuntimeError(f"Only {long_clips} distinct long clips after audio checks")
    (root/"train.csv").write_text("\n".join(lines)+"\n",encoding="utf8")
    (root/"map.json").write_text(json.dumps(MAP))
    return {"clips":len(lines),"long_clips":long_clips,"seconds":seconds,"credit":CREDIT}

def fit(root, epochs):
    run = root/"fit"
    args = [sys.executable,"-m","piper.train","fit","--seed_everything=42",
        "--data.voice_name=rainy-mini","--data.espeak_voice=mn",
        "--data.phoneme_type=text","--data.dataset_type=phoneme_ids",
        f"--data.csv_path={root/'train.csv'}",f"--data.audio_dir={root/'wav'}",
        f"--data.cache_dir={root/'cache'}",f"--data.config_path={root/'mini.onnx.json'}",
        f"--data.phonemes_path={root/'map.json'}","--data.batch_size=4",
        "--model.sample_rate=22050","--model.hidden_channels=96","--model.inter_channels=96",
        "--model.filter_channels=384","--model.n_layers=4","--model.upsample_initial_channel=128",
        "--trainer.devices=1",f"--trainer.default_root_dir={run}",f"--trainer.max_epochs={epochs}",
        "--trainer.enable_progress_bar=false","--trainer.log_every_n_steps=5"]
    subprocess.run(args,check=True)
    ckpt = max(run.rglob("*.ckpt"),key=lambda p:p.stat().st_mtime)
    subprocess.run([sys.executable,"-m","piper.train.export_onnx","--checkpoint",str(ckpt),
                    "--output-file",str(root/"mini.onnx")],check=True)

def evaluate(root):
    from onnxruntime.quantization import quantize_dynamic, QuantType
    model = root/"mini.onnx"
    q = root/"mini-int8.onnx"
    results = {}
    for file in [model,q]:
        info = results[file.name] = {}
        try:
            if file==q:
                quantize_dynamic(str(model),str(q),weight_type=QuantType.QInt8,op_types_to_quantize=["MatMul","Gemm"])
            info["bytes"] = file.stat().st_size
            info["fits"] = info["bytes"]<=LIMIT
            engine = session(file)
            info["tests"] = [synth(engine,t,root/f"{file.stem}-{i}.wav") for i,t in enumerate(PROMPTS)]
        except Exception as e:
            info["error"] = str(e)
    (root/"report.json").write_text(json.dumps(results,indent=2))
    print(results)
    if not any(v.get("fits") and v.get("tests") for v in results.values()):
        raise RuntimeError("No candidate passed. Review report and checkpoint.")

if __name__=="__main__":
    from datasets import load_dataset, Audio
    from huggingface_hub import dataset_info
    revision = os.environ.get("DATA_REVISION")
    data = dataset_info(SOURCE, revision=revision)
    if revision and data.sha != revision:
        raise RuntimeError("Unexpected dataset revision")
    if data.card_data.get("license")!="cc-by-4.0":
        raise RuntimeError("Review data license before training")
    ds = load_dataset(SOURCE, revision=data.sha, split="train", streaming=True).cast_column("audio",Audio(decode=False))
    root = Path("attempt").resolve()
    root.mkdir(exist_ok=False)
    stats = prepare(ds,root,int(os.getenv("CLIPS","512")), min_long_clips=1)
    stats["revision"] = data.sha
    if stats["clips"] < int(os.getenv("MIN_CLIPS","32")):
        raise RuntimeError("Insufficient valid audio")
    stats["epochs"] = int(os.getenv("EPOCHS","10"))
    print(stats,flush=True)
    (root/"source.json").write_text(json.dumps(stats,indent=2))
    fit(root,stats["epochs"])
    evaluate(root)
