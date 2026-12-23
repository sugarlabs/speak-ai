# Speak.activity
# This file is part of Speak.activity
#
# Copyright (C) 2026  NSA Raiyyan <f20241312@pilani.bits-pilani.ac.in>
#
#     Speak.activity is free software: you can redistribute it and/or modify
#     it under the terms of the GNU General Public License as published by
#     the Free Software Foundation, either version 3 of the License, or
#     (at your option) any later version.
#
#     Speak.activity is distributed in the hope that it will be useful,
#     but WITHOUT ANY WARRANTY; without even the implied warranty of
#     MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#     GNU General Public License for more details.
#
#     You should have received a copy of the GNU General Public License
#     along with Speak.activity.  If not, see <http://www.gnu.org/licenses/>.

"""
Alternative TTS backends: MMS-TTS (VITS) and Piper (ONNX).

Provides on-device synthesis for languages not covered by Kokoro.
Each backend lazy-loads models on first use with thread-safe caching.
"""

import logging
import threading

import numpy as np

logger = logging.getLogger('speak')

_EMPTY_WAVEFORM = np.array([], dtype=np.float32)

_model_manager = None
_model_manager_lock = threading.Lock()


def _verified_model_dir(name):
    """Verified local directory for `name`, or None to fetch from the hub.

    None is the *expected* answer today. MANIFEST.json ships with empty
    hashes on purpose — scripts/populate_manifest.py fills them from real
    downloads, because a hash nobody verified is worse than no hash — and
    ModelManager refuses to install anything it cannot verify. So until a
    maintainer populates the manifest this returns None and both backends
    fetch from HuggingFace exactly as they did before.

    Wiring it now rather than after the hashes exist is the point: it makes
    populating the manifest the only remaining step, instead of populating it
    *and* then rewriting both loaders under a deadline.
    """
    global _model_manager
    try:
        from model_manager import ModelManager
    except ImportError:
        return None

    try:
        with _model_manager_lock:
            if _model_manager is None:
                _model_manager = ModelManager()
        # Checked before calling get_dir so an unpinned language (most Piper
        # voices) is a quiet fallback rather than a logged error.
        if name not in _model_manager.manifest:
            return None
        return _model_manager.get_dir(name)
    except Exception:
        logger.debug("ModelManager could not provide %s; using the hub",
                     name, exc_info=True)
        return None


class FallbackTTSBackend:
    """Base class for alternative TTS synthesizers."""

    def synthesize(self, text):
        """Return (float32_waveform, sample_rate) for the given text."""
        raise NotImplementedError

    @property
    def sample_rate(self):
        raise NotImplementedError

    @property
    def language_name(self):
        raise NotImplementedError

    def __repr__(self):
        return f"<{self.__class__.__name__} lang={getattr(self, 'lang_code', '?')}>"


