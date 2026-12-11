"""Strict local YAML loading. No transport, keyring or OAuth side effects."""

from __future__ import annotations

import base64
import builtins
import difflib
import ipaddress
import json
import keyword
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, Self
from urllib.parse import urlsplit

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    ValidationError,
    field_validator,
    model_validator,
)
from yaml.nodes import MappingNode, Node, SequenceNode
from yaml.tokens import AliasToken, AnchorToken


class ConfigError(ValueError):
    """An input error whose message contains no input values."""


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class OAuthConfig(StrictModel):
    type: Literal["oauth"]
    scopes: list[str] = Field(default_factory=list)


class BasicAuth(StrictModel):
    """HTTP Basic auth from two values, such as an email and an API token."""

    type: Literal["basic"]
    username: Annotated[str, Field(min_length=1)]
    password: Annotated[str, Field(min_length=1)]

    def header(self) -> str:
        raw = f"{self.username}:{self.password}".encode()
        return "Basic " + base64.b64encode(raw).decode()


class ArgumentCuration(StrictModel):
    description: str | None = None
    default: str | int | float | bool | None = None
    hide: bool = False
    required: Literal[True] | None = None
    examples: list[Any] | None = None

    @model_validator(mode="after")
    def transformable(self) -> ArgumentCuration:
        """The combinations FastMCP's ArgTransform refuses, refused here so check-config
        reports them rather than the first tool listing."""
        if self.required and "default" in self.model_fields_set:
            raise ValueError("required: true cannot have a default")
        if self.required and self.hide:
            raise ValueError("hide: true cannot be required; give it a default instead")
        return self


Mode = Literal["code", "proxy"]
Listing = Literal["compact", "full", "name"]
# How a shared gateway splits a server: one instance for everyone, per project folder, or
# per client. Over stdio, with one client, every scope is one instance.
Share = Literal["gateway", "project", "client"]
# OneTool's own references, filled per server instance: the client's project folder, the
# client's ID, and a free port for a started HTTP server.
PROJECT = "ONETOOL_PROJECT"
CLIENT = "ONETOOL_CLIENT"
PORT = "ONETOOL_PORT"
OWN_VARIABLES = (PROJECT, CLIENT, PORT)


def own_reference(name: str) -> re.Pattern[str]:
    return re.compile(r"\$\{" + name + r"(?::-[^}]*)?\}")


PROJECT_REFERENCE = own_reference(PROJECT)
CLIENT_REFERENCE = own_reference(CLIENT)
PORT_REFERENCE = own_reference(PORT)
OWN_DEFAULT = re.compile(r"\$\{(" + "|".join(OWN_VARIABLES) + r"):-")
SECRET_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Where OneTool's own variables resolve in a server entry.
LAUNCH_KEYS = ("args", "env", "cwd", "on_close")


def nonempty_patterns(value: list[str] | None) -> list[str] | None:
    if value is not None and any(not name.strip() for name in value):
        raise ValueError("names and patterns must not be empty")
    return value


class UtilConfig(StrictModel):
    """`ot_util`: which of OneTool's escapes from the sandbox code may call, by the same
    `*` patterns as a server's include_tools and exclude_tools. All, without the section."""

    include_tools: list[str] | None = None
    exclude_tools: list[str] | None = None
    # The largest image read_image may send back to the model: about what model APIs take.
    max_image_bytes: Annotated[int, Field(ge=1, le=100 * 1024 * 1024)] = 5 * 1024 * 1024
    # The most runtime/<config>/images/ may hold in total; write_image refuses past it.
    max_images_bytes: Annotated[int, Field(ge=1, le=100 * 1024**3)] = 100 * 1024 * 1024

    @field_validator("include_tools", "exclude_tools")
    @classmethod
    def nonempty(cls, value: list[str] | None) -> list[str] | None:
        return nonempty_patterns(value)


class ToolCuration(StrictModel):
    description: str | None = None
    listing: Listing | None = None
    code: bool = True
    read_only: bool | None = None
    destructive: bool | None = None
    tags: list[str] | None = None
    meta: dict[str, Any] | None = None
    arguments: dict[str, ArgumentCuration] = Field(default_factory=dict)


