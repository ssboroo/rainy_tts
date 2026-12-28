"""Private releases only. No raw data, samples, checkpoints or credentials."""
import hashlib
import json
import math
import sys
from pathlib import Path
from huggingface_hub import HfApi, CommitOperationAdd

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
* {src['clips']} clips, {src['seconds']:.1f} seconds. Dataset revision {src['revision']}.
* Mean CPU real-time factor {rtf:.4f} across three prompts on the export host.
* Signal checks only. No intelligibility score.
* SHA256 {digest}

Install numpy and onnxruntime. Spell out numbers and use the bundled frontend.

    python voice.py model.onnx "Сайн байна уу?" demo.wav

{src['credit']}
"""
    files = {"README.md":card.encode(), "model.onnx":weights,
             "voice.py":Path(__file__).with_name("voice.py").read_bytes(),
             "source.json":json.dumps(src,indent=2).encode(),
             "metrics.json":json.dumps(result,indent=2).encode(),
             "map.json":(root/"map.json").read_bytes(),
             "model.onnx.json":(root/"mini.onnx.json").read_bytes()}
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
