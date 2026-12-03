"""Strict local YAML loading. No transport, keyring or OAuth side effects."""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from yaml.nodes import MappingNode, Node, SequenceNode
from yaml.tokens import AliasToken, AnchorToken


class ConfigError(ValueError):
    """An input error whose message contains no input values."""


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class OAuthConfig(StrictModel):
    type: Literal["oauth"]
    scopes: list[str] = Field(default_factory=list)


class ArgumentCuration(StrictModel):
    description: str | None = None
    default: str | int | float | bool | None = None
    hide: bool = False
    required: Literal[True] | None = None
    examples: list[Any] | None = None


Mode = Literal["code", "proxy"]
Detail = Literal["compact", "full", "name"]


class ToolCuration(StrictModel):
    description: str | None = None
    enabled: bool = True
    detail: Detail | None = None
    code: bool = True
    read_only: bool | None = None
    destructive: bool | None = None
    tags: list[str] | None = None
    meta: dict[str, Any] | None = None
    arguments: dict[str, ArgumentCuration] = Field(default_factory=dict)


class Server(StrictModel):
    description: str | None = None
    source: str | None = None
    instructions: str | None = None
    tools: dict[str, ToolCuration] = Field(default_factory=dict)
    include_tags: list[str] | None = None
    exclude_tags: list[str] | None = None
    allow_tools: list[str] | None = None
    names: Literal["clean", "as_is"] = "clean"
    rename: dict[str, str] = Field(default_factory=dict)
    mode: Mode | None = None
    proxy: list[str] | None = None
    detail: Detail = "compact"

    @field_validator("tools")
    @classmethod
    def nonempty_tools(cls, value: dict[str, ToolCuration]) -> dict[str, ToolCuration]:
        if any(not name.strip() for name in value):
            raise ValueError("tool names must not be empty")
        return value

    @field_validator("allow_tools", "proxy")
    @classmethod
    def nonempty_patterns(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and any(not name.strip() for name in value):
            raise ValueError("names and patterns must not be empty")
        return value

    @field_validator("rename")
    @classmethod
    def rename_rules(cls, value: dict[str, str]) -> dict[str, str]:
        for source, target in value.items():
            stars = source.count("*")
            if not source.strip() or stars > 1 or target.count("*") > stars:
                raise ValueError(
                    "rename: at most one * per side; a target * needs one in its pattern"
                )
            if not target.replace("*", "x").isidentifier():
                raise ValueError("rename targets must be Python names")
        return value

    enabled: bool = True
    timeout_seconds: Annotated[float, Field(gt=0, le=3600, allow_inf_nan=False)] = 30


class StdioServer(Server):
    transport: Literal["stdio"]
    command: Annotated[str, Field(min_length=1)]
    args: list[str] = Field(default_factory=list)
    cwd: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    inherit_env: bool = False

    @field_validator("command")
    @classmethod
    def command_not_blank(cls, value: str) -> str:
        if not value.strip() or "${" in value or "\x00" in value:
            raise ValueError("command must be a literal executable name or path")
        return value


class HttpServer(Server):
    transport: Literal["http"]
    url: str
    headers: dict[str, str] = Field(default_factory=dict)
    auth: OAuthConfig | None = None

    @model_validator(mode="after")
    def auth_conflict(self) -> Self:
        if self.auth and any(key.lower() == "authorization" for key in self.headers):
            raise ValueError("Authorization header conflicts with OAuth")
        return self


class Execution(StrictModel):
    timeout_seconds: Annotated[float, Field(gt=0, le=3600, allow_inf_nan=False)] = 60
    max_output_bytes: Annotated[int, Field(ge=1024, le=1048576)] = 65536
    max_tool_calls: Annotated[int, Field(ge=1, le=1000)] = 50


class SessionConfig(StrictModel):
    """One Python session per gateway process; names persist between execute calls."""

    enabled: bool = True
    idle_timeout_seconds: Annotated[float, Field(gt=0, le=86400, allow_inf_nan=False)] = 1800
    max_memory_bytes: Annotated[int, Field(ge=1_000_000, le=4_000_000_000)] = 100_000_000
    max_host_calls: Annotated[int, Field(ge=1, le=100_000)] = 100_000


class LoggingConfig(StrictModel):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    file: str | None = None


class GatewayConfig(StrictModel):
    env: dict[str, str] = Field(default_factory=dict)
    instructions: str = (
        "The configured MCP servers' tools are not listed; call them from Python in execute "
        "as {example}: the server name, a dot, then the tool name as search shows it. One "
        "search returns each tool's exact call line and what it returns; then do the whole job "
        "in one execute, returning only the answer. Inside execute, ot.search, ot.help and "
        "ot.tool_info look things up. help shows servers and their state, onetool_servers "
        "controls them, onetool_status diagnoses, and onetool_results reads stored output. "
        "Never replay unknown outcomes. The ot agent skill describes these workflows."
    )
    client_hints: bool = True
    mode: Mode = "code"
    version: int
    servers: dict[str, Annotated[StdioServer | HttpServer, Field(discriminator="transport")]]
    execution: Execution = Field(default_factory=Execution)
    session: SessionConfig = Field(default_factory=SessionConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    @field_validator("version")
    @classmethod
    def v4_only(cls, value: int) -> int:
        if value != 4:
            raise ValueError("version must be 4")
        return value

    @field_validator("servers")
    @classmethod
    def server_names(
        cls, values: dict[str, StdioServer | HttpServer]
    ) -> dict[str, StdioServer | HttpServer]:
        for name in values:
            if name in {
                "onetool",
                "ot",
                "call_tool",
                "call_tools",
                "set_format",
                "results",
            } or not re.fullmatch(r"[a-z][a-z0-9_]*", name):
                raise ValueError("invalid or reserved server name")
        return values


class UniqueLoader(yaml.SafeLoader):
    """SafeLoader which rejects duplicate mapping keys before schema validation."""

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Any, Any]:
        keys: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                if key in keys:
                    raise ConfigError(f"duplicate YAML key at line {key_node.start_mark.line + 1}")
                keys.add(key)
            except TypeError:
                raise ConfigError("YAML mapping keys must be scalar") from None
        return super().construct_mapping(node, deep=deep)


def _schema_error(
    exc: ValidationError, source: Callable[[tuple[str, ...]], str] | None = None
) -> ConfigError:
    # Pydantic's usual string form includes rejected values. Never emit it.
    failures = []
    for item in exc.errors(include_input=False, include_context=False, include_url=False):
        location = ".".join(str(part) for part in item["loc"])
        origin = source(tuple(str(part) for part in item["loc"])) + " " if source else ""
        failures.append(f"{origin}{location or 'config'}: {item['type']}")
    return ConfigError("invalid config: " + "; ".join(failures))


def _validate_url(value: str) -> None:
    try:
        if any(char.isspace() or ord(char) < 32 for char in value):
            raise ValueError
        parts = urlsplit(value)
        host = parts.hostname
        if not host or parts.username is not None or parts.password is not None or parts.fragment:
            raise ValueError
        _ = parts.port  # Validate port syntax without connecting.
        loopback = host.lower() == "localhost"
        try:
            loopback = loopback or ipaddress.ip_address(host).is_loopback
        except ValueError:
            pass
        if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
            raise ValueError
    except ValueError:
        raise ConfigError(
            "HTTP URL must use HTTPS or loopback HTTP, without credentials or fragment"
        ) from None


def _path(value: str, directory: Path) -> str:
    path = Path(value)
    return os.path.abspath(directory / path)


if TYPE_CHECKING:
    from onetool.secrets import Variables


@dataclass(frozen=True)
class LoadedConfig:
    path: Path
    model: GatewayConfig
    env_names: frozenset[str]
    secret_values: tuple[str, ...]
    variables: Variables | None = None
    templates: dict[str, StdioServer | HttpServer] = field(default_factory=dict)
    server_errors: dict[str, str] = field(default_factory=dict)
    secrets_path: Path | None = None
    sources: tuple[Path, ...] = ()
    server_sources: dict[str, Path] = field(default_factory=dict)

    def redacted_env(self) -> dict[str, bool]:
        return {
            name: self.variables.present(name) if self.variables else name in os.environ
            for name in sorted(self.env_names)
        }

    def resolve_server(self, name: str) -> StdioServer | HttpServer:
        if name in self.server_errors:
            raise ConfigError(self.server_errors[name])
        template = self.templates.get(name, self.model.servers[name])
        if self.variables is None:
            return template
        return resolve_values(template, self.variables, runtime=True)


def read_document(path: Path, *, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """Safe single-document mapping loader shared by config and secrets."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(1048577)
    except OSError as exc:
        raise ConfigError(f"{path}:1 cannot read config: {type(exc).__name__}") from None
    if len(raw) > 1048576:
        raise ConfigError(f"{path}:1 config exceeds 1 MiB")
    try:
        text = raw.decode("utf-8")
        if any(isinstance(token, AliasToken | AnchorToken) for token in yaml.scan(text)):
            raise ConfigError("YAML anchors and aliases are not supported")
        document = yaml.load(text, Loader=UniqueLoader)
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from None
    except (yaml.YAMLError, UnicodeError, RecursionError) as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ConfigError(f"{path}: invalid safe YAML" + location) from None
    if not isinstance(document, dict):
        raise ConfigError(f"{path}:1 config root must be a mapping")
    if metadata is not None:
        locations: dict[tuple[str, ...], int] = {(): 1}

        def locate(node: Node, prefix: tuple[str, ...] = ()) -> None:
            if isinstance(node, MappingNode):
                for key, value in node.value:
                    child = (*prefix, str(key.value))
                    locations[child] = value.start_mark.line + 1
                    locate(value, child)
            elif isinstance(node, SequenceNode):
                for index, value in enumerate(node.value):
                    child = (*prefix, str(index))
                    locations[child] = value.start_mark.line + 1
                    locate(value, child)

        node = yaml.compose(text, Loader=UniqueLoader)
        if node is not None:
            locate(node)
        metadata.update(size=len(raw), lines=locations)
    return document


def resolve_values(
    server: StdioServer | HttpServer, variables: Variables, *, runtime: bool
) -> StdioServer | HttpServer:
    from onetool.secrets import maskable

    def substitute(value: str) -> str:
        return variables.text(value, runtime=runtime)

    if isinstance(server, StdioServer):
        env = {key: substitute(value) for key, value in {**variables.shared, **server.env}.items()}
        variables.masks.update(value for value in env.values() if maskable(value))
        return server.model_copy(update={"args": [substitute(v) for v in server.args], "env": env})
    url = substitute(server.url)
    if runtime or "${" not in url:
        _validate_url(url)
    headers = {key: substitute(value) for key, value in server.headers.items()}
    variables.masks.update(value for value in headers.values() if maskable(value))
    if urlsplit(url).query:
        variables.masks.add(url)
        variables.masks.update(
            part.partition("=")[2]
            for part in urlsplit(url).query.split("&")
            if maskable(part.partition("=")[2])
        )
    return server.model_copy(update={"url": url, "headers": headers})


def load_config(
    path: Path, *, secrets_path: Path | None = None, defer_errors: bool = False
) -> LoadedConfig:
    from onetool.composition import compose
    from onetool.secrets import Variables

    path = path.absolute()
    composed = compose(path)
    document = composed.document
    try:
        model = GatewayConfig.model_validate(document)
    except ValidationError as exc:
        raise _schema_error(exc, composed.location) from None

    variables = Variables(secrets_path.absolute() if secrets_path else None, model.env)
    resolved: dict[str, StdioServer | HttpServer] = {}
    templates: dict[str, StdioServer | HttpServer] = {}
    errors: dict[str, str] = {}
    for name, server in model.servers.items():
        directory = composed.origin(("servers", name)).parent
        if isinstance(server, StdioServer):
            command = server.command
            if "/" in command or "\\" in command:
                command = _path(command, directory)
            server = server.model_copy(
                update={
                    "command": command,
                    "cwd": _path(server.cwd, directory) if server.cwd is not None else None,
                }
            )
        templates[name] = server
        try:
            resolved[name] = resolve_values(server, variables, runtime=False)
        except ConfigError as exc:
            detail = f"{composed.location(('servers', name))} servers.{name}: {exc}"
            if not defer_errors:
                raise ConfigError(detail) from None
            errors[name] = detail
            resolved[name] = server
    logging = model.logging
    if logging.file is not None:
        logging = logging.model_copy(
            update={"file": _path(logging.file, composed.origin(("logging", "file")).parent)}
        )
    model = model.model_copy(update={"servers": resolved, "logging": logging})
    return LoadedConfig(
        path,
        model,
        frozenset(variables.names),
        tuple(sorted(variables.masks, key=len, reverse=True)),
        variables,
        templates,
        errors,
        secrets_path.absolute() if secrets_path else None,
        composed.sources,
        {name: composed.origin(("servers", name)) for name in model.servers},
    )