class MMSTTSBackend(FallbackTTSBackend):
    """Meta MMS-TTS backend using VITS architecture.

    Covers low-resource languages with ~30 MB per language model at 16 kHz.
    """

    SUPPORTED_LANGUAGES = {
        # Cusco Quechua. facebook/mms-tts-que does not exist; MMS uses the
        # ISO 639-3 code quz for the Quechua checkpoint that actually ships.
        'qu': {'model': 'facebook/mms-tts-quz', 'name': 'Quechua', 'sr': 16000},
        'gn': {'model': 'facebook/mms-tts-grn', 'name': 'Guarani', 'sr': 16000},
        'ay': {'model': 'facebook/mms-tts-ayr', 'name': 'Aymara', 'sr': 16000},
        'sw': {'model': 'facebook/mms-tts-swh', 'name': 'Swahili', 'sr': 16000},
        'rw': {'model': 'facebook/mms-tts-kin', 'name': 'Kinyarwanda', 'sr': 16000},
        'ar': {'model': 'facebook/mms-tts-arb', 'name': 'Arabic', 'sr': 16000},
        # Urdu in Urdu (Perso-Arabic) script. facebook/mms-tts-urd is not a
        # checkpoint; MMS splits Urdu by script and this is the one that reads
        # the script Urdu speakers actually type.
        'ur': {'model': 'facebook/mms-tts-urd-script_arabic', 'name': 'Urdu', 'sr': 16000},
    }

    def __init__(self, lang_code):
        if lang_code not in self.SUPPORTED_LANGUAGES:
            raise ValueError(f"MMS does not support '{lang_code}'.")
        self.lang_code = lang_code
        self.config = self.SUPPORTED_LANGUAGES[lang_code]
        self._model = None
        self._tokenizer = None
        self._lock = threading.Lock()

    def _ensure_loaded(self):
        if self._model is not None:
            return
        with self._lock:
            if self._model is not None:
                return
            try:
                from transformers import AutoTokenizer, VitsModel
            except ImportError as e:
                raise ImportError(f"MMS requires 'transformers': {e}") from e
            name = self.config['model']
            # A verified local copy when the manifest is populated, the hub
            # otherwise. from_pretrained takes either a repo id or a directory
            # containing config.json + vocab.json + the tokenizer files, which
            # is exactly what get_dir assembles.
            local = _verified_model_dir(f'mms_{self.lang_code}')
            source = str(local) if local is not None else name
            logger.debug("Loading MMS model: %s (from %s)", name,
                         "verified local copy" if local else "hub")
            self._tokenizer = AutoTokenizer.from_pretrained(source)
            self._model = VitsModel.from_pretrained(source)
            self._model.eval()

    def synthesize(self, text):
        if not text or not text.strip():
            return _EMPTY_WAVEFORM, self.config['sr']
        self._ensure_loaded()
        import torch
        inputs = self._tokenizer(text, return_tensors="pt")
        with torch.no_grad():
            output = self._model(**inputs)
        waveform = output.waveform.squeeze().cpu().numpy().astype(np.float32)
        return waveform, self.config['sr']

    @property
    def sample_rate(self):
        return self.config['sr']

    @property
    def language_name(self):
        return self.config['name']


class PiperBackend(FallbackTTSBackend):
    """Piper TTS backend using ONNX-optimized VITS models.

    Covers Tier 1/2 languages with ~60 MB per medium-quality voice at 22.05 kHz.
    """

    SUPPORTED_LANGUAGES = {
        'ar': {'model': 'ar_JO-kareem-medium', 'name': 'Arabic', 'sr': 22050},
        'es': {'model': 'es_ES-davefx-medium', 'name': 'Spanish', 'sr': 22050},
        'fr': {'model': 'fr_FR-siwis-medium', 'name': 'French', 'sr': 22050},
        'pt': {'model': 'pt_BR-faber-medium', 'name': 'Portuguese (BR)', 'sr': 22050},
        'hi': {'model': 'hi_IN-priyamvada-medium', 'name': 'Hindi', 'sr': 22050},
        'sw': {'model': 'sw_CD-lanfrica-medium', 'name': 'Swahili', 'sr': 22050},
        'zh': {'model': 'zh_CN-huayan-medium', 'name': 'Chinese (Mandarin)', 'sr': 22050},
    }

    def __init__(self, lang_code):
        if lang_code not in self.SUPPORTED_LANGUAGES:
            raise ValueError(f"Piper does not support '{lang_code}'.")
        self.lang_code = lang_code
        self.config = self.SUPPORTED_LANGUAGES[lang_code]
        self._engine = None
        self._lock = threading.Lock()

    def _ensure_loaded(self):
        if self._engine is not None:
            return
        with self._lock:
            if self._engine is not None:
                return
            try:
                from piper import PiperVoice
            except ImportError as e:
                raise ImportError(f"Piper requires 'piper-tts': {e}") from e

            model_name = self.config['model']

            # PiperVoice.load needs the .onnx and the .onnx.json beside it,
            # so both are pinned in the manifest and both come from get_dir.
            local = _verified_model_dir(f'piper_{self.lang_code}')
            if local is not None:
                logger.debug("Loading Piper model: %s (verified local copy)",
                             model_name)
                onnx = str(local / f"{model_name}.onnx")
                cfg = str(local / f"{model_name}.onnx.json")
            else:
                try:
                    from huggingface_hub import hf_hub_download
                except ImportError as e:
                    raise ImportError(
                        "Piper requires 'huggingface_hub': "
                        "pip install huggingface_hub"
                    ) from e
                logger.debug("Loading Piper model: %s (hub)", model_name)
                parts = model_name.replace('-', '_').split('_')
                base = (f"{parts[0]}/{parts[0]}_{parts[1]}/"
                        f"{parts[2]}/{parts[3]}/{model_name}")
                onnx = hf_hub_download("rhasspy/piper-voices", f"{base}.onnx")
                cfg = hf_hub_download("rhasspy/piper-voices", f"{base}.onnx.json")

            self._engine = PiperVoice.load(onnx, config_path=cfg)

    def synthesize(self, text):
        if not text or not text.strip():
            return _EMPTY_WAVEFORM, self.config['sr']
        self._ensure_loaded()
        # piper-tts 1.5.x returns an iterable of AudioChunk (one per sentence)
        # from synthesize(). The old synthesize_stream_raw() that streamed raw
        # int16 bytes was removed, so join the chunks' int16 bytes instead.
        raw = b"".join(chunk.audio_int16_bytes for chunk in self._engine.synthesize(text))
        waveform = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        return waveform, self.config['sr']

    @property
    def sample_rate(self):
        return self.config['sr']

    @property
    def language_name(self):
        return self.config['name']


