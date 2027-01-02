"""Offline inference preflight for short Mongolian prompts, independent of training."""
from hashlib import sha256
import json
import re
import tempfile
import unicodedata
import wave
from pathlib import Path

import numpy as np

from voice import ALPHABET, RATE, check, normalize, synth


def _decay_only(initial, observed, steps, multiplier):
    """Require a bit-for-bit control match before flagging unchanged rows."""
    if (initial.ndim != 2 or initial.shape != observed.shape or not initial.shape[1]
            or initial.shape[0] < len(ALPHABET) + 8
            or any(a.dtype != np.float32 or not np.isfinite(a).all()
                   for a in (initial, observed))):
        raise ValueError("Invalid embedding tables")
    if type(steps) is not int or steps < 1 or not 0 < multiplier < 1:
        raise ValueError("Invalid decay schedule")
    expected = initial.copy()
    factor = np.float32(multiplier)
    if not 0 < factor < 1:
        raise ValueError("Unrepresentable decay")
    # One rounding per update. A single power changes the control rows.
    for _ in range(steps):
        expected *= factor
    same = np.all(expected == observed, axis=1)
    if not same[len(ALPHABET):].all() or not np.all(np.any(expected != 0, axis=1)):
        raise ValueError("Unused embedding control mismatch")
    return frozenset(c for i, c in enumerate(ALPHABET) if same[i])


def decay_only_symbols(path, *, seed, steps, learning_rate, weight_decay):
    """Offline audit of a float Piper export using the bundled alphabet.

    Assumes a fresh CPU-initialized text encoder and constant AdamW decay.
    Count generator updates only. A match shows no detectable learned
    change in that row. A mismatch is not evidence of correct pronunciation.
    """
    import onnx
    import torch

    if not (0 < learning_rate < 1 and 0 < weight_decay < 1):
        raise ValueError("Expected positive AdamW settings below one")
    graph = onnx.load(str(path), load_external_data=False).graph
    keys = [n.input[0] for n in graph.node if n.op_type == "Gather" and not n.domain
            and len(n.input) == 2 and n.input[1] == "input"
            and all(a.name != "axis" or a.i == 0 for a in n.attribute)]
    weights = [w for w in graph.initializer if w.name in keys]
    if (len(keys) != 1 or len(weights) != 1 or len(weights[0].dims) != 2
            or min(weights[0].dims) < 1
            or weights[0].external_data or weights[0].data_type != onnx.TensorProto.FLOAT):
        raise ValueError("Expected one inline float text embedding")
    table = onnx.numpy_helper.to_array(weights[0])
    # Reproduce both draws without advancing any global RNG.
    rng = torch.Generator(device="cpu").manual_seed(seed)
    initial = torch.empty(table.shape, dtype=torch.float32, device="cpu")
    initial.normal_(generator=rng)
    initial.normal_(0., table.shape[1] ** -.5, generator=rng)
    return _decay_only(initial.numpy(), table, steps, 1 - learning_rate * weight_decay)


def session(path, *, threads=2):
    """Limit CPU contention for short previews. Reuse the session across calls."""
    if type(threads) is not int or threads < 1:
        raise ValueError("Expected a positive CPU thread count")
    import onnxruntime as ort
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    return ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])


