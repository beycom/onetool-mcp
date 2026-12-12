"""Explicit, local-first command line interface."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from onetool import __version__

# Every other import is made by the command that needs it: `--version` and `help` load no
# config code, and `status` and `stop` load no FastMCP unless a gateway answers.
if TYPE_CHECKING:
    from mcp.types import CallToolResult

    from onetool.config import LoadedConfig

# Used when no path is given: the project's own OneTool folder in the working directory.
DEFAULT_CONFIG = Path(".onetool/onetool.yaml")
CONFIG_HELP = f"default: $ONETOOL_CONFIG, else {DEFAULT_CONFIG}"
SECRETS_HELP = "default: secrets.yaml beside the config"
SECRET_ACTIONS = {
    "init": "create the file's key in the keychain; run once, before set",
    "set": "encrypt and store one value, read from the prompt or one piped line",
    "unset": "remove one value",
    "encrypt": "encrypt plain values written into the file by hand",
    "audit": "show names, storage form and permissions; never values",
    "rotate": "re-encrypt under a new key and delete the old one",
}
# How long past execution.timeout_seconds a call to the gateway waits: queueing and the trip.
CALL_MARGIN = 30
# Each server's on_close may take up to 10 seconds, after in-flight calls drain.
STOP_SECONDS = 30.0
NO_GATEWAY = "no gateway runs for this config; start it with onetool start"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="onetool", description="MCP gateway with Python orchestration"
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in [
        ("serve", "run the gateway here, serving MCP over HTTP on 127.0.0.1"),
        ("start", "run the gateway in the background, unless it already runs"),
        ("stop", "stop the gateway for this config"),
        ("connect", "print the URL and header an MCP client needs"),
        ("status", "show what is connected and running"),
        ("check-config", "validate config locally"),
    ]:
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--config", type=Path, help=CONFIG_HELP)
        command.add_argument("--secrets", type=Path, help=SECRETS_HELP)
        if name == "status":
            command.add_argument(
                "--detail",
                choices=["summary", "full"],
                default="summary",
                help="full adds usage",
            )
        if name == "serve":
            # How `onetool start` runs it: stderr goes quiet once it serves.
            command.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
        if name == "connect":
            command.add_argument(
                "--client",
                metavar="ID",
                help="add a client ID to the URL: 1 to 64 letters, digits, _ or -. Clients "
                "with different IDs get their own instance of a server with share: client",
            )
            command.add_argument(
                "--project",
                nargs="?",
                type=Path,
                const=Path(),
                metavar="DIR",
                help="add a project folder to the URL; default DIR: the current folder",
            )
            token = command.add_mutually_exclusive_group()
            token.add_argument(
                "--show-token",
                action="store_true",
                help="print the token itself, for a client that cannot read the environment",
            )
            token.add_argument(
                "--rotate",
                action="store_true",
                help="replace the token; only while the gateway is stopped",
            )
    usage = commands.add_parser("help", help="show this usage, or one command's")
    usage.add_argument("topic", nargs="?", metavar="COMMAND", help="the command to explain")
    # A CLI command that calls an MCP tool takes the tool's word; info is the one exception,
    # since help means usage in a CLI.
    for name, help_text in [
        ("execute", "run Python, as the execute tool does"),
        ("search", "find tools by task, as the search tool does"),
        ("info", "show servers or tools, as the help tool does"),
    ]:
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--config", type=Path, help=CONFIG_HELP)
        command.add_argument("--secrets", type=Path, help=SECRETS_HELP)
        command.add_argument(
            "--project", type=Path, help="the project folder; default: the current folder"
        )
        if name == "execute":
            code = command.add_mutually_exclusive_group()
            code.add_argument("-c", dest="code", help="the code; default: read from stdin")
            code.add_argument("-f", dest="file", type=Path, help="a file holding the code")
            command.add_argument(
                "--session",
                default=os.environ.get("ONETOOL_SESSION") or None,
                help="a named Python session to keep names in; default: $ONETOOL_SESSION. "
                "Without one, names are cleared after each call",
            )
        else:
            command.add_argument(
                "query",
                nargs=None if name == "search" else "?",
                help="what the tool should do, in words"
                if name == "search"
                else "a server name, a tool name or words; default: the overview",
            )
        if name == "info":
            command.add_argument(
                "--detail",
                choices=["summary", "full"],
                default="summary",
                help="full adds the config, versions and Python sandbox limits",
            )
    init = commands.add_parser("init", help="write a starter config and its .gitignore")
    init.add_argument("--config", type=Path, help=CONFIG_HELP)
    init.add_argument(
        "--force", action="store_true", help="replace an existing config, keeping a backup"
    )
    secrets_command = commands.add_parser("secrets", help="manage the encrypted secrets file")
    secret_actions = secrets_command.add_subparsers(dest="secret_action", required=True)
    for action, action_help in SECRET_ACTIONS.items():
        child = secret_actions.add_parser(action, help=action_help)
        child.add_argument("--config", type=Path, help=CONFIG_HELP)
        child.add_argument("--secrets", type=Path, help=SECRETS_HELP)
        if action in {"set", "unset"}:
            child.add_argument("name", help="the secret's name, as ${NAME} uses it")
    return parser


def main() -> int:
    parser = build_parser()
    args, extra = parser.parse_known_args()
    if extra and args.command == "secrets":
        # Never echo them: a stray argument here is likely a secret value.
        parser.error("unexpected arguments; secret values must be entered at the prompt")
    if extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    return COMMANDS[args.command](args)


def piped_line() -> str:
    """One line of stdin without its line ending, and nothing else removed."""
    line = sys.stdin.readline()
    return line[:-1].removesuffix("\r") if line.endswith("\n") else line


def secrets(args: argparse.Namespace) -> int:
    import getpass

    from onetool.config import ConfigError
    from onetool.secrets import SecretManager

    try:
        value = None
        if args.secret_action == "set":
            # Piped input is read quietly; getpass warns when it cannot hide a terminal.
            # Only the line ending is removed: spaces may be part of a secret.
            value = getpass.getpass("Secret value: ") if sys.stdin.isatty() else piped_line()
        path = args.secrets or chosen_config(args).parent / "secrets.yaml"
        report = SecretManager(path).run(args.secret_action, getattr(args, "name", None), value)
        print(json.dumps(report), file=sys.stderr)
        return 0
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except OSError:
        print("Secrets operation failed; check the file and secure keyring", file=sys.stderr)
        return 2


def init(args: argparse.Namespace) -> int:
    from onetool.initialize import ConfigExistsError, InitializationError, initialize

    try:
        for message in initialize(chosen_config(args), force=args.force):
            print(message, file=sys.stderr)
        return 0
    except ConfigExistsError as exc:
        print(exc, file=sys.stderr)
        return 1
    except OSError as exc:
        detail = str(exc) if isinstance(exc, InitializationError) else type(exc).__name__
        print(f"cannot initialize config: {detail}", file=sys.stderr)
        return 2


def chosen_config(args: argparse.Namespace) -> Path:
    """The file serve would use: --config, else $ONETOOL_CONFIG, else the default."""
    return cast(Path, args.config or Path(os.environ.get("ONETOOL_CONFIG") or DEFAULT_CONFIG))


def config_path(args: argparse.Namespace) -> Path | None:
    """The --config path, else $ONETOOL_CONFIG, else the default if it exists; None, with
    a message, otherwise."""
    chosen = args.config or os.environ.get("ONETOOL_CONFIG")
    if chosen and not Path(chosen).exists():
        print(
            f"No config at {Path(chosen).absolute()}; create it with onetool init", file=sys.stderr
        )
        return None
    if chosen:
        return Path(chosen)
    if not DEFAULT_CONFIG.is_file():
        print(
            f"No --config given and no config at {DEFAULT_CONFIG.absolute()}; "
            "pass --config PATH or create it with onetool init",
            file=sys.stderr,
        )
        return None
    return DEFAULT_CONFIG


def load(args: argparse.Namespace) -> LoadedConfig | None:
    from onetool.config import ConfigError, load_for_serve

    path = config_path(args)
    if path is None:
        return None
    try:
        return load_for_serve(path, args.secrets)
    except ConfigError as exc:
        print(f"Invalid config: {exc}", file=sys.stderr)
        return None


def check_config(args: argparse.Namespace) -> int:
    from onetool.config import requirements, warnings
    from onetool.serving import address

    config = load(args)
    if config is None:
        return 2
    # The report on stdout; errors and warnings on stderr.
    print("Config valid" if not config.server_errors else "Config has problems")
    for source in config.sources:
        print(f"Source: {source}")
    if config.secrets_path:
        print(f"Secrets: {config.secrets_path}")
    for name, line in requirements(config).items():
        source = config.server_sources[name]
        where = "" if source == config.path else f" (from {source})"
        print(f"Server {name}: {line}{where}")
    print(f"Gateway: {address(config)}")
    for message in config.server_errors.values():
        print(message, file=sys.stderr)
    for message in warnings(config.model):
        print(f"Warning: {message}", file=sys.stderr)
    return 2 if config.server_errors else 0


def serve(args: argparse.Namespace) -> int:
    config = load(args)
    if config is None:
        return 2
    try:
        # These imports can create runtime objects; validation never imports them.
        from onetool import gateway

        gateway.serve(config, background=args.background)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"gateway failed: {type(exc).__name__}: {reason(config, exc)}", file=sys.stderr)
        return 1
    return 0


def reason(config: LoadedConfig, exc: Exception) -> str:
    """An exception's text for stderr, with every secret masked: the values known when the
    config loaded, and those decrypted since."""
    from onetool.diagnostics import Redactor

    decrypted = config.variables.masks if config.variables else ()
    masks = {*config.secret_values, *decrypted}
    return Redactor(tuple(masks))(str(exc))[:500]


def start(args: argparse.Namespace) -> int:
    """Run the gateway in the background and wait until it answers. Safe to repeat: with
    the gateway already running it says so and exits 0."""
    from onetool import serving

    config = load(args)
    if config is None:
        return 2
    try:
        started = serving.start(config)
    except (serving.PortInUse, serving.Unavailable, OSError) as exc:
        print(reason(config, exc), file=sys.stderr)
        return 1
    state = "started at" if started else "already running at"
    print(f"OneTool gateway {state} {serving.address(config)}")
    return 0


def stop(args: argparse.Namespace) -> int:
    """SIGTERM the gateway and wait for it to exit; its servers close and run on_close
    first."""
    from onetool import serving

    config = load(args)
    if config is None:
        return 2
    try:
        pid = serving.stop(config, STOP_SECONDS)
    except (serving.PortInUse, serving.Unavailable) as exc:
        print(str(exc), file=sys.stderr)
        return 3
    if pid is None:
        print("no gateway runs for this config", file=sys.stderr)
    else:
        print(f"stopped the gateway (process {pid})", file=sys.stderr)
    return 0


def connect(args: argparse.Namespace) -> int:
    """What an MCP client is given: the URL and the Authorization header. The token is
    shown only on request; by default the header names a variable, and one line for a
    shell profile fills it from the token file."""
    import shlex

    from onetool import serving

    config = load(args)
    if config is None:
        return 2
    if args.client is not None and not serving.CLIENT_ID.fullmatch(args.client):
        print("a client ID is 1 to 64 letters, digits, _ or -", file=sys.stderr)
        return 2
    project = args.project.resolve() if args.project is not None else None
    if project is not None and not project.is_dir():
        print(f"the project folder {project} does not exist", file=sys.stderr)
        return 2
    try:
        if args.rotate:
            try:
                running = serving.gateway_of(config) is not None
            except serving.PortInUse:
                running = False  # What holds the port does not hold this config's token.
            if running:
                print(
                    "the gateway is running and would keep the old token; run onetool stop "
                    "first, then onetool connect --rotate, then onetool start",
                    file=sys.stderr,
                )
                return 1
            serving.rotate_token(config.runtime)
            print("the token was replaced; every client needs the new value", file=sys.stderr)
        token = serving.ensure_token(config.runtime)
    except OSError as exc:
        print(f"cannot write the token file: {type(exc).__name__}", file=sys.stderr)
        return 2
    path = shlex.quote(str(config.runtime / serving.TOKEN))
    shown = token if args.show_token else "$ONETOOL_TOKEN"
    print(f"URL:     {serving.address(config, args.client, project and str(project))}")
    print(f"Header:  Authorization: Bearer {shown}")
    if not args.show_token:
        print(f'Token:   export ONETOOL_TOKEN="$(cat {path})"')
    return 0


def status(args: argparse.Namespace) -> int:
    """What is connected and running, from the gateway when it runs, else the configured
    servers. Never starts anything."""
    from onetool import serving

    config = load(args)
    if config is None:
        return 2
    if not serving.answering(config):
        view: dict[str, Any] = {
            "gateway": None,
            "note": NO_GATEWAY,
            "servers": {
                name: {"share": server.share, "enabled": server.enabled, "state": "not started"}
                for name, server in config.model.servers.items()
            },
        }
    else:
        result = gateway_call(
            config,
            "onetool_get_status",
            {"detail": args.detail},
            serving.STATUS_CLIENT,
            timeout=serving.STATUS_SECONDS,
        )
        if isinstance(result, int):
            return result
        view = {
            name: value
            for name, value in (result.structured_content or {}).items()
            if name not in SETUP
        }
    print(as_json(view))
    return 0


def as_json(value: Any) -> str:
    """JSON for a reader at a terminal, indented, or one line for a pipe or a script."""
    return json.dumps(value, indent=2 if sys.stdout.isatty() else None, ensure_ascii=False)


def execute(args: argparse.Namespace) -> int:
    if args.code is not None:
        code = args.code
    elif args.file is not None:
        try:
            code = args.file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"cannot read {args.file}: {type(exc).__name__}", file=sys.stderr)
            return 2
    elif sys.stdin.isatty():
        print("give the code with -c CODE, -f FILE or on stdin", file=sys.stderr)
        return 2
    else:
        code = sys.stdin.read()
    # Without a named session, each call runs in a session of its own that the gateway
    # discards when it ends, so calls from one folder start clean and run side by side.
    arguments: dict[str, Any] = {"code": code}
    if args.session:
        arguments["session"] = args.session
    return call(args, "execute", arguments, throwaway=not args.session)


def search(args: argparse.Namespace) -> int:
    return call(args, "search", {"query": args.query}, lookup=True)


def help_command(args: argparse.Namespace) -> int:
    """Usage, as `onetool --help` or `onetool COMMAND --help` prints it."""
    build_parser().parse_args([args.topic, "--help"] if args.topic else ["--help"])
    return 0


# The setup sections of the full status report: info shows them, status does not.
SETUP = ("config", "runtime", "sandbox")


def info(args: argparse.Namespace) -> int:
    """The help tool's answer; with --detail full, the setup from the full status report."""
    found = request(args, "help", {"query": args.query} if args.query else {}, lookup=True)
    if isinstance(found, int) or args.detail != "full" or found.is_error:
        return found if isinstance(found, int) else print_result(found)
    report = request(args, "onetool_get_status", {"detail": "full"}, lookup=True)
    if isinstance(report, int) or report.is_error:
        return report if isinstance(report, int) else print_result(report)
    full = report.structured_content or {}
    print(as_json({**(found.structured_content or {}), **{k: full[k] for k in SETUP if k in full}}))
    return 0


