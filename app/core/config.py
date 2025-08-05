from pydantic_settings import BaseSettings
from typing import Optional


class Settings(BaseSettings):
    # Application
    app_name: str = "Slack Analytics Bot"
    app_version: str = "1.0.0"
    app_host: str = "0.0.0.0"
    app_port: int = 12000
    debug: bool = False
    
    # Database
    database_url: str = "sqlite:///./data/app_portfolio.db"
    
    # Slack
    slack_bot_token: str
    slack_signing_secret: str
    
    # OpenAI
    openai_api_key: str
    openai_model: str
    openai_proxy_url: str
    
    # LangSmith (Optional)
    langsmith_tracing: bool = False
    langsmith_endpoint: Optional[str] = None
    langsmith_api_key: Optional[str] = None
    langsmith_project: str = "slack-analytics-bot"
    
    class Config:
        env_file = ".env"
        case_sensitive = False


settings = Settings()