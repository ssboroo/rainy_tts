import json
import tempfile
import unittest
from unittest.mock import Mock
from pathlib import Path
from publish import publish

class Release(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.p=Path(d.name)
        self.api=Mock()
        self.api.model_info.return_value.private=True
        self.api.list_repo_refs.return_value.tags=[]
        for name, data in {"source.json":dict(clips=45,seconds=110,revision="rev",credit="FLEURS"),
            "map.json":{}, "mini.onnx.json":{},
            "report.json":{"mini.onnx":dict(bytes=1000001,fits=True,tests=[dict(seconds=1,rtf=.7)]*3)}}.items():
            (self.p/name).write_text(json.dumps(data))
        (self.p/"mini.onnx").write_bytes(bytes(1000001))
        (self.p/"demo.wav").touch()

    def test_private_release(self):
        tag=publish(self.api,self.p)
        ops=self.api.create_commit.call_args.kwargs["operations"]
        self.assertEqual({o.path_in_repo for o in ops},{"README.md","voice.py","model.onnx","metrics.json","source.json","map.json","model.onnx.json"})
        self.assertIn(b"45 clips",ops[0].path_or_fileobj)
        ref=Mock()
        ref.name=tag
        self.api.list_repo_refs.return_value.tags=[ref]
        publish(self.api,self.p)
        self.api.create_commit.assert_called_once()
        self.api.create_tag.assert_called_once()

    def test_public(self):
        self.api.model_info.return_value.private=False
        with self.assertRaises(RuntimeError):
            publish(self.api,self.p)
        self.api.create_commit.assert_not_called()

    def test_bad_file(self):
        (self.p/"mini.onnx").write_bytes(b"")
        with self.assertRaises(ValueError):
            publish(self.api,self.p)
        self.api.create_commit.assert_not_called()
