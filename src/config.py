"""Central configuration for Meridian.

All runtime knobs are read from environment variables (optionally via ``.env``) exactly once,
validated, and exposed as a frozen :class:`Settings` object through :func:`get_settings`.

Design notes
------------
* No secrets ever live in code. ``.env.example`` documents every variable; ``.env`` is gitignored.
* Paths default to the repository layout (``data/``, ``lakehouse/``, ``reports/``) and are
  resolved relative to the repository root so the same code works locally, in Docker and in CI.
* ``MERIDIAN_ENV=test`` points every artefact at a throw-away directory tree so that tests and
  idempotency checks never pollute the real lakehouse.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Final

try:  # pragma: no cover - import guard only
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None  # type: ignore[assignment]

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[1]

#: Valid values for ``MERIDIAN_ENV``.
VALID_ENVS: Final[frozenset[str]] = frozenset({"dev", "test", "ci", "prod"})


class ConfigError(RuntimeError):
    """Raised when the environment is not usable (bad path, unsupported env, ...)."""


def _load_dotenv_once() -> None:
    """Load ``.env`` from the repository root (never overriding real env vars)."""
    if load_dotenv is None:  # pragma: no cover
        return
    env_file = REPO_ROOT / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)


def _bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class Settings:
    """Immutable, validated view of the Meridian runtime configuration."""

    env: str
    repo_root: Path
    data_dir: Path
    raw_dir: Path
    lakehouse_dir: Path
    bronze_dir: Path
    silver_dir: Path
    gold_dir: Path
    metadata_dir: Path
    reports_dir: Path
    figures_dir: Path
    logs_dir: Path
    duckdb_path: Path
    dbt_project_dir: Path
    # Source of raw CSVs: "auto" (kagglehub -> manual cache), "kaggle" or "manual".
    raw_source: str
    #: Minimum number of physical CSV rows accepted per dataset (guards against truncated files).
    min_rows_ratio: float
    row_cap: int
    strict_contracts: bool
    checksum_sidecar: str
    supabase_url: str | None = field(default=None, repr=False)
    supabase_key: str | None = field(default=None, repr=False)
    hf_token: str | None = field(default=None, repr=False)
    hf_model_repo: str | None = field(default=None, repr=False)
    gemini_api_key: str | None = field(default=None, repr=False)
    ollama_host: str | None = field(default=None, repr=False)
    llm_provider: str = "auto"
    #: Root of the multi-workspace tree (Phase 7). ``None`` keeps the single-tenant behaviour:
    #: workspace paths are then resolved under ``data_dir / "workspaces"`` on demand, which is what
    #: the Olist demo workspace does. Nothing in the Olist pipeline reads this.
    workspaces_root: Path | None = None

    # ------------------------------------------------------------------ helpers
    @property
    def resolved_workspaces_root(self) -> Path:
        """Where workspace directories live, whether or not ``workspaces_root`` was set."""
        return self.workspaces_root or (self.data_dir / "workspaces")

    def ensure_dbt_profile(self) -> Path:
        """Make sure ``dbt_project/profiles.yml`` exists; return its path.

        The real profile is machine-local (gitignored) because it can point anywhere. A fresh
        clone therefore has no ``meridian`` target, and dbt dies with `Could not find profile named
        'meridian'` — which is what CI hit. The committed ``profiles.yml.ci`` is the portable
        equivalent, so seeding from it is safe: it reads the database path from the environment.
        """
        profile = self.dbt_project_dir / "profiles.yml"
        template = self.dbt_project_dir / "profiles.yml.ci"
        if not profile.is_file() and template.is_file():
            shutil.copy2(template, profile)
        return profile

    def ensure_dirs(self) -> None:
        """Create every directory the platform writes to (idempotent)."""
        for path in (
            self.data_dir,
            self.raw_dir,
            self.lakehouse_dir,
            self.bronze_dir,
            self.silver_dir,
            self.gold_dir,
            self.metadata_dir,
            self.reports_dir,
            self.figures_dir,
            self.logs_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)

    @property
    def is_test(self) -> bool:
        """True when running against the disposable test tree."""
        return self.env == "test"

    @property
    def has_supabase(self) -> bool:
        """True when both Supabase credentials are present."""
        return bool(self.supabase_url and self.supabase_key)

    @property
    def as_dict(self) -> dict[str, str]:
        """Serialisable view of the config (secrets redacted)."""
        out: dict[str, str] = {}
        for f in fields(self):
            value = getattr(self, f.name)
            if any(token in f.name for token in ("key", "token", "url", "host")) and value:
                out[f.name] = "***redacted***"
            else:
                out[f.name] = str(value)
        return out


def _resolve(env_name: str, default: Path, *, repo_root: Path) -> Path:
    raw = os.getenv(env_name)
    if not raw:
        return default
    path = Path(raw).expanduser()
    return path if path.is_absolute() else (repo_root / path)


def get_settings(env_override: str | None = None) -> Settings:
    """Build :class:`Settings` from the environment.

    Args:
        env_override: Force an environment name (``test`` / ``ci`` / ...). Mostly for tests.

    Raises:
        ConfigError: when ``MERIDIAN_ENV`` is not one of :data:`VALID_ENVS`.
    """
    _load_dotenv_once()
    env = (env_override or os.getenv("MERIDIAN_ENV", "dev")).strip().lower()
    if env not in VALID_ENVS:
        raise ConfigError(f"MERIDIAN_ENV={env!r} is invalid; expected one of {sorted(VALID_ENVS)}")

    repo_root = REPO_ROOT
    if env == "test":
        # Disposable tree rooted under data/_test so nothing leaks into the real lakehouse.
        root = repo_root / "data" / "_test"
    else:
        root = _resolve("MERIDIAN_DATA_DIR", repo_root / "data", repo_root=repo_root)

    data_dir = root
    lakehouse_dir = data_dir / "lakehouse"
    reports_dir = _resolve("MERIDIAN_REPORTS_DIR", repo_root / "reports", repo_root=repo_root)
    logs_dir = _resolve("MERIDIAN_LOGS_DIR", repo_root / "logs", repo_root=repo_root)

    raw_dir = _resolve("MERIDIAN_RAW_DIR", data_dir / "raw", repo_root=repo_root)
    settings = Settings(
        env=env,
        repo_root=repo_root,
        data_dir=data_dir,
        raw_dir=raw_dir,
        lakehouse_dir=lakehouse_dir,
        bronze_dir=lakehouse_dir / "bronze",
        silver_dir=lakehouse_dir / "silver",
        gold_dir=lakehouse_dir / "gold",
        metadata_dir=data_dir / "metadata",
        reports_dir=reports_dir,
        figures_dir=reports_dir / "figures",
        logs_dir=logs_dir,
        duckdb_path=Path(os.getenv("MERIDIAN_DUCKDB_PATH", str(lakehouse_dir / "meridian.duckdb"))),
        dbt_project_dir=_resolve("MERIDIAN_DBT_PROJECT_DIR", repo_root / "dbt_project", repo_root=repo_root),
        raw_source=os.getenv("MERIDIAN_RAW_SOURCE", "auto").strip().lower(),
        min_rows_ratio=float(os.getenv("MERIDIAN_MIN_ROWS_RATIO", "0.90")),
        row_cap=int(os.getenv("MERIDIAN_ROW_CAP", "500")),
        strict_contracts=_bool_env("MERIDIAN_STRICT_CONTRACTS", True),
        checksum_sidecar=".sha256",
        supabase_url=os.getenv("SUPABASE_URL") or None,
        supabase_key=os.getenv("SUPABASE_KEY") or None,
        hf_token=os.getenv("HF_TOKEN") or None,
        hf_model_repo=os.getenv("HF_MODEL_REPO") or None,
        gemini_api_key=os.getenv("GEMINI_API_KEY") or None,
        ollama_host=os.getenv("OLLAMA_HOST") or None,
        llm_provider=os.getenv("MERIDIAN_LLM_PROVIDER", "auto").strip().lower(),
        workspaces_root=Path(os.environ["MERIDIAN_WORKSPACES_DIR"])
        if os.getenv("MERIDIAN_WORKSPACES_DIR")
        else None,
    )
    if settings.raw_source not in {"auto", "kaggle", "manual"}:
        raise ConfigError(f"MERIDIAN_RAW_SOURCE={settings.raw_source!r} must be auto|kaggle|manual")
    return settings


__all__ = ["ConfigError", "REPO_ROOT", "Settings", "VALID_ENVS", "get_settings"]
