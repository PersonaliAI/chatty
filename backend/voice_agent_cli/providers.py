"""Build tenant-scoped LiveKit provider components from Chatty settings.

Provider API keys are decrypted only in the worker process and passed directly
to the official LiveKit plugin constructors. They are never copied into global
environment variables or returned to a client.
"""

from __future__ import annotations

import logging
import os
from importlib import import_module
from typing import Any

from app.core.crypto import decrypt_secret
from livekit.agents import inference
from livekit.plugins import google

from .config import VoiceSettings
from .organization import OrganizationContext

logger = logging.getLogger("chatty.voice.providers")


def _value(bot: dict[str, Any], key: str, default: str) -> str:
    return str(bot.get(key) or default).strip()


def _secret(bot: dict[str, Any], key: str) -> str | None:
    raw = str(bot.get(key) or "").strip()
    return decrypt_secret(raw) if raw else None


def _import_realtime_plugin(provider: str) -> Any:
    """Import one optional LiveKit realtime plugin only when it is selected."""
    return import_module(f"livekit.plugins.{provider}")


def _azure_transcription_options(language: str) -> Any:
    """Build the typed Azure Voice Live transcription options lazily."""
    from azure.ai.voicelive.models import AudioInputTranscriptionOptions  # type: ignore[import-not-found]

    return AudioInputTranscriptionOptions(model="whisper-1", language=language)


def _load_google_credentials(settings: VoiceSettings) -> Any | None:
    """Load and refresh Google ADC off the LiveKit event loop.

    The Google Live API client refreshes ADC lazily when its realtime task is
    created. On a cold worker that synchronous refresh can pause the audio
    loop for several seconds. Provider construction already runs in a worker
    thread, so doing the refresh here keeps the first room responsive while
    preserving the official plugin's credential handling.

    Workload-identity deployments may not expose a credential file. In that
    case the plugin keeps its normal ADC fallback behavior.
    """
    credential_file = str(
        getattr(settings, "google_application_credentials", "") or ""
    ).strip()
    if not credential_file and not os.getenv("GOOGLE_APPLICATION_CREDENTIALS"):
        return None

    import google.auth  # noqa: PLC0415
    from google.auth.transport.requests import Request  # noqa: PLC0415

    credentials, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    if not credentials.valid:
        credentials.refresh(Request())
    return credentials


