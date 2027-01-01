import json
import tempfile
import unittest
from unittest.mock import Mock
from types import SimpleNamespace
from pathlib import Path
import numpy as np
from publish import bundle, infer_split, publish
from voice import MAP, RATE, synth

class Release(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.p=Path(d.name)
        self.api=Mock()
        self.api.whoami.return_value={"name":"test"}
        self.api.model_info.side_effect=[
            SimpleNamespace(private=True, siblings=[], sha="initial"),
            SimpleNamespace(private=True, sha="next")]
        self.api.create_commit.return_value.oid="next"
        def download(repo, filename, revision, force_download):
            self.assertEqual(revision,"next")
            self.assertTrue(force_download)
            op=next(o for o in self.api.create_commit.call_args.kwargs["operations"]
                    if o.path_in_repo == filename)
            path=self.p/("remote-"+filename)
            path.write_bytes(op.path_or_fileobj)
            return path
        self.api.hf_hub_download.side_effect=download
        self.api.list_repo_refs.side_effect=lambda repo: SimpleNamespace(tags=[
            SimpleNamespace(name=self.api.create_tag.call_args.kwargs["tag"], target_commit="next")])
        for name, data in {"source.json":dict(clips=45,seconds=110,revision="rev",credit="FLEURS"),
            "map.json":MAP, "mini.onnx.json":dict(
                audio=dict(sample_rate=RATE), phoneme_type="text", phoneme_id_map=MAP,
                num_symbols=256, num_speakers=1, hop_length=256,
                inference=dict(noise_scale=.667, length_scale=1., noise_w=.8)),
            "report.json":{"mini.onnx":dict(bytes=1000001,fits=True,tests=[dict(seconds=1,rtf=.7)]*3)}}.items():
            (self.p/name).write_text(json.dumps(data))
        (self.p/"mini.onnx").write_bytes(bytes(1000001))
        (self.p/"demo.wav").touch()

    def test_published_config_matches_actual_inference(self):
        original = (self.p/"mini.onnx.json").read_bytes()
        _, files = bundle(self.p)
        config = json.loads(files["model.onnx.json"])
        self.assertEqual((self.p/"mini.onnx.json").read_bytes(), original)
        self.assertEqual(config["hop_length"], 256)
        self.assertEqual(config["phoneme_id_map"], json.loads(files["map.json"]))
        engine = Mock()
        engine.run.return_value = [.1*np.sin(.1*np.arange(RATE))]
        synth(engine, "Жишээ.", self.p/"test.wav")
        actual = engine.run.call_args.args[1]["scales"]
        settings = [config["inference"][key] for key in ("noise_scale", "length_scale", "noise_w")]
        np.testing.assert_array_equal(actual, np.asarray(settings, dtype=np.float32))

    def test_reject_incompatible_frontend_before_creation(self):
        path = self.p/"mini.onnx.json"
        original = json.loads(path.read_bytes())
        for key, value in (("audio", {"sample_rate": 16000}), ("phoneme_type", "espeak"),
                           ("num_speakers", 2), ("num_symbols", len(MAP)-1),
                           ("phoneme_id_map", {**MAP, "ө": MAP["о"]}),
                           ("phoneme_id_map", {**MAP, "_": [False]})):
            path.write_text(json.dumps({**original, key: value}))
            with self.subTest(key=key), self.assertRaises(ValueError):
                publish(self.api, self.p, "test/release")
        path.write_text(json.dumps(original))
        (self.p/"map.json").write_text(json.dumps({**MAP, "ү": MAP["у"]}))
        with self.assertRaises(ValueError):
            publish(self.api, self.p, "test/release")
        self.api.create_repo.assert_not_called()

    def fit_fixture(self):
        fit = self.p/"fit"/"version_0"
        fit.mkdir(parents=True)
        config = fit/"config.yaml"
        config.write_text("data:\n  validation_split: 0.1\n  num_test_examples: 5\n  extra: OMIT_ME\n")
        (self.p/"wav").mkdir()
        (self.p/"cache").mkdir()
        with (self.p/"train.csv").open("w") as f:
            for i in range(45):
                f.write(f"{i}.wav|OMIT_ME|1 0 2\n")
                (self.p/"wav"/f"{i}.wav").touch()
                (self.p/"cache"/f"{i}.audio.pt").touch()
        return config

    def test_split_counts_are_separate_and_private(self):
        config = self.fit_fixture()
        _, files = bundle(self.p)
        source = json.loads(files["source.json"])
        self.assertEqual(source["clips"], 45)
        self.assertEqual(source["inferred_split_clips"], {"train": 36, "validation": 4, "test": 5})
        self.assertIn(b"36 training, 4 validation, 5 test", files["README.md"])
        for payload in files.values():
            self.assertNotIn(b"OMIT_ME", payload)
        config.write_text("data: {validation_split: 0.2, num_test_examples: 2}")
        self.assertEqual(infer_split(self.p, 45), {"train": 34, "validation": 9, "test": 2})

    def test_incomplete_or_ambiguous_fit_never_invents_counts(self):
        config = self.fit_fixture()
        other = self.p/"fit"/"config.yaml"
        other.write_bytes(config.read_bytes())
        self.assertIsNone(infer_split(self.p, 45))
        other.unlink()
        (self.p/"cache"/"0.audio.pt").unlink()
        self.assertIsNone(infer_split(self.p, 45))
        (self.p/"cache"/"0.audio.pt").touch()
        for text in ["data: [", "data: {}", "data: {validation_split: 0.1, num_test_examples: 41}",
                     "data: {validation_split: .nan, num_test_examples: 1}"]:
            config.write_text(text)
            self.assertIsNone(infer_split(self.p, 45))

    def test_private_release(self):
        repo,tag=publish(self.api,self.p,"test/release")
        self.assertTrue(repo.startswith("test/release-"))
        self.api.create_repo.assert_called_once_with(repo_id=repo,private=True,repo_type="model",exist_ok=False)
        self.assertEqual(self.api.hf_hub_download.call_count,7)
        ops=self.api.create_commit.call_args.kwargs["operations"]
        self.assertEqual({o.path_in_repo for o in ops},{"README.md","voice.py","model.onnx","metrics.json","source.json","map.json","model.onnx.json"})
        self.assertIn(b"45 clips",ops[0].path_or_fileobj)
        self.assertIn(b"split counts unavailable",ops[0].path_or_fileobj)
        self.api.create_tag.assert_called_once()

    def test_conflict(self):
        self.api.create_repo.side_effect=RuntimeError("name taken")
        with self.assertRaises(RuntimeError):
            publish(self.api,self.p,"test/release")
        self.api.create_commit.assert_not_called()

    def test_mismatch(self):
        self.api.hf_hub_download.side_effect=lambda *args,**kw: self.p/"demo.wav"
        with self.assertRaisesRegex(RuntimeError, "mismatch"):
            publish(self.api,self.p,"test/release")
        self.api.create_tag.assert_not_called()

    def test_wrong_owner(self):
        with self.assertRaises(RuntimeError):
            publish(self.api,self.p,"other/release")
        self.api.create_repo.assert_not_called()

    def test_public(self):
        self.api.model_info.side_effect=[SimpleNamespace(private=False)]
        with self.assertRaises(RuntimeError):
            publish(self.api,self.p,"test/release")
        self.api.create_commit.assert_not_called()

    def test_bad_file(self):
        (self.p/"mini.onnx").write_bytes(b"")
        with self.assertRaises(ValueError):
            publish(self.api,self.p,"test/release")
        self.api.create_commit.assert_not_called()