_FINAL = "тэг нэг хоёр гурав дөрөв тав зургаа долоо найм ес".split()
_COUNT = "тэг нэг хоёр гурван дөрвөн таван зургаан долоон найман есөн".split()
_TENS = "тэг арав хорь гуч дөч тавь жар дал ная ер".split()
_LINK = "тэг арван хорин гучин дөчин тавин жаран далан наян ерэн".split()
_IMAGE_FORMATS = {
    "JPEG": "жэй пэг", "PNG": "пи эн жи", "GIF": "жи ай эф",
    "WebP": "вэб пи", "TIFF": "ти ай эф эф",
}
_FORMAT = "(?:" + "|".join(_IMAGE_FORMATS) + ")"
_FORMAT_LIST = re.compile(
    rf"(?<=\S)[ \t\u00a0]+\(({_FORMAT}(?:(?:, | эсвэл | болон ){_FORMAT})+)\)"
    r"(?=[.,!?]?(?:\s|$))"
)
_NAMES = {
    "(=)": "тэнцүүгийн тэмдэг",
    "ASCII": "аски", "B-сплайн": "би сплайн",
    "CSS": "си эс эс", "JSX": "жэй эс экс", "OBJ": "оу би жэй",
    # Expand the full title before the desktop name inside it.
    "Eye of GNOME": "ай ов гном", "Eye of GNOME-ийн": "ай ов гномын",
    "Eye of Gnome": "ай ов гном", "Eye of Gnome-ийн": "ай ов гномын",
    "GNOME": "гном", "GNOME-ийн": "гномын", "MIME": "майм", "Nautilus": "наутилус",
    **_IMAGE_FORMATS, "HTTPS": "эйч ти ти пи эс",
    "HTTP": "эйч ти ти пи", "ID": "ай ди", "ID-г": "ай дийг", "libgtop": "либ жи топ",
    "ID-ийн": "ай дийн", "URL": "юү ар эл", "URI": "юү ар ай",
    "API": "эй пи ай", "GraphQL": "граф кью эл", "GraphQL-ийн": "граф кью элийн",
    "JavaScript": "жава скрипт", "Interceptor": "интерсептор",
    "Hoppscotch": "хопскоч", "Hoppscotch-ийг": "хопскочийг",
    "Penpot": "пенпот", "Penpot-ийн": "пенпотын", "PDF": "пи ди эф",
    "Git": "гит", "Gitea": "гитеа", "Gitea-аас": "гитеагаас",
    "Kanboard": "канборд",
    "PHP": "пи эйч пи", "php.ini": "пи эйч пи цэг ай эн ай",
    "IP": "ай пи", "JSON": "жэй сон", "ISSN": "ай эс эс эн",
    "ISBN-10": "ай эс би эн арав", "ISBN-13": "ай эс би эн арван гурав",
    "BookStack": "букстэк", "“Guest”": "гэст", '"Guest"': "гэст",
    "HTML-ийн head": "эйч ти эм элийн хэд", "HTML": "эйч ти эм эл",
    "HTML-ийн": "эйч ти эм элийн", "<head>": "хэд таг",
    "Syncthing": "синктинг", "Syncthing-ийн": "синктингийн",
    # Only expand variables inside a complete mathematical expression.
    "e тооны x зэрэг": "е тооны икс зэрэг",
    "Аравтын x зэрэг": "аравтын икс зэрэг",
    "X тооны y зэрэг": "икс тооны игрек зэрэг",
    "2-ын квадрат язгуур": "хоёрын квадрат язгуур",
    "Metacity": "метасити", "Metacity-гаар": "метаситигаар",
    "Nautilus-ийн": "наутилусын",
    "'{'": "нээх угалзан хаалт", "'}'": "хаах угалзан хаалт",
    "SSL": "эс эс эл", "SQL": "эс кью эл", "SQL-ийн": "эс кью элийн",
    "MySQL": "май эс кью эл", "InnoDB": "инно ди би",
    "SSL-ийн": "эс эс элийн", "MySQL-ийн": "май эс кью элийн",
    "InnoDB-ийн": "инно ди бигийн",
    "CSV": "си эс ви",
    "DXF": "ди экс эф", "SVG": "эс ви жи", "BIM": "би ай эм",
    "ASMT": "эй эс эм ти",
    "2D": "хоёр хэмжээст", "3D": "гурван хэмжээст",
    # Channel indices are labels. Read them as cardinals even before a noun.
    "UV": "юү ви", "UV-г": "юү вийг",
    "UV1": "юү ви нэг", "UV1-ийг": "юү ви нэгийг",
    "UV2": "юү ви хоёр", "UV2-г": "юү ви хоёрыг",
    "УБ": "Улаанбаатар",
    "НҮБ": "Нэгдсэн Үндэстний Байгууллага",
    "МУИС": "Монгол Улсын Их Сургууль",
    # Match whole inflected tokens before case folding. The spoken ending
    # belongs to the full name and may differ from the written suffix.
    "УБ-аас": "Улаанбаатараас",
    "УБ-д": "Улаанбаатарт",
    "УБ-т": "Улаанбаатарт",
    "УБ-ын": "Улаанбаатарын",
    "НҮБ-ын": "Нэгдсэн Үндэстний Байгууллагын",
    "НҮБ-аас": "Нэгдсэн Үндэстний Байгууллагаас",
    "МУИС-ийн": "Монгол Улсын Их Сургуулийн",
    "МУИС-д": "Монгол Улсын Их Сургуульд",
    "МУИС-т": "Монгол Улсын Их Сургуульд",
    "МУИС-аас": "Монгол Улсын Их Сургуулиас",
}
# An encoding number is an identifier even when it precedes a noun.
for _bits, _label in (("8", "найм"), ("16", "арван зургаа"), ("32", "гучин хоёр")):
    _NAMES["UTF-" + _bits] = "юү ти эф " + _label
    if _bits != "8":
        for _order, _spoken in (("LE", "эл ий"), ("BE", "би ий")):
            _NAMES["UTF-" + _bits + _order] = "юү ти эф " + _label + " " + _spoken

