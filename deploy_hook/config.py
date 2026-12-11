"""Environment and apps.yaml loading/validation."""

from __future__ import annotations

import copy
import os
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)

REGISTRY_HOST = "registry.digitalocean.com"
MIN_TOKEN_LENGTH = 32
DEFAULT_CONFIG_PATH = "/etc/deploy-hook/apps.yaml"
DEFAULT_STATE_DIR = "/var/lib/deploy-hook"

APP_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
REGISTRY_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
REPOSITORY_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*$")
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
CONTAINER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")
NETWORK_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")
ENV_VAR_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
LABEL_KEY_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
PORT_RE = re.compile(
    r"^(?:(?:\d{1,3}(?:\.\d{1,3}){3}|\[[0-9a-fA-F:]+\]):)?"
    r"(?:\d{1,5}(?:-\d{1,5})?:)?\d{1,5}(?:-\d{1,5})?(?:/(?:tcp|udp|sctp))?$"
)
RESTART_POLICY_RE = re.compile(r"^(?:no|always|unless-stopped|on-failure(?::\d{1,3})?)$")
RESERVED_LABEL_PREFIX = "deploy-hook."

# extra_args allow-list. Value flags must be written as "--flag=value".
VALUE_FLAGS = frozenset({
    "--add-host", "--cap-drop", "--cpu-shares", "--cpus", "--dns", "--env",
    "--hostname", "--log-driver", "--log-opt", "--memory", "--memory-reservation",
    "--memory-swap", "--pids-limit", "--shm-size", "--stop-signal", "--stop-timeout",
    "--tmpfs", "--ulimit", "--user", "--workdir",
})
BOOL_FLAGS = frozenset({"--init", "--read-only"})

DOCKER_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")
# Host paths that may not be bind-mounted, either exactly or anything beneath them.
DENIED_MOUNT_TREES = (
    "/proc", "/sys", "/dev", "/boot", "/root", "/var/lib/docker",
    "/var/lib/deploy-hook", "/etc/deploy-hook", "/run", "/var/run",
)
DENIED_MOUNT_EXACT = ("/", "/etc", "/var", "/usr", "/home")


class ConfigError(Exception):
    """Raised when environment or apps.yaml is invalid."""


class HealthCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["http", "running", "none"] = "running"
    path: str = "/health"
    port: int | None = Field(default=None, ge=1, le=65535)
    timeout_seconds: float = Field(default=60, gt=0, le=3600)
    interval_seconds: float = Field(default=2, gt=0, le=60)

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        if not v.startswith("/") or any(c.isspace() for c in v):
            raise ValueError("path must start with '/' and contain no whitespace")
        return v

    @model_validator(mode="after")
    def _http_needs_port(self) -> "HealthCheck":
        if self.type == "http" and self.port is None:
            raise ValueError("http health check requires 'port' (host port to probe)")
        return self


def _validate_volume(spec: str) -> str:
    parts = spec.split(":")
    if len(parts) not in (2, 3) or not parts[0] or not parts[1]:
        raise ValueError(f"volume {spec!r} must be 'source:target[:options]'")
    source, target = parts[0], parts[1]
    if not target.startswith("/"):
        raise ValueError(f"volume {spec!r}: target must be an absolute path")
    if source.startswith("/"):
        src = posixpath.normpath(source)
        if src in DENIED_MOUNT_EXACT:
            raise ValueError(f"volume {spec!r}: mounting {src} is not allowed")
        for tree in DENIED_MOUNT_TREES:
            if src == tree or src.startswith(tree + "/"):
                raise ValueError(f"volume {spec!r}: mounting under {tree} is not allowed")
        for sock in DOCKER_SOCKETS:
            if sock.startswith(src + "/"):
                raise ValueError(f"volume {spec!r}: would expose the Docker socket")
    elif not CONTAINER_NAME_RE.match(source):
        raise ValueError(f"volume {spec!r}: invalid named volume")
    return spec


