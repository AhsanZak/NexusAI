"""Application settings loaded from the environment."""

from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_ENV_FILE = Path(__file__).resolve().parents[3] / ".env"


class Settings(BaseSettings):
    """Runtime configuration. Secrets come from the environment, never from code."""

    model_config = SettingsConfigDict(
        env_prefix="NEXUS_",
        env_file=_ENV_FILE,
        extra="ignore",
    )

    app_name: str = "NexusAI"
    environment: str = "local"
    log_level: str = "INFO"
    database_url: str = "postgresql+asyncpg://nexus:nexus@postgres:5432/nexusai"
    cors_origins: str = "http://localhost:5173,http://localhost:8080"
    chat_alias: str = "chat-default"
    chat_model: str = "openai/gpt-4o-mini"
    chat_api_base: str = ""
    llm_timeout_seconds: float = 60
    llm_max_retries: int = 2
    trace_database_url: str = "sqlite+aiosqlite:///./data/debug/llm_traces.db"
    openai_api_key: str = Field(
        default="",
        repr=False,
        validation_alias=AliasChoices("OPENAI_API_KEY", "NEXUS_OPENAI_API_KEY"),
    )
    jwt_secret: str = Field(default="local-nexusai-change-me", repr=False)
    jwt_ttl_hours: int = 12
    openfga_api_url: str = "http://127.0.0.1:8090"
    openfga_store_name: str = "nexusai"
    ollama_base_url: str = "http://192.168.100.11:11434"
    local_ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_chat_model: str = "qwen3.8:27b"
    ollama_intent_model: str = "qwen3:8b"
    # Passages in another language are translated by this model before the chat model reads
    # them, so a name is not guessed by the chat model. Empty turns the step off. gemma4 read a
    # transliterated hotel name and an Arabic date correctly where translategemma did not.
    ollama_translation_model: str = "gemma4:31b"
    ollama_embed_model: str = "bge-m3:latest"
    openai_model: str = "gpt-4o-mini"
    # Pictures in a PDF are described by this vision model, only when a question asks for them.
    # Empty shows the pictures without a description. The chat model is used so the GPU does not
    # have to swap models for it.
    ollama_image_model: str = "qwen3.8:27b"
    pdf_pictures_per_answer: int = Field(default=6, ge=1)
    max_upload_mb: int = Field(default=200, ge=1)
    # Each person's memory is two short lists of notes. The limits keep the memory small enough
    # to be read at the start of every chat. A full list is never trimmed by the platform: a new
    # note is refused until an old one is merged or removed.
    memory_profile_chars: int = Field(default=1375, ge=200)
    memory_notes_chars: int = Field(default=2200, ge=200)
    # A review of a person's recent chats runs after this many of their messages.
    memory_review_interval: int = Field(default=10, ge=1)
    pdf_ocr_engine: str = "paddleocr-vl"
    pdf_ocr_ollama_model: str = "qwen3.8:27b"
    pdf_ocr_ollama_fallback_model: str = "qwen3-vl:32b-instruct"
    pdf_ocr_python: str = ""
    pdf_ocr_device: str = "cpu"
    pdf_ocr_dpi: int = 150
    pdf_ocr_start_timeout_seconds: float = 900
    pdf_ocr_page_timeout_seconds: float = 600
    pdf_enrichment_enabled: bool = True
    litellm_master_key: str = Field(
        default="",
        repr=False,
        validation_alias=AliasChoices("LITELLM_MASTER_KEY", "NEXUS_LITELLM_MASTER_KEY"),
    )
    langsmith_api_key: str = Field(
        default="",
        repr=False,
        validation_alias=AliasChoices("LANGSMITH_API_KEY", "NEXUS_LANGSMITH_API_KEY"),
    )
    langsmith_project: str = Field(
        default="nexusai",
        validation_alias=AliasChoices("LANGSMITH_PROJECT", "NEXUS_LANGSMITH_PROJECT"),
    )
    langsmith_endpoint: str = Field(
        default="https://eu.api.smith.langchain.com",
        validation_alias=AliasChoices(
            "LANGSMITH_BASE_URL",
            "LANGSMITH_ENDPOINT",
            "NEXUS_LANGSMITH_ENDPOINT",
        ),
    )

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def ocr_python_path(self) -> Path:
        if self.pdf_ocr_python.strip():
            return Path(self.pdf_ocr_python.strip())
        return Path(__file__).resolve().parents[2] / ".ocr-venv" / "bin" / "python"

    @property
    def openai_configured(self) -> bool:
        return bool(self.openai_api_key.strip())

    @property
    def chat_provider(self) -> str:
        model = self.chat_model.strip()
        if "/" not in model:
            return "openai"
        return model.split("/", 1)[0]


@lru_cache
def get_settings() -> Settings:
    return Settings()