class Server(StrictModel):
    description: str | None = None
    fast_start: bool | None = None  # None follows the top-level fast_start
    source: str | None = None
    instructions: str | None = None
    tools: dict[str, ToolCuration] = Field(default_factory=dict)
    include_tags: list[str] | None = None
    exclude_tags: list[str] | None = None
    # Matched against the name the server publishes; every later key sees the final name.
    rename_tools: dict[str, str] = Field(default_factory=dict)
    include_tools: list[str] | None = None
    exclude_tools: list[str] | None = None
    mode: Mode | None = None
    proxy_tools: list[str] | None = None
    listing: Listing = "compact"
    share: Share = "gateway"

    @model_validator(mode="before")
    @classmethod
    def secrets_to_env(cls, data: Any) -> Any:
        """`secrets: [NAME]` is `env: {NAME: ${NAME}}`: the child gets that secret under its
        own name, and it resolves, masks and is reported like any reference."""
        if not isinstance(data, dict) or "secrets" not in data:
            return data
        names = data["secrets"]
        if not isinstance(names, list) or not all(
            isinstance(name, str) and SECRET_NAME.fullmatch(name) for name in names
        ):
            raise ValueError("secrets: a list of variable names, such as [BRAVE_API_KEY]")
        if getattr(cls, "transport", None) == "http" and data.get("command") is None:
            raise ValueError("secrets needs a command: a server OneTool does not start has no env")
        env = dict(data.get("env") or {})
        if clash := sorted(set(names) & set(env)):
            raise ValueError(f"{', '.join(clash)}: in both secrets and env; keep one")
        if own := sorted(set(names) & {PROJECT, CLIENT, PORT}):
            raise ValueError(f"{', '.join(own)}: OneTool's own variable, not a secret")
        rest = {key: value for key, value in data.items() if key != "secrets"}
        return {**rest, "env": {**env, **{name: f"${{{name}}}" for name in names}}}

    @model_validator(mode="before")
    @classmethod
    def implied_share(cls, data: Any) -> Any:
        """With no `share`, a server whose launch uses ${ONETOOL_CLIENT} gets one instance
        per client, and one using ${ONETOOL_PROJECT} one per project. Only the keys where
        the variables resolve count, so a description naming one changes nothing."""
        if isinstance(data, dict) and "share" not in data:
            launch = json.dumps([data.get(key) for key in LAUNCH_KEYS], default=str)
            if CLIENT_REFERENCE.search(launch):
                return {**data, "share": "client"}
            if PROJECT_REFERENCE.search(launch):
                return {**data, "share": "project"}
        return data

    def effective_mode(self, default: Mode) -> Mode:
        """Its own mode; a `proxy_tools` list implies proxy mode; else the top-level `default`."""
        return self.mode or ("proxy" if self.proxy_tools is not None else default)

    @field_validator("tools")
    @classmethod
    def nonempty_tools(cls, value: dict[str, ToolCuration]) -> dict[str, ToolCuration]:
        if any(not name.strip() for name in value):
            raise ValueError("tool names must not be empty")
        return value

    @field_validator("include_tools", "exclude_tools", "proxy_tools")
    @classmethod
    def nonempty(cls, value: list[str] | None) -> list[str] | None:
        return nonempty_patterns(value)

    @field_validator("rename_tools")
    @classmethod
    def rename_rules(cls, value: dict[str, str]) -> dict[str, str]:
        for source, target in value.items():
            stars = source.count("*")
            if not source.strip() or stars > 1 or target.count("*") > stars:
                raise ValueError(
                    "rename_tools: at most one * per side; a target * needs one in its pattern"
                )
            if not target.replace("*", "x").isidentifier() or keyword.iskeyword(target):
                raise ValueError(f"rename_tools: {target!r} is not a Python name")
        return value

    enabled: bool = True
    timeout_seconds: Annotated[float, Field(gt=0, le=3600, allow_inf_nan=False)] = 60


def number_text(value: Any) -> Any:
    """A process only receives strings, so an unquoted port such as 8080 is its text. YAML's
    booleans have several spellings (yes, on, true), so one stays refused."""
    if isinstance(value, bool):
        raise ValueError(f"write it in quotes: '{str(value).lower()}'")
    return str(value) if isinstance(value, int | float) else value


# The text of an argument, env value or header: an unquoted number becomes its string form.
Text = Annotated[str, BeforeValidator(number_text)]


# True passes OneTool's whole environment to the server; a list passes just those names,
# for values bound to the login session or machine (SSH_AUTH_SOCK, AWS_PROFILE).
InheritEnv = bool | list[Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]]


class StdioServer(Server):
    transport: ClassVar[str] = "stdio"  # Inferred: a command and no url.
    command: Annotated[str, Field(min_length=1)]
    args: list[Text] = Field(default_factory=list)
    cwd: str | None = None
    env: dict[str, Text] = Field(default_factory=dict)
    inherit_env: InheritEnv = False
    # Arguments for the server's own command, run when OneTool closes an instance normally.
    on_close: list[Text] | None = None

    @field_validator("command")
    @classmethod
    def command_not_blank(cls, value: str) -> str:
        return literal_command(value)


def server_kind(value: Any) -> str | None:
    """A url makes an entry HTTP, a command without one stdio; FastMCP's own MCP config
    infers it the same way, but its models are not strict, so OneTool cannot reuse them."""
    if isinstance(value, dict):
        return "http" if "url" in value else "stdio" if "command" in value else None
    return getattr(value, "transport", None)


def literal_command(value: str) -> str:
    if not value.strip() or "${" in value or "\x00" in value:
        raise ValueError("command must be a literal executable name or path")
    return value


