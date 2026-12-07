"""配置管理模块：通过 pydantic-settings 从环境变量或 .env 文件加载系统配置。"""

from pathlib import Path
from typing import Literal, get_args

from pydantic import Field, PositiveInt, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


DataProvider = Literal["baostock", "akshare", "tushare", "tickflow"]
DATA_PROVIDERS = get_args(DataProvider)
BAOSTOCK_DB_PATH = "data/sequoia_v2.db"
DEFAULT_DB_PATH = "data/sequoia_v2_tickflow.db"


class Settings(BaseSettings):
    db_path: str = DEFAULT_DB_PATH
    start_date: str = "2024-01-01"
    data_provider: DataProvider = "tickflow"
    data_provider_fallbacks: list[DataProvider] = Field(default_factory=list)
    data_provider_timeout_seconds: PositiveInt = 240
    data_run_timeout_seconds: PositiveInt = 600
    data_min_daily_coverage: float = Field(default=0.9, gt=0, le=1)
    tushare_token: SecretStr | None = None
    feishu_webhook_url: str = Field(repr=False)
    strategy_webhooks: dict[str, str] = Field(default_factory=dict, repr=False)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",  # <--- 加上这一行！让 Pydantic 放行未定义的变量
        hide_input_in_errors=True,
    )

    @model_validator(mode="after")
    def validate_data_providers(self) -> "Settings":
        order = self.provider_order()
        if len(order) != len(set(order)):
            raise ValueError("主数据源和备用数据源不得重复")
        if "tushare" in order:
            self.require_tushare_token()
        return self

    def provider_order(self) -> list[DataProvider]:
        return [self.data_provider, *self.data_provider_fallbacks]

    def require_tushare_token(self) -> str:
        if self.tushare_token is None or not self.tushare_token.get_secret_value().strip():
            raise ValueError("启用 Tushare 需要设置 TUSHARE_TOKEN")
        return self.tushare_token.get_secret_value().strip()

    def database_path(self, provider: DataProvider | None = None) -> str:
        if provider is None:
            provider = self.data_provider
        if provider == self.data_provider and "db_path" in self.model_fields_set:
            using_old_default = (
                provider == "tickflow"
                and "data_provider" not in self.model_fields_set
                and Path(self.db_path) == Path(BAOSTOCK_DB_PATH)
            )
            if not using_old_default:
                return self.db_path
        if provider == "baostock":
            return BAOSTOCK_DB_PATH
        if provider == "tickflow":
            return DEFAULT_DB_PATH
        return f"data/sequoia_v2_{provider}.db"

    @classmethod
    def settings_customise_sources(cls, settings_cls, **kwargs):  # type: ignore[override]
        """扩展配置源，支持从环境变量中扫描 STRATEGY_WEBHOOK_ 前缀的键。"""
        from pydantic_settings import EnvSettingsSource
        import os

        sources = super().settings_customise_sources(settings_cls, **kwargs)

        # 扫描环境变量，将 STRATEGY_WEBHOOK_<KEY> 收集到 strategy_webhooks
        prefix = "STRATEGY_WEBHOOK_"
        webhooks: dict[str, str] = {}
        for key, value in os.environ.items():
            if key.upper().startswith(prefix):
                strategy_key = key[len(prefix):].lower()
                webhooks[strategy_key] = value

        # 注入到初始化数据中（通过 init_kwargs source）
        if webhooks:
            original_init = kwargs.get("init_settings")
            # 直接在 env 层注入，通过 model_post_init 处理
            os.environ.setdefault("_STRATEGY_WEBHOOKS_PARSED", "1")
            # 存储解析结果供 model_validator 使用
            cls._parsed_strategy_webhooks = webhooks

        return sources

    def model_post_init(self, __context: object) -> None:
        """初始化后合并 STRATEGY_WEBHOOK_ 前缀的环境变量到 strategy_webhooks。"""
        import os

        prefix = "STRATEGY_WEBHOOK_"
        webhooks: dict[str, str] = dict(self.strategy_webhooks)
        for key, value in os.environ.items():
            if key.upper().startswith(prefix):
                strategy_key = key[len(prefix):].lower()
                webhooks[strategy_key] = value

        # 使用 object.__setattr__ 绕过 pydantic 的不可变保护
        object.__setattr__(self, "strategy_webhooks", webhooks)

    def get_webhook_url(self, webhook_key: str) -> str:
        """
        根据 webhook_key 返回对应的 Webhook URL。

        优先从 strategy_webhooks 查找，找不到则 fallback 到 feishu_webhook_url。

        Args:
            webhook_key: 策略标识，如 'ma_volume'、'breakout'。

        Returns:
            对应的 Webhook URL 字符串。
        """
        return self.strategy_webhooks.get(webhook_key.lower(), self.feishu_webhook_url)


_settings: Settings | None = None


def get_settings() -> Settings:
    """返回全局 Settings 单例。

    首次调用时从环境变量或 .env 文件加载配置。
    若必填字段（feishu_webhook_url）缺失，抛出 pydantic_core.ValidationError。

    Returns:
        Settings: 全局唯一的配置实例。

    Raises:
        pydantic_core.ValidationError: 当必填字段缺失或字段类型不匹配时抛出。
    """
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings
