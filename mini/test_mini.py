import tempfile
import unittest
from pathlib import Path
import numpy as np
import onnx
from onnx import TensorProto as T, helper as h, numpy_helper
from train import PROMPTS, prepare, evaluate, condition_audio
from voice import ids, check, RATE, save

class Tests(unittest.TestCase):
    def test_letters(self):
        self.assertEqual(ids(" ЁЙ  ӨҮ "),ids("ёй өү"))
        self.assertEqual(len({tuple(ids(c)) for c in "оөуүиеёй"}),8)

    def test_invalid(self):
        for text in ("","12", "АI", "^сайн", "!!!"):
            with self.assertRaises(ValueError):
                ids(text)

    def test_audio(self):
        for v in [np.zeros(RATE),np.full(RATE,np.nan),np.ones(20),np.tile([-1,1],RATE)]:
            with self.assertRaises(ValueError):
                check(v)

    def test_prepare(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            rows=[]
            for i,c in enumerate("абвгдеёжзийклмноөпрстуүфхцчшщъыьэюя"):
                save(p/"test.wav", np.sin(np.arange(RATE*3)*(.1+i*.001))*.1)
                rows.append(dict(audio={"bytes":(p/"test.wav").read_bytes()},
                                 split="train",snr_db=30,cer=.02,duration_s=3,text="монгол хэл "+c))
            bad=[dict(rows[0],cer=float('nan'),text="алдаатай мөр"),
                 dict(rows[1],snr_db=None,text="буруу мөр")]
            dup=dict(rows[2],text="давхардсан дуу")
            self.assertEqual(prepare(bad+rows+[dup]+rows,p,100)["clips"],35)
            self.assertNotIn("мөр", (p/"train.csv").read_text(encoding="utf8"))
            self.assertIn("монгол хэл ө", (p/"train.csv").read_text(encoding="utf8"))

    def test_only_explicit_train_rows_are_decoded(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            save(p/"tone.wav", .08*np.sin(np.arange(3*RATE)*.12))
            row = dict(audio={"bytes": (p/"tone.wav").read_bytes()},
                       text="шалгах өгүүлбэр", cer=.01, snr_db=32, duration_s=3)
            blocked = [row] + [dict(row, split=label) for label in
                               ("withheld", "validation", "test", "TRAIN", "", None)]
            with self.assertRaisesRegex(RuntimeError, "Only 0 usable"):
                prepare(blocked, p, 100)
            self.assertFalse(list((p/"wav").iterdir()))
            self.assertFalse((p/"train.csv").exists())
            with self.assertRaisesRegex(RuntimeError, "Only 1 usable"):
                prepare(blocked + [dict(row, split="train")], p, 100)

    def test_duplicate_after_leveling_does_not_reserve_another_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            def row(samples, text):
                save(p/"input.wav", samples / 32767.)
                return dict(split="train", text=text, cer=.01, snr_db=30,
                            duration_s=3, audio={"bytes": (p/"input.wav").read_bytes()})

            x = np.rint(2300 * np.sin(.062 * np.arange(3 * RATE)))
            first = row(x, "эхний мөр")
            louder = row(2*x, "өөр бичвэр")
            self.assertNotEqual(first["audio"], louder["audio"])
            other = row(x[::-1], "өөр бичвэр")
            with self.assertRaisesRegex(RuntimeError, "Only 2 usable"):
                prepare([first, louder, other], p, 100)
            files = sorted((p/"wav").glob("*.wav"))
            self.assertEqual(len(files), 2)
            self.assertFalse(files[0].read_bytes() == files[1].read_bytes())

    def test_prompt_variants_and_invalid_metadata_are_not_training_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            save(p/"input.wav", .08 * np.sin(.06 * np.arange(3 * RATE)))
            item = dict(split="train", cer=.01, snr_db=30, duration_s=3,
                        audio={"bytes": (p/"input.wav").read_bytes()})
            variants = [dict(item, text=t.upper().rstrip(".?!") + " !") for t in PROMPTS]
            variants.append(dict(item, text=PROMPTS[0].rstrip(".")))
            with self.assertRaisesRegex(RuntimeError, "Only 0 usable"):
                prepare(variants, p, 100)
            valid = dict(item, text="дараагийн мөр")
            with self.assertRaisesRegex(RuntimeError, "Only 1 usable"):
                prepare([item, dict(item, text=None), dict(valid, audio=None), valid], p, 100)

    def test_non_training_rows_need_no_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "Only 0 usable"):
                prepare([{"split": "withheld"}, {}], Path(tmp), 100)

    def test_level_and_trim(self):
        wave=np.pad(.04*np.sin(np.arange(RATE*2)*.12), RATE)
        out=condition_audio(wave,4)
        self.assertTrue(2*RATE < len(out) < 3*RATE)
        self.assertAlmostEqual(float(out.std()),.08,places=3)
        self.assertLessEqual(np.abs(out).max(),.941)
        with self.assertRaises(ValueError):
            condition_audio(wave,6)

    def test_runtime_fixture(self):
        # Synthetic signal for transport checks only, never a trained voice.
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            inputs=[h.make_tensor_value_info(k,t,s) for k,t,s in [
                ("input",T.INT64,[1,None]),("input_lengths",T.INT64,[1]),("scales",T.FLOAT,[3])]]
            y=h.make_tensor_value_info("output",T.FLOAT,[1,1,RATE])
            signal=(.1*np.sin(.1*np.arange(RATE))).astype("float32").reshape(1,1,-1)
            graph=h.make_graph([h.make_node("Identity",["x"],["output"])],"fixture",inputs,[y],
                               [numpy_helper.from_array(signal,"x")])
            onnx.save(h.make_model(graph,ir_version=9,opset_imports=[h.make_opsetid("",15)]),p/"mini.onnx")
            evaluate(p)
            self.assertEqual(len(list(p.glob("*.wav"))),6)