class HttpServer(Server):
    transport: ClassVar[str] = "http"  # Inferred: a url, with or without a command.
    url: str
    headers: dict[str, Text] = Field(default_factory=dict)
    auth: Annotated[OAuthConfig | BasicAuth, Field(discriminator="type")] | None = None
    # A local server OneTool starts on first use and stops with itself, then reaches at `url`.
    command: str | None = None
    args: list[Text] = Field(default_factory=list)
    cwd: str | None = None
    env: dict[str, Text] = Field(default_factory=dict)
    inherit_env: InheritEnv = False

    @field_validator("command")
    @classmethod
    def command_not_blank(cls, value: str | None) -> str | None:
        return None if value is None else literal_command(value)

    @field_validator("auth", mode="before")
    @classmethod
    def auth_shorthand(cls, value: Any) -> Any:
        """`auth: oauth` is `{type: oauth}` with the server's default scopes."""
        if value == "oauth":
            return {"type": "oauth"}
        if isinstance(value, str):
            raise ValueError(
                "write auth: oauth, {type: oauth, scopes: [...]} or "
                "{type: basic, username: ..., password: ...}"
            )
        return value

    @model_validator(mode="after")
    def auth_conflict(self) -> Self:
        if self.auth and any(key.lower() == "authorization" for key in self.headers):
            raise ValueError(f"Authorization header conflicts with {self.auth.type} auth")
        return self

    @model_validator(mode="after")
    def started_locally(self) -> Self:
        launch = {"args", "cwd", "env", "inherit_env"} & self.model_fields_set
        if self.command is None and launch:
            raise ValueError(f"{', '.join(sorted(launch))} needs command")
        host = urlsplit(self.url).hostname or ""
        if self.command is not None and host not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("a server OneTool starts must have a localhost url")
        return self


RESERVED_NAMES = (
    "onetool",
    "ot",
    "ot_util",
    "call_tool",
    "call_tools",
    "set_format",
    "results",
    "helpers",
)


def server_name(name: str) -> str:
    if name in RESERVED_NAMES:
        raise ValueError("reserved; the reserved names are " + ", ".join(RESERVED_NAMES))
    if name.startswith("onetool_"):
        # Its tools would be named onetool_<...>, and those names are OneTool's own tools.
        raise ValueError("reserved; names starting with onetool_ are OneTool's own tools")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
        example = re.sub(r"[^a-z0-9_]", "_", name.lower()).lstrip("0123456789_") or "my_server"
        raise ValueError(
            f"names are lowercase letters, digits and _ ([a-z][a-z0-9_]*), such as {example}"
        )
    return name


ServerName = Annotated[str, AfterValidator(server_name)]


ServerEntry = Annotated[
    Annotated[StdioServer, Tag("stdio")] | Annotated[HttpServer, Tag("http")],
    Discriminator(
        server_kind,
        custom_error_type="server_kind",
        custom_error_message="give a url (HTTP) or a command (stdio)",
    ),
]


class Execution(StrictModel):
    timeout_seconds: Annotated[float, Field(gt=0, le=3600, allow_inf_nan=False)] = 300
    max_output_bytes: Annotated[int, Field(ge=1024, le=1048576)] = 65536
    max_tool_calls: Annotated[int, Field(ge=1, le=1000)] = 100
    # How long reload, disable and restart let running calls finish before cancelling them.
    drain_seconds: Annotated[float, Field(ge=0, le=60, allow_inf_nan=False)] = 5


class SessionConfig(StrictModel):
    """Persistent Python sessions: the caller's own, and named ones any caller can reach."""

    enabled: bool = True
    idle_seconds: Annotated[float, Field(gt=0, le=86400, allow_inf_nan=False)] = 1800
    max_memory_bytes: Annotated[int, Field(ge=1_000_000, le=4_000_000_000)] = 100_000_000
    max_host_calls: Annotated[int, Field(ge=1, le=100_000)] = 100_000
    # Live sessions, each holding one Monty worker of about 5 MiB.
    max_sessions: Annotated[int, Field(ge=1, le=256)] = 16


class SharedConfig(StrictModel):
    """A shared gateway: whether `serve` uses one, which project folders clients may name,
    how long a project or client instance of a server may sit idle before it is closed, and
    how long the gateway runs after its last client leaves."""

    enabled: bool = True
    project_roots: Annotated[list[str], Field(min_length=1)] | None = None
    instance_idle_seconds: Annotated[float, Field(gt=0, le=86400, allow_inf_nan=False)] = 1800
    gateway_idle_seconds: Annotated[float, Field(gt=0, le=86400, allow_inf_nan=False)] = 600


class UsageConfig(StrictModel):
    """Usage counts: one file per UTC day under runtime/<config>/usage, kept retention_days days."""

    enabled: bool = True
    retention_days: Annotated[int, Field(ge=1, le=366)] = 7


LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}  # Where llm.base_url may be plain http.
LLM_REFERENCE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")


