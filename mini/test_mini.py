from contextlib import redirect_stdout
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
import numpy as np
import onnx
from onnx import TensorProto as T, helper as h, numpy_helper
from train import PROMPTS, prepare, evaluate, condition_audio, fit
from voice import ids, check, RATE, save

class Tests(unittest.TestCase):
    def fit_command(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/"fit").mkdir()
            (root/"fit"/"test.ckpt").touch()
            with patch("train.subprocess.run") as run:
                fit(root, 1)
            return run.call_args_list[0].args[0]

    def test_fit_keeps_checked_audio(self):
        # A second VAD pass could merge different endings or leave too
        # few spectrogram frames for the IDs already written to the CSV.
        command = self.fit_command()
        self.assertEqual(command[2:4], ["piper.train", "fit"])
        self.assertEqual([arg for arg in command if arg.startswith("--data.trim_silence")],
                         ["--data.trim_silence=false"])

    def test_fit_rejects_stale_audio_cache(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/"cache").mkdir()
            (root/"cache"/"old.audio.pt").touch()
            with patch("train.subprocess.run") as run:
                with self.assertRaisesRegex(RuntimeError, "cache"):
                    fit(root, 1)
                run.assert_not_called()

    def test_piper_preserves_cyrillic_ids(self):
        import importlib.util
        if importlib.util.find_spec("piper") is None:
            self.skipTest("Optional Piper runtime not installed")
        from dataclasses import replace
        from unittest.mock import Mock
        from piper import PiperVoice
        from piper.config import PhonemeType, PiperConfig
        from voice import MAP, SCALES, as_piper

        config = PiperConfig(256, 1, RATE, "mn", MAP, PhonemeType.TEXT)
        engine = Mock()
        engine.run.return_value = [np.zeros((1, 1, RATE), dtype=np.float32)]
        original = PiperVoice(engine, config)
        reader = as_piper(original)
        self.assertIs(reader.session, original.session)
        self.assertIsNot(reader.config, config)
        for text in ("ЁЙ ӨҮ", "е\u0308и\u0306 өү", "Сайн байна уу?", "Хоёр цонх нээх."):
            chunk, = reader.synthesize(text)
            self.assertEqual(chunk.phoneme_ids, ids(text))
            feed = engine.run.call_args.args[1]
            self.assertEqual(feed["input"].tolist(), [ids(text)])
            np.testing.assert_array_equal(feed["scales"], np.asarray(SCALES, dtype=np.float32))
        engine.reset_mock()
        for bad in ("а"*201, "Сайн %s", "АI", " "):
            with self.assertRaises(ValueError):
                list(reader.synthesize(bad))
        engine.run.assert_not_called()
        for changes in (dict(phoneme_id_map={**MAP, "й": MAP["и"]}),
                        dict(sample_rate=16000), dict(num_speakers=2),
                        dict(phoneme_type=PhonemeType.ESPEAK)):
            with self.assertRaises(ValueError):
                as_piper(PiperVoice(engine, replace(config, **changes)))

    @unittest.skipUnless(os.environ.get("MINI_CHECK_TRAINER") == "1",
                         "Requires the training dependencies installed by run.sh")
    def test_trainer_cli_initializes_without_fit(self):
        from lightning.pytorch import LightningDataModule, LightningModule
        from lightning.pytorch.cli import LightningCLI

        class Model(LightningModule):
            pass

        class Data(LightningDataModule):
            def __init__(self, trim_silence: bool = True):
                super().__init__()
                self.trim_silence = trim_silence

        # Exercise the real parser and its instantiators before downloading data.
        cli = LightningCLI(
            Model, Data, run=False, seed_everything_default=42,
            args=["--trainer.accelerator=cpu", "--trainer.logger=false",
                  "--trainer.enable_checkpointing=false",
                  *(arg for arg in self.fit_command() if arg.startswith("--data.trim_silence="))],
        )
        self.assertIsInstance(cli.model, Model)
        self.assertIsInstance(cli.datamodule, Data)
        self.assertIs(cli.datamodule.trim_silence, False)

    def test_keep_better_aligned_take_only_after_all_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            def row(pitch, cer, alignment, text="дуу шалгах"):
                save(p/"input.wav", .08*np.sin(np.arange(3*RATE)*pitch))
                return dict(split="train", text=text, duration_s=3, cer=cer,
                            snr_db=29, align_score=alignment,
                            audio={"bytes": (p/"input.wav").read_bytes()})

            first = row(.09, .045, .91)
            best = row(.11, .03, .95, "Дуу шалгах!")
            other = row(.13, .01, .99, "өөр мөр")
            for case, rows in enumerate((
                [first, best, other], [best, first, other],
                [first, other, dict(best, audio=other["audio"]), best,
                 row(.14, .04, .96), row(.15, .02, .92),
                 dict(first, text="давхардсан дуу"), dict(first, split="withheld", cer=0, align_score=1)],
            )):
                root = p/str(case)
                with self.assertRaisesRegex(RuntimeError, "Only 2 usable"):
                    prepare(rows, root, 10)
                current = (root/"wav"/"000000.wav").read_bytes()
                if case == 0:
                    expected = current
                self.assertEqual(current, expected)

    def test_duration_and_uncertain_transcripts_require_alignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            def row(seconds, cer=.03, **kwargs):
                save(p/"input.wav", .08*np.sin(np.arange(seconds*RATE)*.11))
                return dict(split="train", text="өгүүлбэр шалгах", duration_s=seconds,
                            cer=cer, snr_db=30, audio={"bytes": (p/"input.wav").read_bytes()},
                            **kwargs)
            for n, item in enumerate([row(13), row(13, align_score=.89),
                                     row(15, align_score=.98), row(4, .055, align_score=.81),
                                     row(3, .055), row(3, .055, align_score=True),
                                     dict(row(3, align_score=.94), text="а" * 160)]):
                with self.subTest(n=n), self.assertRaisesRegex(RuntimeError, "Only 0 usable"):
                    prepare([item], p, 10)
            for item in (row(14, align_score=.9), row(4, .06, align_score=.9)):
                with self.assertRaisesRegex(RuntimeError, "Only 1 usable"):
                    prepare([item], p, 10)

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

    def test_long_utterances_keep_full_text_and_require_alignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            def row(size, pitch, seconds=11, **extra):
                text = ("монгол хэл " * 20)[:size-2] + "а."
                save(p/"input.wav", .07*np.sin(np.arange(RATE*seconds)*pitch))
                return dict(split="train", text=text, duration_s=seconds, cer=.02,
                            snr_db=29, audio={"bytes": (p/"input.wav").read_bytes()}, **extra)

            short = row(160, .09)
            long = row(161, .11, align_score=.90)
            limit = row(200, .12, align_score=.95)
            rejected = [row(201, .13, align_score=1.), row(180, .14),
                        row(182, .15, seconds=3, align_score=.99),
                        dict(limit, split="withheld"), dict(limit, cer=.07)]
            rejected += [dict(long, align_score=a) for a in (.899, float("nan"), True, 1.01, None)]
            with self.assertRaisesRegex(RuntimeError, "Only 0 usable"):
                prepare(rejected, p, 100)
            duplicate_audio = dict(long, text="б" + long["text"][1:])
            duplicate_text = dict(limit, text=long["text"].upper())
            with self.assertRaisesRegex(RuntimeError, "Only 3 usable"):
                prepare([short, long, duplicate_audio, duplicate_text, limit], p, 100)
            self.assertEqual(len(ids(limit["text"])), 403)

    def test_long_clip_gate_counts_only_accepted_unique_recordings(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            rows = []
            for i, c in enumerate("абвгдеёжзийклмноөпрстуүфхцчшщъыьэюя"):
                save(p/"input.wav", .07*np.sin(np.arange(3*RATE)*(.08+i*.001)))
                rows.append(dict(split="train", text="богино мөр "+c, duration_s=3,
                                 cer=.01, snr_db=30, audio={"bytes": (p/"input.wav").read_bytes()}))
            with self.assertRaisesRegex(RuntimeError, "Only 0 distinct long"):
                prepare(rows, p, 100, min_long_clips=1)
            self.assertFalse((p/"train.csv").exists())
            save(p/"input.wav", .07*np.sin(np.arange(11*RATE)*.07))
            text = "монгол хэл " * 16 + "юм."
            item = dict(rows[0], text=text, duration_s=11, align_score=.91,
                        audio={"bytes": (p/"input.wav").read_bytes()})
            save(p/"input.wav", .07*np.sin(np.arange(13*RATE)*.08))
            better = dict(item, duration_s=13, align_score=.95, cer=.01,
                          audio={"bytes": (p/"input.wav").read_bytes()})
            stats = prepare(rows + [item, item, better], p, 100, min_long_clips=1)
            self.assertEqual(stats["improved_takes"], 1)
            self.assertEqual(stats["over_12s"], 1)
            self.assertEqual(stats["seconds"], 35*3 + 13)
            self.assertEqual(stats["long_clips"], 1)
            last = (p/"train.csv").read_text(encoding="utf8").splitlines()[-1]
            self.assertEqual(last.split("|")[1:], [text, " ".join(map(str, ids(text)))])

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
            # run.sh shares stdout with the real training report. Keep the
            # synthetic benchmark local to this test, including on failure.
            with redirect_stdout(io.StringIO()):
                evaluate(p)
            report = json.loads((p/"report.json").read_text(encoding="utf8"))
            for name in ("mini.onnx", "mini-int8.onnx"):
                with self.subTest(model=name):
                    self.assertNotIn("error", report[name])
                    self.assertEqual(report[name]["bytes"], (p/name).stat().st_size)
                    self.assertEqual([r["seconds"] for r in report[name]["tests"]],
                                     [1.0] * len(PROMPTS))
            self.assertEqual(len(list(p.glob("*.wav"))),6)
