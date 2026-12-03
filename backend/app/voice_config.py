from pydantic_settings import BaseSettings


class VoiceConfig(BaseSettings):
    # Feature flags
    ENABLE_EARLY_EOT_LLM: bool = False     # UNUSED: Early EOT speculation disabled in favour of turn state machine
    ENABLE_SPECULATIVE_INTERIM_LLM: bool = False
    ENABLE_FILLER_RESPONSE: bool = False
    ENABLE_BARGE_IN: bool = True

    # STT tuning
    STT_ENDPOINTING_MS: int = 220          # Fast 220ms endpointing for snappy turn-taking
    STT_UTTERANCE_END_MS: int = 800        # Deepgram UtteranceEnd trigger threshold
    STT_MODEL: str = "nova-2"              # nova-2 | nova-3

    # Turn commit tuning
    TURN_COMMIT_CONNECTOR_WAIT_MS: int = 180   # Wait after trailing connectors before commit
    TURN_COMMIT_SAFETY_NET_MS: int = 550       # Safety net commit when speech_final does not fire

    # LLM tuning
    OPENAI_MAX_OUTPUT_TOKENS: int = 140
    OPENAI_VOICE_MODEL: str = "gpt-4o-mini"
    VOICE_SYSTEM_PREFIX: str = (
        "Reply briefly and naturally for a phone/voice conversation. "
        "Keep the first sentence under 10 words."
    )

    # TTS chunking & playback
    TTS_PREBUFFER_MS: int = 80             # Fast-start 80ms prebuffer before audio playback
    TTS_CHUNK_FIRST_WORD_MIN: int = 3      # Min words before fast first chunk release on pause punc
    TTS_CHUNK_FIRST_WORD_MAX: int = 5      # Max words before fast first chunk release without punc
    TTS_CHUNK_WORD_MIN: int = 8            # Min words before subsequent chunk release on pause punc
    TTS_CHUNK_TIMEOUT_MS: int = 180        # Max wait before releasing first chunk if >= 3 words

    model_config = {
        "env_prefix": "",
        "extra": "ignore",
        "env_file": ".env",
        "case_sensitive": False,
    }


voice_cfg = VoiceConfig()