class LlmConfig(StrictModel):
    """One model connection for ot_util.llm: a provider, a model and an API key from secrets."""

    type: Literal["openai", "anthropic", "openrouter"]
    model: Annotated[str, Field(min_length=1)]
    api_key: str
    thinking: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None = None
    base_url: str | None = None
    timeout_seconds: Annotated[float, Field(ge=1, le=600)] = 60
    max_input_chars: Annotated[int, Field(ge=1, le=2_000_000)] = 100_000
    max_output_tokens: Annotated[int, Field(ge=1, le=200_000)] = 4096
    max_calls: Annotated[int, Field(ge=1, le=100)] = 10

    @field_validator("api_key")
    @classmethod
    def secret_reference(cls, value: str) -> str:
        if not LLM_REFERENCE.fullmatch(value):
            raise ValueError(
                "write a ${NAME} reference to the secrets file, such as ${ANTHROPIC_API_KEY}, "
                "and set it with `onetool secrets set NAME`; a literal key is not accepted"
            )
        return value

    @field_validator("base_url")
    @classmethod
    def http_url(cls, value: str | None) -> str | None:
        """https, or http to this computer only: the API key goes with every request."""
        if value is None:
            return value
        if not re.fullmatch(r"https?://[^\s/]+(/\S*)?", value):
            raise ValueError("write an https:// address, such as https://api.openai.com/v1")
        if value.startswith("http://") and urlsplit(value).hostname not in LOCAL_HOSTS:
            raise ValueError(
                "write an https:// address: the API key would cross the network in clear "
                "text. http:// is for localhost, 127.0.0.1 or [::1] only"
            )
        return value


class LoggingConfig(StrictModel):
    level: Annotated[
        Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        BeforeValidator(lambda value: value.upper() if isinstance(value, str) else value),
    ] = "INFO"
    # Off by default; a path is relative to the config's folder, such as
    # runtime/logs/onetool.log. `false` turns off a file an included config set.
    file: str | Literal[False] | None = None
    format: Literal["text", "json"] = "text"


# OneTool's own tools, whose descriptions `descriptions` may replace.
OWN_TOOLS = (
    "execute",
    "search",
    "help",
    "check",
    "onetool_get_status",
    "onetool_reload",
    "onetool_manage_servers",
    "onetool_read_results",
    "onetool_manage_results",
)


class GatewayConfig(StrictModel):
    env: dict[str, Text] = Field(default_factory=dict)
    # The call form uses a made-up server, `foo`, and says so: a config name made the text
    # depend on server order and `enabled`, and the server lines give the real names.
    instructions: str = (
        "The configured MCP servers' tools are not listed; call them from Python in execute. "
        "For a server named foo, write await foo.<tool>(arg=value): the server name, a dot, "
        "then the tool name as search shows it. One "
        "search returns each tool's exact call line and what it returns; then do the whole job "
        "in one execute, returning only the answer. Inside execute, ot.search, ot.help and "
        "ot.describe_tool look things up. help shows servers and their state, "
        "onetool_manage_servers controls them, onetool_get_status diagnoses, and "
        "onetool_read_results reads stored output. "
        "Never replay unknown outcomes."
    )
    # The `help` overview's rules: read on demand, so longer guidance belongs here.
    help_rules: list[str] = [
        "return selects the answer; print is for diagnostics, captured and bounded",
        "await ot.search, ot.help, ot.list_tools, ot.describe_tool, ot.list_servers and "
        'ot.get_status inside execute too; help("ot"), help("results") and help("helpers") '
        "describe each",
        'Python here is the Monty subset; onetool_get_status(detail="full") lists what is '
        "unsupported and which modules import",
        "a tool with no declared return gives a dict for structured content, otherwise text; "
        "ot.parse(text) reads JSON or JSON lines",
        "never replay a call whose outcome is unknown",
    ]
    descriptions: dict[str, str] = Field(default_factory=dict)
    client_hints: bool = True
    mode: Mode = "code"
    # How search hits and server listings show arguments: names, or each one's meaning.
    argument_detail: Literal["names", "full"] = "names"
    # Run a call written with a tool's upstream name, or its server's name twice, with a notice.
    accept_upstream_tool_names: bool = False
    # Answer tool lists and search from a small cache, and start a server on first use.
    fast_start: bool = True
    version: int
    servers: dict[ServerName, ServerEntry]
    execution: Execution = Field(default_factory=Execution)
    session: SessionConfig = Field(default_factory=SessionConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    usage: UsageConfig = Field(default_factory=UsageConfig)
    shared: SharedConfig = Field(default_factory=SharedConfig)
    llm: LlmConfig | None = None
    ot_util: UtilConfig = Field(default_factory=UtilConfig)

    @field_validator("version")
    @classmethod
    def v4_only(cls, value: int) -> int:
        if value != 4:
            raise ValueError("version must be 4")
        return value

    @model_validator(mode="after")
    def code_false_needs_a_listing(self) -> Self:
        """`code: false` leaves only the client's direct call, so the tool must be listed."""
        for server in self.servers.values():
            if server.effective_mode(self.mode) != "proxy" and any(
                not item.code for item in server.tools.values()
            ):
                raise ValueError(
                    "code: false needs the server in proxy mode (mode: proxy or proxy_tools); "
                    "otherwise nothing could call the tool"
                )
        return self

    @field_validator("descriptions")
    @classmethod
    def own_tools(cls, value: dict[str, str]) -> dict[str, str]:
        if any(name not in OWN_TOOLS for name in value):
            raise ValueError("descriptions: only " + ", ".join(OWN_TOOLS))
        return value


class YamlProblem(ConfigError):
    """A problem at one line of a YAML file, which the reader prefixes with the path."""

    def __init__(self, line: int, message: str) -> None:
        super().__init__(message)
        self.line = line


class UniqueLoader(yaml.SafeLoader):
    """SafeLoader which rejects duplicate mapping keys before schema validation."""

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Any, Any]:
        keys: set[Any] = set()
        for key_node, _ in node.value:
            # A merge key never reaches SafeConstructor's merge, whose results depend on
            # string interning in PyYAML 6.0.4 (yaml/pyyaml#1013): the anchors it would
            # need are refused too.
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise YamlProblem(
                    key_node.start_mark.line + 1,
                    "YAML merge keys (<<) are not supported; write each key in full",
                )
            key = self.construct_object(key_node, deep=deep)
            try:
                if key in keys:
                    raise YamlProblem(key_node.start_mark.line + 1, "duplicate YAML key")
                keys.add(key)
            except TypeError:
                raise ConfigError("YAML mapping keys must be scalar") from None
        return super().construct_mapping(node, deep=deep)