_UNIT = {
    "%": "хувь",
    "%-д": "хувьд", "%-иар": "хувиар", "%-ийн": "хувийн", "%-аас": "хувиас",
    # Match byte units case-sensitively to avoid confusing bytes with bits.
    "КБ": "килобайт", "KB": "килобайт",
    "KiB": "кибибайт",
    "МБ": "мегабайт", "MB": "мегабайт",
    "ГБ": "гигабайт", "GB": "гигабайт",
    "px": "пиксел", "pt": "пункт", "dpi": "ди пи ай",
    "mm": "миллиметр", "cm": "сантиметр", "°": "градус",
    "fps": "кадр",
    "Pa": "паскаль", "kPa": "килопаскаль", "MPa": "мегапаскаль", "GPa": "гигапаскаль",
}
# Accept explicit bytes per second, never bit rates or an arbitrary divisor.
_BYTE_UNITS = ("KB", "KiB", "MB", "GB", "КБ", "МБ", "ГБ")
_BYTE_RATES = {unit + "/s": _UNIT[unit] for unit in _BYTE_UNITS}
_UNIT.update(_BYTE_RATES)
_UNIT.update({unit + "-аас": _UNIT[unit] + "аас" for unit in _BYTE_UNITS})
_NAMES.update({unit + "-аар": _UNIT[unit] + "аар" for unit in _BYTE_UNITS})
# Preserve unit spelling in the displayed text. Expand only after a quantity.
for _symbols, _name, _endings in (
    (("км", "km"), "километр", {"-т": "т", "-ийн": "ийн", "-ээс": "ээс", "-ээр": "ээр"}),
    (("кг", "kg"), "килограмм", {"-д": "д", "-ын": "ын", "-аас": "аас", "-аар": "аар"}),
):
    for _symbol in _symbols:
        _UNIT[_symbol] = _name
        _UNIT.update({_symbol + suffix: _name + ending for suffix, ending in _endings.items()})
_UNIT_PATTERN = "|".join(map(re.escape, sorted(_UNIT, key=len, reverse=True)))
_NAMES.update({f"[{key}]": _UNIT[key] for key in ("mm", "cm", "Pa", "kPa", "MPa", "GPa")})
_MODIFIERS = {
    "ctrl": "контрол", "control": "контрол", "shift": "шифт", "alt": "альт", "win": "вин",
    "cmd": "команд", "command": "команд", "opt": "опшн", "option": "опшн", "fn": "эф эн",
}
_LETTERS = dict(zip(
    "abcdefghijklmnopqrstuvwxyz",
    "эй би си ди ий эф жи эйч ай жэй кэй эл эм эн оу пи кью ар эс ти юү ви даблью экс уай зэд".split(),
))
_FILE_FILTER = re.compile(r"(?<!\S)\*\.([a-zA-Z]{1,8})(?=[.,!?]?(?:\s|$))")
_KEYS = {
    **{str(i): name for i, name in enumerate(_FINAL)},
    **_LETTERS, "pause": "пауз", "tab": "таб", "enter": "энтер",
    "esc": "эскейп", "escape": "эскейп", "space": "зай",
    "del": "дилит", "delete": "дилит",
    "ins": "инсерт", "insert": "инсерт", "bksp": "бэкспэйс", "backspace": "бэкспэйс",
    "home": "хоум", "end": "энд", "pgup": "пэйж ап", "pgdn": "пэйж даун",
    ",": "таслал", ".": "цэг", "+": "плюс", "-": "хасах тэмдэг", "=": "тэнцүүгийн тэмдэг",
    "/": "ташуу зураас", "\\": "урвуу ташуу зураас", "`": "урвуу хашилт",
    "[": "нээх дөрвөлжин хаалт", "]": "хаах дөрвөлжин хаалт",
}
_FUNCTION_KEY = r"f(?:[1-9]|1[0-9]|2[0-4])"
_SHORTCUT = re.compile(
    r"(?<!\S)(?P<paren>\()?(?ai:(?P<modifiers>(?:(?:" + "|".join(_MODIFIERS) + r")"
    r"[ \t\u00a0]*\+[ \t\u00a0]*){1,4})?(?P<key>(?(modifiers)(?:"
    + "|".join(map(re.escape, _KEYS)) + "|" + _FUNCTION_KEY
    # Delete may be a menu action. Require a parenthesized label or key context.
    + r")|(?:esc|enter|del|backspace|delete(?=\)|[ \t\u00a0]+(?u:(?:товч\w*|дар(?:на|ах|ж|аад)?)\b))|"
    + _FUNCTION_KEY + r"))))"
    r"(?(paren)\))(?=[.,!?]?(?:\s|$))"
)


