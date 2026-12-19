"""Native ctypes backend for eSpeak/eSpeak NG."""

from __future__ import annotations

import ctypes
import os
import threading
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path

from .._text import normalize_phoneme_output, split_best_effort_clauses
from ..discovery import data_parent_for_espeak
from ..errors import (
    CapabilityError,
    EspeakConflictError,
    EspeakUnavailableError,
    PhonemizationError,
    VoiceNotFoundError,
)
from ..types import Clause, RuntimeInfo, Voice

_SYSTEM_CDLL = ctypes.CDLL
# Windows DLLs may use a different C runtime, making foreign FILE pointers unsafe.
_TRACE_STREAM_SUPPORTED = os.name != "nt"

AUDIO_OUTPUT_SYNCHRONOUS = 2
CHARS_UTF8 = 1
PHONEMES_IPA = 0x02
PHONEMES_TIE = 0x80

# Phoneme trace mode flags for espeak_SetPhonemeTrace
PHONEME_EVENTS_FLAG = 0x100

# espeak_AUDIO_OUTPUT values
# AUDIO_OUTPUT_PLAYBACK = 0
# AUDIO_OUTPUT_RETRIEVAL = 1
# AUDIO_OUTPUT_SYNCHRONOUS = 2
# AUDIO_OUTPUT_SYNCH_PLAYBACK = 3

# Callback type: int (*callback)(const char *phoneme)
_PHONEME_CALLBACK = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p)


@contextmanager
def _discard_trace_output():
    """Provide a C ``FILE*`` sink so native trace never defaults to stdout."""
    stdio = _SYSTEM_CDLL(None)
    stdio.fopen.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    stdio.fopen.restype = ctypes.c_void_p
    stdio.fclose.argtypes = [ctypes.c_void_p]
    stdio.fclose.restype = ctypes.c_int
    stream = stdio.fopen(os.fsencode(os.devnull), b"w")
    if not stream:
        raise OSError("could not open native eSpeak trace sink")
    try:
        yield stream
    finally:
        stdio.fclose(stream)


CLAUSE_TYPE_SENTENCE = 0x00080000
CLAUSE_PUNCTUATION_MASK = 0x000FFFFF

_TERMINATORS: dict[int, str] = {
    0x80028: ".",  # CLAUSE_PERIOD
    0x82028: "?",  # CLAUSE_QUESTION
    0x8302D: "!",  # CLAUSE_EXCLAMATION
    0x41014: ",",  # CLAUSE_COMMA
    0x4001E: ":",  # CLAUSE_COLON
    0x4101E: ";",  # CLAUSE_SEMICOLON
}


def _decode_terminator(value: int) -> tuple[str | None, bool]:
    punctuation = value & CLAUSE_PUNCTUATION_MASK
    return _TERMINATORS.get(punctuation), bool(value & CLAUSE_TYPE_SENTENCE)


class _VoiceStruct(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char_p),
        ("languages", ctypes.c_char_p),
        ("identifier", ctypes.c_char_p),
        ("gender", ctypes.c_ubyte),
        ("age", ctypes.c_ubyte),
        ("variant", ctypes.c_ubyte),
        ("xx1", ctypes.c_ubyte),
        ("score", ctypes.c_int),
        ("spare", ctypes.c_void_p),
    ]


def _decode(value: bytes | None) -> str:
    return value.decode("utf-8", errors="replace") if value else ""


def _voice_language(value: bytes | None) -> str:
    if not value:
        return ""
    # eSpeak language records are priority-byte + language strings. For the
    # common one-language case, skipping the first priority byte is sufficient.
    payload = value[1:] if len(value) > 1 else b""
    return payload.split(b"\0", 1)[0].decode("utf-8", errors="replace")


def _path_identity(value: str | None) -> str | None:
    if value is None:
        return None
    path = Path(value)
    if path.is_absolute() or path.exists():
        try:
            return str(path.resolve())
        except OSError:
            pass
    return value


