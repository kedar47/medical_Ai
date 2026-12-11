from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "AI-Powered Medicine Order Calling Agent API"
    app_env: str = "development"
    log_level: str = "INFO"
    database_url: str = Field(..., validation_alias="DATABASE_URL")
    sql_echo: bool = False
    order_session_ttl_minutes: int = Field(default=30, ge=1)
    max_order_item_quantity: int = Field(default=100, ge=1)
    fuzzy_match_threshold: float = Field(default=0.72, ge=0.0, le=1.0)
    # A nearly heard name is added without a yes/no only when it is this sure
    # and this far ahead of every other brand (it is still read back at the end).
    direct_add_min_score: float = Field(default=0.85, ge=0.0, le=1.0)
    direct_add_min_margin: float = Field(default=0.12, ge=0.0, le=1.0)
    fuzzy_confirmation_threshold: float = Field(default=0.55, ge=0.0, le=1.0)
    fuzzy_match_limit: int = Field(default=5, ge=1, le=20)
    medicine_aliases: dict[str, str] = Field(default_factory=dict)

    # Comma-separated browser origins allowed to call the API cross-origin,
    # e.g. "https://medicalai.softgoway.com". Empty disables CORS entirely.
    cors_allowed_origins: str = ""

    dashboard_enabled: bool = False
    dashboard_token: str = ""

    telephony_enabled: bool = False
    # "plivo" for live calls; "mock" only enables the simulated incoming event.
    telephony_provider: str = Field(default="plivo", pattern="^(plivo|mock)$")
    telephony_public_base_url: str = ""
    telephony_monitor_token: str = ""
    telephony_demo_number: str = ""  # Configuration only; never evidence of activation.
    telephony_allowed_destinations: str = ""
    telephony_max_call_seconds: int = Field(default=600, ge=10, le=3600)
    telephony_silence_seconds: int = Field(default=45, ge=5, le=300)
    telephony_vad_threshold: int = Field(default=450, ge=100, le=10000)
    telephony_end_silence_ms: int = Field(default=1600, ge=300, le=3000)
    telephony_turn_queue_size: int = Field(default=4, ge=2, le=16)
    greeting_delay_ms: int = Field(default=1500, ge=0, le=10000)
    # Plivo. The stream token is the secret path segment of the answer URL,
    # hangup URL and media WebSocket. Auth ID/token and caller ID are needed
    # only for outbound calls; the Auth ID also rejects streams from any other
    # Plivo account.
    plivo_stream_token: str = ""
    plivo_auth_id: str = ""
    plivo_auth_token: str = ""
    plivo_caller_id: str = ""  # Plivo number calls are placed from, E.164.
    plivo_api_base_url: str = "https://api.plivo.com"
    plivo_ring_timeout_seconds: int = Field(default=45, ge=5, le=120)
    plivo_record_calls: bool = True  # Plivo records the whole call (Plivo console, kept 30 days).

    voice_enabled: bool = True
    voice_session_ttl_minutes: int = Field(default=30, ge=1)
    voice_max_audio_bytes: int = Field(default=10_000_000, ge=1)
    voice_max_transcript_chars: int = Field(default=1_000, ge=1)
    voice_max_turns: int = Field(default=100, ge=1)
    voice_max_tts_chars: int = Field(default=600, ge=1)
    voice_preload_models: bool = False
    # "sarvam": Sarvam AI speech-to-text (Indian languages, 8 kHz phone audio),
    # with local Whisper as automatic backup. Needs SARVAM_API_KEY.
    voice_stt_provider: str = Field(default="faster-whisper", pattern="^(faster-whisper|sarvam)$")
    sarvam_api_key: str = ""
    sarvam_stt_model: str = "saarika:v2.5"
    sarvam_stt_language: str = "unknown"
    # saaras models only (ignored for saarika): transcribe | codemix | verbatim | translit.
    sarvam_stt_mode: str = Field(default="transcribe", pattern="^(transcribe|codemix|verbatim|translit)$")
    # saaras:v4 only: bias recognition toward the active catalogue's names.
    # Off by default: on the client recordings (2026-12-07 benchmark) keyterms
    # swapped unlisted names for listed ones ("Pilomin" -> PANTOCID), broke
    # strengths ("डोलो 650" -> "2000") and, with codemix, returned the keyterm
    # list instead of the speech. Matching stays strict on the text instead.
    sarvam_keyterms_enabled: bool = False
    sarvam_timeout_seconds: float = Field(default=8.0, gt=0, le=30)
    # Diagnostic only: log what speech-to-text heard (phone-like digits
    # redacted). Off by default; transcripts can hold a caller's name.
    voice_log_transcripts: bool = False
    voice_stt_model: str = "small"
    voice_stt_device: str = "cpu"
    voice_stt_compute_type: str = "int8"
    voice_stt_beam_size: int = Field(default=1, ge=1, le=5)
    voice_stt_language: str = "hi"
    voice_stt_fallback_language: str = "en"
    voice_stt_initial_prompt: str = ""
    voice_stt_vad_filter: bool = True
    voice_stt_vad_threshold: float = Field(default=0.35, ge=0.0, le=1.0)
    voice_stt_vad_min_silence_ms: int = Field(default=700, ge=100, le=3000)
    voice_stt_vad_speech_pad_ms: int = Field(default=400, ge=0, le=2000)
    # Faster-Whisper hotwords are opt-in: measured locally they can make short
    # turns 15-20x slower and copy the hint into the transcript.
    voice_stt_hotwords_enabled: bool = False
    # Whisper's default retries a hard-to-decode clip at 6 temperatures with 5
    # samples each, each filling up to 448 tokens of junk: 34-63 s per phone
    # turn on the 2 vCPU demo server. One retry is still needed: at 0.0 alone,
    # English phone speech in Hindi mode loops. Comma-separated.
    voice_stt_temperatures: str = "0.0,0.4"
    voice_stt_best_of: int = Field(default=1, ge=1, le=5)
    # Whisper's own loop signal: text this repetitive is junk, not speech.
    voice_stt_max_compression_ratio: float = Field(default=2.4, ge=1.0, le=10.0)
    # Cap output tokens by audio length (base + per second) so a noise clip
    # cannot decode a long loop of junk. 0 per second turns the cap off.
    voice_stt_max_tokens_base: int = Field(default=24, ge=8, le=448)
    voice_stt_max_tokens_per_second: int = Field(default=16, ge=0, le=100)
    voice_tts_enabled: bool = True
    voice_tts_voice_hi: str = "hf_alpha"
    voice_tts_voice_en: str = "af_heart"
    voice_tts_speed: float = Field(default=1.0, ge=0.5, le=2.0)
    kokoro_model_path: str = "models/kokoro/kokoro-v1.0.int8.onnx"
    kokoro_voices_path: str = "models/kokoro/voices-v1.0.bin"
    voice_llm_enabled: bool = False
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:3b"
    ollama_timeout_seconds: float = Field(default=8.0, gt=0)
    # Whole-list extraction: "sarvam" asks Sarvam's chat model to split a spoken
    # list into items (name, count, unit, strength, form, volume) in one call.
    # The catalogue match and every safety check stay in our code. "off" keeps
    # the rule-based splitter only. Uses SARVAM_API_KEY.
    voice_order_extractor: str = Field(default="off", pattern="^(off|sarvam)$")
    sarvam_llm_model: str = "sarvam-105b-conversations"
    sarvam_llm_timeout_seconds: float = Field(default=3.0, gt=0, le=15)
    # Answers to an open question ("चार सौ वाली तीन पत्ता") read by Sarvam's chat
    # model: option number, yes/no, skip, repeat. The model never picks a
    # medicine ID; VoiceService checks each answer against the caller's words.
    # "off" keeps the word-list rules only. Uses SARVAM_API_KEY.
    voice_turn_reader: str = Field(default="off", pattern="^(off|sarvam)$")
    voice_turn_reader_timeout_seconds: float = Field(default=1.5, gt=0, le=10)


@lru_cache
def get_settings() -> Settings:
    return Settings()
