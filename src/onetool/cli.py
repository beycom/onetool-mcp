"""Explicit, local-first command line interface."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

from onetool import __version__
from onetool.config import ConfigError, LoadedConfig, load_for_serve

# Used when no path is given: the project's own OneTool folder in the working directory.
DEFAULT_CONFIG = Path(".onetool/onetool.yaml")
DEFAULT_SECRETS = Path(".onetool/secrets.yaml")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="onetool", description="MCP gateway with Python orchestration"
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in [
        ("serve", "serve MCP over stdio"),
        ("check-config", "validate config locally"),
    ]:
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--config", type=Path, help=f"default: {DEFAULT_CONFIG}")
        command.add_argument("--secrets", type=Path)
        if name == "serve":
            mode = command.add_mutually_exclusive_group()
            mode.add_argument(
                "--shared", action="store_true", help="serve every client over local HTTP"
            )
            mode.add_argument(
                "--attach", action="store_true", help="use the shared gateway when one runs"
            )
    init = commands.add_parser("init", help="create a starter config explicitly")
    init.add_argument(
        "--config", type=Path, default=DEFAULT_CONFIG, help=f"default: {DEFAULT_CONFIG}"
    )
    init.add_argument("--force", action="store_true")
    secrets_command = commands.add_parser("secrets", help="manage an explicit secrets file")
    secret_actions = secrets_command.add_subparsers(dest="secret_action", required=True)
    for action in ("init", "set", "unset", "encrypt", "status", "rotate", "audit"):
        child = secret_actions.add_parser(action)
        child.add_argument("--secrets", type=Path, default=DEFAULT_SECRETS)
        if action in {"set", "unset"}:
            child.add_argument("name")
    return parser


def main() -> int:
    parser = build_parser()
    args, extra = parser.parse_known_args()
    if extra:
        parser.error("unexpected arguments; secret values must be entered at the prompt")
    return COMMANDS[args.command](args)


def secrets(args: argparse.Namespace) -> int:
    import getpass
    import json

    from onetool.secrets import SecretManager

    try:
        value = None
        if args.secret_action == "set":
            # Piped input is read quietly; getpass warns when it cannot hide a terminal.
            value = (
                getpass.getpass("Secret value: ")
                if sys.stdin.isatty()
                else sys.stdin.readline().rstrip("\r\n")
            )
        report = SecretManager(args.secrets).run(
            args.secret_action, getattr(args, "name", None), value
        )
        print(json.dumps(report), file=sys.stderr)
        return 0
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except OSError:
        print("Secrets operation failed; check the file and secure keyring", file=sys.stderr)
        return 2


def init(args: argparse.Namespace) -> int:
    from onetool.initialize import InitializationError, initialize

    try:
        for message in initialize(args.config, force=args.force):
            print(message, file=sys.stderr)
        return 0
    except OSError as exc:
        detail = str(exc) if isinstance(exc, InitializationError) else type(exc).__name__
        print(f"cannot initialize config: {detail}", file=sys.stderr)
        return 2


def config_path(args: argparse.Namespace) -> Path | None:
    """The --config path, else the default if it exists; None, with a message, otherwise."""
    if args.config is not None:
        return cast(Path, args.config)
    if not DEFAULT_CONFIG.is_file():
        print(
            f"No --config given and no config at {DEFAULT_CONFIG.absolute()}; "
            "pass --config PATH or create it with onetool init",
            file=sys.stderr,
        )
        return None
    return DEFAULT_CONFIG


def load(args: argparse.Namespace) -> LoadedConfig | None:
    path = config_path(args)
    if path is None:
        return None
    try:
        return load_for_serve(path, args.secrets)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return None


def check_config(args: argparse.Namespace) -> int:
    from onetool.config import requirements, warnings

    config = load(args)
    if config is None:
        return 2
    print("Config valid" if not config.server_errors else "Config has problems", file=sys.stderr)
    for source in config.sources:
        print(f"Source: {source}", file=sys.stderr)
    if config.secrets_path:
        print(f"Secrets: {config.secrets_path}", file=sys.stderr)
    for name, line in requirements(config).items():
        print(f"Server {name}: {config.server_sources[name]}", file=sys.stderr)
        print(f"  {line}", file=sys.stderr)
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
            gateway.serve_shared(config)
        elif args.attach:
            gateway.serve_attached(config)
        else:
            gateway.serve(config)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        from onetool.diagnostics import Redactor

        reason = Redactor(config.secret_values)(str(exc))[:500]
        print(f"gateway failed: {type(exc).__name__}: {reason}", file=sys.stderr)
        return 1
    return 0


COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "secrets": secrets,
    "init": init,
    "check-config": check_config,
    "serve": serve,
}
