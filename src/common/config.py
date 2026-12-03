"""
Central, validated configuration for every Aegis component.

All environment variables are read here and nowhere else. Values are validated at import time,
so a malformed or insecure deployment fails fast at startup instead of mid-request.
"""

from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["development", "test", "staging", "production"]
_ENV_ALIASES = {"dev": "development", "local": "development", "prod": "production", "stage": "staging"}


class AppSettings(BaseSettings):
    """Application-wide configuration settings and risk thresholds."""

    # Application & Infrastructure Metadata
    app_name: str = "aegis-underwrite"
    modal_volume_name: str = "aegis-underwrite-volume"
    environment: Environment = Field(default="development", description="Deployment environment")
    log_level: str = Field(default="INFO", description="Root log level (DEBUG, INFO, WARNING, ...)")

    # Deprecated shared keys are retained only for configuration compatibility. Human APIs
    # authenticate with JWT and never consult these values.
    master_api_key: SecretStr = Field(default=SecretStr("MASTER_API_KEY"), description="Admin key")
    underwriter_api_key: SecretStr = Field(
        default=SecretStr("UNDERWRITER_API_KEY"), description="Underwriter key (may run underwriting)"
    )
    auditor_api_key: SecretStr = Field(
        default=SecretStr("AUDITOR_API_KEY"), description="Read-only compliance/audit key"
    )

    # Individual identity and step-up authentication
    auth_jwt_issuer: str | None = Field(default=None, description="Exact expected JWT issuer")
    auth_jwt_audience: str | None = Field(default=None, description="Expected API audience")
    auth_jwt_secret: SecretStr | None = Field(
        default=None, description="Local/test HS256 secret only; never use in staging/production"
    )
    auth_jwks_url: str | None = Field(
        default=None, description="OIDC JWKS endpoint; required outside local/test"
    )
    mfa_max_age_seconds: int = Field(
        default=300, ge=30, le=3600, description="Maximum age of a step-up MFA authentication"
    )
    allow_legacy_api_keys: bool = Field(
        default=False,
        description="Reserved compatibility switch; human workflow routes always require JWT",
    )

    # Frontend Decoupling & Security
    allowed_origins: list[str] = Field(
        default=["http://localhost:3000"], description="CORS allowed origins (JSON list in env)"
    )
    enable_docs: bool | None = Field(
        default=None, description="Expose /docs and /openapi.json. Defaults to off in production."
    )
    rate_limit_per_minute: int = Field(
        default=30, ge=1, description="Per-identity limit on underwriting calls (per container)"
    )
    max_upload_mb: float = Field(default=10.0, gt=0, le=50, description="Max uploaded document size")
    max_document_pages: int = Field(
        default=10, ge=1, le=20, description="Maximum rendered pages per vision extraction"
    )
    clamav_host: str | None = Field(default=None, description="ClamAV daemon host; required in staging/production")
    clamav_port: int = Field(default=3310, ge=1, le=65535, description="ClamAV daemon TCP port")
    clamav_timeout_seconds: float = Field(default=10.0, gt=0, le=60, description="ClamAV scan timeout")
    sanctions_provider_mode: Literal["local_watchlist", "opensanctions"] = "local_watchlist"
    opensanctions_base_url: str | None = None
    opensanctions_api_key: SecretStr | None = None
    sanctions_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    sanctions_match_threshold: float = Field(default=0.85, gt=0, le=1)
    sanctions_potential_match_threshold: float = Field(default=0.65, gt=0, le=1)
    fraud_provider_mode: Literal["local_forensics", "rest"] = "local_forensics"
    fraud_provider_base_url: str | None = None
    fraud_provider_api_key: SecretStr | None = None
    fraud_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    fraud_confirmed_threshold: float = Field(default=0.80, gt=0, le=1)
    fraud_review_threshold: float = Field(default=0.40, gt=0, le=1)
    fraud_velocity_lookback_days: int = Field(default=90, ge=1, le=365)
    fraud_velocity_case_threshold: int = Field(default=3, ge=1, le=100)
    ubo_provider_mode: Literal["local_graph", "rest"] = "local_graph"
    ubo_provider_base_url: str | None = None
    ubo_provider_api_key: SecretStr | None = None
    ubo_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    document_retention_days: int = Field(
        default=90, ge=1, le=90,
        description="Days to retain source documents and extraction candidates (maximum 90)",
    )
    vision_timeout_seconds: float = Field(
        default=540.0, gt=0, description="Vision extraction timeout, including Modal cold start"
    )

    # Private Neon Object Storage (S3-compatible)
    neon_storage_bucket: str | None = Field(
        default=None, description="Private Neon Object Storage bucket for uploaded documents"
    )
    aws_endpoint_url_s3: str | None = Field(
        default=None, description="Neon S3-compatible endpoint URL"
    )
    aws_access_key_id: SecretStr | None = Field(default=None, description="Neon storage access key")
    aws_secret_access_key: SecretStr | None = Field(
        default=None, description="Neon storage secret key"
    )
    aws_region: str | None = Field(default=None, description="Neon Object Storage region")

    # Transactional outbox delivery
    outbox_webhook_url: SecretStr | None = Field(
        default=None, description="Optional HTTPS endpoint for transactional outbox events"
    )

    # Decision persistence (audit ledger)
    database_url: SecretStr | None = Field(
        default=None,
        description=(
            "PostgreSQL DSN (Neon in production), e.g. "
            "postgresql://user:pass@host/db?sslmode=require. Required by the API gateway; "
            "optional only for GPU/training containers, which never open the ledger."
        ),
    )
    db_pool_min_size: int = Field(default=1, ge=0, le=20, description="Connections kept open per container")
    db_pool_max_size: int = Field(default=5, ge=1, le=50, description="Max connections per container")
    db_command_timeout_seconds: float = Field(default=10.0, gt=0, description="Per-query timeout")

    # LLM advisory review
    llm_review_enabled: bool = Field(
        default=True, description="Ask the vLLM worker for an advisory second opinion"
    )
    llm_timeout_seconds: float = Field(default=300.0, gt=0, description="Incl. GPU cold start")

    # Compute & Hardware Selection
    use_gpu: bool = True
    gpu_type: str = "A10G"
    cpu_cores: float = 2.0
    memory_mb: int = 16384

    # Agentic Models & Modalities
    base_model_name: str = "Qwen/Qwen2.5-1.5B-Instruct"
    vision_model_name: str = Field(
        default="Qwen/Qwen2-VL-7B-Instruct",
        description="Vision-language model used to extract unverified financial figure candidates",
    )
    vision_gpu_type: str = Field(
        default="L40S",
        description="GPU for the vision worker. Qwen2-VL-7B needs ~16.5 GB for weights alone, so a "
        "24 GB A10G leaves too little for multi-page image context; L40S has 48 GB.",
    )
    lora_output_dir: str = "/vol/lora_adapters"

    # Offline dataset generation (src/training/dataset_generator.py)
    groq_api_key: SecretStr | None = None
    groq_model: str = "openai/gpt-oss-20b"

    # External Microservices
    vector_db_url: str | None = Field(default=None, description="Reserved: GraphRAG knowledge base")

    # Business Underwriting Thresholds (policy - change only with credit-policy sign-off)
    max_dti_threshold: float = Field(default=0.43, gt=0, le=1)
    min_dscr_threshold: float = Field(default=1.25, gt=0)
    min_liquidity_months: float = Field(default=6.0, ge=0)
    max_fraud_probability: float = Field(default=0.15, ge=0, le=1)
    max_ltv_threshold: float = Field(default=0.80, gt=0, le=1.5)
    # Verified income below this fraction of stated income is a severe misrepresentation.
    severe_income_shortfall_ratio: float = Field(default=0.75, gt=0, le=1)
    # Verified income below this fraction of stated income raises an anomaly flag.
    income_mismatch_flag_ratio: float = Field(default=0.85, gt=0, le=1)
    # Document tampering score above this raises an anomaly flag.
    tampering_flag_threshold: float = Field(default=0.15, ge=0, le=1)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # Unknown keys (e.g. HF_TOKEN in .env) are ignored instead of silently attached.
        extra="ignore",
        # Validation errors must never echo raw inputs: they include API keys and DATABASE_URL.
        hide_input_in_errors=True,
    )

    @field_validator("environment", mode="before")
    @classmethod
    def _normalise_environment(cls, value: object) -> object:
        if isinstance(value, str):
            lowered = value.strip().lower()
            return _ENV_ALIASES.get(lowered, lowered)
        return value

    @field_validator("database_url", mode="before")
    @classmethod
    def _blank_database_url_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator(
        "neon_storage_bucket",
        "aws_endpoint_url_s3",
        "aws_region",
        "clamav_host",
        mode="before",
    )
    @classmethod
    def _blank_storage_setting_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("aws_access_key_id", "aws_secret_access_key", mode="before")
    @classmethod
    def _blank_storage_secret_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("outbox_webhook_url", mode="before")
    @classmethod
    def _blank_outbox_webhook_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _validate_database(self) -> "AppSettings":
        if self.database_url is not None:
            dsn = self.database_url.get_secret_value()
            if not dsn.startswith(("postgresql://", "postgres://")):
                # Do not echo the DSN: it contains the password.
                raise ValueError("DATABASE_URL must start with postgresql:// or postgres://.")
        elif self.is_production:
            raise ValueError(
                "DATABASE_URL is required in production: the decision ledger is PostgreSQL only."
            )
        if self.db_pool_min_size > self.db_pool_max_size:
            raise ValueError("DB_POOL_MIN_SIZE must not exceed DB_POOL_MAX_SIZE.")
        storage_values = (
            self.neon_storage_bucket,
            self.aws_endpoint_url_s3,
            self.aws_access_key_id,
            self.aws_secret_access_key,
            self.aws_region,
        )
        if any(value is not None for value in storage_values) and not all(
            value is not None for value in storage_values
        ):
            raise ValueError(
                "Neon Object Storage requires NEON_STORAGE_BUCKET, AWS_ENDPOINT_URL_S3, "
                "AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and AWS_REGION together."
            )
        if self.aws_endpoint_url_s3 is not None and not self.aws_endpoint_url_s3.startswith("https://"):
            raise ValueError("AWS_ENDPOINT_URL_S3 must use HTTPS.")
        return self

    @model_validator(mode="after")
    def _validate_security(self) -> "AppSettings":
        if self.sanctions_potential_match_threshold >= self.sanctions_match_threshold:
            raise ValueError("The potential match threshold must be lower than the match threshold.")
        if self.fraud_review_threshold >= self.fraud_confirmed_threshold:
            raise ValueError("The fraud review threshold must be lower than the confirmed threshold.")
        if self.fraud_provider_base_url:
            url = urlsplit(self.fraud_provider_base_url)
            if (
                url.scheme != "https" or not url.hostname or url.username or url.password
                or url.query or url.fragment
            ):
                raise ValueError("FRAUD_PROVIDER_BASE_URL must be an HTTPS URL without credentials or query.")
        if self.ubo_provider_base_url:
            url = urlsplit(self.ubo_provider_base_url)
            if (
                url.scheme != "https" or not url.hostname or url.username or url.password
                or url.query or url.fragment
            ):
                raise ValueError("UBO_PROVIDER_BASE_URL must be an HTTPS URL without credentials or query.")
        if self.outbox_webhook_url is not None:
            webhook = urlsplit(self.outbox_webhook_url.get_secret_value())
            if (
                webhook.scheme != "https"
                or not webhook.hostname
                or webhook.username
                or webhook.password
                or webhook.query
                or webhook.fragment
            ):
                raise ValueError(
                    "OUTBOX_WEBHOOK_URL must be an HTTPS URL without credentials or query."
                )
        if self.opensanctions_base_url and not self.opensanctions_base_url.startswith("https://"):
            raise ValueError("OPENSANCTIONS_BASE_URL must use HTTPS.")
        jwt_configured = any(
            (self.auth_jwt_issuer, self.auth_jwt_audience, self.auth_jwt_secret, self.auth_jwks_url)
        )
        if jwt_configured and (not self.auth_jwt_issuer or not self.auth_jwt_audience):
            raise ValueError("AUTH_JWT_ISSUER and AUTH_JWT_AUDIENCE are required with JWT auth.")
        if self.auth_jwt_secret is not None and self.auth_jwks_url is not None:
            raise ValueError("Configure either AUTH_JWT_SECRET or AUTH_JWKS_URL, not both.")

        if self.environment in ("staging", "production"):
            if self.auth_jwt_secret is not None or not self.auth_jwks_url:
                raise ValueError("Staging/production require asymmetric OIDC JWKS authentication.")
            if not self.auth_jwt_issuer or not self.auth_jwt_issuer.startswith("https://"):
                raise ValueError("Staging/production require an HTTPS AUTH_JWT_ISSUER.")
            if not self.auth_jwks_url.startswith("https://"):
                raise ValueError("Staging/production require an HTTPS AUTH_JWKS_URL.")
            if self.allow_legacy_api_keys:
                raise ValueError("Legacy API keys cannot be enabled in staging/production.")
            if "*" in self.allowed_origins:
                raise ValueError("ALLOWED_ORIGINS must not contain '*' outside development.")
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def docs_enabled(self) -> bool:
        return self.enable_docs if self.enable_docs is not None else not self.is_production

    @property
    def document_storage_configured(self) -> bool:
        return self.neon_storage_bucket is not None


# Global singleton instance for clean imports across the project
settings = AppSettings()