# Pydantic's error types in words. Its own messages are not used: some hold the input.
PLAIN = {
    "missing": "required",
    "string_type": "must be a string",
    "int_type": "must be a whole number",
    "int_parsing": "must be a whole number",
    "int_from_float": "must be a whole number",
    "float_type": "must be a number",
    "float_parsing": "must be a number",
    "finite_number": "must be a finite number",
    "bool_type": "must be true or false",
    "bool_parsing": "must be true or false",
    "list_type": "must be a list",
    "dict_type": "must be a mapping",
    "model_type": "must be a mapping",
    "model_attributes_type": "must be a mapping",
    "string_too_short": "must not be empty",
    "greater_than": "must be greater than {gt}",
    "greater_than_equal": "must be at least {ge}",
    "less_than": "must be less than {lt}",
    "less_than_equal": "must be at most {le}",
    "too_short": "needs at least {min_length} item",
    "string_pattern_mismatch": "must match {pattern}",
    "literal_error": "must be {expected}",
    "union_tag_invalid": "{discriminator} must be {expected_tags}",
    "union_tag_not_found": "needs {discriminator}",
    "server_kind": "give a url (HTTP) or a command (stdio)",
}
UNION_TAGS = {"servers": ("stdio", "http"), "auth": ("oauth", "basic")}


def plain_location(loc: tuple[Any, ...]) -> tuple[str, ...]:
    """The keys as written: without Pydantic's union tags or its [key] marker."""
    parts: list[str] = []
    for part in map(str, loc):
        if part == "[key]":
            continue
        if len(parts) >= 1 and parts[-1] == "auth" and part in UNION_TAGS["auth"]:
            continue
        if len(parts) == 2 and parts[0] == "servers" and part in UNION_TAGS["servers"]:
            continue
        parts.append(part)
    return tuple(parts)


def _schema_error(
    exc: ValidationError, source: Callable[[tuple[str, ...]], str] | None = None
) -> ConfigError:
    # Pydantic's usual string form includes rejected values. Never emit it. The context
    # used below holds only the schema's own bounds and allowed values, never the input.
    failures = []
    for item in exc.errors(include_input=False, include_url=False):
        location = plain_location(item["loc"])
        origin = source(location) + " " if source else ""
        failures.append(f"{origin}{'.'.join(location) or 'config'}: {plain_message(item)}")
    return ConfigError("; ".join(failures))


def plain_value(value: Any) -> str:
    """A bound as written: 0, not 0.0."""
    return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)


def plain_message(item: Any) -> str:
    """What is wrong and what to write instead: the nearest key or the allowed values."""
    kind, context = item["type"], item.get("ctx") or {}
    if kind == "extra_forbidden":
        name = str(item["loc"][-1]) if item["loc"] else ""
        near = difflib.get_close_matches(name, sorted(_KEYS - {name}), n=1)
        return f"unknown key (did you mean {near[0]}?)" if near else "unknown key"
    if kind == "value_error" and "error" in context:
        # Only OneTool's own validators raise these, with messages that hold no input.
        return str(context["error"])
    template = PLAIN.get(kind)
    if template is None:
        return "invalid value"
    try:
        return template.format(**{key: plain_value(value) for key, value in context.items()})
    except KeyError:
        return template.split(" {")[0]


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


