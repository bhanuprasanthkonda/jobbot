"""Settings, profile resolution, and the models.yaml schema."""

from __future__ import annotations

import os
import re
import shutil
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, Field, field_validator

REPO = Path(__file__).resolve().parent.parent
CONFIG_DIR = REPO / "config"
PROFILES_DIR = REPO / "profiles"


DEFAULT_SOURCES = {
    "greenhouse": True, "lever": True, "ashby": True, "smartrecruiters": True, "workday": True,
    "workable": True, "bamboohr": True, "adzuna": True, "jsearch": True, "linkedin": False, "indeed": False,
}  # fmt: skip
BROWSER_SOURCES = ("linkedin", "indeed")


def resolve_vault(path: str | Path) -> Path:
    """~ expanded; a relative vault_path (the bundled default, "vault") is relative to the repo."""
    p = Path(path).expanduser()
    return p if p.is_absolute() else REPO / p


class Settings(BaseModel):
    vault_path: Path

    @field_validator("vault_path", mode="after")
    @classmethod
    def _vault(cls, v: Path) -> Path:
        return resolve_vault(v)

    default_profile: str = "example"
    score_threshold: int = 60
    confirm_before_submit: bool = True
    allow_opus: bool = False
    port: int = 8787
    notify: bool = True  # macOS notification (osascript) at the end of `jobbot run`
    digest_dir: str = "Jobs/{profile}"  # under vault_path; {profile} is the profile name
    share: bool = False  # S6: bind 0.0.0.0 (Tailscale) instead of 127.0.0.1-only; needs dashboard_password
    dashboard_password: str | None = None  # scrypt hash (jobbot.web.auth.hash_password); needed if share=true
    dashboard_url: str | None = None  # digest Link base, e.g. http://<tailscale-name>:8787; default localhost
    # S8: the one ON/OFF switch per discovery source (per-profile override: criteria.yaml `sources:`).
    # LinkedIn/Indeed are off but their adapters stay - flip the flag to bring them back.
    sources: dict[str, bool] = Field(default_factory=lambda: dict(DEFAULT_SOURCES))
    max_companies_per_run: int = 400  # round-robin budget over the `companies` table per discover run
    # P3a apply-with-bot: one worker per profile, serial, this many per worker run, this far apart
    max_applications_per_run: int = 5
    min_seconds_between: int = 90
    # Recruiter email drafts (`jobbot draft-email`): off by default. Drafts are .eml files on disk;
    # jobbot has no code that sends mail - you open the draft in your mail app and send it yourself.
    recruiter_drafts: bool = False

    def dashboard_url_or_default(self) -> str:
        return (self.dashboard_url or f"http://127.0.0.1:{self.port}").rstrip("/")


def settings_path() -> Path:
    # JOBBOT_SETTINGS points a worktree/test run at a different settings.yaml (vault copy, temp digest dir)
    return Path(os.environ.get("JOBBOT_SETTINGS") or CONFIG_DIR / "settings.yaml")


# --- vault-backed config ---------------------------------------------------------------------
# The user-editable shared files live in the vault, <vault>/Config/<name>, and nowhere else: they
# are preferences, not code, so they're never committed. config/defaults/<name> (tracked) only
# seeds a vault that doesn't have the file yet. config/settings.yaml stays as the bootstrap - it
# names the vault - and <vault>/Config/settings.yaml is layered on top of it (vault wins).
VAULT_CONFIG_FILES = ("settings.yaml", "sources.yaml", "companies_manual.yaml")
DEFAULTS_DIR = CONFIG_DIR / "defaults"


def _bootstrap_settings(path: Path | None = None) -> dict:
    return yaml.safe_load((path or settings_path()).read_text()) or {}


def config_path(name: str, vault_path: Path | None = None) -> Path:
    """<vault>/Config/<name>, created from config/defaults/<name> the first time it's asked for.
    Reads and writes both use this, so the vault copy is the only copy."""
    vault_path = vault_path or resolve_vault(_bootstrap_settings()["vault_path"])
    f = vault_path / "Config" / name
    if not f.exists():
        f.parent.mkdir(parents=True, exist_ok=True)
        if (DEFAULTS_DIR / name).exists():
            shutil.copy(DEFAULTS_DIR / name, f)
        else:
            f.write_text("")
    return f