def call(
    args: argparse.Namespace,
    tool: str,
    arguments: dict[str, Any],
    *,
    throwaway: bool = False,
    lookup: bool = False,
) -> int:
    """One tool call, its result printed; the exit code as `request` and `print_result` give."""
    result = request(args, tool, arguments, throwaway=throwaway, lookup=lookup)
    return result if isinstance(result, int) else print_result(result)


def request(
    args: argparse.Namespace,
    tool: str,
    arguments: dict[str, Any],
    *,
    throwaway: bool = False,
    lookup: bool = False,
) -> CallToolResult | int:
    """One tool call to the running gateway. With none running, a lookup answers in this
    process from the saved tool lists and starts nothing; anything else says to start it.

    Exit codes: 0 success, 1 a tool or Python error, 2 usage or config, 3 the gateway is
    not running, refused the token or cannot be reached. Nothing is retried.
    """
    import hashlib

    from onetool import serving

    config = load(args)
    if config is None:
        return 2
    project = (args.project or Path.cwd()).resolve()
    if not project.is_dir():
        print(f"the project folder {project} does not exist", file=sys.stderr)
        return 2
    if serving.answering(config):
        # One client ID per project folder, so its `client`-shared servers stay warm.
        client_id = "cli-" + hashlib.sha256(str(project).encode()).hexdigest()[:16]
        return gateway_call(
            config,
            tool,
            arguments,
            client_id,
            str(project),
            {serving.THROWAWAY: True} if throwaway else None,
            timeout=config.model.execution.timeout_seconds + CALL_MARGIN,
        )
    if not lookup:
        # Not started from here: a gateway outlives this shell, and would keep its
        # environment and limits for every client.
        print(NO_GATEWAY, file=sys.stderr)
        return 3
    import asyncio

    from mcp.shared.exceptions import MCPError

    from onetool.gateway import lookup_once

    try:
        os.chdir(project)  # In process, the project folder is the one it runs in.
        return asyncio.run(lookup_once(config, tool, arguments))
    except KeyboardInterrupt:
        return 130
    except MCPError as exc:
        print(exc.error.message, file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"call failed: {type(exc).__name__}: {reason(config, exc)}", file=sys.stderr)
        return 1