def expand_home(value: str) -> str:
    """Expand a leading `~` or `~/` to the home folder. `~user` depends on other accounts."""
    if not value.startswith("~"):
        return value
    if value != "~" and value[1] not in "/" + os.sep:
        raise ConfigError("~user paths are not supported; write ~/ or a full path")
    return os.path.expanduser(value)


def _path(value: str, directory: Path, location: str) -> str:
    try:
        expanded = expand_home(value)
    except ConfigError as exc:
        raise ConfigError(f"{location}: {exc}") from None
    return os.path.abspath(directory / expanded)


if TYPE_CHECKING:
    from onetool.secrets import Variables


def runtime_folder(path: Path) -> Path:
    """A config's own folder for its gateway, cache, results and usage counts:
    runtime/<config file name without extension>/ beside it, so two configs in one folder
    never share a gateway."""
    return path.absolute().parent / "runtime" / path.stem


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

    @property
    def runtime(self) -> Path:
        return runtime_folder(self.path)

    def with_server(self, name: str, candidate: LoadedConfig) -> LoadedConfig:
        """This config with one server's definition, and what it needs, from `candidate`.
        Secret values are kept from both, so neither load's values reach a log."""
        secrets = tuple(
            sorted(set(self.secret_values + candidate.secret_values), key=len, reverse=True)
        )
        return replace(
            self,
            model=self.model.model_copy(
                update={"servers": {**self.model.servers, name: candidate.model.servers[name]}}
            ),
            secret_values=secrets,
            env_names=self.env_names | candidate.env_names,
            variables=candidate.variables,
            sources=candidate.sources,
            server_sources={**self.server_sources, name: candidate.server_sources[name]},
            templates={**self.templates, name: candidate.templates[name]},
            server_errors={n: m for n, m in candidate.server_errors.items() if n == name},
        )

    def redacted_env(self) -> dict[str, bool]:
        return {
            name: bool(self.variables and self.variables.present(name))
            for name in sorted(self.env_names)
        }

    def resolve_server(
        self,
        name: str,
        project: str | None = None,
        client: str | None = None,
        port: int | None = None,
    ) -> StdioServer | HttpServer:
        """One instance's definition, with OneTool's own names filled in: the project
        folder, the client ID and the started server's port."""
        if name in self.server_errors:
            raise ConfigError(self.server_errors[name])
        template = self.templates.get(name, self.model.servers[name])
        if self.variables is None:
            return template
        own = {PROJECT: project, CLIENT: client, PORT: None if port is None else str(port)}
        self.variables.own = {key: value for key, value in own.items() if value is not None}
        try:
            return resolve_values(template, self.variables, runtime=True)
        finally:
            self.variables.own = {}