def _validate_extra_arg(arg: str) -> str:
    if arg in BOOL_FLAGS:
        return arg
    flag, sep, value = arg.partition("=")
    if flag in VALUE_FLAGS and sep and value:
        return arg
    raise ValueError(
        f"extra_arg {arg!r} is not allowed; permitted: "
        f"{', '.join(sorted(BOOL_FLAGS))} and --flag=value for {', '.join(sorted(VALUE_FLAGS))}"
    )


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    repository: str
    tag: str = "latest"
    container_name: str
    ports: list[str] = Field(default_factory=list)
    env_file: str | None = None
    volumes: list[str] = Field(default_factory=list)
    network: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    extra_args: list[str] = Field(default_factory=list)
    health_check: HealthCheck = Field(default_factory=HealthCheck)
    restart_policy: str = "unless-stopped"
    deploy_timeout_seconds: float = Field(default=300, gt=0, le=3600)
    stop_timeout_seconds: int = Field(default=20, ge=0, le=600)
    keep_images: int = Field(default=2, ge=1, le=50)
    token_env: str | None = None
    token: SecretStr | None = Field(default=None, exclude=True)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not APP_NAME_RE.match(v):
            raise ValueError(f"app name {v!r} must match {APP_NAME_RE.pattern}")
        return v

    @field_validator("repository")
    @classmethod
    def _repository(cls, v: str) -> str:
        if not REPOSITORY_RE.match(v):
            raise ValueError(f"invalid repository {v!r}")
        return v

    @field_validator("tag")
    @classmethod
    def _tag(cls, v: str) -> str:
        if not TAG_RE.match(v):
            raise ValueError(f"invalid tag {v!r}")
        return v

    @field_validator("container_name")
    @classmethod
    def _container_name(cls, v: str) -> str:
        if not CONTAINER_NAME_RE.match(v) or "-previous-" in v:
            raise ValueError(f"invalid container_name {v!r}")
        return v

    @field_validator("ports")
    @classmethod
    def _ports(cls, v: list[str]) -> list[str]:
        for p in v:
            if not PORT_RE.match(p):
                raise ValueError(f"invalid port mapping {p!r}")
        return v

    @field_validator("env_file")
    @classmethod
    def _env_file(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith("/"):
            raise ValueError("env_file must be an absolute path")
        return v

    @field_validator("volumes")
    @classmethod
    def _volumes(cls, v: list[str]) -> list[str]:
        return [_validate_volume(s) for s in v]

    @field_validator("network")
    @classmethod
    def _network(cls, v: str | None) -> str | None:
        if v is not None and (not NETWORK_RE.match(v) or v == "host"):
            raise ValueError(f"invalid or disallowed network {v!r}")
        return v

    @field_validator("labels")
    @classmethod
    def _labels(cls, v: dict[str, str]) -> dict[str, str]:
        for key in v:
            if not LABEL_KEY_RE.match(key) or key.startswith(RESERVED_LABEL_PREFIX):
                raise ValueError(f"invalid or reserved label key {key!r}")
        return v

    @field_validator("extra_args")
    @classmethod
    def _extra_args(cls, v: list[str]) -> list[str]:
        return [_validate_extra_arg(a) for a in v]

    @field_validator("restart_policy")
    @classmethod
    def _restart_policy(cls, v: str) -> str:
        if not RESTART_POLICY_RE.match(v):
            raise ValueError(f"invalid restart_policy {v!r}")
        return v

    @field_validator("token_env")
    @classmethod
    def _token_env(cls, v: str | None) -> str | None:
        if v is not None and not ENV_VAR_RE.match(v):
            raise ValueError(f"invalid token_env {v!r}")
        return v


@dataclass(frozen=True)
class Settings:
    token: str = field(repr=False)
    registry: str
    config_path: Path
    state_dir: Path
    log_level: str
    trusted_proxies: int
    apps: dict[str, AppConfig]
    secrets: tuple[str, ...] = field(default=(), repr=False)

    def image_base(self, app: AppConfig) -> str:
        return f"{REGISTRY_HOST}/{self.registry}/{app.repository}"


_DEFAULTABLE = set(AppConfig.model_fields) - {"name", "repository", "container_name", "token_env", "token"}


def _merge_defaults(defaults: Mapping[str, Any], app: Mapping[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(dict(defaults))
    for key, value in app.items():
        if key == "health_check" and isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


def _format_validation_error(prefix: str, exc: ValidationError) -> str:
    lines = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"])
        lines.append(f"{prefix}{'.' + loc if loc else ''}: {err['msg']}")
    return "; ".join(lines)


def load_apps(path: Path, environ: Mapping[str, str]) -> dict[str, AppConfig]:
    try:
        raw = yaml.safe_load(path.read_text())
    except OSError as exc:
        raise ConfigError(f"cannot read config {path}: {exc.strerror}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    unknown = set(raw) - {"defaults", "apps"}
    if unknown:
        raise ConfigError(f"{path}: unknown top-level keys {sorted(unknown)}")

    defaults = raw.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise ConfigError(f"{path}: 'defaults' must be a mapping")
    bad_defaults = set(defaults) - _DEFAULTABLE
    if bad_defaults:
        raise ConfigError(f"{path}: keys not allowed in defaults: {sorted(bad_defaults)}")

    apps_raw = raw.get("apps")
    if not isinstance(apps_raw, dict) or not apps_raw:
        raise ConfigError(f"{path}: 'apps' must be a non-empty mapping")

    apps: dict[str, AppConfig] = {}
    containers: dict[str, str] = {}
    for name, body in apps_raw.items():
        if not isinstance(body, dict):
            raise ConfigError(f"apps.{name}: must be a mapping")
        if "name" in body or "token" in body:
            raise ConfigError(f"apps.{name}: 'name' and 'token' cannot be set in config")
        data = _merge_defaults(defaults, body)
        data["name"] = str(name)
        data.setdefault("container_name", str(name))
        token_env = data.get("token_env")
        if token_env is not None:
            token = environ.get(str(token_env), "")
            if len(token) < MIN_TOKEN_LENGTH:
                raise ConfigError(
                    f"apps.{name}: env var {token_env} must be set to a token of at least "
                    f"{MIN_TOKEN_LENGTH} characters"
                )
            data["token"] = token
        try:
            app = AppConfig.model_validate(data)
        except ValidationError as exc:
            raise ConfigError(_format_validation_error(f"apps.{name}", exc)) from None
        if app.container_name in containers:
            raise ConfigError(
                f"apps.{name}: container_name {app.container_name!r} already used by "
                f"apps.{containers[app.container_name]}"
            )
        containers[app.container_name] = app.name
        apps[app.name] = app
    return apps


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if environ is None else environ

    token = env.get("DEPLOY_HOOK_TOKEN", "")
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConfigError(f"DEPLOY_HOOK_TOKEN must be set and at least {MIN_TOKEN_LENGTH} characters")

    do_token = env.get("DIGITALOCEAN_ACCESS_TOKEN", "")
    if not do_token:
        raise ConfigError("DIGITALOCEAN_ACCESS_TOKEN must be set")

    registry = env.get("DOCR_REGISTRY", "")
    if not REGISTRY_NAME_RE.match(registry):
        raise ConfigError("DOCR_REGISTRY must be set to a valid registry name")

    log_level = env.get("DEPLOY_HOOK_LOG_LEVEL", "INFO").upper()
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ConfigError(f"invalid DEPLOY_HOOK_LOG_LEVEL {log_level!r}")

    try:
        trusted_proxies = int(env.get("DEPLOY_HOOK_TRUSTED_PROXIES", "1"))
        if trusted_proxies < 0:
            raise ValueError
    except ValueError:
        raise ConfigError("DEPLOY_HOOK_TRUSTED_PROXIES must be a non-negative integer") from None

    config_path = Path(env.get("DEPLOY_HOOK_CONFIG", DEFAULT_CONFIG_PATH))
    state_dir = Path(env.get("DEPLOY_HOOK_STATE_DIR", DEFAULT_STATE_DIR))
    apps = load_apps(config_path, env)

    secrets = [token, do_token] + [a.token.get_secret_value() for a in apps.values() if a.token]
    return Settings(
        token=token,
        registry=registry,
        config_path=config_path,
        state_dir=state_dir,
        log_level=log_level,
        trusted_proxies=trusted_proxies,
        apps=apps,
        secrets=tuple(secrets),
    )