def build_components(
    organization: OrganizationContext, settings: VoiceSettings
) -> tuple[Any, Any, Any]:
    """Return ``(stt, llm, tts)`` using the bot's configured providers.

    Google uses the account's Vertex ADC configuration. Other providers use
    the encrypted BYOK value saved on the bot and are imported lazily so a
    Google-only installation does not need every optional provider package.
    """
    bot = organization.bot
    llm_provider = _value(bot, "voice_llm_provider", "google").lower()
    stt_provider = _value(bot, "voice_stt_provider", "google").lower()
    tts_provider = _value(bot, "voice_tts_provider", "google").lower()

    if llm_provider == "livekit-inference":
        llm = inference.LLM(
            model=_value(bot, "voice_llm_model", "google/gemma-4-31b-it"),
            api_key=settings.livekit_api_key,
            api_secret=settings.livekit_api_secret,
        )
    elif llm_provider == "google":
        llm_kwargs: dict[str, Any] = {
            "model": _value(bot, "voice_llm_model", settings.llm_model),
            "vertexai": True,
            "location": settings.google_cloud_location,
        }
        if settings.google_cloud_project:
            llm_kwargs["project"] = settings.google_cloud_project
        llm = google.LLM(**llm_kwargs)
    elif llm_provider in {"openai", "openrouter", "anthropic"}:
        from plugins.llm_providers import normalize_byok_model

        if llm_provider == "anthropic":
            from livekit.plugins import anthropic  # type: ignore[import-not-found]

            llm = anthropic.LLM(
                model=normalize_byok_model("anthropic", _value(bot, "voice_llm_model", "claude-sonnet-5-6")),
                api_key=_secret(bot, "voice_llm_byok_key_encrypted"),
            )
        else:
            from livekit.plugins import openai  # type: ignore[import-not-found]

            raw_model = _value(bot, "voice_llm_model", "gpt-6-luna")
            llm_kwargs = {
                "model": normalize_byok_model(llm_provider, raw_model) if llm_provider == "openai" else raw_model,
                "api_key": _secret(bot, "voice_llm_byok_key_encrypted"),
            }
            if llm_provider == "openrouter":
                llm_kwargs["base_url"] = "https://openrouter.ai/api/v1"
                llm_kwargs["_provider_fmt"] = "openai"
            llm = openai.LLM(**llm_kwargs)
    else:
        raise RuntimeError(f"Unsupported voice LLM provider: {llm_provider}")

    raw_stt_lang = _value(bot, "voice_stt_language", settings.stt_language).strip()
    is_auto_stt = not raw_stt_lang or raw_stt_lang.lower() in {
        "auto",
        "auto-detect",
        "detect",
        "multi",
    }

    if stt_provider == "livekit-inference":
        inference_stt_kwargs: dict[str, Any] = {
            "model": _value(bot, "voice_stt_model", "deepgram/nova-3"),
            "api_key": settings.livekit_api_key,
            "api_secret": settings.livekit_api_secret,
        }
        if not is_auto_stt:
            inference_stt_kwargs["language"] = raw_stt_lang
        stt = inference.STT(**inference_stt_kwargs)
    elif stt_provider == "google":
        try:
            stt = google.STT(
                model=_value(bot, "voice_stt_model", settings.stt_model),
                languages=_value(bot, "voice_stt_language", settings.stt_language),
                detect_language=True,
                project=settings.google_cloud_project,
                location=settings.stt_location,
            )
        except Exception as exc:
            logger.warning("Google STT initialization failed (%s); falling back to LiveKit Inference STT", exc)
            fallback_stt_kwargs: dict[str, Any] = {
                "model": "deepgram/nova-3",
                "api_key": getattr(settings, "livekit_api_key", ""),
                "api_secret": getattr(settings, "livekit_api_secret", ""),
            }
            if not is_auto_stt:
                fallback_stt_kwargs["language"] = raw_stt_lang
            stt = inference.STT(**fallback_stt_kwargs)
    elif stt_provider == "openai":
        from livekit.plugins import openai  # type: ignore[import-not-found]

        openai_stt_kwargs: dict[str, Any] = {
            "model": _value(bot, "voice_stt_model", "gpt-transcribe"),
            "api_key": _secret(bot, "voice_stt_byok_key_encrypted"),
            "detect_language": True if is_auto_stt else False,
        }
        if not is_auto_stt:
            openai_stt_kwargs["language"] = raw_stt_lang
        stt = openai.STT(**openai_stt_kwargs)
    elif stt_provider == "deepgram":
        from livekit.plugins import deepgram  # type: ignore[import-not-found]

        deepgram_kwargs: dict[str, Any] = {
            "model": _value(bot, "voice_stt_model", "nova-3"),
            "api_key": _secret(bot, "voice_stt_byok_key_encrypted"),
            "detect_language": True if is_auto_stt else False,
        }
        if not is_auto_stt:
            deepgram_kwargs["language"] = raw_stt_lang
        stt = deepgram.STT(**deepgram_kwargs)
    elif stt_provider == "cartesia":
        from livekit.plugins import cartesia  # type: ignore[import-not-found]

        cartesia_stt_kwargs: dict[str, Any] = {
            "model": _value(bot, "voice_stt_model", "ink-2"),
            "api_key": _secret(bot, "voice_stt_byok_key_encrypted"),
        }
        if not is_auto_stt:
            cartesia_stt_kwargs["language"] = raw_stt_lang
        stt = cartesia.STT(**cartesia_stt_kwargs)
    elif stt_provider == "assemblyai":
        from livekit.plugins import assemblyai  # type: ignore[import-not-found]

        assembly_kwargs: dict[str, Any] = {
            "model": _value(bot, "voice_stt_model", "universal-3-6-pro"),
            "api_key": _secret(bot, "voice_stt_byok_key_encrypted"),
        }
        if is_auto_stt:
            assembly_kwargs["language_detection"] = True
        else:
            assembly_kwargs["language_code"] = raw_stt_lang
        stt = assemblyai.STT(**assembly_kwargs)
    elif stt_provider == "soniox":
        from livekit.plugins import soniox  # type: ignore[import-not-found]

        stt = soniox.STT(api_key=_secret(bot, "voice_stt_byok_key_encrypted"))
    else:
        raise RuntimeError(f"Unsupported voice STT provider: {stt_provider}")

    if tts_provider == "livekit-inference":
        inference_tts_kwargs: dict[str, Any] = {
            "model": _value(bot, "voice_tts_model", "cartesia/sonic-3"),
            "voice": _value(bot, "voice_tts_voice", ""),
            "api_key": settings.livekit_api_key,
            "api_secret": settings.livekit_api_secret,
        }
        if not is_auto_stt:
            inference_tts_kwargs["language"] = raw_stt_lang
        tts = inference.TTS(**inference_tts_kwargs)
    elif tts_provider == "google":
        try:
            tts = google.beta.GeminiTTS(
                model=_value(bot, "voice_tts_model", settings.tts_model),
                voice_name=_value(bot, "voice_tts_voice", settings.tts_voice),
                vertexai=True,
                project=settings.google_cloud_project,
                location=settings.tts_location,
            )
        except Exception as exc:
            logger.warning("Google GeminiTTS initialization failed (%s); falling back to LiveKit Inference TTS", exc)
            fallback_tts_kwargs: dict[str, Any] = {
                "model": "cartesia/sonic-3",
                "voice": _value(bot, "voice_tts_voice", ""),
                "api_key": getattr(settings, "livekit_api_key", ""),
                "api_secret": getattr(settings, "livekit_api_secret", ""),
            }
            if not is_auto_stt:
                fallback_tts_kwargs["language"] = raw_stt_lang
            tts = inference.TTS(**fallback_tts_kwargs)
    elif tts_provider == "openai":
        from livekit.plugins import openai  # type: ignore[import-not-found]

        tts = openai.TTS(
            model=_value(bot, "voice_tts_model", "gpt-4o-mini-tts"),
            voice=_value(bot, "voice_tts_voice", "alloy"),
            api_key=_secret(bot, "voice_tts_byok_key_encrypted"),
        )
    elif tts_provider == "cartesia":
        from livekit.plugins import cartesia  # type: ignore[import-not-found]

        cartesia_tts_kwargs: dict[str, Any] = {
            "model": _value(bot, "voice_tts_model", "sonic-3"),
            "voice": _value(bot, "voice_tts_voice", "f786b574-daa5-4673-aa0c-cbe3e8534c02"),
            "api_key": _secret(bot, "voice_tts_byok_key_encrypted"),
        }
        if is_auto_stt:
            cartesia_tts_kwargs["language"] = None
        tts = cartesia.TTS(**cartesia_tts_kwargs)
    elif tts_provider == "deepgram":
        from livekit.plugins import deepgram  # type: ignore[import-not-found]

        tts = deepgram.TTS(
            model=_value(bot, "voice_tts_model", "aura-2-thalia-en"),
            api_key=_secret(bot, "voice_tts_byok_key_encrypted"),
        )
    elif tts_provider == "elevenlabs":
        from livekit.plugins import elevenlabs  # type: ignore[import-not-found]

        tts = elevenlabs.TTS(
            model=_value(bot, "voice_tts_model", "eleven_turbo_v2_5"),
            voice_id=_value(bot, "voice_tts_voice", "21m00Tcm4TlvDq8ikWAM"),
            api_key=_secret(bot, "voice_tts_byok_key_encrypted"),
        )
    elif tts_provider == "fishaudio":
        from livekit.plugins import fishaudio  # type: ignore[import-not-found]

        fish_kwargs: dict[str, Any] = {
            "model": _value(bot, "voice_tts_model", "s2.1-pro"),
            "api_key": _secret(bot, "voice_tts_byok_key_encrypted"),
        }
        voice_id = str(bot.get("voice_tts_voice") or "").strip()
        if voice_id:
            fish_kwargs["voice_id"] = voice_id
        tts = fishaudio.TTS(**fish_kwargs)
    else:
        raise RuntimeError(f"Unsupported voice TTS provider: {tts_provider}")

    return stt, llm, tts


