"""TTSEngine abstract base class (ARCHITECTURE_v1 §11.1, AC-501, AC-505).

The app never calls an engine directly: everything goes through this
interface, so new engines are added as adapters without touching app code.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field


@dataclass
class WordBoundary:
    """One word's time span within a synthesis result (ms)."""

    word: str
    start_ms: float
    end_ms: float


@dataclass
class SynthesisResult:
    """Normalized synthesis output (AC-508: consistent format across engines).

    format: "wav" (PCM16) or "mp3"; both decode via the Web Audio API.
    word_boundaries is None for engines without timestamps (AC-507).
    usage is the provider's token accounting for the request (issue #25:
    {"prompt": int, "candidates": int, "total": int}), or None when the
    provider does not report it.
    """

    audio: bytes
    sample_rate: int
    duration_ms: float
    format: str = "wav"
    word_boundaries: list[WordBoundary] | None = field(default=None)
    usage: dict | None = field(default=None)


class EngineError(Exception):
    """Raised when an engine fails or is misconfigured (drives AC-506 fallback)."""


class EngineQuotaError(EngineError):
    """A quota or budget refusal that a later run can resume from (cached
    work is kept): a provider's quota, or a spending cap the caller set.
    Readers turn it into their resumable exit 75."""


class EngineCreditsError(EngineQuotaError):
    """The provider refused because prepaid credits are used up (HTTP
    402): resumable, but only after a top-up (exit 76)."""


class ContentBlocked(EngineError):
    """The provider's content filter refused this text (Mistral's
    `403 guardrail_violation`). A block of the text, not of the account:
    the caller splits the text or reads it with another engine."""

    def __init__(self, message: str, text: str = "", body: str = ""):
        super().__init__(message)
        self.text = text
        self.body = body


class TTSEngine(ABC):
    """A pluggable TTS engine adapter."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Stable identifier, e.g. "gemini"."""

    @property
    @abstractmethod
    def display_name(self) -> str:
        """Human-readable name for the UI."""

    @abstractmethod
    async def list_voices(self, language: str | None = None) -> list[dict]:
        """Voices as dicts with at least ShortName/name, gender, locale."""

    @abstractmethod
    async def synthesize(
        self,
        text: str,
        voice: str,
        rate: float = 1.0,
        pitch: float = 0.0,
    ) -> SynthesisResult:
        """Synthesize text to audio; rate is a multiplier (1.0 = native)."""

    async def synthesize_stream(
        self,
        text: str,
        voice: str,
        rate: float = 1.0,
        pitch: float = 0.0,
    ) -> AsyncIterator[bytes]:
        """Stream raw audio chunks; default: yield the full synthesize() blob."""
        result = await self.synthesize(text, voice, rate, pitch)
        yield result.audio

    def is_available(self) -> bool:
        """Whether the engine can run in this environment (keys, deps)."""
        return True
