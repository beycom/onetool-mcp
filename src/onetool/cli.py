"""Explicit, local-first command line interface."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from onetool import __version__
from onetool.config import ConfigError, load_config

# Used when no path is given: the project's own OneTool folder in the working directory.
DEFAULT_CONFIG = Path(".onetool/onetool.yaml")
DEFAULT_SECRETS = Path(".onetool/secrets.yaml")


def main() -> int:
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
    args, extra = parser.parse_known_args()
    if extra:
        parser.error("unexpected arguments; secret values must be entered at the prompt")
    if args.command == "secrets":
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
    if args.command == "init":
        from onetool.initialize import InitializationError, initialize

        try:
            for message in initialize(args.config, force=args.force):
                print(message, file=sys.stderr)
            return 0
        except OSError as exc:
            detail = str(exc) if isinstance(exc, InitializationError) else type(exc).__name__
            print(f"cannot initialize config: {detail}", file=sys.stderr)
            return 2
    if args.config is None:
        if not DEFAULT_CONFIG.is_file():
            print(
                f"No --config given and no config at {DEFAULT_CONFIG.absolute()}; "
                "pass --config PATH or create it with onetool init",
                file=sys.stderr,
            )
            return 2
        args.config = DEFAULT_CONFIG
    beside = args.config.parent / "secrets.yaml"
    if args.secrets is None and beside.is_file():
        args.secrets = beside
    try:
        config = load_config(args.config, secrets_path=args.secrets, defer_errors=True)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.command == "check-config":
        from onetool.config import requirements, warnings

        print(
            "Config valid" if not config.server_errors else "Config has problems", file=sys.stderr
        )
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
    try:
        # These imports can create runtime objects; validation never imports them.
        from onetool.gateway import serve

        serve(config)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        from onetool.diagnostics import Redactor

        reason = Redactor(config.secret_values)(str(exc))[:500]
        print(f"gateway failed: {type(exc).__name__}: {reason}", file=sys.stderr)
        return 1
    return 0