def _init_data_path(data: str | None) -> bytes | None:
    value = data_parent_for_espeak(data)
    return value.encode("utf-8") if value else None


class _NativeManager:
    """One process-wide native runtime; eSpeak itself uses global state."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.library: ctypes.CDLL | None = None
        self.library_path: str | None = None
        self.data_path: str | None = None
        self.version: str | None = None
        self.users = 0

    def acquire(self, library_path: str, data_path: str | None) -> ctypes.CDLL:
        with self.lock:
            requested_library = _path_identity(library_path)
            requested_data = _path_identity(data_path)
            if self.library is not None:
                if _path_identity(self.library_path) != requested_library:
                    raise EspeakConflictError(
                        "a different eSpeak shared library is already active in this process"
                    )
                if requested_data and _path_identity(self.data_path) not in {None, requested_data}:
                    raise EspeakConflictError(
                        "a different eSpeak data directory is already active in this process"
                    )
                self.users += 1
                return self.library

            try:
                loaded = ctypes.CDLL(library_path)
            except OSError as exc:
                raise EspeakUnavailableError(
                    f"could not load eSpeak library {library_path!r}: {exc}"
                ) from exc
            self._configure(loaded)
            result = loaded.espeak_Initialize(
                AUDIO_OUTPUT_SYNCHRONOUS,
                0,
                _init_data_path(data_path),
                0,
            )
            if result < 0:
                raise EspeakUnavailableError(f"eSpeak initialization failed with code {result}")

            self.library = loaded
            self.library_path = library_path
            self.data_path = data_path
            if hasattr(loaded, "espeak_Info"):
                reported = ctypes.c_char_p()
                version = loaded.espeak_Info(ctypes.byref(reported))
                self.version = _decode(version)
                if reported.value:
                    self.data_path = _decode(reported.value)
            self.users = 1
            return loaded

    @staticmethod
    def _configure(library: ctypes.CDLL) -> None:
        library.espeak_Initialize.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
        ]
        library.espeak_Initialize.restype = ctypes.c_int
        library.espeak_SetVoiceByName.argtypes = [ctypes.c_char_p]
        library.espeak_SetVoiceByName.restype = ctypes.c_int
        library.espeak_Terminate.argtypes = []
        library.espeak_Terminate.restype = ctypes.c_int
        library.espeak_TextToPhonemes.argtypes = [
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_int,
            ctypes.c_int,
        ]
        library.espeak_TextToPhonemes.restype = ctypes.c_char_p
        if hasattr(library, "espeak_TextToPhonemesWithTerminator"):
            func = library.espeak_TextToPhonemesWithTerminator
            func.argtypes = [
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.c_int,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_int),
            ]
            func.restype = ctypes.c_char_p
        if hasattr(library, "espeak_Info"):
            library.espeak_Info.argtypes = [ctypes.POINTER(ctypes.c_char_p)]
            library.espeak_Info.restype = ctypes.c_char_p
        if hasattr(library, "espeak_ListVoices"):
            library.espeak_ListVoices.argtypes = [ctypes.POINTER(_VoiceStruct)]
            library.espeak_ListVoices.restype = ctypes.POINTER(ctypes.POINTER(_VoiceStruct))
        if hasattr(library, "espeak_SetVoiceByProperties"):
            library.espeak_SetVoiceByProperties.argtypes = [ctypes.POINTER(_VoiceStruct)]
            library.espeak_SetVoiceByProperties.restype = ctypes.c_int
        if hasattr(library, "espeak_SetPhonemeTrace"):
            library.espeak_SetPhonemeTrace.argtypes = [ctypes.c_int, ctypes.c_void_p]
            library.espeak_SetPhonemeTrace.restype = None
        if hasattr(library, "espeak_SetPhonemeCallback"):
            library.espeak_SetPhonemeCallback.argtypes = [_PHONEME_CALLBACK]
            library.espeak_SetPhonemeCallback.restype = _PHONEME_CALLBACK
        if hasattr(library, "espeak_Synth"):
            library.espeak_Synth.argtypes = [
                ctypes.c_char_p,  # text
                ctypes.c_uint,  # size
                ctypes.c_uint,  # position
                ctypes.c_int,  # position_type
                ctypes.c_uint,  # end_position
                ctypes.c_uint,  # flags
                ctypes.POINTER(ctypes.c_uint),  # unique_identifier
                ctypes.c_void_p,  # user_data
            ]
            library.espeak_Synth.restype = ctypes.c_int
        if hasattr(library, "espeak_Synchronize"):
            library.espeak_Synchronize.argtypes = []
            library.espeak_Synchronize.restype = None

    def release(self) -> None:
        with self.lock:
            self.users = max(0, self.users - 1)
            # eSpeak native state is process-global. Keep an initialized native
            # library resident for the process lifetime instead of repeatedly
            # calling espeak_Terminate()/espeak_Initialize().
            #
            # In particular, eSpeak NG 1.51 starts its async FIFO worker during
            # general initialization even for clients that later select
            # AUDIO_OUTPUT_SYNCHRONOUS. Terminating that process-global state can
            # block in the native worker teardown on affected builds.


_MANAGER = _NativeManager()


class NativeBackend:
    def __init__(
        self,
        *,
        library: str,
        data: str | None,
        executable: str | None,
        source: str,
        requested_mode: str,
        fallback_reason: str | None = None,
    ) -> None:
        self._closed = False
        self._library = _MANAGER.acquire(library, data)
        self._library_arg = library
        self._data_arg = data
        self._executable = executable
        self._source = source
        self._requested_mode = requested_mode
        self._fallback_reason = fallback_reason
        self.exact_clause_api = hasattr(self._library, "espeak_TextToPhonemesWithTerminator")
        self.phoneme_trace_api = _TRACE_STREAM_SUPPORTED and all(
            hasattr(self._library, name)
            for name in (
                "espeak_SetPhonemeTrace",
                "espeak_SetPhonemeCallback",
                "espeak_Synth",
                "espeak_Synchronize",
            )
        )
        self._phoneme_callback_obj: object | None = None  # prevent GC of C callback

    @property
    def info(self) -> RuntimeInfo:
        return RuntimeInfo(
            requested_mode=self._requested_mode,  # type: ignore[arg-type]
            implementation="native",
            executable=self._executable,
            library=_MANAGER.library_path or self._library_arg,
            data=_MANAGER.data_path or self._data_arg,
            source=self._source,
            version=_MANAGER.version,
            exact_clause_api=self.exact_clause_api,
            phoneme_output_api="native-trace" if self.phoneme_trace_api else "native-translation",
            phoneme_parity="exact" if self.phoneme_trace_api else "best-effort",
            parity="exact" if self.exact_clause_api else "best-effort",
            fallback_reason=self._fallback_reason,
        )

    def _ensure_open(self) -> None:
        if self._closed:
            raise PhonemizationError("native eSpeak backend is closed")

    def _set_voice(self, voice: str) -> None:
        encoded = voice.encode("utf-8")

        name_code = self._library.espeak_SetVoiceByName(encoded)
        if name_code == 0:
            return

        if hasattr(self._library, "espeak_SetVoiceByProperties"):
            spec = _VoiceStruct()
            spec.languages = encoded
            prop_code = self._library.espeak_SetVoiceByProperties(ctypes.byref(spec))
            if prop_code == 0:
                return
            raise VoiceNotFoundError(
                f"eSpeak voice/language selector {voice!r} was not found"
                f" (name lookup code {name_code}, language lookup code {prop_code})"
            )

        raise VoiceNotFoundError(
            f"eSpeak voice/language selector {voice!r} was not found"
            f" (name lookup code {name_code}; language-property lookup unavailable)"
        )

    @staticmethod
    def _phoneme_mode(
        separator: str | None,
        use_tie: bool,
        tie_char: str,
    ) -> int:
        mode = PHONEMES_IPA
        if use_tie:
            if not tie_char:
                raise ValueError("tie_char must not be empty")
            mode |= PHONEMES_TIE
            mode |= ord(tie_char[0]) << 8
        elif separator:
            mode |= ord(separator[0]) << 8
        return mode

    def _translate_phonemes_locked(
        self,
        text: str,
        *,
        separator: str | None,
        use_tie: bool,
        tie_char: str,
    ) -> str:
        """Phonemize using espeak_TextToPhonemes (legacy translation path)."""
        buffer = ctypes.create_string_buffer(text.encode("utf-8") + b"\0")
        pointer = ctypes.c_void_p(ctypes.addressof(buffer))
        mode = self._phoneme_mode(separator, use_tie, tie_char)
        chunks: list[str] = []
        while pointer.value:
            previous = pointer.value
            value = self._library.espeak_TextToPhonemes(ctypes.byref(pointer), CHARS_UTF8, mode)
            if pointer.value == previous:
                raise PhonemizationError("espeak_TextToPhonemes made no progress")
            if value:
                chunks.append(_decode(value))
        joined = " ".join(chunk.strip() for chunk in chunks if chunk.strip())
        return normalize_phoneme_output(joined)

    def _trace_phonemes_locked(
        self,
        text: str,
        *,
        separator: str | None,
        use_tie: bool,
        tie_char: str,
    ) -> str:
        """Phonemize using synthesis trace without inheriting process stdout."""
        mode = self._phoneme_mode(separator, use_tie, tie_char)
        chunks: list[str] = []

        @_PHONEME_CALLBACK
        def on_phoneme(value: bytes | None) -> int:
            if value:
                chunks.append(value.decode("utf-8", errors="replace"))
            return 0

        # Store callback to prevent GC while eSpeak may call it.
        self._phoneme_callback_obj = on_phoneme
        previous_callback = self._library.espeak_SetPhonemeCallback(on_phoneme)
        try:
            with _discard_trace_output() as trace_stream:
                self._library.espeak_SetPhonemeTrace(mode, trace_stream)
                try:
                    encoded = text.encode("utf-8")
                    synth_id = ctypes.c_uint(0)
                    result = self._library.espeak_Synth(
                        encoded,
                        len(encoded),  # size
                        0,  # position
                        0,  # position_type
                        0,  # end_position
                        0x20,  # espeakCHARS_UTF8
                        ctypes.byref(synth_id),
                        None,  # user_data
                    )
                    if result != 0:  # EE_OK = 0
                        raise PhonemizationError(f"espeak_Synth failed with code {result}")
                    self._library.espeak_Synchronize()
                finally:
                    self._library.espeak_SetPhonemeTrace(0, trace_stream)
        finally:
            self._library.espeak_SetPhonemeCallback(previous_callback)
            self._phoneme_callback_obj = None

        joined = " ".join(chunks)
        return normalize_phoneme_output(joined)

    def _phonemize_body_locked(
        self,
        text: str,
        *,
        separator: str | None,
        use_tie: bool,
        tie_char: str,
    ) -> str:
        """Phonemize text assuming voice is already set.

        Uses trace API when available for CLI-equivalent semantics,
        falls back to direct translation otherwise.
        """
        if self.phoneme_trace_api:
            return self._trace_phonemes_locked(
                text, separator=separator, use_tie=use_tie, tie_char=tie_char
            )
        return self._translate_phonemes_locked(
            text, separator=separator, use_tie=use_tie, tie_char=tie_char
        )

    def _phonemize_locked(
        self,
        text: str,
        *,
        voice: str,
        separator: str | None,
        use_tie: bool,
        tie_char: str,
    ) -> str:
        if not text or not text.strip():
            return ""
        self._set_voice(voice)
        joined = self._phonemize_body_locked(
            text, separator=separator, use_tie=use_tie, tie_char=tie_char
        )
        return normalize_phoneme_output(joined)

    def phonemize(
        self,
        text: str,
        *,
        voice: str,
        separator: str | None = None,
        use_tie: bool = False,
        tie_char: str = "͡",
    ) -> str:
        self._ensure_open()
        with _MANAGER.lock:
            return self._phonemize_locked(
                text,
                voice=voice,
                separator=separator,
                use_tie=use_tie,
                tie_char=tie_char,
            )

    def phonemize_many(
        self,
        texts: Sequence[str],
        *,
        voice: str,
        separator: str | None = None,
        use_tie: bool = False,
        tie_char: str = "\u0361",
    ) -> list[str]:
        self._ensure_open()
        values = list(texts)
        has_nonempty = any(text and text.strip() for text in values)
        if not has_nonempty:
            return [""] * len(values)
        with _MANAGER.lock:
            self._set_voice(voice)
            return [
                self._phonemize_body_locked(
                    text,
                    separator=separator,
                    use_tie=use_tie,
                    tie_char=tie_char,
                )
                if text and text.strip()
                else ""
                for text in values
            ]

    def _exact_clauses_locked(self, text: str, voice: str) -> list[Clause]:
        self._set_voice(voice)
        buffer = ctypes.create_string_buffer(text.encode("utf-8") + b"\0")
        pointer = ctypes.c_void_p(ctypes.addressof(buffer))
        clauses: list[Clause] = []
        while pointer.value:
            previous = pointer.value
            terminator = ctypes.c_int(0)
            value = self._library.espeak_TextToPhonemesWithTerminator(
                ctypes.byref(pointer),
                CHARS_UTF8,
                PHONEMES_IPA,
                ctypes.byref(terminator),
            )
            if pointer.value == previous:
                raise PhonemizationError("espeak_TextToPhonemesWithTerminator made no progress")
            token, sentence_end = _decode_terminator(terminator.value)
            clauses.append(
                Clause(
                    phonemes=_decode(value),
                    terminator=token,
                    terminator_code=terminator.value,
                    sentence_end=sentence_end,
                )
            )
        return clauses

    def clauses(self, text: str, *, voice: str, exact: bool = False) -> list[Clause]:
        self._ensure_open()
        if not text:
            return []
        with _MANAGER.lock:
            if self.exact_clause_api:
                return self._exact_clauses_locked(text, voice)
            if exact:
                raise CapabilityError(
                    "loaded eSpeak library lacks espeak_TextToPhonemesWithTerminator"
                )
            return [
                Clause(
                    self._phonemize_locked(
                        body,
                        voice=voice,
                        separator=None,
                        use_tie=False,
                        tie_char="͡",
                    ),
                    terminator,
                    None,
                    sentence_end,
                )
                for body, terminator, sentence_end in split_best_effort_clauses(text)
            ]

    def list_voices(self, filter_name: str | None = None) -> list[Voice]:
        self._ensure_open()
        if not hasattr(self._library, "espeak_ListVoices"):
            raise CapabilityError("loaded eSpeak library does not expose espeak_ListVoices")
        spec: _VoiceStruct | None = None
        if filter_name:
            spec = _VoiceStruct()
            spec.languages = filter_name.encode("utf-8")
        with _MANAGER.lock:
            values = self._library.espeak_ListVoices(
                ctypes.byref(spec) if spec is not None else None
            )
            voices: list[Voice] = []
            index = 0
            while values and values[index]:
                item = values[index].contents
                voices.append(
                    Voice(
                        name=_decode(item.name).replace("_", " "),
                        language=_voice_language(item.languages),
                        identifier=_decode(item.identifier).replace("\\", "/"),
                        gender=int(item.gender),
                        age=int(item.age),
                    )
                )
                index += 1
            return voices

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            _MANAGER.release()
