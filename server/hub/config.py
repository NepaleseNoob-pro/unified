"""Configuration loader for Unified Hub (.env + providers.json, zero hardcoded secrets)."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import Any


BASE_DIR = Path(__file__).resolve().parent


def load_dotenv_file(path: Path) -> None:
    """Minimal zero-dependency .env loader (does not override already-exported env vars)."""
    if not path.is_file():
        return
    try:
        for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


def _parse_bool(val: str | None, default: bool) -> bool:
    if val is None or val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _parse_int(val: str | None, default: int) -> int:
    if val is None or val == "":
        return default
    try:
        return int(val.strip())
    except ValueError:
        return default


def parse_csv_env(env_name: str) -> list[str]:
    if not env_name:
        return []
    raw = os.environ.get(env_name, "")
    seen: set[str] = set()
    out: list[str] = []
    for part in raw.split(","):
        item = part.strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


@dataclass
class ProviderConfig:
    name: str
    type: str
    enabled: bool = True
    priority: int = 100
    max_chars: int = 32000
    base_url: str = ""
    path: str = ""
    api_keys_env: str = ""
    url_env: str = ""
    models: list[str] = field(default_factory=list)
    connect_timeout: float = 4.0
    read_timeout: float = 30.0
    max_output_tokens: int = 4096
    extra_headers: dict[str, str] = field(default_factory=dict)

    def get_keys(self) -> list[str]:
        return parse_csv_env(self.api_keys_env)

    def get_endpoint_url(self) -> str:
        if self.url_env:
            base = os.environ.get(self.url_env, "").strip().rstrip("/")
            if not base:
                return ""
            return f"{base}{self.path}" if self.path else base
        return self.base_url.strip().rstrip("/")


@dataclass
class Settings:
    host: str
    port: int
    log_level: str
    data_dir: Path
    providers_file: Path
    admin_key: str
    require_auth: bool
    agent_identity: str
    max_total_chars: int
    max_turn_chars: int
    max_sys_chars: int
    max_searches_per_turn: int
    providers: list[ProviderConfig]

    @property
    def db_path(self) -> Path:
        return self.data_dir / "unified_hub.db"


def _load_providers(path: Path) -> list[ProviderConfig]:
    target = path
    if not target.is_file():
        fallback = BASE_DIR / "providers.example.json"
        if fallback.is_file():
            target = fallback
        else:
            return []
    raw = json.loads(target.read_text(encoding="utf-8"))
    items = raw.get("providers") if isinstance(raw, dict) else []
    providers: list[ProviderConfig] = []
    for entry in items:
        if not isinstance(entry, dict) or not entry.get("name") or not entry.get("type"):
            continue
        providers.append(
            ProviderConfig(
                name=str(entry["name"]),
                type=str(entry["type"]),
                enabled=bool(entry.get("enabled", True)),
                priority=int(entry.get("priority", 100)),
                max_chars=int(entry.get("max_chars", 32000)),
                base_url=str(entry.get("base_url", "")),
                path=str(entry.get("path", "")),
                api_keys_env=str(entry.get("api_keys_env", "")),
                url_env=str(entry.get("url_env", "")),
                models=[str(m) for m in (entry.get("models") or []) if m],
                connect_timeout=float(entry.get("connect_timeout", 4.0)),
                read_timeout=float(entry.get("read_timeout", 30.0)),
                max_output_tokens=int(entry.get("max_output_tokens", 4096)),
                extra_headers={
                    str(k): str(v) for k, v in (entry.get("extra_headers") or {}).items()
                },
            )
        )
    providers.sort(key=lambda p: (p.priority, p.name))
    return providers


def load_settings(env_path: Path | None = None) -> Settings:
    load_dotenv_file(env_path or (BASE_DIR / ".env"))
    data_dir = Path(os.environ.get("HUB_DATA_DIR", str(BASE_DIR / "data")))
    if not data_dir.is_absolute():
        data_dir = (BASE_DIR / data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    providers_file = Path(os.environ.get("HUB_PROVIDERS_FILE", str(BASE_DIR / "providers.json")))
    if not providers_file.is_absolute():
        providers_file = (BASE_DIR / providers_file).resolve()

    return Settings(
        host=os.environ.get("HUB_HOST", "127.0.0.1"),
        port=_parse_int(os.environ.get("HUB_PORT"), 8090),
        log_level=os.environ.get("HUB_LOG_LEVEL", "info"),
        data_dir=data_dir,
        providers_file=providers_file,
        admin_key=os.environ.get("HUB_ADMIN_KEY", "").strip(),
        require_auth=_parse_bool(os.environ.get("HUB_REQUIRE_AUTH"), True),
        agent_identity=os.environ.get(
            "HUB_AGENT_IDENTITY",
            "You are Unified Agent, an autonomous AI assistant powered by Unified Hub.",
        ).strip(),
        max_total_chars=_parse_int(os.environ.get("HUB_MAX_TOTAL_CHARS"), 380000),
        max_turn_chars=_parse_int(os.environ.get("HUB_MAX_TURN_CHARS"), 120000),
        max_sys_chars=_parse_int(os.environ.get("HUB_MAX_SYS_CHARS"), 8000),
        max_searches_per_turn=_parse_int(os.environ.get("HUB_MAX_SEARCHES_PER_TURN"), 2),
        providers=_load_providers(providers_file),
    )
