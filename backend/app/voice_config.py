from typing import Optional
from pydantic_settings import BaseSettings


class VoiceConfig(BaseSettings):
    # Feature flags
    ENABLE_EARLY_EOT_LLM: bool = False     # UNUSED: Early EOT speculation disabled in favour of turn state machine
    ENABLE_SPECULATIVE_INTERIM_LLM: bool = False
    ENABLE_FILLER_RESPONSE: bool = False
    ENABLE_BARGE_IN: bool = True

    # STT tuning
    STT_ENDPOINTING_MS: int = 250          # Fast 250ms baseline endpointing
    STT_UTTERANCE_END_MS: int = 1000       # Deepgram UtteranceEnd trigger threshold
    STT_MODEL: str = "nova-2"              # nova-2 | nova-3

    # Turn commit tuning
    TURN_COMMIT_CONNECTOR_WAIT_MS: int = 300       # Wait after trailing connectors before commit
    TURN_COMMIT_SAFETY_NET_MS: int = 550           # Safety net commit when speech_final does not fire
    TURN_COMMIT_COMPLETE_FINAL_MS: int = 250       # Fast commit when EVT_FINAL ends with sentence punctuation
    TURN_COMMIT_SPEECH_STARTED_REARM_MS: int = 450 # Short re-arm after SpeechStarted (cough/breath) with buffered acc
    TURN_COMMIT_INTERIM_FALLBACK_MS: int = 1500    # Commit latest interim if no final/speech_final arrives within 1.5s
    TURN_COMMIT_HARD_CAP_S: float = 1.0            # Max wait from first final before forced commit

    # End-call graceful hangup tuning
    END_CALL_GRACE_PERIOD_S: float = 2.0           # Caller-silence grace period after goodbye audio completes

    # LLM tuning
    OPENAI_MAX_OUTPUT_TOKENS: int = 120
    OPENAI_VOICE_MODEL: str = "gpt-4o-mini"
    OPENAI_VOICE_MODEL_OVERRIDE: Optional[str] = None  # Env override for A/B testing LLM models without DB changes
    VOICE_SYSTEM_PREFIX: str = (
        "Reply briefly and naturally for a phone/voice conversation. "
        "Keep the first sentence under 15 words."
    )

    # TTS chunking & playback
    TTS_PREBUFFER_MS: int = 220            # Prebuffer before starting audio playback (220ms)
    TTS_CHUNK_FIRST_WORD_MIN: int = 5      # Min words before fast first chunk release on pause punc
    TTS_CHUNK_FIRST_WORD_MAX: int = 12     # Max words before fast first chunk release without punc
    TTS_CHUNK_WORD_MIN: int = 10           # Min words before subsequent chunk release on pause punc
    TTS_CHUNK_TIMEOUT_MS: int = 650        # Max wait before releasing first chunk if >= 3 words

    model_config = {
        "env_prefix": "",
        "extra": "ignore",
        "env_file": ".env",
        "case_sensitive": False,
    }


voice_cfg = VoiceConfig()


def resolve_voice_llm_model(agent_model: Optional[str] = None) -> str:
    """Resolve active LLM model: env override takes precedence over agent DB config, then default."""
    override = (voice_cfg.OPENAI_VOICE_MODEL_OVERRIDE or "").strip()
    if override:
        return override
    return (agent_model or "").strip() or voice_cfg.OPENAI_VOICE_MODEL
