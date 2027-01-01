"""Private releases only. No raw data, samples, checkpoints or credentials."""
import hashlib
import json
import math
import sys
from pathlib import Path
from huggingface_hub import HfApi, CommitOperationAdd
from voice import MAP, RATE, SCALES


def runtime_config(config_bytes, map_bytes):
    """Validate the text frontend and align a copy with the ONNX preview."""
    config = json.loads(config_bytes)
    if not isinstance(config, dict):
        raise ValueError("Expected a voice configuration")
    audio = config.get("audio")
    symbols = config.get("num_symbols")
    if (not isinstance(audio, dict) or audio.get("sample_rate") != RATE
            or config.get("phoneme_type") != "text"
            or type(config.get("num_speakers")) is not int or config["num_speakers"] != 1
            or type(symbols) is not int or symbols < len(MAP)):
        raise ValueError("Incompatible voice configuration")
    for mapping in (json.loads(map_bytes), config.get("phoneme_id_map")):
        # Python equality alone accepts booleans and floats as integer IDs.
        if mapping != MAP or any(type(ids[0]) is not int for ids in mapping.values()):
            raise ValueError("Unexpected character IDs")
    config["inference"] = dict(zip(("noise_scale", "length_scale", "noise_w"), SCALES))
    return json.dumps(config, indent=2, allow_nan=False).encode()

def infer_split(root, clips):
    """Infer Piper split sizes only for a complete, single local fit.

    Do not assume defaults for old exports. Never include the full Lightning
    configuration, utterance text or file paths in release metadata.
    """
    configs = list((root/"fit").rglob("config.yaml"))
    if len(configs) != 1 or type(clips) is not int or clips < 1:
        return None
    try:
        import yaml
    except ImportError:
        return None
    try:
        data = yaml.safe_load(configs[0].read_text(encoding="utf-8"))["data"]
        fraction = data["validation_split"]
        test = data["num_test_examples"]
        if (type(fraction) not in (int, float) or not 0 <= fraction < 1
                or type(test) is not int or test < 0):
            return None
        rows = (root/"train.csv").read_text(encoding="utf-8").splitlines()
        names = [row.partition("|")[0] for row in rows]
        if len(names) != clips or len(set(names)) != clips:
            return None
        if set(names) != {p.name for p in (root/"wav").glob("*.wav") if p.is_file()}:
            return None
        cache = root/"cache"
        if sum(p.is_file() for p in cache.glob("*.audio.pt")) != clips:
            return None
        # Match VitsDataModule.setup, which truncates the validation count.
        validation = int(clips * fraction)
        train = clips - validation - test
        if train <= 0:
            return None
        return {"train": train, "validation": validation, "test": test}
    except (OSError, UnicodeError, KeyError, TypeError, yaml.YAMLError):
        return None

def bundle(root):
    src = json.loads((root/"source.json").read_text())
    report = json.loads((root/"report.json").read_text())
    if not (32 <= src["clips"] and src["seconds"] > 0 and src["revision"]):
        raise ValueError("Missing training provenance")
    for name in ("mini.onnx","mini-int8.onnx"):
        result = report.get(name,{})
        path = root/name
        tests = result.get("tests",[])
        if (result.get("fits") and not result.get("error") and len(tests)==3
            and path.is_file() and path.stat().st_size==result["bytes"]
            and 1_000_000 < result["bytes"] <= 50_000_000
            and all(all(math.isfinite(t[k]) and t[k]>0 for k in ("seconds","rtf")) for t in tests)):
            break
    else:
        raise ValueError("No eligible Mini weights")
    rtf = sum(t["rtf"] for t in tests)/len(tests)
    weights = path.read_bytes()
    digest = hashlib.sha256(weights).hexdigest()
    src.pop("inferred_split_clips", None)
    split = infer_split(root, src["clips"])
    split_note = "Internal split counts unavailable."
    if split is not None:
        src["inferred_split_clips"] = split
        split_note = ("Inferred from fit configuration: {train} training, "
                      "{validation} validation, {test} test.").format(**split)
    card = f"""---
language: [mn]
pipeline_tag: text-to-speech
tags: [onnx, vits]
datasets: [btsee/fleurs-mn]
---
# RAINY Voice Mini

Private experimental Mongolian Cyrillic TTS. Native-speaker review pending.
The mixed-reader training set can produce changes of voice or pronunciation.
Do not distribute before listening and rights review.

* Piper VITS, {name}, {result['bytes']} bytes. 22,050 Hz mono.
* Prepared before Piper's internal split and additional silence trimming: {src['clips']} clips, {src['seconds']:.1f} seconds.
* {split_note}
* Dataset revision {src['revision']}.
* Mean CPU real-time factor {rtf:.4f} across three prompts on the export host.
* Signal checks only. No intelligibility score.
* SHA256 {digest}

Install numpy and onnxruntime. Spell out numbers and use the bundled frontend.

    python voice.py model.onnx "Сайн байна уу?" demo.wav

{src['credit']}
"""
    mapping = (root/"map.json").read_bytes()
    config = runtime_config((root/"mini.onnx.json").read_bytes(), mapping)
    files = {"README.md":card.encode(), "model.onnx":weights,
             "voice.py":Path(__file__).with_name("voice.py").read_bytes(),
             "source.json":json.dumps(src,indent=2).encode(),
             "metrics.json":json.dumps(result,indent=2).encode(),
             "map.json":mapping, "model.onnx.json":config}
    return "mini-"+digest[:20], files

def publish(api, root, prefix):
    """A content-specific private repository. Never update an existing model."""
    import re
    if not re.fullmatch(r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+", prefix):
        raise ValueError("Expected owner/name")
    owner = prefix.split("/")[0]
    if api.whoami()["name"] != owner:
        raise RuntimeError("Unexpected account")
    tag, files = bundle(root)
    repo = prefix + "-" + tag.split("-")[-1]
    # A name conflict, request timeout or partial upload must stop this job.
    api.create_repo(repo_id=repo, private=True, repo_type="model", exist_ok=False)
    info = api.model_info(repo)
    if info.private is not True or any(f.rfilename != ".gitattributes" for f in info.siblings):
        raise RuntimeError("Expected a new private repository")
    ops = [CommitOperationAdd(path_in_repo=k, path_or_fileobj=v) for k,v in files.items()]
    commit = api.create_commit(repo_id=repo, operations=ops, commit_message=tag, parent_commit=info.sha)
    uploaded = api.model_info(repo)
    if uploaded.private is not True or uploaded.sha != commit.oid:
        raise RuntimeError("Unexpected remote revision or visibility")
    for name, expected in files.items():
        path = api.hf_hub_download(repo, name, revision=commit.oid, force_download=True)
        if Path(path).read_bytes() != expected:
            raise RuntimeError("Remote file mismatch: " + name)
    api.create_tag(repo, tag=tag, revision=commit.oid)
    if not any(t.name == tag and t.target_commit == commit.oid for t in api.list_repo_refs(repo).tags):
        raise RuntimeError("Unverified release tag")
    return repo, tag

if __name__=="__main__":
    from kaggle_secrets import UserSecretsClient
    api=HfApi(token=UserSecretsClient().get_secret("HF_TOKEN"))
    print(publish(api, Path(sys.argv[1]), sys.argv[2]))