def config_stamp(vault_path: Path) -> tuple:
    """mtimes of the bootstrap + every vault config file; changes when any of them is edited."""
    files = [settings_path(), *(vault_path / "Config" / n for n in VAULT_CONFIG_FILES)]
    return tuple((str(f), f.stat().st_mtime_ns) for f in files if f.exists())


def apply_vault_overlay(base: Settings) -> Settings:
    """base (the bootstrap settings) with <vault>/Config/settings.yaml on top."""
    overlay = yaml.safe_load(config_path("settings.yaml", base.vault_path).read_text()) or {}
    overlay.pop("vault_path", None)  # the vault can't relocate itself
    return Settings.model_validate(base.model_dump() | overlay)


def load_settings(path: Path | None = None) -> Settings:
    return apply_vault_overlay(Settings.model_validate(_bootstrap_settings(path)))


class LiveSettings:
    """Settings that re-read themselves when any config file changes on disk - the dashboard
    calls `current()` per request (a few stat() calls), so an edit in Obsidian or a
    `jobbot sources enable` is picked up without a restart. `jobbot run` loads once per run."""

    def __init__(self, initial: Settings):
        self.settings = initial
        self._stamp = config_stamp(initial.vault_path)

    def current(self) -> Settings:
        stamp = config_stamp(self.settings.vault_path)
        if stamp != self._stamp:
            self._stamp = stamp
            self.settings = apply_vault_overlay(self.settings)
        return self.settings


def vault_config_readme(vault_path: Path) -> Path:
    """Drop a README next to the vault config files (once) so they're self-explaining in Obsidian."""
    readme = vault_path / "Config" / "README.md"
    if not readme.exists():
        readme.parent.mkdir(parents=True, exist_ok=True)
        readme.write_text(
            "# jobbot config\n\nThe only copy of these settings - nothing here is in git. `jobbot run`"
            " reads them at the start of every run; the dashboard re-reads whenever a file changes."
            " Edit them here, or use the dashboard / `jobbot sources enable|disable` /"
            " `jobbot companies add`, which write here.\n\n"
            "- `settings.yaml` - preferences layered over the repo's config/settings.yaml"
            " (score_threshold, sources on/off, max_companies_per_run, notify, ...).\n"
            "- `sources.yaml` - per-source tuning, blocklist, hand-pinned company boards.\n"
            "- `companies_manual.yaml` - companies to watch.\n"
        )
    return readme


_SOURCES_LINE = re.compile(r"^sources:.*$", re.M)


def set_source_switch(name: str, on: bool, path: Path | None = None) -> dict[str, bool]:
    """Flips one `sources:` flag in settings.yaml in place. The block is kept as a single
    flow-style line so this is a one-line regex swap that leaves every comment in the file
    alone (yaml.safe_dump of the whole file would drop them). Returns the new map."""
    path = path or config_path("settings.yaml")
    text = path.read_text()
    sources = dict(DEFAULT_SOURCES) | (yaml.safe_load(text).get("sources") or {})
    if name not in sources:
        raise KeyError(f"unknown source '{name}'; known: {', '.join(sources)}")
    sources[name] = on
    flow = yaml.safe_dump(sources, default_flow_style=True, width=10_000, sort_keys=False).strip()
    line = f"sources: {flow}"
    if _SOURCES_LINE.search(text):
        text = _SOURCES_LINE.sub(line, text, count=1)
    else:
        text = text.rstrip() + "\n" + line + "\n"
    path.write_text(text)
    return sources


def effective_sources(settings: Settings, criteria: CriteriaConfig) -> dict[str, bool]:
    """settings.sources with the profile's criteria.yaml `sources:` overrides on top."""
    return dict(DEFAULT_SOURCES) | settings.sources | criteria.sources


class ProviderCfg(BaseModel):
    type: Literal["openai_compat", "anthropic", "claude_code"]
    base_url: str | None = None
    api_key_env: str | None = None
    local: bool = False  # free + on this machine; the only kind used in local_only


