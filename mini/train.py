"""Run from the mini directory. No credentials or remote writes."""
import io
import os
import subprocess
import sys
import json
from pathlib import Path
import numpy as np
from voice import MAP, RATE, ids, normalize, save, check, session, synth

SOURCE = "btsee/fleurs-mn"
CREDIT = "Google FLEURS mn_mn via https://huggingface.co/datasets/btsee/fleurs-mn (btsee), https://creativecommons.org/licenses/by/4.0/ . Filtered, normalized, resampled and used for experimental training."
PROMPTS = ["Өглөөний мэнд.", "Өнөөдөр Улаанбаатарт цаг агаар ямар байна вэ?", "Таны хүссэн файлыг хадгаллаа."]
LIMIT = 50_000_000

def prepare(rows, root, count):
    import soundfile as sf
    from scipy.signal import resample_poly
    audio = root/"wav"
    audio.mkdir(parents=True,exist_ok=True)
    lines, seen, seconds = [], set(PROMPTS), 0
    seen = {normalize(t) for t in seen}
    for row in rows:
        if row["cer"]>.06 or row["snr_db"]<20 or not 2<=row["duration_s"]<=12:
            continue
        try:
            t = normalize(row["text"])
            if t in seen or not 5<=len(t)<=160:
                continue
            x, sr = sf.read(io.BytesIO(row["audio"]["bytes"]),dtype="float32")
            if x.ndim!=1:
                continue
            x = resample_poly(x,RATE,sr)
            check(x)
        except (ValueError, sf.LibsndfileError):
            continue
        filename = f"{len(lines):06}.wav"
        save(audio/filename,x)
        lines.append(filename+"|"+t+"|"+" ".join(map(str,ids(t))))
        seen.add(t)
        seconds += x.size/RATE
        if len(lines)>=count:
            break
    if len(lines)<32:
        raise RuntimeError(f"Only {len(lines)} usable clips")
    (root/"train.csv").write_text("\n".join(lines)+"\n",encoding="utf8")
    (root/"map.json").write_text(json.dumps(MAP))
    return {"clips":len(lines),"seconds":seconds,"credit":CREDIT}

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
    data = dataset_info(SOURCE)
    if data.card_data.get("license")!="cc-by-4.0":
        raise RuntimeError("Review data license before training")
    ds = load_dataset(SOURCE, revision=data.sha, split="train", streaming=True).cast_column("audio",Audio(decode=False))
    root = Path("attempt").resolve()
    root.mkdir(exist_ok=False)
    stats = prepare(ds,root,int(os.getenv("CLIPS","512")))
    stats["revision"] = data.sha
    print(stats,flush=True)
    (root/"source.json").write_text(json.dumps(stats,indent=2))
    fit(root,int(os.getenv("EPOCHS","10")))
    evaluate(root)
