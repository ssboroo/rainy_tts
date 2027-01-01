"""RAINY Mini. Shared front end and offline ONNX CPU inference."""
import json
import sys
import time
import unicodedata
import wave
from pathlib import Path
import numpy as np

RATE = 22050
# ONNX input order: noise_scale, length_scale, noise_w.
SCALES = (.5, 1., .4)
ALPHABET = "_^$ абвгдеёжзийклмноөпрстуүфхцчшщъыьэюя.,?!-"
MAP = {ch: [i] for i, ch in enumerate(ALPHABET)}

def normalize(text):
    text = unicodedata.normalize("NFC", text.lower())
    text = text.translate(str.maketrans({"—":"-", "–":"-", "…":".", "“":"", "”":"", '"':"", ":":",", ";":","}))
    text = " ".join(text.split())
    if not any(c in ALPHABET[4:-5] for c in text) or set(text)-set(ALPHABET[3:]):
        raise ValueError("Use Mongolian Cyrillic and spell out numbers and abbreviations")
    return text

def ids(text):
    return [1, 0] + [v for c in normalize(text) for v in (MAP[c][0], 0)] + [2]

def as_piper(voice):
    """Wrap a loaded PiperVoice for synthesize() and synthesize_wav().

    Piper's default TEXT mode decomposes й and ё. The model uses one ID
    per NFC character. Keep the original session and configuration intact.
    """
    from dataclasses import replace
    from piper import PiperVoice
    from piper.config import PhonemeType

    config = voice.config
    if (config.phoneme_type != PhonemeType.TEXT or config.sample_rate != RATE
            or config.num_speakers != 1 or config.num_symbols < len(MAP)
            or config.phoneme_id_map != MAP
            or any(type(v[0]) is not int for v in config.phoneme_id_map.values())):
        raise ValueError("Incompatible Piper text configuration")

    class CyrillicVoice(PiperVoice):
        def phonemize(self, text):
            phrase = normalize(text)
            if len(phrase) > 200:
                raise ValueError("Split text into shorter sentences")
            return [list(phrase)]

    return CyrillicVoice(session=voice.session, config=replace(
        config, noise_scale=SCALES[0], length_scale=SCALES[1], noise_w_scale=SCALES[2]))

def pcm16(samples):
    return (np.clip(samples, -1, 1)*32767).astype("<i2").tobytes()

def save(path, samples):
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, RATE, 0, "NONE", ""))
        w.writeframes(pcm16(samples))

def check(x):
    if not RATE*.25 <= x.size <= RATE*25 or not np.isfinite(x).all():
        raise ValueError("invalid length or non-finite audio")
    if x.std() < .002 or (np.abs(x) >= .999).mean() > .01:
        raise ValueError("silent or clipped audio")

def synth(session, text, path):
    seq = ids(text)
    if len(seq)>403:
        raise ValueError("Split text into shorter sentences")
    start = time.perf_counter()
    x = session.run(None, {"input":np.array([seq],np.int64),
        "input_lengths":np.array([len(seq)],np.int64),
        "scales":np.array(SCALES,np.float32)})[0].flatten()
    elapsed = time.perf_counter()-start
    check(x)
    save(path,x)
    return {"seconds":x.size/RATE,"rtf":elapsed*RATE/x.size}

def session(path):
    import onnxruntime as ort
    return ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])

if __name__ == "__main__":
    model, text, wav = sys.argv[1:]
    print(json.dumps(synth(session(model),text,Path(wav))))
