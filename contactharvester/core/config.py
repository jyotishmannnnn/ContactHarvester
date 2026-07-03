"""Typed configuration loading/saving backed by ``config.yaml``.

The config is loaded into nested dataclasses for attribute access and type
hints, and can be written back (used by the Settings page in the GUI).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"


@dataclass
class AppConfig:
    name: str = "ContactHarvester"
    data_dir: str = "data"
    db_file: str = "contacts.sqlite"


@dataclass
class NetworkConfig:
    timeout: int = 20
    max_retries: int = 3
    retry_backoff: float = 1.5
    rate_limit_per_domain: float = 1.0
    global_concurrency: int = 8
    respect_robots: bool = True
    verify_ssl: bool = True
    user_agents: list[str] = field(default_factory=list)


@dataclass
class SearchConfig:
    engines: list[str] = field(default_factory=lambda: ["duckduckgo", "bing"])
    results_per_engine: int = 20
    max_sites_to_visit: int = 40
    crawl_depth: int = 1
    rank_results: bool = True
    prefer_sources: list[str] = field(default_factory=list)
    avoid_sources: list[str] = field(default_factory=list)
    min_result_score: float = -10.0


@dataclass
class CrawlConfig:
    priority_keywords: list[str] = field(default_factory=list)
    skip_keywords: list[str] = field(default_factory=list)
    company_pages_only: bool = True   # skip blog/news/tag pages unless enabled
    follow_pdfs: bool = True
    follow_directories: bool = True   # jump from listicles to real company sites
    max_external_companies: int = 40  # global cap on directory-discovered sites
    max_pages_per_site: int = 12


@dataclass
class EmailConfig:
    validate: bool = True
    smtp_check: bool = False
    smtp_timeout: int = 8
    smtp_from: str = "verify@example.com"
    infer_patterns: bool = True
    common_mailboxes: list[str] = field(default_factory=list)
    role_mailboxes: list[str] = field(default_factory=list)


@dataclass
class LoggingConfig:
    level: str = "INFO"
    file: str = "contactharvester.log"
    console: bool = True


@dataclass
class ExportConfig:
    default_format: str = "csv"
    output_dir: str = "exports"


@dataclass
class Config:
    app: AppConfig = field(default_factory=AppConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    crawl: CrawlConfig = field(default_factory=CrawlConfig)
    email: EmailConfig = field(default_factory=EmailConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    export: ExportConfig = field(default_factory=ExportConfig)

    _source_path: Path = field(default=DEFAULT_CONFIG_PATH, repr=False)

    # --- derived paths -------------------------------------------------
    @property
    def data_path(self) -> Path:
        p = Path(self.app.data_dir)
        return p if p.is_absolute() else PROJECT_ROOT / p

    @property
    def db_path(self) -> Path:
        return self.data_path / self.app.db_file

    @property
    def log_path(self) -> Path:
        return self.data_path / self.logging.file

    @property
    def export_path(self) -> Path:
        p = Path(self.export.output_dir)
        return p if p.is_absolute() else PROJECT_ROOT / p

    def ensure_dirs(self) -> None:
        self.data_path.mkdir(parents=True, exist_ok=True)
        self.export_path.mkdir(parents=True, exist_ok=True)

    # --- serialization -------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for f in dataclasses.fields(self):
            if f.name.startswith("_"):
                continue
            value = getattr(self, f.name)
            out[f.name] = dataclasses.asdict(value) if dataclasses.is_dataclass(value) else value
        return out

    def save(self, path: str | Path | None = None) -> None:
        target = Path(path) if path else self._source_path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8") as fh:
            yaml.safe_dump(self.to_dict(), fh, sort_keys=False, allow_unicode=True)


def _build_section(cls, data: dict[str, Any] | None):
    data = data or {}
    valid = {f.name for f in dataclasses.fields(cls)}
    return cls(**{k: v for k, v in data.items() if k in valid})


def load_config(path: str | Path | None = None) -> Config:
    """Load configuration from YAML, falling back to defaults for missing keys."""
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    raw: dict[str, Any] = {}
    if cfg_path.exists():
        with cfg_path.open("r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}

    cfg = Config(
        app=_build_section(AppConfig, raw.get("app")),
        network=_build_section(NetworkConfig, raw.get("network")),
        search=_build_section(SearchConfig, raw.get("search")),
        crawl=_build_section(CrawlConfig, raw.get("crawl")),
        email=_build_section(EmailConfig, raw.get("email")),
        logging=_build_section(LoggingConfig, raw.get("logging")),
        export=_build_section(ExportConfig, raw.get("export")),
    )
    cfg._source_path = cfg_path
    return cfg