def _speak_shortcut(match):
    # Split only the modifier prefix. The final key may itself be a plus.
    key = match["key"].lower()
    modifiers = [part.strip() for part in (match["modifiers"] or "").lower().split("+")[:-1]]
    # Detect duplicate modifiers even when aliases use different spellings.
    names = [_MODIFIERS[mod] for mod in modifiers]
    if len(set(names)) != len(names):
        raise ValueError("Repeated modifier")
    # Key labels use the cardinal form even when followed by a noun.
    label = ("эф " + _words(int(key[1:])) if re.fullmatch(_FUNCTION_KEY, key)
             else _KEYS[key])
    return " нэмэх ".join([*names, label])


# Only expand plain tokens. Do not reinterpret ranges, IDs or codes as counts.
_NUMBER = re.compile(
    r"(?<!\S)(?:(?P<clock>(?:[01]?[0-9]|2[0-3]):[0-5][0-9])"
    r"(?:[ \t\u00a0]+(?P<clock_unit>(?i:цаг(?:т|ийн|аас|тай)?))"
    r"|-(?P<clock_suffix>(?i:д|т|аас|ээс|оос|өөс))(?!\s+(?i:цаг(?:т|ийн|аас|тай)?)\b))?"
    r"|(?P<year>[1-9][0-9]{3})[ \t\u00a0]+(?P<year_unit>(?i:он(?:д|ы|оос|оор)?))"
    r"|(?P<pixels>[1-9][0-9]{3})[ \t\u00a0]*px"
    r"|(?P<hertz>0|[1-9][0-9]{0,5})[ \t\u00a0]*Hz"
    r"|(?P<number>0|[1-9][0-9]{0,2})(?:\.(?P<decimal>[0-9]{1,2}))?"
    rf"(?:[ \t\u00a0]*(?P<unit>{_UNIT_PATTERN}))?)(?=[.,!?]?(?:\s|$))"
)


def _words(n, count=False):
    if n >= 1000:
        thousands, remainder = divmod(n, 1000)
        prefix = _words(thousands, True) + " " if thousands > 1 else ""
        if remainder:
            return prefix + "мянга " + _words(remainder, count)
        return prefix + ("мянган" if count else "мянга")
    if n < 10:
        return (_COUNT if count else _FINAL)[n]
    if n < 100:
        q, r = divmod(n, 10)
        tens = (_LINK if r or count else _TENS)[q]
        return tens + (" " + _words(r, count) if r else "")
    q, r = divmod(n, 100)
    prefix = (_COUNT[q] + " " if q > 1 else "") + ("зуун" if r or count else "зуу")
    return prefix + (" " + _words(r, count) if r else "")


def _expand(m):
    if m["year"]:
        return _words(int(m["year"]), True) + " " + m["year_unit"].lower()
    if m["pixels"]:
        return _words(int(m["pixels"]), True) + " " + _UNIT["px"]
    if m["hertz"]:
        return _words(int(m["hertz"]), True) + " герц"
    if m["clock"]:
        h, minute = map(int, m["clock"].split(":"))
        unit = (m["clock_unit"] or "цаг").lower()
        if m["clock_suffix"]:
            # Attach the case ending to the spoken time unit.
            unit = "цагт" if m["clock_suffix"].lower() in {"д", "т"} else "цагаас"
        hour = _words(h, True)
        if not minute:
            return hour + " " + unit
        minute_unit = {"цаг": "минут", "цагт": "минутад", "цагийн": "минутын",
                       "цагаас": "минутаас", "цагтай": "минуттай"}[unit]
        return hour + " цаг " + _words(minute, True) + " " + minute_unit
    # Use attributive forms before a following noun, but not at sentence end.
    count = bool(m["unit"] or re.match(r"\s+[А-Яа-яӨөҮүЁё]", m.string[m.end():]))
    if m["decimal"] is None:
        result = _words(int(m["number"]), count)
    else:
        # Accept hundredths only on explicit lengths or frame rates, not on numbers
        # that could instead be identifiers, dates or version strings.
        hundredths = len(m["decimal"]) == 2
        if hundredths and m["unit"] not in {"mm", "cm", "fps"}:
            raise ValueError("Expected a length or frame rate")
        fraction = "зууны" if hundredths else "аравны"
        result = (_words(int(m["number"]), True) + " бүхэл " + fraction + " "
                  + _words(int(m["decimal"]), count))
    if m["unit"] == "fps" or m["unit"] in _BYTE_RATES:
        result = "секундэд " + result
    return result + (" " + _UNIT[m["unit"]] if m["unit"] else "")