class ModelCfg(BaseModel):
    provider: str
    model: str  # "auto" = ask a local endpoint what is loaded
    max_tokens: int = 800
    price_in: float = 0.0  # USD per 1M tokens
    price_out: float = 0.0
    price_cached_in: float | None = None
    prompt_cache: bool = False
    enabled: bool = True

    @property
    def paid(self) -> bool:
        return self.price_in > 0 or self.price_out > 0


class Budgets(BaseModel):
    daily_usd_cap: float = 2.0
    warn_usd: float = 1.0


class ModelsConfig(BaseModel):
    mode: Literal["local_only", "hybrid", "cloud"] = "local_only"
    providers: dict[str, ProviderCfg]
    models: dict[str, ModelCfg]
    tasks: dict[str, list[str]]
    budgets: Budgets = Field(default_factory=Budgets)


# A profile's models.yaml replaces the defaults entirely, so one written before a task existed has
# no ladder for it: borrow a sibling task's (cover letters: the screening-answers model; reply
# classification: the confirmation-page classifier, same short-text JSON job).
BORROWED_LADDERS = {"cover_letter": "screening_answers", "classify_reply": "is_confirmation_page"}


def load_models_config(path: Path) -> ModelsConfig:
    cfg = ModelsConfig.model_validate(yaml.safe_load(path.read_text()))
    for task, donor in BORROWED_LADDERS.items():
        if task not in cfg.tasks and donor in cfg.tasks:
            cfg.tasks[task] = list(cfg.tasks[donor])
    return cfg


class Profile(BaseModel):
    """Everything user-specific lives under profiles/<name>/."""

    name: str
    dir: Path

    @property
    def data_dir(self) -> Path:
        return self.dir / "data"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobbot.db"

    @property
    def models_path(self) -> Path:
        own = self.dir / "models.yaml"
        return own if own.exists() else CONFIG_DIR / "models.yaml"

    @property
    def criteria_path(self) -> Path:
        own = self.dir / "criteria.yaml"
        return own if own.exists() else CONFIG_DIR / "criteria.yaml"

    def env(self) -> dict[str, str]:
        """profile/.env values, falling back to the process environment. Never logged."""
        merged: dict[str, str] = dict(os.environ)
        env_file = self.dir / ".env"
        if env_file.exists():
            merged.update({k: v for k, v in dotenv_values(env_file).items() if v is not None})
        return merged


def set_env_keys(path: Path, updates: dict[str, str]) -> None:
    """Update/append only `updates`' keys in a .env file; every other line (comments, other
    keys) is kept as is. Values are written bare (no quoting) - IMAP host/user/app password
    never contain newlines. The file is gitignored (CLAUDE.md rule 5)."""
    lines = path.read_text().splitlines() if path.exists() else []
    todo = dict(updates)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if "=" in line and key in todo:
            lines[i] = f"{key}={todo.pop(key)}"
    lines += [f"{k}={v}" for k, v in todo.items()]
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o600)


class SeniorityRangeCfg(BaseModel):
    min: int = 0
    max: int = 99


class LocationCfg(BaseModel):
    us_anywhere: bool = True
    metros: list[str] = Field(default_factory=list)
    remote: Literal["any", "remote_only", "onsite_only"] = "any"
    home_base: str = ""


class ExcludeCfg(BaseModel):
    industries: list[str] = Field(default_factory=list)
    companies: list[str] = Field(default_factory=list)
    contract: int = 12  # exclude a contract / contract-to-hire posting under this many months
    clearance: bool = True
    no_sponsorship: bool = True
    other: list[str] = Field(default_factory=list)  # extra free-text reject keywords


class SystemCfg(BaseModel):
    name: str
    years: float = 0