def gateway_call(
    config: LoadedConfig,
    tool: str,
    arguments: dict[str, Any],
    client_id: str,
    project: str = "",
    meta: dict[str, Any] | None = None,
    *,
    timeout: float,
) -> CallToolResult | int:
    """One call to the running gateway: its result, or the exit code after saying on
    stderr why there is none."""
    import asyncio

    from mcp.shared.exceptions import MCPError

    from onetool import serving

    call = serving.call(config, tool, arguments, client_id, project, meta)
    try:
        result, version = asyncio.run(asyncio.wait_for(call, timeout))
    except KeyboardInterrupt:
        print("Interrupted; the call's outcome is unknown", file=sys.stderr)
        return 130
    except serving.Refused as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except (serving.Unreachable, TimeoutError) as exc:
        why = str(exc) or f"the gateway did not answer within {timeout:g} seconds"
        print(f"{why}; if the call had started, its outcome is unknown", file=sys.stderr)
        return 3
    except MCPError as exc:  # The gateway refused the client ID, the project or the call.
        print(exc.error.message, file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"call failed: {type(exc).__name__}: {reason(config, exc)}", file=sys.stderr)
        return 1
    if version != __version__:
        print(
            f"the gateway runs OneTool {version} and this is {__version__}; restart it "
            "with onetool stop, then onetool start",
            file=sys.stderr,
        )
    return result


def print_result(result: CallToolResult) -> int:
    """The result on stdout as the MCP tool returns it; print output and errors on stderr.

    `execute` marks the code's print output, and its session notices, as content of its own.
    """
    from onetool.serving import NOTICE, PRINTED

    parts = []
    for item in result.content:
        if item.type != "text":
            parts.append(item.model_dump_json(by_alias=True))
        elif (item.meta or {}).get(PRINTED) or (item.meta or {}).get(NOTICE):
            sys.stderr.write(item.text)
        else:
            parts.append(item.text)
    text = "".join(parts)
    if result.is_error:
        print(text, file=sys.stderr)
        return 1
    if parts:
        try:
            value = json.loads(text)
        except ValueError:
            value = None
        print(as_json(value) if isinstance(value, dict | list) else text)
    return 0


COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "secrets": secrets,
    "init": init,
    "check-config": check_config,
    "serve": serve,
    "start": start,
    "stop": stop,
    "connect": connect,
    "status": status,
    "execute": execute,
    "search": search,
    "info": info,
    "help": help_command,
}