def read_document(path: Path, *, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """Safe single-document mapping loader shared by config and secrets."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(1048577)
    except FileNotFoundError:
        raise ConfigError(f"{path}: no such file") from None
    except IsADirectoryError:
        raise ConfigError(f"{path}: a folder, not a file") from None
    except PermissionError:
        raise ConfigError(f"{path}: cannot read it (permission denied)") from None
    except OSError:
        raise ConfigError(f"{path}: cannot read it") from None
    if len(raw) > 1048576:
        raise ConfigError(f"{path}:1 config exceeds 1 MiB")
    try:
        text = raw.decode("utf-8")
        for token in yaml.scan(text):
            if isinstance(token, AliasToken | AnchorToken):
                raise YamlProblem(
                    token.start_mark.line + 1,
                    "YAML anchors and aliases are not supported; quote values that start "
                    "with * or &",
                )
        document = yaml.load(text, Loader=UniqueLoader)
    except YamlProblem as exc:
        raise ConfigError(f"{path}:{exc.line} {exc}") from None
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

    def expand_variables(value: str) -> str:
        return variables.expand_text(value, runtime=runtime)

    def mask(template: str, value: str) -> None:
        # A literal written in a server's env or headers can be a credential; a value made
        # only from the config's own top-level env is not, so it stays readable (F21).
        if maskable(value) and not variables.shared_only(template):
            variables.masks.add(value)

    variables.missing = set()
    try:
        launch: dict[str, Any] = {}
        if isinstance(server, StdioServer) or server.command is not None:
            env = {key: expand_variables(value) for key, value in variables.shared.items()}
            for key, template in server.env.items():
                env[key] = expand_variables(template)
                mask(template, env[key])
            args = [expand_variables(v) for v in server.args]
            cwd = server.cwd
            if cwd is not None and (PROJECT_REFERENCE.search(cwd) or CLIENT_REFERENCE.search(cwd)):
                cwd = expand_variables(cwd)
            launch = {"args": args, "env": env, "cwd": cwd}
            if isinstance(server, StdioServer) and server.on_close is not None:
                launch["on_close"] = [expand_variables(v) for v in server.on_close]
            # Values passed through by name are masked like secret values.
            if isinstance(server.inherit_env, list):
                variables.masks.update(
                    value
                    for name in server.inherit_env
                    if maskable(value := os.environ.get(name, ""))
                )
        if isinstance(server, StdioServer):
            variables.check_missing()
            return server.model_copy(update=launch)
        url = expand_variables(server.url)
        headers = {key: expand_variables(value) for key, value in server.headers.items()}
        for key, template in server.headers.items():
            mask(template, headers[key])
        auth = server.auth
        if isinstance(auth, BasicAuth):
            auth = auth.model_copy(
                update={
                    "username": expand_variables(auth.username),
                    "password": expand_variables(auth.password),
                }
            )
            mask(server.auth.password, auth.password)  # type: ignore[union-attr]
            variables.masks.add(auth.header())
            variables.masks.add(auth.header().removeprefix("Basic "))
        variables.check_missing()
    finally:
        variables.missing = None
    if runtime or "${" not in url:
        _validate_url(url)
    server = server.model_copy(update={"auth": auth})
    if urlsplit(url).query:
        variables.masks.add(url)
        variables.masks.update(
            part.partition("=")[2]
            for part in urlsplit(url).query.split("&")
            if maskable(part.partition("=")[2])
        )
    return server.model_copy(update={"url": url, "headers": headers, **launch})


def own_scoped(server: StdioServer | HttpServer) -> None:
    """OneTool's own references only where each instance has one value for them."""
    if own := OWN_DEFAULT.search(server.model_dump_json()):
        raise ConfigError(f"${{{own.group(1)}}} takes no default; OneTool sets it")
    if CLIENT_REFERENCE.search(server.model_dump_json()):
        outside = server.model_copy(update={"env": {}, "args": [], "cwd": None})
        if isinstance(server, HttpServer) or CLIENT_REFERENCE.search(outside.model_dump_json()):
            raise ConfigError(f"${{{CLIENT}}} goes only in a stdio server's env, args or cwd")
        if server.share != "client":
            raise ConfigError(
                f"${{{CLIENT}}} needs share: client; with share: {server.share} one instance "
                "serves several clients"
            )
    if PORT_REFERENCE.search(server.model_dump_json()):
        outside = server.model_copy(update={"url": "", "args": []})
        if (
            isinstance(server, StdioServer)
            or server.command is None
            or PORT_REFERENCE.search(outside.model_dump_json())
        ):
            raise ConfigError(f"${{{PORT}}} goes only in a started HTTP server's url and args")
    if not PROJECT_REFERENCE.search(server.model_dump_json()):
        return
    if isinstance(server, HttpServer):
        raise ConfigError(
            f"${{{PROJECT}}} is for stdio servers: a started HTTP server is one process for "
            "every project"
        )
    launch = json.dumps([getattr(server, key, None) for key in LAUNCH_KEYS])
    if server.share == "gateway" and PROJECT_REFERENCE.search(launch):
        raise ConfigError(
            f"${{{PROJECT}}} needs share: project or client; with share: gateway one instance "
            "serves every project"
        )
    if server.cwd is not None and PROJECT_REFERENCE.search(server.cwd):
        if not PROJECT_REFERENCE.match(server.cwd):
            raise ConfigError(f"a cwd with ${{{PROJECT}}} must start with it")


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
    for own in OWN_VARIABLES:
        if own in model.env:
            raise ConfigError(
                f"{composed.location(('env', own))} env.{own}: OneTool sets {own} for each "
                "server instance; remove it"
            )
        if own in variables.values:
            raise ConfigError(
                f"{secrets_path} {own}: OneTool sets {own} for each server instance; "
                "remove it from the secrets file"
            )
    if model.llm is not None:
        # The key must be set now, and its value is masked in every log line and error.
        where = f"{composed.location(('llm', 'api_key'))} llm.api_key"
        try:
            variables.expand_text(model.llm.api_key)
        except ConfigError as exc:
            raise ConfigError(f"{where}: {exc}") from None
        name = model.llm.api_key[2:-1]
        if name not in variables.values:
            # A value from the config's own env is never masked, so the key may not live there.
            raise ConfigError(
                f"{where}: {name} is set in the config's env, not in the secrets file; "
                f"set it with `onetool secrets set {name}` and remove it from env"
            )
    resolved: dict[str, StdioServer | HttpServer] = {}
    templates: dict[str, StdioServer | HttpServer] = {}
    errors: dict[str, str] = {}
    for name, server in model.servers.items():
        directory = composed.origin(("servers", name)).parent
        if isinstance(server, StdioServer) or server.command is not None:
            command, cwd = server.command, server.cwd
            assert command is not None
            if "/" in command or "\\" in command:
                where = composed.location(("servers", name, "command"))
                command = _path(command, directory, f"{where} servers.{name}.command")
            if cwd is not None and not PROJECT_REFERENCE.match(cwd):
                where = composed.location(("servers", name, "cwd"))
                cwd = _path(cwd, directory, f"{where} servers.{name}.cwd")
            server = server.model_copy(update={"command": command, "cwd": cwd})
        templates[name] = server
        try:
            own_scoped(server)
            resolved[name] = resolve_values(server, variables, runtime=False)
        except ConfigError as exc:
            detail = f"{composed.location(('servers', name))} servers.{name}: {exc}"
            if not defer_errors:
                raise ConfigError(detail) from None
            errors[name] = detail
            resolved[name] = server
    logging = model.logging
    if logging.file is None or logging.file is False:
        logging = logging.model_copy(update={"file": None})
    else:
        declared = "file" in logging.model_fields_set
        folder = composed.origin(("logging", "file")).parent if declared else path.parent
        where = f"{composed.location(('logging', 'file'))} logging.file"
        logging = logging.model_copy(update={"file": _path(logging.file, folder, where)})
    shared = model.shared
    if shared.project_roots is not None:
        folder = composed.origin(("shared", "project_roots")).parent
        where = f"{composed.location(('shared', 'project_roots'))} shared.project_roots"
        roots = [_path(root, folder, where) for root in shared.project_roots]
        shared = shared.model_copy(update={"project_roots": roots})
    model = model.model_copy(update={"servers": resolved, "logging": logging, "shared": shared})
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


# Every key the config accepts, for "did you mean" hints.
_KEYS = {
    key
    for model in (
        GatewayConfig,
        StdioServer,
        HttpServer,
        ToolCuration,
        ArgumentCuration,
        LoggingConfig,
        Execution,
        SessionConfig,
        SharedConfig,
        UsageConfig,
        UtilConfig,
        OAuthConfig,
        BasicAuth,
    )
    for key in model.model_fields
}


def requirements(config: LoadedConfig) -> dict[str, str]:
    """For check-config: each server's transport, the variables and login it needs, and
    whether each variable is set. Reads no keychain and launches nothing."""
    from onetool.secrets import REFERENCE

    report = {}
    for name, template in config.templates.items():
        found = set(REFERENCE.findall(template.model_dump_json()))
        # OneTool's own variables get their values per instance, never from the user.
        names = sorted(
            (m for m in found if m[0] not in {PROJECT, CLIENT, PORT}), key=lambda m: m[0]
        )

        def state(variable: str, default: str) -> str:
            if config.variables and config.variables.present(variable):
                return "set"
            return "default" if default else "missing"

        variables = [f"{variable} ({state(variable, default)})" for variable, default in names]
        parts = [template.transport if template.enabled else f"{template.transport}, disabled"]
        if variables:
            parts.append("needs " + ", ".join(variables))
        inherited = getattr(template, "inherit_env", False)
        if isinstance(inherited, list) and inherited:
            states = [f"{n} ({'set' if n in os.environ else 'not set'})" for n in inherited]
            parts.append("inherits " + ", ".join(states))
        if isinstance(template, HttpServer) and template.auth is not None:
            parts.append(
                "browser login (OAuth) on first enable"
                if template.auth.type == "oauth"
                else "Basic auth"
            )
        report[name] = "; ".join(parts)
    return report


def runnable(command: str) -> bool:
    """An executable path, or a name on OneTool's PATH."""
    if os.sep in command:
        return os.access(command, os.X_OK) and not os.path.isdir(command)
    return shutil.which(command) is not None


def warnings(model: GatewayConfig) -> list[str]:
    """Settings that load but will not do what they seem to: for check-config."""
    found = []
    if "mode" in model.model_fields_set and model.mode == "code":
        found.append("mode: code is the default; remove it")
    for name, server in model.servers.items():
        if server.enabled and not server.description:
            found.append(f"servers.{name}: no description; the model sees only the name")
        if hasattr(builtins, name) or keyword.iskeyword(name):
            kind = "keyword" if keyword.iskeyword(name) else "builtin"
            found.append(
                f"servers.{name}: named like a Python {kind}, so its tools are called with "
                f'call_tool("{name}_<tool>", {{...}}), not {name}.<tool>()'
            )
        if server.command is not None and not runnable(server.command):
            found.append(
                f"servers.{name}.command: {server.command} is not found here; "
                "the MCP client's PATH may differ"
            )
        if server.mode == "proxy" and server.proxy_tools is not None:
            found.append(f"servers.{name}.mode: proxy is implied by proxy_tools; remove it")
        if server.mode == "code" and server.proxy_tools is not None:
            found.append(f"servers.{name}.proxy_tools: has no effect with mode: code")
        if server.effective_mode(model.mode) != "proxy":
            if "listing" in server.model_fields_set:
                found.append(f"servers.{name}.listing: has no effect outside proxy mode")
            found += [
                f"servers.{name}.tools.{key}.listing: has no effect outside proxy mode"
                for key, item in server.tools.items()
                if item.listing is not None
            ]
    return found


def load_for_serve(path: Path, secrets_path: Path | None = None) -> LoadedConfig:
    """Load a config the way `onetool serve` does: a secrets.yaml beside it is used when no
    other secrets file is named, and one server's error leaves the others usable."""
    beside = path.parent / "secrets.yaml"
    if secrets_path is None and beside.is_file():
        secrets_path = beside
    return load_config(path, secrets_path=secrets_path, defer_errors=True)
