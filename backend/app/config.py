from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Optional


class Settings(BaseSettings):
    """
    Application configuration using Pydantic Settings.
    Environment variables are loaded from .env file.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore"
    )

    # Google Ads API Configuration (optional - can use onboarding flow instead)
    google_ads_developer_token: Optional[str] = None
    google_ads_client_id: Optional[str] = None
    google_ads_client_secret: Optional[str] = None
    google_ads_refresh_token: Optional[str] = None
    google_ads_customer_id: Optional[str] = None
    google_ads_login_customer_id: Optional[str] = None

    # API Configuration
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    api_cors_origins: str = "http://localhost:3000,http://localhost:5173"

    # Security - Optional API key for sync endpoint
    sync_api_key: Optional[str] = None

    # MCP connector for Claude (served at /api/mcp/<token>/mcp). Unset = disabled.
    mcp_connector_token: Optional[str] = None
    mcp_allowed_hosts: str = "marketing.brianborncamp.com,localhost:*,127.0.0.1:*"
    mcp_allowed_origins: str = "https://claude.ai,https://claude.com,https://marketing.brianborncamp.com,http://localhost:*"

    # Guardrails for max CPC changes queued through the connector (USD)
    bid_min: float = 0.01  # Google Ads' lowest allowed bid
    bid_max: float = 2.00
    bid_max_change_pct: Optional[float] = None  # unset = no cap on % change per adjustment
    bid_max_batch: Optional[int] = None  # unset = no limit on changes per request

    # Background Tasks
    shopify_sync_interval_minutes: int = 10  # How often to sync Shopify data (default: 10 minutes)

    @property
    def cors_origins_list(self) -> list[str]:
        """Parse CORS origins from comma-separated string."""
        return [origin.strip() for origin in self.api_cors_origins.split(",")]


# Global settings instance
def get_settings() -> Settings:
    """Get settings instance."""
    return Settings()


settings = get_settings()