class CriteriaConfig(BaseModel):
    """Shape is the same for every profile (CLAUDE.md rule). `functions` is a list of bucket
    keys resolved against config/buckets/*.yaml (jobbot.filter.load_bucket_keywords)."""

    functions: list[str] = Field(default_factory=list)
    titles: list[str] = Field(default_factory=list)
    seniority: SeniorityRangeCfg = Field(default_factory=SeniorityRangeCfg)
    location: LocationCfg = Field(default_factory=LocationCfg)
    salary_floor: int = 0
    # pay-first ranking: yearly total comp you're aiming for. Advisory only (the dashboard's
    # "pay ≥ target" filter, `postings list --sort pay --min-pay`); unknown pay is never hidden.
    tc_floor: int = 0
    keep_if_salary_unknown: bool = True
    max_age_days: int = 60  # reject a posting older than this (posted_at unknown -> never rejected)
    exclude: ExcludeCfg = Field(default_factory=ExcludeCfg)
    systems: list[SystemCfg] = Field(default_factory=list)
    queries: list[str] = Field(default_factory=list)
    sources: dict[str, bool] = Field(default_factory=dict)  # per-profile override of settings.sources
    # SOC code prefixes the H-1B seed source keeps (`jobbot companies build --source h1b`).
    seed_soc_prefixes: list[str] = Field(default_factory=lambda: ["15-1", "15-2051"])


def load_criteria_config(path: Path) -> CriteriaConfig:
    return CriteriaConfig.model_validate(yaml.safe_load(path.read_text()) or {})


def save_criteria_config(cfg: CriteriaConfig, path: Path) -> None:
    """Write a profile's criteria.yaml from the dashboard's Search criteria form. Unlike the
    `sources:` line in settings.yaml (one-line regex swap, comments kept), this re-dumps the
    whole document, so hand-written comments in it are lost - the header says so. Written to a
    temp file and os.replace'd, so a crash mid-write can't leave a half file behind for the
    next run to choke on."""
    header = (
        f"# Edited from the dashboard (Settings → Search criteria) on {date.today().isoformat()}.\n"
        "# Hand-written comments are not preserved.\n"
    )
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(header + yaml.safe_dump(cfg.model_dump(), sort_keys=False, allow_unicode=True))
    os.replace(tmp, path)


BUCKETS_DIR = CONFIG_DIR / "buckets"


def load_bucket_keywords(function_names: list[str], buckets_dir: Path = BUCKETS_DIR) -> dict[str, list[str]]:
    """Loads config/buckets/*.yaml and returns {bucket: keywords} for `function_names`, using
    whichever bucket file defines all of them (one file per profile "kind" — software,
    supply_chain, ...; a profile picks its kind implicitly via which functions it lists)."""
    return dict(_load_bucket_file(buckets_dir, tuple(function_names)))


def bucket_keys(buckets_dir: Path = BUCKETS_DIR) -> dict[str, list[str]]:
    """{bucket file stem: the function keys it defines} - the valid values for
    criteria.functions, which the dashboard's Search criteria form renders as checkboxes."""
    return {f.stem: sorted(yaml.safe_load(f.read_text()) or {}) for f in sorted(buckets_dir.glob("*.yaml"))}


@lru_cache(maxsize=8)
def _load_bucket_file(
    buckets_dir: Path, function_names: tuple[str, ...]
) -> tuple[tuple[str, list[str]], ...]:
    # cached: a discover/filter run calls this once per posting; the yaml files don't change mid-run.
    for f in sorted(buckets_dir.glob("*.yaml")):
        data = yaml.safe_load(f.read_text()) or {}
        if set(function_names) <= set(data):
            return tuple((name, data[name]) for name in function_names)
    raise KeyError(f"no {buckets_dir}/*.yaml defines all of {function_names}")


class CompanyCfg(BaseModel):
    """One entry in sources.yaml `companies`. Fields used depend on `ats`."""

    name: str
    ats: Literal["greenhouse", "lever", "ashby", "smartrecruiters", "workday", "workable", "bamboohr"]
    slug: str | None = None  # greenhouse / lever / ashby / workable / bamboohr
    id: str | None = None  # smartrecruiters company identifier
    tenant: str | None = None  # workday
    wd: str | None = None  # workday pod, e.g. "wd5"
    site: str | None = None  # workday site id
    blocked: bool = False