def build_realtime_model(
    organization: OrganizationContext,
    settings: VoiceSettings,
    *,
    expression_enabled: bool,
) -> Any:
    """Build a tenant-scoped LiveKit realtime model from the selected plugin.

    Realtime providers are intentionally lazy-imported: a deployment that uses
    Google ADC or LiveKit Inference must not import optional provider SDKs at
    process startup. Provider credentials are read only in this worker.
    """
    bot = organization.bot
    provider = _value(bot, "voice_realtime_provider", "google").lower()
    model = _value(bot, "voice_realtime_model", "")
    configured_voice = str(bot.get("voice_tts_voice") or "").strip()
    api_key = _secret(bot, "voice_realtime_byok_key_encrypted")
    language = _value(bot, "voice_stt_language", settings.stt_language)

    if provider == "google":
        realtime_model = model or "gemini-live-2.5-flash-native-audio"
        kwargs: dict[str, Any] = {
            "model": realtime_model,
            "voice": configured_voice or "Puck",
            "vertexai": True,
            "location": settings.google_cloud_location,
            # Vertex's Beyond backend currently rejects affective dialog with
            # a 1007 websocket error. Keep the Chatty expression setting for
            # the visualizer, but never send this unsupported session option
            # to Google Realtime or the room is disconnected before audio.
            "enable_affective_dialog": False,
        }
        credentials = _load_google_credentials(settings)
        if credentials is not None:
            kwargs["credentials"] = credentials
        if settings.google_cloud_project:
            kwargs["project"] = settings.google_cloud_project
        return google.realtime.RealtimeModel(**kwargs)

    if provider == "openai":
        openai = _import_realtime_plugin("openai")

        return openai.realtime.GPTLiveModel(
            model=model or "gpt-live-1",
            voice=configured_voice or "marin",
            api_key=api_key,
        )

    if provider == "azure":
        azure = _import_realtime_plugin("azure")

        return azure.realtime.RealtimeModel(
            model=model or "gpt-realtime",
            voice=configured_voice or "en-US-AvaNeural",
            api_key=api_key,
            input_audio_transcription=_azure_transcription_options(language),
        )

    if provider == "aws":
        aws = _import_realtime_plugin("aws")

        # Nova Sonic authenticates through the standard boto credential chain.
        # The dashboard key is retained for the common single-secret contract,
        # while production AWS deployments should use an IAM role or secret
        # manager-backed AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY pair.
        return aws.realtime.RealtimeModel(
            model=model or "amazon.nova-2-sonic-v1:0",
            voice=configured_voice or "tiffany",
        )

    if provider == "nvidia":
        nvidia = _import_realtime_plugin("nvidia")

        return nvidia.realtime.RealtimeModel(voice=configured_voice or "NATF2")

    if provider == "phonic":
        phonic = _import_realtime_plugin("phonic")

        return phonic.realtime.RealtimeModel(
            phonic_model=model or "phonic_v1_1",
            voice=configured_voice or None,
            api_key=api_key,
            default_language=language,
        )

    if provider == "spacexai":
        xai = _import_realtime_plugin("xai")

        return xai.realtime.RealtimeModel(
            model=model or "grok-voice-latest",
            voice=configured_voice or "Ara",
            api_key=api_key,
        )

    if provider == "ultravox":
        ultravox = _import_realtime_plugin("ultravox")

        return ultravox.RealtimeModel(
            model=model or "fixie-ai/ultravox",
            voice=configured_voice or "Mark",
            api_key=api_key,
            language_hint=language,
        )

    raise RuntimeError(f"Unsupported voice realtime provider: {provider}")
