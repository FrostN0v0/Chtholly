"""Provider-controlled speech preparation."""

from __future__ import annotations

import wave
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from dataclasses import dataclass
from collections.abc import Callable

from arclet.entari import Audio, Session
from arclet.letoderea import Subscriber
from arclet.entari.plugin.model import PluginDispatcher

from utils.tts_service_core.providers import TTSSynthesisError

from ._tts import ServiceFactory
from ..config import LLMChatConfig
from .support import truncate_for_tts
from ..core.types import JSONType
from ._registration import register_tool
from ..core.delivery import DeliveryError
from ..prepared_media import prepare_media

AudioFactory = Callable[[bytes, str], Audio]

_MAX_SYNTHESIZED_AUDIO_BYTES = 10 * 1024 * 1024
_QQ_VOICE_RATE = 24_000
_QQ_VOICE_TAIL_FRAMES = 800 * _QQ_VOICE_RATE // 1000


async def _prepare_qq_voice(audio: bytes) -> bytes:
    # QQ playback can lose the end of speech. Match the gateway's PCM conversion before padding.
    with TemporaryDirectory(prefix="chtholly-qq-voice-") as directory:
        source = Path(directory) / "speech"
        result = source.with_suffix(".wav")
        source.write_bytes(audio)
        try:
            process = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-loglevel", "error", "-xerror",
                "-protocol_whitelist", "file,pipe", "-format_whitelist", "aac,mp3,ogg,wav", "-i", str(source),
                "-map", "0:a:0", "-map_metadata", "-1",
                "-af", (
                    f"aformat=sample_fmts=s16:sample_rates={_QQ_VOICE_RATE}:channel_layouts=mono,"
                    f"apad=pad_len={_QQ_VOICE_TAIL_FRAMES}"
                ),
                "-c:a", "pcm_s16le", "-fflags", "+bitexact", "-fs", str(_MAX_SYNTHESIZED_AUDIO_BYTES + 1), str(result),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
        except FileNotFoundError:
            raise DeliveryError("QQ voice preparation requires FFmpeg on PATH") from None
        try:
            async with asyncio.timeout(15):
                status = await process.wait()
        except TimeoutError:
            raise DeliveryError("QQ voice preparation timed out") from None
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()

        if status:
            raise DeliveryError("Synthesized audio could not be converted to QQ voice")
        if result.stat().st_size > _MAX_SYNTHESIZED_AUDIO_BYTES:
            raise DeliveryError("Synthesized audio exceeded the size limit")
        with result.open("rb") as stream:
            with wave.open(stream, "rb") as wav:
                if wav.getnframes() <= _QQ_VOICE_TAIL_FRAMES:
                    raise DeliveryError("Synthesized audio did not contain any samples")
            stream.seek(0)
            return stream.read()


@dataclass
class SpeakToolContext:
    """Dependencies for synthesized voice preparation."""

    config: LLMChatConfig
    get_service: ServiceFactory
    make_audio: AudioFactory


def register_synthesize_speech(
    dispatcher: PluginDispatcher[JSONType],
    runtime: SpeakToolContext,
) -> Subscriber[JSONType] | None:
    """Register synthesized speech when TTS is enabled."""

    if not runtime.config.media.speech.enabled:
        return None

    async def synthesize_speech(
        session: Session,
        text: str,
        version: str = "",
        model_name: str = "",
        reference_language: str = "",
        emotion: str = "",
        text_language: str = "",
        speed: float | None = None,
    ) -> JSONType:
        """Synthesize and prepare one short new utterance without sending it.

        Use proactively when vocal delivery adds warmth, intimacy, playfulness, comfort, celebration, surprise,
        or a meaningful emotional turn in casual conversation.
        Prefer it over another plain-text sentence when tone itself carries the response.
        Use this for arbitrary new speech, not for selecting a prerecorded clip.
        Pass the returned media_ref to send_msg. Do not repeat the spoken sentence as text after delivery.

        For GPT-SoVITS, call list_tts_voices before choosing a character, version, reference language, or emotion. Pass
        exact catalog values. If the user explicitly requests a character, never substitute another character when the
        requested model is absent. Omit selectors to use the configured provider default. GPT-SoVITS emotion is a
        separate argument and bracketed Fish Audio style tags must not be embedded in its text.

        For Fish Audio, leave GPT-SoVITS selectors empty. Only use bracketed emotion or delivery tags when
        list_tts_voices reports supports_inline_style_tags=true.

        Args:
            text (str): Short text to speak.
            version (str): Exact GPT-SoVITS version returned by list_tts_voices, or empty for provider default.
            model_name (str): Exact GPT-SoVITS character model, or empty for provider default.
            reference_language (str): Exact reference language for the selected model.
            emotion (str): Exact reference emotion for the selected model and reference language.
            text_language (str): Exact synthesis language label returned by list_tts_voices.
            speed (float | None): Optional speech speed within the catalog range.
        Returns:
            dict | str: Prepared media reference or safe synthesis failure.
        """

        speech = truncate_for_tts(text, runtime.config.media.speech.max_chars)
        if not speech:
            return "Speech text is empty"
        try:
            service = runtime.get_service()
            audio = await service.synthesize(
                speech,
                version=version,
                model_name=model_name,
                reference_language=reference_language,
                emotion=emotion,
                text_language=text_language,
                speed=speed,
            )
        except TTSSynthesisError as exc:
            return f"Speech synthesis failed: {exc}"
        except Exception:
            return "Speech synthesis service is unavailable"
        if not audio:
            return "Speech synthesis returned empty audio"
        if len(audio) > _MAX_SYNTHESIZED_AUDIO_BYTES:
            raise DeliveryError("Synthesized audio exceeded the size limit")
        if session.account.platform == "qq-client":
            audio = await _prepare_qq_voice(audio)
            suffix = ".wav"
        else:
            suffix = service.file_extension
        return prepare_media(
            session,
            runtime.make_audio(audio, suffix),
            byte_count=len(audio),
            tool_name="synthesize_speech",
            history_marker=f"[用语音说: {speech}]",
        )

    return register_tool(dispatcher, synthesize_speech)