def prepare_speech(text):
    # Only a labeled diagnostic, never a formula or arbitrary identifier.
    if re.match(r"^SUMIF:[ \u00a0]+[А-Яа-яЁёӨөҮү]", text):
        text = text.replace("SUMIF:", "сам иф:", 1)
        text = re.sub(r"\bмуж[ \u00a0]+\(sum_range\)(?=[ \u00a0]+[А-Яа-яЁёӨөҮү]|[.!?]?$)",
                      "муж, сам доогуур зураас рэнж", text)
    # A literal break between complete sentences already has a spoken
    # pause. Do not strip arbitrary tags or join separate word fragments.
    text = re.sub(r"(?<=[.!?])[ \u00a0]+<br>[ \u00a0]+(?=[А-Яа-яЁёӨөҮү])", " ", text)
    # Match raw key names before NFC can turn the Kelvin sign into K.
    text = _SHORTCUT.sub(_speak_shortcut, text)
    text = re.sub(r"(?<!\S)SHIFT(?=\s+(?:товч\w*|болон)\b)", "шифт", text)
    # Do not reinterpret arbitrary one-letter identifiers as axes.
    def axes(match):
        return " ба ".join(_LETTERS[c.lower()] for c in match[0].split(" ба "))

    text = re.sub(r"(?<!\S)[XYZ](?: ба [XYZ])?(?=[ \t\u00a0]+тэнхлэг(?:ийн|ийг|т|ээр|ээс)?\b)",
                  axes, text)
    text = _FILE_FILTER.sub(
        lambda m: "од цэг " + " ".join(_LETTERS[c] for c in m[1].lower()), text)
    # Single letters can also be IDs. Only read labeled components and
    # direction names, before NFC maps the Kelvin sign to a Latin K.
    text = re.sub(r"(?<!\S)(I,J,K|I,K|I)(?=[ \t\u00a0]+\([А-Яа-яЁёӨөҮү])",
                  lambda m: ", ".join(_LETTERS[c.lower()] for c in m[1].split(",")), text)
    text = re.sub(r"(?<!\S)(u/v|u|v)(?=[ \t\u00a0]+чиглэл(?:үүд)?(?=[.,!?]?(?:\s|$)))",
                  lambda m: " ташуу зураас ".join(_LETTERS[c] for c in m[1].split("/")), text)
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r"(?<!\S)OK(?=[ \t\u00a0]+дар(?:на|ах|ж|аад)?\b)", "оу кэй", text)
    text = re.sub(r"(?<!\S)X(?=[ \t\u00a0]+(?:системд|цонхны|серверийн|дэлгэц)\b)", "экс", text)
    text = re.sub(r"(?<!\S)root(?=[ \t\u00a0]+хэрэглэгчийн\b)", "рүүт", text)
    # Read the literal itself. A null value need not be an empty string.
    literals = {"true": "трүү", "false": "фолс", "null": "налл"}
    text = re.sub(r"(?<!\S)(true|false|null)(?=[ \u00a0]+байх[ \u00a0]+ёстой\b)",
                  lambda m: literals[m[1]], text)
    asides = {"GROUP BY": "групп бай", "ZIP": "зип", "TAR.GZ": "тар цэг жи зэд",
              ".penpot": "цэг пенпот", ".svg + .json": "цэг эс ви жи нэмэх цэг жэй сон",
              "KiB/s": "секундэд кибибайт",
              "RSS": "ар эс эс", "nice утга": "найс утга", "ISIN": "ай эс ай эн"}
    for base in (2, 8, 10, 16):
        asides[f"суурь {base}"] = "суурь " + _words(base)
    for label, spoken in asides.items():
        text = re.sub(r"(?<!\S)\(" + re.escape(label) + r"\)(?=[.,!?]?(?:\s|$))",
                      f"({spoken})", text)
    # Keep spoken words in simple UI asides. Leave codes and unmatched
    # parentheses untouched so unsupported strings still fail validation.
    text = re.sub(r"(?<=\S)[ \t\u00a0]+\(((?:[23]D )?[А-Яа-яЁёӨөҮү]+(?: [А-Яа-яЁёӨөҮү]+)*)\)"
                  r"(?=[.,!?]?(?:\s|$))", r", \1", text)
    # Only unwrap complete lists of known formats. Keep the conjunction.
    text = _FORMAT_LIST.sub(r", \1", text)
    for short, long in _NAMES.items():
        text = re.sub(r"(?<!\S)" + re.escape(short) + r"(?=(?:[.,!?]|\.\.\.|…)?(?:\s|$))", long, text)
    # Spaces between groups of digits can represent thousands or an identifier.
    if re.search(r"\d\s+\d", text):
        raise ValueError("Spell out grouped digits")
    # Read only a resolved task identifier. Never turn a placeholder or
    # a zero-prefixed code into an ordinary quantity.
    text = re.sub(r"(?<!\S)№[ \t\u00a0]*([1-9][0-9]{0,5})"
                  r"(?=[ \t\u00a0]+даалгав(?:ар|рыг|рын|арт|раас|раар)\b)",
                  lambda m: _words(int(m[1])) + " дугаартай", text)
    return normalize(_NUMBER.sub(_expand, text))


