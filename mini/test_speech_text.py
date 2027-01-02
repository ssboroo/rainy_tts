import tempfile
import wave
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from speech_text import calibrate_slowdown, prepare_speech, check_render, render, shared_periodicity
from speech_text import compare_prompt_repeats, preview_periodic_residual
from speech_text import match_preview_levels
from voice import RATE, ids, normalize


class TestPreview(unittest.TestCase):
    def test_spreadsheet_labels_are_not_formula_inputs(self):
        for raw, expected in [
            ("SUMIF: муж шалгах", "сам иф, муж шалгах"),
            ("SUMIF: муж (sum_range) сонго", "сам иф, муж, сам доогуур зураас рэнж сонго"),
            ("SUMIF: нийлбэрийн муж (sum_range).",
             "сам иф, нийлбэрийн муж, сам доогуур зураас рэнж."),
        ]:
            self.assertEqual(prepare_speech(raw), expected)
            self.assertEqual(ids(prepare_speech(raw)), ids(expected))
        for bad in ("=SUMIF(A1)", "SUMIFS: муж", "SUMIF: (sum_range2)",
                    "SUMIF: {sum_range}", "Файл (sum_range)", "SUMIF: (sum_range.exe)"):
            with self.assertRaises(ValueError):
                prepare_speech(bad)

    def test_validation_labels_and_values(self):
        for label, spoken in [
            ("PHP шалгах", "пи эйч пи шалгах"),
            ("php.ini файл", "пи эйч пи цэг ай эн ай файл"),
            ("JSON төрөл", "жэй сон төрөл"),
            ("IP хаяг", "ай пи хаяг"),
            ("ISBN-10 ба ISBN-13", "ай эс би эн арав ба ай эс би эн арван гурав"),
            ("ISSN шалгах", "ай эс эс эн шалгах"),
            ("Дугаар (ISIN)", "дугаар, ай эс ай эн"),
            ("Талбар true байх ёстой", "талбар трүү байх ёстой"),
            ("Талбар false байх ёстой", "талбар фолс байх ёстой"),
            ("Талбар null байх ёстой", "талбар налл байх ёстой"),
        ]:
            self.assertEqual(prepare_speech(label), spoken)
            self.assertEqual(ids(prepare_speech(label)), ids(spoken))
        for label in ("{{ value }} байх ёстой", "php.ini.bak файл", "ISBN-11",
                      "JSONP төрөл", "true файл", "null.exe", "false_1 байх ёстой"):
            with self.assertRaises(ValueError):
                prepare_speech(label)

    def test_settings_labels_are_spoken_as_text_only(self):
        for label, spoken in [
            ("BookStack сонгох", "букстэк сонгох"),
            ("“Guest” хэрэглэгч", "гэст хэрэглэгч"),
            ("HTML-ийн head хэсэг", "эйч ти эм элийн хэд хэсэг"),
            ("<head> хэсэг", "хэд таг хэсэг"),
            ("Эхлэл. <br> Төгсгөл.", "эхлэл. төгсгөл."),
        ]:
            self.assertEqual(prepare_speech(label), spoken)
        for label in ("Текст <br> үргэлжлэл", "Текст <br id='a'>", "<body> хэсэг",
                      "BookStack.exe", "head хэсэг", ":address хаяг"):
            with self.assertRaises(ValueError):
                prepare_speech(label)

    def test_task_number_is_an_identifier_not_a_count(self):
        self.assertEqual(prepare_speech("№27 даалгаврыг сонгох"),
                         "хорин долоо дугаартай даалгаврыг сонгох")
        self.assertEqual(prepare_speech("№ 35 даалгавар"),
                         "гучин тав дугаартай даалгавар")
        for label in ("№%d", "№01", "№1.2", "№1-3", "№2 300", "№+4", "№2А"):
            with self.assertRaises(ValueError):
                prepare_speech(label + " даалгавар")
        with self.assertRaises(ValueError):
            prepare_speech("№27 файл")

    def test_board_name(self):
        self.assertEqual(prepare_speech("Kanboard шалгах"), "канборд шалгах")
        for text in ("Kanboard.exe", "KanboardX", "Kanboard %d"):
            with self.assertRaises(ValueError):
                prepare_speech(text)

    def test_embedding_audit_uses_gather_and_local_seed(self):
        import importlib.util
        if any(importlib.util.find_spec(name) is None for name in ("torch", "onnx")):
            self.skipTest("Offline embedding inspection needs torch and onnx")
        import torch
        import onnx
        from onnx import helper, numpy_helper, TensorProto
        from voice import ALPHABET
        from speech_text import decay_only_symbols

        with torch.random.fork_rng(devices=[]):
            torch.random.default_generator.manual_seed(7)
            encoder = torch.nn.Embedding(len(ALPHABET) + 12, 8, device="cpu")
            torch.nn.init.normal_(encoder.weight, 0., 8 ** -.5)
            table = encoder.weight.detach().numpy()
        table *= np.float32(.99)
        table[ALPHABET.index("ө")] += .05
        graph = helper.make_graph(
            [helper.make_node("Gather", ["lookup", "input"], ["out"])], "test",
            [helper.make_tensor_value_info("input", TensorProto.INT64, [1])],
            [helper.make_tensor_value_info("out", TensorProto.FLOAT, [1, 8])],
            [numpy_helper.from_array(table, "lookup")])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.onnx"
            onnx.save(helper.make_model(graph), str(path))
            args = dict(steps=1, learning_rate=.1, weight_decay=.1)
            state = torch.get_rng_state()
            self.assertEqual(decay_only_symbols(path, seed=7, **args), set(ALPHABET) - {"ө"})
            self.assertTrue(torch.equal(state, torch.get_rng_state()))
            with self.assertRaisesRegex(ValueError, "control"):
                decay_only_symbols(path, seed=8, **args)

    def test_guard_after_spoken_expansion(self):
        engine = Mock()
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "guard.wav"
            for text, symbol in [("Цонх нээх үү?", "?"), ("Хамт явъя.", "ъ"),
                                 ("УБ", "л"), ("3 ном", "в")]:
                with self.subTest(text=text), self.assertRaisesRegex(ValueError, "embedding"):
                    render(engine, text, wav, unverified_symbols={symbol})
                self.assertFalse(wav.exists())
            engine.run.assert_not_called()

    def test_decay_control_requires_all_unused_rows(self):
        from speech_text import _decay_only
        from voice import ALPHABET
        rng = np.random.default_rng(5)
        initial = rng.standard_normal((len(ALPHABET) + 8, 4), dtype=np.float32)
        observed = initial * np.float32(.99) * np.float32(.99)
        observed[:len(ALPHABET)] += .01
        idx = ALPHABET.index("ү")
        observed[idx] = initial[idx] * np.float32(.99) * np.float32(.99)
        self.assertEqual(_decay_only(initial, observed, 2, .99), {"ү"})
        for steps in (1, 3):
            with self.assertRaisesRegex(ValueError, "control"):
                _decay_only(initial, observed, steps, .99)
        observed[-1, 0] += .001
        with self.assertRaisesRegex(ValueError, "control"):
            _decay_only(initial, observed, 2, .99)

    def test_repository_labels(self):
        for text, expected in [("Git салаа", "гит салаа"),
                               ("Gitea-аас авах", "гитеагаас авах"),
                               ("Gitea нээх", "гитеа нээх")]:
            self.assertEqual(prepare_speech(text), expected)
        for bad in ("GitHub", "Git.exe", "_Sidebar", "Git%s"):
            with self.assertRaises(ValueError):
                prepare_speech(bad)

    def test_match_preview_levels_attenuates_only_louder_copy(self):
        rng = np.random.default_rng(41)
        quiet = rng.integers(-800, 801, RATE, dtype="<i2")
        loud = rng.integers(-4000, 4001, RATE * 2, dtype="<i2")
        before = loud.copy()
        for pair in ((loud, quiet), (quiet, loud)):
            a, b = match_preview_levels(*pair)
            self.assertAlmostEqual(a.std(), b.std(), delta=.5)
            for original, copy in zip(pair, (a, b)):
                self.assertEqual(copy.dtype, original.dtype)
                self.assertFalse(np.shares_memory(copy, original))
                self.assertTrue(np.all(np.abs(copy) <= np.abs(original)))
                if original is quiet:
                    np.testing.assert_array_equal(copy, quiet)
        np.testing.assert_array_equal(before, loud)
        loud[120:128] = 32767
        for bad in (loud, quiet.astype(float), quiet[:, None], np.zeros_like(quiet)):
            with self.assertRaises(ValueError):
                match_preview_levels(quiet, bad)

    def test_compare_repeats_by_sound_order(self):
        # Same total spectrum, different order, gain and duration.
        def tones(reverse, frames, gain):
            t = np.arange(frames) / RATE
            parts = [np.sin(2*np.pi*f*t) for f in (210, 1300)]
            return gain * np.concatenate(parts[::-1] if reverse else parts)

        a, b = tones(False, 5000, .1), tones(True, 5000, .3)
        c, d = tones(False, 6200, .3), tones(True, 6200, .1)
        e, f = tones(True, 5700, .2), tones(False, 5700, .2)
        self.assertEqual(compare_prompt_repeats([(a, b), (c, d), (e, f)]),
                         {"matched": 1, "swapped": 2, "tied": 0})
        self.assertEqual(compare_prompt_repeats([(a, 2*a), (c, d)]),
                         {"matched": 0, "swapped": 0, "tied": 1})
        for bad in ([], [(a, b)], [(a, b), (a.copy(), d)],
                    [(a, b), (c, 20*d)], [(a, b), (c, np.zeros_like(d))]):
            with self.assertRaises(ValueError):
                compare_prompt_repeats(bad)

    def test_browser_labels_and_byte_rates(self):
        for raw, spoken in (
            ("URL оруулна уу.", "юү ар эл оруулна уу."),
            ("URI шалгах", "юү ар ай шалгах"),
            ("3 MB/s", "секундэд гурван мегабайт"),
            ("Хурд 2.5МБ/s.", "хурд секундэд хоёр бүхэл аравны таван мегабайт."),
            ("8 GB/s", "секундэд найман гигабайт"),
            ("4 КБ/s", "секундэд дөрвөн килобайт"),
            ("Хэмжээ МБ-аар", "хэмжээ мегабайтаар"),
            ("Хэмжээ KB-аар", "хэмжээ килобайтаар"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), spoken)
                self.assertEqual(ids(prepare_speech(raw)), ids(spoken))
        for raw in ("3 Mb/s", "3 MB/min", "3 MB/s/s", "3 MB/S", "3 MB/s2",
                    "URL2", "URL.exe", "URL://", "URI%s", "MB/s"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_document_and_sync_labels(self):
        for raw, spoken in (
            ("Penpot-ийн цэс", "пенпотын цэс"),
            ("Penpot зураг (.penpot)", "пенпот зураг, цэг пенпот"),
            ("Зураг (.svg + .json)", "зураг, цэг эс ви жи нэмэх цэг жэй сон"),
            ("PDF хуулбар", "пи ди эф хуулбар"),
            ("Syncthing-ийн цонх", "синктингийн цонх"),
            ("Syncthing нээх", "синктинг нээх"),
            ("Дамжуулах хурд (KiB/s)", "дамжуулах хурд, секундэд кибибайт"),
            ("3 KiB/s", "секундэд гурван кибибайт"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), spoken)
                self.assertEqual(ids(prepare_speech(raw)), ids(spoken))
        for bad in ("Penpot2", "Syncthing.exe", "PDF%s", "PDF-г", "3 Kib/s",
                    "Хурд (KiB/min)", "Файл (.svg - .json)", "a.penpot", "(.penpot)"):
            with self.subTest(raw=bad), self.assertRaises(ValueError):
                prepare_speech(bad)

    def test_upload_labels(self):
        for raw, expected in (
            ("Зураг (GIF, WebP эсвэл TIFF).", "зураг, жи ай эф, вэб пи эсвэл ти ай эф эф."),
            ("Формат (PNG болон JPEG)", "формат, пи эн жи болон жэй пэг"),
            ("WebP файл 3MB-аас бага.", "вэб пи файл гурван мегабайтаас бага."),
            ("8 ГБ-аас их", "найман гигабайтаас их"),
            ("ID-ийн утга", "ай дийн утга"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), expected)
                self.assertEqual(ids(prepare_speech(raw)), ids(expected))
        for bad in ("Зураг (GIF, {file})", "Зураг (WebP, GIF2)", "WebP.exe", "Гаралт GIF89a",
                    "ID-ийн2", "5Mb-аас", "MB-аас", "4 MB/s-аас", "2 MB-аас2"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                prepare_speech(bad)

    def test_developer_terms_are_whole_words(self):
        for raw, expected in (
            ("GraphQL-ийн URL", "граф кью элийн юү ар эл"),
            ("GraphQL болон JavaScript", "граф кью эл болон жава скрипт"),
            ("API шалгах", "эй пи ай шалгах"),
            ("Hoppscotch-ийг нээ.", "хопскочийг нээ."),
            ("Interceptor сонгох", "интерсептор сонгох"),
        ):
            self.assertEqual(prepare_speech(raw), expected)
        for bad in ("API_KEY", "GraphQL-ийн2", "JavaScript.exe", "Hoppscotch%s"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                prepare_speech(bad)

    def test_image_and_protocol_terms(self):
        for raw, expected in (
            ("JPEG зураг.", "жэй пэг зураг."),
            ("PNG зураг.", "пи эн жи зураг."),
            ("HTTPS холболт", "эйч ти ти пи эс холболт"),
            ("GNOME-ийн цэс", "гномын цэс"),
            ("Eye of GNOME нээх", "ай ов гном нээх"),
            ("Eye of GNOME-ийн цонх", "ай ов гномын цонх"),
            ("Eye of Gnome-ийн цэс", "ай ов гномын цэс"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), expected)
        for bad in ("JPEG2000 зураг", "PNG.exe", "HTTPS://", "GNOME-ийн2",
                    "Eye of KDE", "JPEG %s", "PNG {file}"):
            with self.subTest(raw=bad), self.assertRaises(ValueError):
                prepare_speech(bad)

    def test_window_manager_labels(self):
        for label, expected in (
            ("Цонхны ID-г шалгах", "цонхны ай дийг шалгах"),
            ("X дэлгэц сонгох", "экс дэлгэц сонгох"),
            ("Metacity нээх", "метасити нээх"),
            ("Metacity-гаар солих", "метаситигаар солих"),
        ):
            with self.subTest(label=label):
                self.assertEqual(prepare_speech(label), expected)
        for raw in ("ID-г2", "ID-г %s", "X дэлгэц2", "X дугаар", "Metacity.exe",
                    "Metacity-гаар2", "Metacity2", "metacity", "Metacity %ld"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_spoken_system_labels(self):
        for raw, expected in (
            ("Шинэ ID шалга.", "шинэ ай ди шалга."),
            ("HTTP хүсэлт", "эйч ти ти пи хүсэлт"),
            ("Хадгалаад OK дар.", "хадгалаад оу кэй дар."),
            ("X серверийн төлөв", "экс серверийн төлөв"),
            ("X системд холбогдох", "экс системд холбогдох"),
            ("X цонхны тохиргоо", "экс цонхны тохиргоо"),
            ("root хэрэглэгчийн эрх", "рүүт хэрэглэгчийн эрх"),
            ("Төлөв (nice утга).", "төлөв, найс утга."),
            ("Санах ой (RSS)", "санах ой, ар эс эс"),
            ("libgtop сан", "либ жи топ сан"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), expected)
        for raw in ("ID3", "HTTP/2", "OK", "OK файл", "X төлөв", "root файл",
                    "nice", "сан (RSS2)", "libgtop.so", "X серверийн2"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_spoken_calculator_labels(self):
        for base, name in ((2, "хоёр"), (8, "найм"), (10, "арав"), (16, "арван зургаа")):
            self.assertEqual(prepare_speech(f"Гаралт (суурь {base})."), f"гаралт, суурь {name}.")
        for raw, expected in (
            ("Олох e тооны x зэрэг.", "олох е тооны икс зэрэг."),
            ("Аравтын x зэрэг.", "аравтын икс зэрэг."),
            ("Утга X тооны y зэрэг", "утга икс тооны игрек зэрэг"),
            ("Олох 2-ын квадрат язгуур.", "олох хоёрын квадрат язгуур."),
        ):
            self.assertEqual(prepare_speech(raw), expected)
        for raw in ("Утга (суурь 02)", "Утга (суурь 16А)", "Утга (суурь 10",
                    "x зэрэг", "X тооны y зэрэг2", "e тооны x", "2-ын код"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_editing_keys_in_instructions(self):
        for key, spoken in (("Backspace", "бэкспэйс"), ("Delete", "дилит")):
            for phrase in ("товч", "товчийг дар", "дарна уу", "дар."):
                self.assertEqual(prepare_speech(f"{key} {phrase}"), f"{spoken} {phrase}")
            self.assertEqual(prepare_speech(f"Устгах ({key})"), f"устгах {spoken}")
        self.assertEqual(prepare_speech("Backspace эсвэл Delete дар"), "бэкспэйс эсвэл дилит дар")
        for bad in ("Delete", "Delete файл", "Delete.txt", "Backspace+X", "MyBackspace дар"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                prepare_speech(bad)

    def test_technical_names_in_spoken_translations(self):
        for raw, expected in (
            ("GNOME тохиргоо", "гном тохиргоо"),
            ("MIME шалгах", "майм шалгах"),
            ("Nautilus нээх", "наутилус нээх"),
            ("Nautilus-ийн цэс", "наутилусын цэс"),
            ("SSL-ийн төлөв", "эс эс элийн төлөв"),
            ("MySQL-ийн төлөв", "май эс кью элийн төлөв"),
            ("SQL хүсэлт.", "эс кью эл хүсэлт."),
            ("SQL-ийн тохиргоо", "эс кью элийн тохиргоо"),
            ("SSL холболт", "эс эс эл холболт"),
            ("MySQL сервер", "май эс кью эл сервер"),
            ("InnoDB-ийн төлөв", "инно ди бигийн төлөв"),
            ("CSS засах", "си эс эс засах"),
            ("OBJ файл", "оу би жэй файл"),
            ("'{' эсвэл JSX элемент", "нээх угалзан хаалт эсвэл жэй эс экс элемент"),
            ("'}' дутуу.", "хаах угалзан хаалт дутуу."),
            ("UTF-8 код", "юү ти эф найм код"),
            ("UTF-16 код", "юү ти эф арван зургаа код"),
            ("UTF-32BE код", "юү ти эф гучин хоёр би ий код"),
            ("UTF-16LE код", "юү ти эф арван зургаа эл ий код"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), expected)
                self.assertEqual(ids(prepare_speech(raw)), ids(expected))
        for bad in ("SQL2", "NoSQL", "sql", "SSl", "MySQL.exe", "InnoDB_1",
                    "CSS3", "OBJ.txt", "UTF-08", "UTF-8LE", "UTF-16LE2",
                    "{", "'{0}'", "{APP_NAME}", "'{'JSX", "SSL %0"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                prepare_speech(bad)

    def test_archive_format_asides(self):
        self.assertEqual(prepare_speech("Сонголт (ZIP)."), "сонголт, зип.")
        self.assertEqual(prepare_speech("Багц (TAR.GZ)"), "багц, тар цэг жи зэд")
        for raw in ("Багц (ZIP", "Багц (zip)", "Багц (TARXGZ)", "Багц (TAR.GZ2)",
                    "Багц (ZIP) %v", "Багц (ZIP)-ийг", "Багц(ZIP)", "Багц.ZIP"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_uv_channel_labels(self):
        for raw, expected in (
            ("UV суваг.", "юү ви суваг."),
            ("UV-г сонгох", "юү вийг сонгох"),
            ("UV1-ийг харуул.", "юү ви нэгийг харуул."),
            ("UV2-г сонгоно уу", "юү ви хоёрыг сонгоно уу"),
            ("UV1 болон UV2", "юү ви нэг болон юү ви хоёр"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), expected)
                self.assertEqual(ids(prepare_speech(raw)), ids(expected))
        for raw in ("UV02", "UV12", "UV1-г", "UV2-x", "SUV2", "uv1", "{UV}"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_preview_removes_dc_without_changing_sample_differences(self):
        engine = Mock()
        noise = np.random.default_rng(5).normal(0, .03, RATE)
        with tempfile.TemporaryDirectory() as tmp:
            for i, bias in enumerate((.01, -.02, 0.)):
                raw = noise + bias
                engine.run.return_value = [raw]
                path = Path(tmp) / f"{i}.wav"
                render(engine, "Намар.", path)
                with wave.open(str(path), "rb") as src:
                    pcm = np.frombuffer(src.readframes(src.getnframes()), "<i2").astype(np.int32)
                self.assertLessEqual(abs(pcm.mean()), .5)
                np.testing.assert_array_equal(np.diff(pcm), np.diff((raw * 32767).astype(np.int32)))

    def test_dc_removal_never_wraps_a_peak(self):
        engine = Mock()
        raw = np.random.default_rng(7).normal(.05, .02, RATE)
        raw[80] = -.98
        engine.run.return_value = [raw]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "signal.wav"
            with self.assertRaisesRegex(ValueError, "headroom"):
                render(engine, "Зун.", path)
            self.assertFalse(path.exists())

    def test_sql_group_label(self):
        self.assertEqual(prepare_speech("Бүлэг (GROUP BY)."), "бүлэг, групп бай.")
        for raw in ("(GROUP BY2)", "(GROUP BY", "(GROUP BY %1)", "a(GROUP BY)"):
            with self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_axis_and_key_readings_require_context(self):
        for raw, expected in (
            ("X тэнхлэг.", "экс тэнхлэг."),
            ("Y тэнхлэгт", "уай тэнхлэгт"),
            ("Z тэнхлэгийн утга", "зэд тэнхлэгийн утга"),
            ("X ба Y тэнхлэгийг сонгох", "экс ба уай тэнхлэгийг сонгох"),
            ("SHIFT товч", "шифт товч"),
            ("SHIFT болон хулгана", "шифт болон хулгана"),
            ("SHIFT+X", "шифт нэмэх экс"),
            ("Томьёо (=)", "томьёо тэнцүүгийн тэмдэг"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), expected)
        for raw in ("X", "X ба Y", "x тэнхлэг", "XX тэнхлэг", "X тэнхлэг2",
                    "SHIFT2 товч", "SHIFT +", "%1 тэнхлэг", "X тэнхлэг %2"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_technical_labels_preserve_letter_order_and_boundaries(self):
        for raw, expected in (
            ("ASCII код.", "аски код."),
            ("Шинэ B-сплайн...", "шинэ би сплайн..."),
            ("u чиглэл", "юү чиглэл"),
            ("v чиглэл", "ви чиглэл"),
            ("Хоёр u/v чиглэл", "хоёр юү ташуу зураас ви чиглэл"),
            ("I,J,K (вектор)", "ай, жэй, кэй, вектор"),
            ("I,K (хавтгай)", "ай, кэй, хавтгай"),
            ("I (эрчим)", "ай, эрчим"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), expected)
        for raw in ("ASCII2", "a.ASCII", "B-сплайн2", "u/v", "u файл", "v чиглэл2",
                    "I", "I,J,K", "I,K (код2)", "J,I (вектор)", "I (дутуу"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_spreadsheet_labels_need_resolved_counts(self):
        self.assertEqual(prepare_speech("CSV файл."), "си эс ви файл.")
        self.assertEqual(prepare_speech("Хүснэгтийг CSV болгон хадгалах"),
                         "хүснэгтийг си эс ви болгон хадгалах")
        self.assertEqual(prepare_speech("3 мөр нэмэх"), "гурван мөр нэмэх")
        for raw in ("%n мөр нэмэх", "%Ln багана", "CSV2 файл", "файл.CSV"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_spell_simple_wildcard_filters(self):
        self.assertEqual(prepare_speech("*.pdf файлууд"), "од цэг пи ди эф файлууд")
        self.assertEqual(prepare_speech("Сонгох *.CSV."), "сонгох од цэг си эс ви.")
        for raw in ("*.tar.gz", "*.K", "*.txt/зам", "x*.doc", "**.txt", "*.123"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_drawing_units_and_initials(self):
        for raw, expected in [
            ("Өргөн [mm]", "өргөн миллиметр"),
            ("Урт [cm].", "урт сантиметр."),
            ("Даралт [MPa]", "даралт мегапаскаль"),
            ("5 kPa", "таван килопаскаль"),
            ("3 MPa", "гурван мегапаскаль"),
            ("DXF зураг", "ди экс эф зураг"),
            ("SVG дүрс", "эс ви жи дүрс"),
            ("BIM загвар", "би ай эм загвар"),
            ("ASMT файлыг нээх", "эй эс эм ти файлыг нээх"),
            ("Del дар.", "дилит дар."),
            ("Талбар (заавал бөглөх)", "талбар, заавал бөглөх"),
            ("Зураг (3D загвар).", "зураг, гурван хэмжээст загвар."),
            ("2D зураг", "хоёр хэмжээст зураг"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), expected)
                self.assertEqual(ids(prepare_speech(raw)), ids(expected))
        for raw in ("[mPa]", "3 mPa", "[MM]", "[mm/s]", "SVGZ", "a.DXF", "DXF2", "m", "P",
                    "Буруу (12)", "Буруу (текст", "Зураг (3D2)", "Зураг (A)", "Delete"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_frame_and_sample_rates(self):
        for raw, expected in [
            ("24 fps", "секундэд хорин дөрвөн кадр"),
            ("59.94fps", "секундэд тавин есөн бүхэл зууны ерэн дөрвөн кадр"),
            ("Кадрын хурд: 23.98 fps.", "кадрын хурд, секундэд хорин гурван бүхэл зууны ерэн найман кадр."),
            ("440 Hz", "дөрвөн зуун дөчин герц"),
            ("8000Hz", "найман мянган герц"),
            ("44100\u00a0Hz", "дөчин дөрвөн мянга зуун герц"),
            ("96000 Hz", "ерэн зургаан мянган герц"),
            ("192000 Hz", "зуун ерэн хоёр мянган герц"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), expected)
                self.assertEqual(ids(prepare_speech(raw)), ids(expected))
        for raw in ("25 FPS", "25 fps/s", "29.970 fps", "4.2.1 fps", "01 fps", "FPS",
                    "48000", "48000 hz", "44100 KB", "12 000 Hz", "x8000Hz", "48000 Hz/s",
                    "44.1 Hz", "0001 Hz", "%d Hz", "1000000 Hz", "24\nfps"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_hundredths_of_a_length(self):
        for raw, expected in [
            ("1.05 mm", "нэг бүхэл зууны таван миллиметр"),
            ("2.40cm", "хоёр бүхэл зууны дөчин сантиметр"),
            ("10.25\u00a0mm", "арван бүхэл зууны хорин таван миллиметр"),
            ("0.01 cm", "тэг бүхэл зууны нэг сантиметр"),
            ("12.00 mm", "арван хоёр бүхэл зууны тэг миллиметр"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), expected)
                self.assertEqual(ids(prepare_speech(raw)), ids(expected))
        for raw in ("1.05", "1.05.2 mm", "3.141 mm", "1.05 mm/s", "01.05 mm",
                    "1.05 MM", "10.05 kg", "2.50%", "%.2f mm"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_metric_readback(self):
        for raw, spoken in [
            ("8 км-т очно.", "найман километрт очно."),
            ("3км-ийн зай", "гурван километрийн зай"),
            ("4 км-ээс", "дөрвөн километрээс"),
            ("5 кг-аар", "таван килограммаар"),
            ("7 кг-ын хайрцаг", "долоон килограммын хайрцаг"),
            ("9 kg", "есөн килограмм"),
            ("13.5\u00a0km", "арван гурван бүхэл аравны таван километр"),
            ("6 km-т", "зургаан километрт"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), spoken)
                self.assertEqual(ids(prepare_speech(raw)), ids(spoken))
        for raw in ("7km/h", "5 KG", "4 km-x", "3 kgm", "km"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_explicit_calendar_year(self):
        for raw, spoken in [
            ("1987 он", "мянга есөн зуун наян долоон он"),
            ("2000 онд", "хоёр мянган онд"),
            ("2013 оны мэдээ", "хоёр мянга арван гурван оны мэдээ"),
            ("2024 ОНООС", "хоёр мянга хорин дөрвөн оноос"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), spoken)
        for raw in ("2024", "2024 онгоц", "2024он", "2024-2026 онд",
                    "2024.1 он", "0204 он", "2024 файл", "2024\nон"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_symbol_keys_and_modifier_aliases(self):
        for raw, spoken in [
            ("Тохиргоо нээх (Ctrl+,).", "тохиргоо нээх контрол нэмэх таслал."),
            ("Засах (Ctrl+.)", "засах контрол нэмэх цэг"),
            ("Ctrl+., Ctrl+,.", "контрол нэмэх цэг, контрол нэмэх таслал."),
            ("Томруулах (Ctrl++)", "томруулах контрол нэмэх плюс"),
            ("Ctrl + -", "контрол нэмэх хасах тэмдэг"),
            ("Alt+=", "альт нэмэх тэнцүүгийн тэмдэг"),
            ("Ctrl+/", "контрол нэмэх ташуу зураас"),
            ("Ctrl+\\", "контрол нэмэх урвуу ташуу зураас"),
            ("Ctrl+`", "контрол нэмэх урвуу хашилт"),
            ("Ctrl+[", "контрол нэмэх нээх дөрвөлжин хаалт"),
            ("Ctrl+]", "контрол нэмэх хаах дөрвөлжин хаалт"),
            ("Хадгалах (Cmd+S)", "хадгалах команд нэмэх эс"),
            ("Cmd+Opt+Shift+W", "команд нэмэх опшн нэмэх шифт нэмэх даблью"),
            ("Command + Option + Esc", "команд нэмэх опшн нэмэх эскейп"),
            ("Fn+F3", "эф эн нэмэх эф гурав"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), spoken)
                self.assertEqual(ids(prepare_speech(raw)), ids(spoken))
        for raw in ("Ctrl+++", "Ctrl++S", "Ctrl+/path", "Ctrl+＝", "Cmd+Command+C",
                    "Opt+Option+Z", "Fn+Fn+F3", "Cmd+\nS", "Ctrl+,+K", "(Ctrl+.)x"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_offline_cpu_session(self):
        from speech_text import session
        runtime = Mock()
        with patch.dict("sys.modules", {"onnxruntime": runtime}):
            for threads in (0, -1, True, 1.5):
                with self.subTest(threads=threads), self.assertRaises(ValueError):
                    session("sample.onnx", threads=threads)
            runtime.InferenceSession.assert_not_called()
            for expected, kwargs in [(2, {}), (1, {"threads": 1})]:
                with self.subTest(threads=expected):
                    engine = session(Path("sample.onnx"), **kwargs)
                    options = runtime.SessionOptions.return_value
                    self.assertEqual(options.intra_op_num_threads, expected)
                    runtime.InferenceSession.assert_called_with(
                        "sample.onnx", sess_options=options, providers=["CPUExecutionProvider"])
                    self.assertIs(engine, runtime.InferenceSession.return_value)

    def test_navigation_and_editing_chords(self):
        for raw, spoken in [
            ("Ctrl+Home", "контрол нэмэх хоум"),
            ("Ctrl+End", "контрол нэмэх энд"),
            ("Shift+Ins", "шифт нэмэх инсерт"),
            ("Ctrl+Backspace", "контрол нэмэх бэкспэйс"),
            ("Ctrl+PgUp", "контрол нэмэх пэйж ап"),
            ("Control+C", "контрол нэмэх си"),
            ("Alt+PgDn", "альт нэмэх пэйж даун"),
            ("Ctrl+Bksp", "контрол нэмэх бэкспэйс"),
            ("Оруулах (CONTROL + Shift + Insert).", "оруулах контрол нэмэх шифт нэмэх инсерт."),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), spoken)
                self.assertEqual(ids(prepare_speech(raw)), ids(spoken))
        for raw in ("Ctrl+Control+C", "CONTROL+Shift+Ctrl+End", "Home",
                    "End", "Alt+InsertX", "Ctrl+Home.txt", "Ctrl+Hоme",
                    "Ctrl+PgDn+X", "Control+\nBksp"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_function_keys_and_escape_label(self):
        for raw, spoken in [
            ("Тусламж (F1)", "тусламж эф нэг"),
            ("F4 товч", "эф дөрөв товч"),
            ("(Esc) дарна уу.", "эскейп дарна уу."),
            ("Ctrl + F5, ALT+f12", "контрол нэмэх эф тав, альт нэмэх эф арван хоёр"),
            ("Shift+F, F24!", "шифт нэмэх эф, эф хорин дөрөв!"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), spoken)
                self.assertEqual(ids(prepare_speech(raw)), ids(spoken))
        labels = {prepare_speech(f"F{i}") for i in range(1, 25)}
        self.assertEqual(len(labels), 24)
        for raw in ("F0", "F01", "F25", "Ctrl+F123", "F1.txt", "Escalate",
                    "Alt+F１", "xF2", "F2+Esc", "F1)", "(Esc", "F 12", "F"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_named_keys_and_horizontal_spacing(self):
        for raw, spoken in [
            ("Товч (Alt+Pause).", "товч альт нэмэх пауз."),
            ("Ctrl + Shift + A", "контрол нэмэх шифт нэмэх эй"),
            ("Alt\u00a0+\tTab", "альт нэмэх таб"),
            ("Shift+ENTER", "шифт нэмэх энтер"),
            ("Ctrl+Esc, Alt+Escape", "контрол нэмэх эскейп, альт нэмэх эскейп"),
            ("Ctrl+Space", "контрол нэмэх зай"),
            ("Ctrl+Del, Shift+Delete", "контрол нэмэх дилит, шифт нэмэх дилит"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), spoken)
                self.assertEqual(ids(prepare_speech(raw)), ids(spoken))
        for raw in ("Ctrl + CTRL+Tab", "Alt+\nTab", "Alt+Tablet", "Ctrl+Pаuse",
                    "Shift+Enter+X", "Ctrl + + C", "(Alt+Tab", "Pause"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_spoken_shortcuts(self):
        for raw, spoken in [
            ("Хуулах (Ctrl+C)", "хуулах контрол нэмэх си"),
            ("Хадгалах\tCtrl+Shift+S.", "хадгалах контрол нэмэх шифт нэмэх эс."),
            ("Сонгох\u00a0(CTRL+Alt+K)", "сонгох контрол нэмэх альт нэмэх кэй"),
            ("Win+D", "вин нэмэх ди"),
            ("Ctrl+Z, Ctrl+Y", "контрол нэмэх зэд, контрол нэмэх уай"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), spoken)
                self.assertEqual(ids(prepare_speech(raw)), ids(spoken))

    def test_reject_broken_shortcuts(self):
        for raw in ("Ctrl+Ctrl+C", "(Alt+X", "Win+A)", "xCtrl+C", "Ctrl++Z",
                    "Ctrl+AA", "Ctrl+С", "Alt+K", "Ctrl+12", "Shift+X+Y"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_digit_keys_and_enter(self):
        for digit, label in enumerate("тэг нэг хоёр гурав дөрөв тав зургаа долоо найм ес".split()):
            with self.subTest(digit=digit):
                self.assertEqual(prepare_speech(f"(Ctrl+{digit}) товч"), "контрол нэмэх " + label + " товч")
        self.assertEqual(prepare_speech("Alt + Shift + 3."), "альт нэмэх шифт нэмэх гурав.")
        self.assertEqual(prepare_speech("Enter дарна уу"), "энтер дарна уу")
        self.assertEqual(prepare_speech("3 товч"), "гурван товч")
        for raw in ("Ctrl+01", "Alt+３", "Ctrl+3а", "Ctrl+1+2", "Enter.txt", "Enter+1"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_layout_units(self):
        for raw, spoken in [
            ("Өргөн: 1440 px", "өргөн, мянга дөрвөн зуун дөчин пиксел"),
            ("Өндөр: 2160px", "өндөр, хоёр мянга зуун жаран пиксел"),
            ("1000 px", "мянган пиксел"),
            ("2000 px", "хоёр мянган пиксел"),
            ("Хэмжээ 6.3 mm", "хэмжээ зургаан бүхэл аравны гурван миллиметр"),
            ("8 cm", "найман сантиметр"),
            ("14 pt", "арван дөрвөн пункт"),
            ("600 dpi", "зургаан зуун ди пи ай"),
            ("Эргүүлэх 30°.", "эргүүлэх гучин градус."),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), spoken)
                self.assertEqual(ids(prepare_speech(raw)), ids(spoken))
        for raw in ("1200", "1200 кг", "0012 px", "12 PX", "45°C", "10 mm/s", "2.4.5 cm",
                    "2 000 px", "2000pxx", "10px-20px", "1920x1080 px", "300 dpix"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_speech(raw)

    def test_display_units(self):
        for raw, spoken in [
            ("Дууны түвшинг 37%-д тохирууллаа.", "дууны түвшинг гучин долоон хувьд тохирууллаа."),
            ("20%-иар нэмэгдлээ.", "хорин хувиар нэмэгдлээ."),
            ("5%-ийн зөрүү", "таван хувийн зөрүү"),
            ("10 %-аас", "арван хувиас"),
            ("Файл 2.5 МБ байна.", "файл хоёр бүхэл аравны таван мегабайт байна."),
            ("16GB", "арван зургаан гигабайт"),
            ("4\u00a0КБ", "дөрвөн килобайт"),
            ("12 MB", "арван хоёр мегабайт"),
            ("8 ГБ", "найман гигабайт"),
            ("3 KB", "гурван килобайт"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), spoken)
                self.assertEqual(ids(prepare_speech(raw)), ids(spoken))

    def test_unit_boundaries(self):
        for text in ("1.2.3MB", "2 Mb", "3 MB/ms", "5%-биш", "5%6", "10MBps"):
            with self.subTest(raw=text), self.assertRaises(ValueError):
                prepare_speech(text)
        self.assertEqual(prepare_speech("МБ"), "мб")

    def test_inflected_names(self):
        for raw, spoken in [
            ("УБ-аас ирлээ.", "улаанбаатараас ирлээ."),
            ("УБ-д очно.", "улаанбаатарт очно."),
            ("УБ-т очно.", "улаанбаатарт очно."),
            ("УБ-ын төвд", "улаанбаатарын төвд"),
            ("НҮБ-ын тайлан.", "нэгдсэн үндэстний байгууллагын тайлан."),
            ("НҮБ-аас", "нэгдсэн үндэстний байгууллагаас"),
            ("МУИС-ийн номын сан", "монгол улсын их сургуулийн номын сан"),
            ("МУИС-д суралцана.", "монгол улсын их сургуульд суралцана."),
            ("МУИС-т", "монгол улсын их сургуульд"),
            ("МУИС-аас", "монгол улсын их сургуулиас"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), spoken)
                self.assertEqual(ids(prepare_speech(raw)), ids(spoken))
        self.assertEqual(prepare_speech("АУБ-д"), "ауб-д")

    def test_frontend(self):
        for raw, spoken in [
            ("УБ хотод 12 файл байна.", "улаанбаатар хотод арван хоёр файл байна."),
            ("Хурлын цаг 09:05.", "хурлын цаг есөн цаг таван минут."),
            ("Нийт 25%.", "нийт хорин таван хувь."),
            ("МУИС", "монгол улсын их сургууль"),
            ("Өнөөдөр 3 зураг нээлээ.", "өнөөдөр гурван зураг нээлээ."),
            ("НҮБ", "нэгдсэн үндэстний байгууллага"),
            ("Жишээ нь 1.5 кг.", "жишээ нь нэг бүхэл аравны таван килограмм."),
            ("100 км", "зуун километр"),
            ("13:00", "арван гурван цаг"),
            ("Хариу 214.", "хариу хоёр зуун арван дөрөв."),
            ("Нүд, үүл, ёс.", "нүд, үүл, ёс."),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), spoken)
                self.assertEqual(ids(prepare_speech(raw)), ids(spoken))

    def test_explicit_clock_unit(self):
        for raw, spoken in [
            ("13:00 цагт эхэлнэ.", "арван гурван цагт эхэлнэ."),
            ("Одоо 09:05 цаг.", "одоо есөн цаг таван минут."),
            ("17:30 ЦАГТ", "арван долоон цаг гучин минутад"),
            ("08:00\u00a0цаг", "найман цаг"),
            ("12:00 цагийн мэдээ", "арван хоёр цагийн мэдээ"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(prepare_speech(raw), spoken)

    def test_clock_suffixes(self):
        for raw, expanded in [
            ("09:30-д уулзъя.", "09:30 цагт уулзъя."),
            ("08:00-д эхэлнэ.", "08:00 цагт эхэлнэ."),
            ("Хурал 10:15-аас эхэлнэ.", "Хурал 10:15 цагаас эхэлнэ."),
            ("11:00-ээс", "11:00 цагаас"),
            ("12:00-т", "12:00 цагт"),
            ("09:05-ААС", "09:05 цагаас"),
            ("17:20-оос", "17:20 цагаас"),
            ("14:04-өөс", "14:04 цагаас"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(ids(prepare_speech(raw)), ids(prepare_speech(expanded)))
        for text in ("09:30-10:00", "10:60-д", "25:00-аас", "09:00-дээ", "09:00-д цагт"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                prepare_speech(text)

    def test_ambiguous(self):
        for text in ("09:71", "25:20", "012", "1234", "1 000", "3-5", "1.2.3",
                     "файл2", "24/7", "15.35%", "-2", "3,5 кг"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                prepare_speech(text)
        with self.assertRaises(ValueError):
            normalize("12")

    def test_shared_periodicity_below_single_clip_threshold(self):
        rng = np.random.default_rng(87)
        wave = np.tile(rng.normal(size=256), 100)
        wave = (wave - wave.mean()) / wave.std()
        clean = [rng.normal(size=wave.size) * .04 for _ in range(12)]
        noisy = [x + .02 * wave for x in clean]
        for x in noisy:
            self.assertLess(check_render(x), .5)
        self.assertAlmostEqual(shared_periodicity(noisy), .2, delta=.01)
        self.assertAlmostEqual(shared_periodicity(clean), 0, delta=.005)
        self.assertAlmostEqual(shared_periodicity(noisy, 255), 0, delta=.005)
        varied = (x * (1 + i/20) + .04 for i, x in enumerate(noisy))
        self.assertAlmostEqual(shared_periodicity(varied), shared_periodicity(noisy))

    def test_residual_on_separate_previews_preserves_pauses(self):
        rng = np.random.default_rng(33)
        tone = np.sin(2 * np.pi * np.arange(256) / 256) * .025
        def example():
            return (rng.normal(0, .05, (110, 256)) + tone).ravel()
        refs = [example() for _ in range(5)]
        targets = [example() for _ in range(4)]
        for x in targets:
            x[3000:6000] = 0
        originals = np.copy(targets)
        before, after, residuals = preview_periodic_residual(iter(refs), targets)
        np.testing.assert_array_equal(targets, originals)
        self.assertGreater(before, .05)
        self.assertLess(abs(after), before / 5)
        for x, y in zip(targets, residuals):
            self.assertEqual(x.shape, y.shape)
            np.testing.assert_array_equal(y[3000:6000], 0)
            np.testing.assert_array_equal(y[[0, -1]], x[[0, -1]])

    def test_residual_rejects_leakage_and_partial_frames(self):
        rng = np.random.default_rng(61)
        group = [rng.normal(0, .03, 256 * 60) for _ in range(6)]
        refs, targets = group[:3], group[3:]
        with self.assertRaisesRegex(ValueError, "overlapping"):
            preview_periodic_residual(refs, [*targets, refs[1].copy()])
        with self.assertRaisesRegex(ValueError, "complete frames"):
            preview_periodic_residual(refs, [*targets, targets[0][1:]])
        with self.assertRaisesRegex(ValueError, "No common"):
            preview_periodic_residual([refs[0], -refs[0], refs[1]], targets)

    def test_invalid_preview_group(self):
        a = np.random.default_rng(51).normal(0, .03, RATE)
        for group in ([], [a, -a], [a, -a, a.copy()], [a, -a, a[:, None]],
                      [a, -a, np.zeros(RATE)], [a, -a, a * np.nan]):
            with self.assertRaises(ValueError):
                shared_periodicity(group)
        for hop in (0, True, 2.5, RATE):
            with self.assertRaises(ValueError):
                shared_periodicity([a, -a, a/2], hop)

    def test_buzz(self):
        rng = np.random.default_rng(133)
        tone = np.tile(rng.normal(0, .03, 256), 90)
        with self.assertRaisesRegex(ValueError, "Repeated"):
            check_render(tone - .04 + rng.normal(0, .002, tone.size))
        nonperiodic = rng.normal(0, .02, RATE)
        self.assertLess(check_render(nonperiodic), .1)
        with self.assertRaises(ValueError):
            check_render(np.zeros(RATE))

    def test_buzz_with_short_transient(self):
        rng = np.random.default_rng(18)
        buzz = np.tile(rng.normal(0, .02, 256), 90)
        for start in (0, 256 * 45 - 24, buzz.size - 48):
            signal = buzz.copy()
            signal[start:start + 48] = .7
            with self.subTest(start=start), self.assertRaisesRegex(ValueError, "Repeated"):
                check_render(signal)
        # An isolated repeated section must not disqualify the entire preview.
        mixed = np.r_[buzz[:4096], rng.normal(0, .02, RATE)]
        self.assertLess(check_render(mixed), .5)

    def test_local_clipping(self):
        rng = np.random.default_rng(21)
        samples = rng.normal(0, .02, RATE)
        samples[::512] = .99999
        self.assertLess(check_render(samples), .1)
        for peak in (-1, 32767 / 32768):
            for start in (0, 252, RATE - 8):
                signal = samples.copy()
                signal[start:start + 8] = peak
                with self.subTest(start=start, peak=peak), self.assertRaisesRegex(ValueError, "clipped"):
                    check_render(signal)

    def test_preview_pace(self):
        engine = Mock()
        engine.run.return_value = [np.random.default_rng(17).normal(0, .02, RATE * 2)]
        with tempfile.TemporaryDirectory() as tmp:
            for i, options in enumerate(({"length_scale": 1.5}, {}, {"length_scale": .5})):
                scale = options.get("length_scale", 1.)
                result = render(engine, "5 ном.", Path(tmp) / f"{i}.wav", **options)
                inputs = engine.run.call_args.args[1]
                np.testing.assert_array_equal(inputs["scales"], np.array([.5, scale, .4], np.float32))
                np.testing.assert_array_equal(inputs["input"], [ids("таван ном.")])
                self.assertEqual(result["chars_per_second"], len("таван ном.") / 2)
                self.assertEqual(result["length_scale"], scale)

    def test_calibration_uses_total_expanded_length(self):
        prompts = ["5 ном.", "Өглөө.", "Гэртээ харья."]
        size = len("таван ном.өглөө.гэртээ харья.")
        engine = Mock()
        rng = np.random.default_rng(62)
        engine.run.side_effect = [[rng.normal(0, .02, RATE * n)]
                                  for n in (1, 1, 2, 2, 2, 3)]
        scale = calibrate_slowdown(engine, iter(prompts), size / 5)
        self.assertAlmostEqual(scale, 1 + 1 / 3)
        self.assertEqual([c.args[1]["scales"][1] for c in engine.run.call_args_list],
                         [1, 1, 1, 2, 2, 2])

    def test_calibration_limits(self):
        prompts = ["Өвөл", "Хавар", "Зун"]
        engine = Mock()
        for bad in (False, 0, -2, float("inf"), float("nan"), "5"):
            with self.assertRaises(ValueError):
                calibrate_slowdown(engine, prompts, bad)
        for bad in ("Өвөл", prompts[:2], ["5 ном", "Таван ном", "Хавар"]):
            with self.assertRaises(ValueError):
                calibrate_slowdown(engine, bad, 5)
        engine.run.assert_not_called()
        engine.run.return_value = [np.random.default_rng(64).normal(0, .02, RATE)]
        self.assertEqual(calibrate_slowdown(engine, prompts, 10), 1.)
        self.assertEqual(engine.run.call_count, 3)
        with self.assertRaisesRegex(ValueError, "outside"):
            calibrate_slowdown(engine, prompts, 1)
        engine.run.return_value = [np.zeros(RATE)]
        with self.assertRaisesRegex(ValueError, "silent"):
            calibrate_slowdown(engine, prompts, 5)

    def test_invalid_pace_before_inference(self):
        engine = Mock()
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "preview.wav"
            for scale in (False, True, None, "1", .49, 2.01, float("nan"), float("inf")):
                with self.subTest(scale=scale), self.assertRaises(ValueError):
                    render(engine, "Тав.", dst, length_scale=scale)
            engine.run.assert_not_called()
            self.assertFalse(dst.exists())

    def test_output_guard(self):
        engine = Mock()
        engine.run.return_value = [np.tile(np.sin(np.arange(256)) * .08, 60)]
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "out.wav"
            with self.assertRaisesRegex(ValueError, "Repeated"):
                render(engine, "Таван ном.", dst)
            self.assertFalse(dst.exists())
            clipped = np.random.default_rng(7).normal(0, .02, RATE)
            clipped[200:248] = 1.1
            engine.run.return_value = [clipped]
            with self.assertRaisesRegex(ValueError, "clipped"):
                render(engine, "Тав.", dst)
            self.assertFalse(dst.exists())
            engine.run.return_value = [np.random.default_rng(7).normal(0, .02, RATE)]
            self.assertEqual(render(engine, "5 ном.", dst)["seconds"], 1)
            before = dst.read_bytes()
            with self.assertRaises(FileExistsError):
                render(engine, "Тав.", dst)
            self.assertEqual(dst.read_bytes(), before)
