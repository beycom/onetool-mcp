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
# config code, and `status` and `stop` load no FastMCP unless they call a running gateway.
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
# How long past execution.timeout_seconds a shared-gateway call waits: queueing and the trip.
CALL_MARGIN = 30


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="onetool", description="MCP gateway with Python orchestration"
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in [
        ("serve", "serve MCP over stdio"),
        ("check-config", "validate config locally"),
        ("status", "show what is connected and running"),
        ("stop", "stop the shared gateway for this config"),
    ]:
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--config", type=Path, help=CONFIG_HELP)
        if name != "stop":
            command.add_argument("--secrets", type=Path, help=SECRETS_HELP)
        if name == "status":
            command.add_argument(
                "--detail",
                choices=["summary", "full"],
                default="summary",
                help="full adds usage from the shared gateway",
            )
        if name == "serve":
            command.add_argument(
                "--shared",
                action="store_true",
                help="run the shared gateway, serving every client over local HTTP; "
                "plain serve starts it when sharing is on",
            )
            # Marks a gateway `serve` started in the background, for status.
            command.add_argument("--auto-started", action="store_true", help=argparse.SUPPRESS)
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

        if args.shared:
            gateway.serve_shared(config, auto_started=args.auto_started)
        elif config.model.shared.enabled:
            gateway.serve_attached(config)
        else:
            gateway.serve(config)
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


# A status call reads state and connects no server, so it answers at once or not at all.
STATUS_TIMEOUT = 10.0


def status(args: argparse.Namespace) -> int:
    """What is connected and running: through the shared gateway when one runs, else the
    configured servers. Never starts a gateway."""
    from onetool import shared

    config = load(args)
    if config is None:
        return 2
    info = shared.discover(config.runtime)
    if info is None:
        note = (
            "no shared gateway runs; the next client starts one"
            if config.model.shared.enabled
            else "sharing is off; each client runs its own private gateway"
        )
        view: dict[str, Any] = {
            "role": "private",
            "note": note,
            "servers": {
                name: {"share": server.share, "enabled": server.enabled, "state": "not started"}
                for name, server in config.model.servers.items()
            },
        }
    else:
        import asyncio

        from mcp.shared.exceptions import MCPError

        call = shared.call(
            info, "onetool_get_status", {"detail": args.detail}, shared.STATUS_CLIENT, ""
        )
        try:
            result = asyncio.run(asyncio.wait_for(call, STATUS_TIMEOUT))
        except TimeoutError:
            print(
                f"the shared gateway did not answer within {STATUS_TIMEOUT:g} seconds",
                file=sys.stderr,
            )
            return 3
        except shared.Unreachable as exc:
            print(str(exc), file=sys.stderr)
            return 3
        except MCPError as exc:  # The gateway refused the token, client ID or project.
            print(
                f"the shared gateway refused the status request: {exc.error.message}",
                file=sys.stderr,
            )
            return 3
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


# Each server's on_close may take up to 10 seconds, after in-flight calls drain.
STOP_SECONDS = 30.0


def stop(args: argparse.Namespace) -> int:
    """SIGTERM the shared gateway and wait for it to exit; its servers close and run
    on_close first. Reads only the config's path, so it works on a config with errors."""
    from onetool import shared
    from onetool.config import runtime_folder

    path = config_path(args)
    if path is None:
        return 2
    runtime = runtime_folder(path)
    info = shared.discover(runtime)
    if info is None or not isinstance(info.get("pid"), int):
        print("no shared gateway runs for this config", file=sys.stderr)
        return 0
    if not shared.stop(runtime, info["pid"], STOP_SECONDS):
        print(
            f"the shared gateway (process {info['pid']}) did not exit within "
            f"{STOP_SECONDS:g} seconds",
            file=sys.stderr,
        )
        return 3
    print(f"stopped the shared gateway (process {info['pid']})", file=sys.stderr)
    return 0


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
    """One tool call: with sharing on, to the shared gateway, started when none runs;
    else, or when it cannot start, once in this process. A lookup starts nothing: it asks
    a running shared gateway, else answers in this process from the saved tool lists.

    Exit codes: 0 success, 1 a tool or Python error, 2 usage or config, 3 the shared
    gateway cannot be reached. Nothing is retried.
    """
    import asyncio
    import hashlib

    from mcp.shared.exceptions import MCPError

    from onetool import shared

    config = load(args)
    if config is None:
        return 2
    project = (args.project or Path.cwd()).resolve()
    if not project.is_dir():
        print(f"the project folder {project} does not exist", file=sys.stderr)
        return 2
    info = None
    if config.model.shared.enabled and lookup:
        info = shared.discover(config.runtime)
        if info is not None and info.get("version") != __version__:
            print(
                f"the shared gateway runs OneTool {info.get('version')} and this is "
                f"{__version__}; answering in this process",
                file=sys.stderr,
            )
            info = None
        if info is not None and shared.stale(info, config):
            print(shared.STALE_CONFIG, file=sys.stderr)
    elif config.model.shared.enabled:
        try:
            info = shared.ensure(config)
        except shared.Unavailable as exc:
            print(f"{exc}; running this call in its own process", file=sys.stderr)
        if info is not None and shared.stale(info, config):
            print(shared.STALE_CONFIG, file=sys.stderr)
    try:
        if info is not None:
            # One client ID per project folder, so its `client`-shared servers stay warm.
            client_id = "cli-" + hashlib.sha256(str(project).encode()).hexdigest()[:16]
            timeout = config.model.execution.timeout_seconds + CALL_MARGIN
            meta = {shared.THROWAWAY: True} if throwaway else None
            call = shared.call(info, tool, arguments, client_id, str(project), meta)
            try:
                result = asyncio.run(asyncio.wait_for(call, timeout))
            except TimeoutError:
                raise shared.Unreachable(
                    f"the shared gateway did not answer within {timeout:g} seconds"
                ) from None
        else:
            # The private gateway's project folder is the one it starts in.
            os.chdir(project)
            from onetool.gateway import call_once

            result = asyncio.run(
                call_once(config, tool, arguments, lookup_only=lookup, throwaway=throwaway)
            )
    except KeyboardInterrupt:
        print("Interrupted; the call's outcome is unknown", file=sys.stderr)
        return 130
    except shared.Unreachable as exc:
        print(f"{exc}; if the call had started, its outcome is unknown", file=sys.stderr)
        return 3

    except MCPError as exc:
        print(exc.error.message, file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"call failed: {type(exc).__name__}: {reason(config, exc)}", file=sys.stderr)
        return 1
    return result


def print_result(result: CallToolResult) -> int:
    """The result on stdout as the MCP tool returns it; print output and errors on stderr.

    `execute` marks the code's print output, and its session notices, as content of its own.
    """
    from onetool import shared

    parts = []
    for item in result.content:
        if item.type != "text":
            parts.append(item.model_dump_json(by_alias=True))
        elif (item.meta or {}).get(shared.PRINTED) or (item.meta or {}).get(shared.NOTICE):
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
    "status": status,
    "stop": stop,
    "execute": execute,
    "search": search,
    "info": info,
    "help": help_command,
}