def check_render(samples, hop=256):
    """Screen previews for local clipping and persistent frame repetition."""
    x = np.asarray(samples, dtype=np.float64)
    if x.ndim != 1 or not 0 < hop <= x.size // 8:
        raise ValueError("Expected mono samples and a valid frame hop")
    check(x)
    # Whole-file peak counts can miss a short, contiguous overload.
    peaks = np.flatnonzero(np.abs(x) >= .999)
    if np.any(peaks[7:] - peaks[:-7] == 7):
        raise ValueError("Locally clipped audio")
    x = x - x.mean()
    a, b = x[hop:], x[:-hop]
    energy = np.sum(a*a) + np.sum(b*b)
    similarity = 2 * np.sum(a*b) / energy
    # A single loud transient can dominate the whole-file comparison.
    # Compare adjacent active frames with equal votes, excluding silent pairs.
    frames = x[:x.size // hop * hop].reshape(-1, hop)
    frames = frames - frames.mean(axis=1, keepdims=True)
    power = np.mean(frames ** 2, axis=1)
    active = (power[1:] > .002 ** 2) & (power[:-1] > .002 ** 2)
    cross = np.mean(frames[1:] * frames[:-1], axis=1)
    repeated = 2 * cross >= .98 * (power[1:] + power[:-1])
    persistent = active.sum() >= max(8, active.size / 2) and repeated[active].mean() >= .75
    if similarity >= .98 or persistent:
        raise ValueError("Repeated waveform across frames; check speech by ear")
    return float(similarity)


def match_preview_levels(first, second):
    """Return two attenuated-only PCM16 copies for a listening comparison.

    Inputs are unmodified mono PCM16 at RATE for the same phrase. Compare
    DC-free whole-clip RMS, not perceptual loudness. Retain the original
    signals for measurement because pauses and noise affect this estimate.
    """
    pair = [np.asarray(x) for x in (first, second)]
    for pcm in pair:
        if pcm.dtype != np.dtype("<i2") or pcm.ndim != 1:
            raise ValueError("Expected mono PCM16")
        check_render(pcm / 32768.)
    levels = [pcm.std() for pcm in pair]
    target = min(levels)
    copies = []
    for pcm, level in zip(pair, levels):
        # Validate before and after rounding. Never boost the quieter file
        # or let attenuation hide an overload in the original.
        copy = np.rint(pcm * (target / level)).astype("<i2")
        check_render(copy / 32768.)
        copies.append(copy)
    return tuple(copies)


def shared_periodicity(previews, hop=256):
    """Measure phase-aligned repetition across distinct, untrimmed prompts.

    Average the normalized cross-power over different recordings only.
    Independent signals should score near zero, including negative estimates.
    This diagnostic cannot assess intelligibility or identify the cause.
    """
    if type(hop) is not int or not 2 <= hop <= RATE // 8:
        raise ValueError("Invalid frame hop")
    total = np.zeros(hop)
    cross = 0.
    count = 0
    seen = set()
    for samples in previews:
        x = np.asarray(samples, dtype=np.float64)
        if x.ndim != 1 or x.size < 8 * hop:
            raise ValueError("Expected mono audio with at least eight frames")
        check(x)
        # Duplicate previews would spuriously raise the cross-power.
        fingerprint = sha256(x.tobytes()).digest()
        if fingerprint in seen:
            raise ValueError("Duplicate preview")
        seen.add(fingerprint)
        frames = x[:x.size // hop * hop].reshape(-1, hop)
        scale = frames.std()
        if scale < .002:
            raise ValueError("Silent complete frames")
        profile = (frames.mean(axis=0) - frames.mean()) / scale
        cross += np.dot(total, profile)
        total += profile
        count += 1
    if count < 3:
        raise ValueError("Use at least three distinct previews")
    return float(2 * cross / (hop * count * (count - 1)))


def compare_prompt_repeats(pairs):
    """Compare two distinct equal-length prompts over independent render pairs.

    Each item contains (A, B) mono float arrays at RATE, one fresh draw
    per prompt. Compare both assignments across draws without using clip
    length or absolute volume as a label. Scores share draws, so comparisons
    are dependent. A repeatable buzz can match too. Report periodicity
    alongside the counts and listen before judging pronunciation.
    """
    from itertools import combinations

    seen = set()

    def spectrum(samples):
        x = np.asarray(samples, dtype=np.float64)
        check_render(x)
        if np.max(np.abs(x)) > 1:
            raise ValueError("Expected normalized PCM")
        digest = sha256(x.tobytes()).digest()
        if digest in seen:
            raise ValueError("Duplicate audio in independent draws")
        seen.add(digest)
        # Pool power into 32 bands up to 5512.5 Hz and eight time bins.
        # Discard DC and phase. The square roots have unit vector norm.
        frames = np.lib.stride_tricks.sliding_window_view(x - x.mean(), 512)[::256]
        power = np.abs(np.fft.rfft(frames * np.hanning(512))[:, 1:129]) ** 2
        bands = power.reshape(len(frames), 32, 4).sum(axis=2)
        bins = np.array([part.mean(axis=0) for part in np.array_split(bands, 8)])
        if bins.sum() <= 0:
            raise ValueError("No energy in comparison bands")
        return np.sqrt(bins / bins.sum()).ravel()

    differences = [spectrum(a) - spectrum(b) for a, b in pairs]
    if len(differences) < 2:
        raise ValueError("Need at least two independent pairs")
    matched = swapped = tied = 0
    for first, second in combinations(differences, 2):
        # Sum of same-prompt cosines minus the swapped assignment.
        margin = np.dot(first, second)
        if margin > 1e-8:
            matched += 1
        elif margin < -1e-8:
            swapped += 1
        else:
            tied += 1
    return {"matched": matched, "swapped": swapped, "tied": tied}


def preview_periodic_residual(calibration, held_out):
    """A/B diagnostic for a phase-locked buzz. Never used by render().

    Pass disjoint phrases synthesized at the same gain, untrimmed. Estimate
    the repeating component only from calibration. The returned copies can
    still contain noise or lose speech. Listen alongside the originals.
    """
    hop = 256
    seen = set()

    def collect(group):
        signals = []
        for samples in group:
            x = np.asarray(samples, dtype=np.float64)
            check_render(x, hop)
            if x.size % hop or np.max(np.abs(x)) > 1:
                raise ValueError("Expected complete frames of normalized PCM")
            digest = sha256(x.tobytes()).digest()
            if digest in seen:
                raise ValueError("Duplicate or overlapping preview")
            seen.add(digest)
            signals.append(x)
        return signals

    refs = collect(calibration)
    targets = collect(held_out)
    if shared_periodicity(refs, hop) <= 0:
        raise ValueError("No common calibration component")
    before = shared_periodicity(targets, hop)
    profiles = [x.reshape(-1, hop).mean(axis=0) for x in refs]
    pattern = np.mean(profiles, axis=0)
    pattern -= pattern.mean()
    level = pattern.std()
    if level < 1 / 32768:
        raise ValueError("Component below PCM resolution")

    residuals = []
    for x in targets:
        frames = x.reshape(-1, hop)
        # Unconditional subtraction adds a tone in pauses. Fade the
        # correction from half to 2.5 times the estimated noise level.
        gain = np.clip((frames.std(axis=1) / level - .5) / 2, 0, 1)
        centers = np.arange(len(frames)) * hop + hop // 2
        weight = np.interp(np.arange(x.size), np.r_[0, centers, x.size - 1],
                           np.r_[0., gain, 0.])
        weight[x == 0] = 0
        y = x - (weight.reshape(-1, hop) * pattern).ravel()
        if np.max(np.abs(y)) > 1:
            raise ValueError("Insufficient headroom for residual")
        check_render(y, hop)
        residuals.append(y)
    return before, shared_periodicity(residuals, hop), residuals


class _PreviewPace:
    """Adjust only the duration input, including for older standalone runtimes."""

    def __init__(self, engine, length_scale):
        if type(length_scale) not in (int, float) or not .5 <= length_scale <= 2:
            raise ValueError("Expected a preview length scale between 0.5 and 2")
        self.engine = engine
        self.length_scale = length_scale

    def run(self, outputs, inputs):
        # Piper passes noise, duration and duration noise in a single tensor.
        scales = inputs["scales"].copy()
        scales[1] = self.length_scale
        return self.engine.run(outputs, {**inputs, "scales": scales})


def render(engine, text, output, *, length_scale=1.0, unverified_symbols=()):
    """Keep a failed preview from overwriting a good file."""
    spoken = prepare_speech(text)
    if not set(spoken).isdisjoint(unverified_symbols):
        raise ValueError("Unverified embedding in spoken text")
    preview = _PreviewPace(engine, length_scale)
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "preview.wav"
        result = synth(preview, spoken, wav)
        with wave.open(str(wav), "rb") as src:
            if (src.getnchannels(), src.getsampwidth(), src.getframerate()) != (1, 2, RATE):
                raise ValueError("Unexpected audio format")
            pcm = np.frombuffer(src.readframes(src.getnframes()), "<i2").astype(np.int32)
        signal = pcm / 32768.
        result["frame_similarity"] = check_render(signal)
        # Screen the original first so centering cannot hide clipping.
        # A constant integer shift preserves all adjacent PCM differences.
        offset = round(float(pcm.mean()))
        if offset:
            pcm -= offset
            if pcm.min() < -32768 or pcm.max() > 32767:
                raise ValueError("Insufficient headroom for DC removal")
            check_render(pcm / 32768.)
            with wave.open(str(wav), "wb") as dst:
                dst.setparams((1, 2, RATE, 0, "NONE", ""))
                dst.writeframes(pcm.astype("<i2").tobytes())
        result["dc_removed_pcm16"] = offset
        # Include spaces and punctuation after expansion. This is a pace
        # diagnostic, not evidence that the words were actually spoken.
        result["chars_per_second"] = len(spoken) * RATE / signal.size
        result["length_scale"] = length_scale
        with Path(output).open("xb") as dst:
            dst.write(wav.read_bytes())
        return result


def calibrate_slowdown(engine, prompts, target_cps):
    """Estimate a reusable preview length_scale for this voice on the CPU.

    Supply short, distinct calibration phrases separate from the test set.
    The reference counts expanded characters including punctuation and spaces
    per second of audio. This measures pace only, not intelligibility.
    """
    if (type(target_cps) not in (int, float) or not 0 < target_cps < float("inf")
            or isinstance(prompts, str)):
        raise ValueError("Expected a positive target rate and a sequence of prompts")
    phrases = [prepare_speech(text) for text in prompts]
    if len(phrases) < 3 or len(set(phrases)) != len(phrases):
        raise ValueError("Use at least three distinct calibration phrases")
    characters = sum(map(len, phrases))

    def duration(scale):
        with tempfile.TemporaryDirectory() as tmp:
            return sum(render(engine, text, Path(tmp) / f"{i}.wav",
                              length_scale=scale)["seconds"]
                       for i, text in enumerate(phrases))

    normal = duration(1.0)
    if characters / normal <= target_cps:
        return 1.0
    slow = duration(2.0)
    if slow <= normal or characters / slow > target_cps:
        raise ValueError("Target pace outside the measured slowdown range")
    # Interpolate in seconds. Frame rounding makes a direct speed ratio biased.
    fraction = (characters / target_cps - normal) / (slow - normal)
    return max(1.0, min(2.0, 1.0 + fraction))


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model")
    parser.add_argument("text")
    parser.add_argument("output")
    parser.add_argument("--length-scale", type=float, default=1.0,
                        help="Duration multiplier for preview (0.5 to 2, higher is slower)")
    args = parser.parse_args()
    print(json.dumps(render(session(args.model), args.text, args.output,
                            length_scale=args.length_scale)))