class AggregatorCfg(BaseModel):
    # on/off lives in settings.sources (S8) - this is just per-source tuning
    country: str = "us"
    salary_min: int | None = None
    max_requests_per_day: int | None = None


class SourcesConfig(BaseModel):
    """Per-source tuning + company overrides only (S8: the company universe itself lives in
    the profile DB's `companies` table; `companies:` here pins/overrides an entry, `blocklist:`
    names companies never to seed or fetch). Saved queries live in the profile's criteria.yaml
    (`queries:`) since they're profile-specific, not shared config."""

    companies: list[CompanyCfg] = Field(default_factory=list)
    blocklist: list[str] = Field(default_factory=list)
    location: str = "United States"
    remote_variants: list[bool] = Field(default_factory=lambda: [True, False])
    aggregators: dict[str, AggregatorCfg] = Field(default_factory=dict)
    browser_sources: dict[str, dict] = Field(default_factory=dict)


def load_sources_config(path: Path | None = None) -> SourcesConfig:
    path = path or config_path("sources.yaml")
    return SourcesConfig.model_validate(yaml.safe_load(path.read_text()) or {})


def save_sources_config(cfg: SourcesConfig, path: Path | None = None) -> None:
    path = path or config_path("sources.yaml")
    data = cfg.model_dump(exclude_defaults=False)
    path.write_text(yaml.safe_dump(data, sort_keys=False))


def resolve_profile(name: str | None, settings: Settings) -> Profile:
    name = name or os.environ.get("JOBBOT_PROFILE") or settings.default_profile
    d = PROFILES_DIR / name
    if not d.is_dir():
        raise FileNotFoundError(f"profile '{name}' not found at {d}; run `jobbot profile init {name}`")
    return Profile(name=name, dir=d)


PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


# `jobbot profile init --models <key>`: which model setup the new profile starts with.
MODEL_TEMPLATES = {
    "local": CONFIG_DIR / "models.yaml",  # local OpenAI-compatible server (oMLX/Ollama), $0
    "cloud": CONFIG_DIR / "models.cloud.yaml",  # API keys: OpenRouter + Anthropic
    "claude-code": CONFIG_DIR / "models.claude_code.yaml",  # your Claude subscription via `claude -p`
}


def init_profile(name: str, vault: Path, profiles_dir: Path = PROFILES_DIR, models: str = "local") -> Path:
    """Create profiles/<name>/ from the vault Templates and config/ defaults - shared by
    `jobbot profile init` and the dashboard's "New profile" form. Raises ValueError on a bad
    name, FileExistsError if the directory is already there."""
    if not PROFILE_NAME_RE.match(name):
        raise ValueError("profile name: lowercase letters, digits, - or _ (max 32, no leading -/_)")
    dest = profiles_dir / name
    if models not in MODEL_TEMPLATES:
        raise ValueError(f"--models must be one of {', '.join(MODEL_TEMPLATES)}")
    if dest.exists():
        raise FileExistsError(f"{dest} already exists")
    dest.mkdir(parents=True)
    (dest / "data").mkdir()
    copies = {
        vault / "Templates" / "Profile.md": "profile.md",
        vault / "Templates" / "Screening answers.md": "screening_answers.md",
        vault / "Templates" / "Base resume.md": "base_resume.md",
        PROFILES_DIR / "example" / "criteria.yaml": "criteria.yaml",  # the software example
        MODEL_TEMPLATES[models]: "models.yaml",
        REPO / ".env.example": ".env",
    }
    for src, name_ in copies.items():
        shutil.copy(src, dest / name_)
    return dest


def list_profiles(profiles_dir: Path = PROFILES_DIR) -> list[str]:
    """Every profiles/<name>/ that's an actual profile (has a criteria.yaml), not the
    `example` template `jobbot profile init` copies from. Used by `jobbot run --all` and the
    dashboard's profile picker (S6)."""
    if not profiles_dir.is_dir():
        return []
    return sorted(
        d.name
        for d in profiles_dir.iterdir()
        if d.is_dir() and d.name != "example" and (d / "criteria.yaml").exists()
    )