LANGUAGE_BACKEND_PREFERENCE = {
    'en-us': ['primary'], 'en-gb': ['primary'],
    # Spanish leads with Piper on review data, not on preference. 21 native
    # speaker responses scored Kokoro's ef_dora at 2.2/5 for naturalness while
    # giving it 4.8 for phonemes and 5.0 for intelligibility, so the
    # pronunciation is right and the voice is what people object to: "robotic",
    # "no emotion", "hoarse". rubric.md's rule for a language under 3/5 is to
    # move it to the dedicated backend, and this is that move.
    #
    # The score does not correlate with sentence length (r=+0.13 against the
    # phoneme-length index Kokoro uses to pick its voice vector), which rules
    # out the chunking and points at the voice itself. Measured pitch dynamics
    # line up: ef_dora sits at f0_std 43.2 / range 123.0, Hindi's hf_alpha at
    # 48.8 / 147.2 scored 4.0, and es_ES-davefx reaches 52.4 / 153.9.
    #
    # Costs ~60 MB where Spanish used to be free inside Kokoro. If Piper is
    # not installed this falls through to 'primary' and behaves exactly as
    # before, so the trade is only paid where it can be honoured.
    'es': ['piper', 'primary'],
    'fr': ['primary', 'piper'],
    'hi': ['primary', 'piper'], 'it': ['primary'],
    'pt-br': ['primary', 'piper'], 'ja': ['primary'],
    'zh': ['primary', 'piper'],
    'ar': ['piper', 'primary', 'mms'],
    'sw': ['piper', 'primary', 'mms'],
    'rw': ['mms', 'primary'], 'gn': ['mms', 'primary'],
    'qu': ['mms', 'primary'], 'ay': ['mms', 'primary'],
    # A native speaker compared all 18 corpus lines in MMS, Kokoro hf_alpha
    # and Kokoro hm_omega: MMS was best on every line, hf_alpha had a clear
    # Hindi accent, and hm_omega was the weakest. See #156.
    'ur': ['mms', 'primary'],
}


def get_tts_backend(lang_code, preferred_engine=None):
    """Pick the best available backend for the given language.

    Returns None when 'primary' (Kokoro/espeak) should be used.
    """
    prefs = (
        [preferred_engine]
        if preferred_engine
        else LANGUAGE_BACKEND_PREFERENCE.get(lang_code, ['primary'])
    )
    for engine in prefs:
        if engine == 'primary':
            return None
        if engine == 'mms' and lang_code in MMSTTSBackend.SUPPORTED_LANGUAGES:
            try:
                import torch  # noqa: F401
                from transformers import AutoTokenizer, VitsModel  # noqa: F401
                return MMSTTSBackend(lang_code)
            except ImportError as e:
                logger.warning("MMS unavailable for %s: %s", lang_code, e)
                continue
        if engine == 'piper' and lang_code in PiperBackend.SUPPORTED_LANGUAGES:
            try:
                from piper import PiperVoice  # noqa: F401
                return PiperBackend(lang_code)
            except ImportError as e:
                logger.warning("Piper unavailable for %s: %s", lang_code, e)
                continue
    return None
