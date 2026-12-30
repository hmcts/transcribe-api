import os
from functools import cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    API_PORT: int = 8080
    APP_URL: str
    AZURE_AD_CLIENT_ID: str
    AZURE_AD_TENANT_ID: str
    AZURE_GROK_API_KEY: str | None = None
    AZURE_GROK_ENDPOINT: str | None = None
    AZURE_OPENAI_API_KEY: str | None = None
    AZURE_OPENAI_ENDPOINT: str | None = None
    AZURE_SPEECH_KEY: str = ""
    AZURE_SPEECH_ENDPOINT: str = ""
    # Full Azure resource ID for the Speech resource — required when public network
    # access is disabled and Managed Identity auth must be used instead of API keys.
    # Format: /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<name>
    AZURE_SPEECH_RESOURCE_ID: str | None = None
    # With AZURE_SPEECH_KEY, for live translation against a key-enabled account (local only).
    AZURE_SPEECH_REGION: str | None = None
    # Azure Storage Configuration (uses Managed Identity)
    AZURE_STORAGE_ACCOUNT_NAME: str
    # Azurite only (local dev and PR previews): when set, storage is reached with this
    # instead of Managed Identity, and SAS URLs are signed with its account key. Never
    # set in deployed environments.
    AZURE_STORAGE_CONNECTION_STRING: str | None = None
    AZURE_STORAGE_CONTAINER_NAME: str
    AZURE_STORAGE_TRANSCRIPTION_CONTAINER: str
    DATABASE_CONNECTION_STRING: str
    ENVIRONMENT: str = "local"
    # Onboarding Override for Development Testing
    FORCE_ONBOARDING_DEV: bool = False
    # Override the default app roles (JSON dictionary of role value strings)
    AUTH_APPROLES: str | None = None
    # PR previews only: token-less requests authenticate as a fixed preview user
    # (domain/auth/token_auth.py). Refused unless ENVIRONMENT is "preview".
    AUTH_PREVIEW_USER_ENABLED: bool = False
    AUTH_PREVIEW_USER_ROLES: str | None = None
    # DIAAT-388: whether dictation is on. The default, used when the system_feature_flag row
    # ``dictation_enabled`` (set by a SystemAdministrator, DIAAT-392) does not exist. Off in
    # prod through the chart; hearing recordings are not affected (domain/feature_flags.py).
    DICTATION_ENABLED: bool = True
    # DIAAT-408: the defaults of the flags `async_upload_preparation` (POST /uploads stores the
    # original and answers at once; the worker transcodes it) and `long_recordings_enabled`
    # (recordings over 240 minutes, up to MAX_AUDIO_DURATION_SECONDS; takes effect only with
    # the first). Both off: behaviour is as before them. A system_feature_flag row set by a
    # SystemAdministrator overrides them (domain/feature_flags.py).
    ASYNC_UPLOAD_PREPARATION: bool = False
    LONG_RECORDINGS_ENABLED: bool = False
    # DIAAT-428: the default of the flag `multi_day_hearings` (adding a recording day to a hearing,
    # deleting one day of several, changing a day's date). Off until the web app is ready for it.
    MULTI_DAY_HEARINGS: bool = False
    # DIAAT-458: the default of the flag `transcript_announcements` (automated announcements in a
    # hearing transcript are recognised when it is read). Off: transcripts are returned as before.
    TRANSCRIPT_ANNOUNCEMENTS: bool = False
    # DIAAT-461: the default of the flag `feedback_reports` (reports of a problem or feedback from
    # inside BenchNotes).
    FEEDBACK_REPORTS: bool = False
    # DIAAT-531: the default of the flag `hearing_assistant` (a Judge asks about a hearing). See docs/ask-governance-gate.md:
    # tests/unit/test_ask_gate.py fails if a chart, a compose file or a workflow sets it before the sign-off is recorded.
    HEARING_ASSISTANT: bool = False
    # DIAAT-573: the default of the flag `live_translation`.
    LIVE_TRANSLATION: bool = False
    # DIAAT-575: what the translation service (transcribe_api/translation) translates with: `azure` (Azure Speech,
    # AZURE_SPEECH_ENDPOINT with the workload identity, or AZURE_SPEECH_KEY with AZURE_SPEECH_REGION) or `simulated`
    # (a scripted exchange, for local runs and PR previews, which have no Speech).
    TRANSLATION_BACKEND: Literal["azure", "simulated"] = "azure"
    # DIAAT-547: the default of the flag `redesign`, the one redesign switch: on, everyone gets the redesigned app; off,
    # everyone gets the app as it was before. The nine page flags follow it and have no setting of their own.
    REDESIGN: bool = False
    # DIAAT-547: the six flags that each need a sign-off first. Each is on only when its setting here is true AND
    # `redesign` is on (domain/feature_flags.SIGN_OFF_FLAGS). They are set per environment (a chart or the environment),
    # not by an administrator, once the sign-off is recorded. All off. `hearing_records` (durable notes and answers per
    # hearing, D30, D38) also does nothing in production until HEARING_RETENTION_AGREED; `union_roles` (D1);
    # `hearing_draft_routes` (D34); `transcript_export` (D8); `decision_tab` (D33);
    # `template_versioning` (D32).
    HEARING_RECORDS: bool = False
    UNION_ROLES: bool = False
    HEARING_DRAFT_ROUTES: bool = False
    TRANSCRIPT_EXPORT: bool = False
    DECISION_TAB: bool = False
    TEMPLATE_VERSIONING: bool = False
    # D38: set only once the retention rule for notes, decisions and exports exists (information governance, the
    # DPO and a judicial lead agree it). Until then `hearing_records` does nothing outside local, dev, test,
    # preview and aat. Deployment configuration only: no admin switch, no flag row.
    HEARING_RETENTION_AGREED: bool = False
    # DIAAT-461: how many days a feedback report and its screen recording are kept.
    FEEDBACK_RETENTION_DAYS: int = Field(default=30, ge=1, le=365)
    # DIAAT-373: signs the BenchNotes access token (domain/auth/app_token.py). Required
    # outside local and test (the API refuses to start without it): at least 32 characters.
    # Generate: python -c "import secrets; print(secrets.token_urlsafe(48))"
    APP_JWT_SIGNING_KEY: str | None = None
    # How long a BenchNotes token lives. A change to a user's assignments, and a
    # deactivation, reaches them at their next token (the web app mints a new one shortly
    # before expiry).
    APP_JWT_TTL_SECONDS: int = 300
    GOOGLE_APPLICATION_CREDENTIALS_JSON_OBJECT: str | None = None
    GOV_NOTIFY_API_KEY: str | None = None
    # DIAAT-398: the GOV.UK Notify templates of the access request emails (ids, not secrets).
    # "new access request" goes to the people who can approve it; "access request decided" to
    # the requester. Without a key nothing is sent (what would be is logged); a key with no
    # template id sends nothing for that email and says so in the log (domain/notify/access_request_emails.py).
    GOV_NOTIFY_TEMPLATE_ACCESS_REQUEST: str | None = None
    GOV_NOTIFY_TEMPLATE_ACCESS_DECIDED: str | None = None
    # DIAAT-357: the product team's inbox, also sent "new access request" (with a link to the app,
    # not to the approvals queue). Blank: only the approvers are.
    ACCESS_REQUEST_TEAM_EMAIL: str | None = None
    # JWT Verification Settings - Strict by default
    JWT_ENABLE_VERIFICATION: bool = True
    JWT_VERIFICATION_STRICT: bool = True
    DISABLE_FASTAPI_INSTRUMENTATION: bool = False
    LANGFUSE_PUBLIC_KEY: str | None = None
    LANGFUSE_SECRET_KEY: str | None = None
    LANGFUSE_HOST: str | None = None
    # When False (default), service endpoints returned to the frontend are rewritten
    # to the app's own domain so all Azure SDK traffic flows through the Caddy proxy.
    # Set True to let the frontend talk directly to Azure services.
    DIRECT_SDK_ACCESS: bool = False
    # SAS URL TTL configuration.
    # Download: 60 minutes balances security (short window) with usability (large files).
    # Upload: 120 minutes covers large courtroom audio files on slow connections.
    # Both are configurable per environment via App Service settings without code change.
    DOWNLOAD_URL_TTL_MINUTES: int = 60
    UPLOAD_URL_TTL_MINUTES: int = 120
    RUN_MIGRATIONS: bool = False
    # CORS configuration from infrastructure
    CORS_ALLOWED_ORIGINS: str | None = None
    # Transcription polling service configuration

    @field_validator("ENVIRONMENT", mode="before")
    @classmethod
    def normalise_environment(cls, v):
        """``Local``, ``LOCAL `` and ``local`` are one environment (the persona check
        normalises it the same way: they must not disagree)."""
        return v.strip().lower() if isinstance(v, str) else v

    def environment_is_set(self) -> bool:
        """Whether ENVIRONMENT came from the environment (or .env) and not from the default
        (``local``). A deployed process that lost its ENVIRONMENT must not be taken for a local one."""
        return "ENVIRONMENT" in self.model_fields_set

    @field_validator("LANGFUSE_HOST")
    @classmethod
    def validate_langfuse_host(cls, v):
        """Validate that only the approved Justice AI Unit Langfuse instance is used."""
        if not v:
            return v
        allowed_host = "https://langfuse-ai.justice.gov.uk"
        if v != allowed_host:
            error_msg = (
                f"Disallowed Langfuse host '{v}'. Only {allowed_host} is permitted. "
                f"This prevents accidental data leakage to unauthorized instances."
            )
            raise ValueError(error_msg)
        return v

    @model_validator(mode="after")
    def preview_user_only_in_preview(self):
        if self.AUTH_PREVIEW_USER_ENABLED and self.ENVIRONMENT.strip().lower() != "preview":
            raise ValueError(
                f"AUTH_PREVIEW_USER_ENABLED is set but ENVIRONMENT is '{self.ENVIRONMENT}'. "
                "The preview user bypasses sign-in and is only allowed when ENVIRONMENT=preview."
            )
        return self


class LocalSettings(Settings):
    """Settings class that loads from .env file for local development."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class ProductionSettings(Settings):
    """Settings class for production environments (no .env file)."""

    model_config = SettingsConfigDict(extra="ignore")


@cache
def get_settings(environment: str | None = None):
    """Get Settings instance with optional environment override.

    Args:
        environment: Override environment setting. If None, uses ENVIRONMENT env var or default.

    Returns:
        Settings: Configured settings instance.
    """
    # Handle None case for lru_cache compatibility
    env_key = (environment if environment is not None else os.getenv("ENVIRONMENT", "local")).strip().lower()

    # Choose the appropriate settings class based on environment
    # Use LocalSettings for local and test environments (allows .env file and mocked values)
    if env_key in ("local", "test"):
        return LocalSettings()
    else:
        return ProductionSettings(ENVIRONMENT=env_key)
