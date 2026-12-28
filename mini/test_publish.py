import json
import tempfile
import unittest
from unittest.mock import Mock
from types import SimpleNamespace
from pathlib import Path
from publish import publish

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
            "map.json":{}, "mini.onnx.json":{},
            "report.json":{"mini.onnx":dict(bytes=1000001,fits=True,tests=[dict(seconds=1,rtf=.7)]*3)}}.items():
            (self.p/name).write_text(json.dumps(data))
        (self.p/"mini.onnx").write_bytes(bytes(1000001))
        (self.p/"demo.wav").touch()

    def test_private_release(self):
        repo,tag=publish(self.api,self.p,"test/release")
        self.assertTrue(repo.startswith("test/release-"))
        self.api.create_repo.assert_called_once_with(repo_id=repo,private=True,repo_type="model",exist_ok=False)
        self.assertEqual(self.api.hf_hub_download.call_count,7)
        ops=self.api.create_commit.call_args.kwargs["operations"]
        self.assertEqual({o.path_in_repo for o in ops},{"README.md","voice.py","model.onnx","metrics.json","source.json","map.json","model.onnx.json"})
        self.assertIn(b"45 clips",ops[0].path_or_fileobj)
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
