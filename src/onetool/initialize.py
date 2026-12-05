"""Explicit starter config creation; no discovery, transport or keyring access."""

from __future__ import annotations

import shlex
from pathlib import Path

STARTER = """# OneTool config. https://onetool.beycom.online/reference/config/ describes every key.
version: 4
# Every client running `onetool serve` with this file shares one gateway, started when
# the first needs it and stopped 10 minutes after the last leaves. For one private
# gateway per client instead:
# shared:
#   enabled: false
servers:
  # A local server OneTool starts over stdio. The description is what the model reads
  # first, so say what the server is for.
  time:
    command: uvx
    args: [mcp-server-time]
    description: Current time and time-zone conversion

  # A hosted server. Uncomment the block below, then store its token beside this file:
  # onetool secrets init, then onetool secrets set GITHUB_TOKEN.
  # github:
  #   url: https://api.githubcopilot.com/mcp/
  #   description: GitHub repositories, issues and pull requests
  #   headers:
  #     Authorization: Bearer ${GITHUB_TOKEN}
  #   # Tool names are the server's own, cleaned for Python (getPage -> get_page).
  #   # rename_tools renames by the published name: "confluence-*": "*" turns
  #   # confluence-search-comments into conf.search_comments() on a Confluence server.
  #   include_tools: ["get_*", "list_*", "search_*"]
"""


GITIGNORE = """# Written by OneTool: this whole folder, this file included, stays out of git.
*
"""


def write_gitignore(folder: Path) -> None:
    """Ignore a dedicated .onetool folder whole; never edit an existing .gitignore.

    Any other folder may be a project root, where `*` would ignore the project.
    """
    if folder.name != ".onetool":
        return
    try:
        with (folder / ".gitignore").open("x", encoding="utf-8") as stream:
            stream.write(GITIGNORE)
    except FileExistsError:
        pass


class InitializationError(OSError):
    """A safe message naming the preserved backup when restoration fails."""


class ConfigExistsError(FileExistsError):
    """The config is there and --force was not given; nothing was written."""


def initialize(path: Path, *, force: bool = False) -> list[str]:
    """Create exclusively; force preserves a regular destination in the first free backup.
    Messages name the absolute path: an MCP client starts servers from a folder of its own."""
    path = path.absolute()
    messages = []
    backup: Path | None = None
    if path.exists() or path.is_symlink():
        if not force:
            raise ConfigExistsError(
                f"Config exists: {path}. Use --force to back it up and replace it."
            )
        if path.is_symlink() or not path.is_file():
            raise OSError("force requires a regular file, not a symlink or directory")
        backup = Path(str(path) + ".bak")
        number = 0
        while backup.exists() or backup.is_symlink():
            number += 1
            backup = Path(str(path) + f".bak{number}")
        path.rename(backup)
        messages.append(f"Backed up {path} to {backup}")
    created = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as stream:
            created = True
            path.chmod(0o600)
            stream.write(STARTER)
    except OSError:
        try:
            if created:
                path.unlink(missing_ok=True)
            if backup is not None:
                if path.exists() or path.is_symlink():
                    raise OSError("destination appeared during initialization")
                backup.rename(path)
        except OSError:
            if backup is not None:
                raise InitializationError(
                    f"Config write failed; original preserved at {backup}"
                ) from None
            raise
        raise
    try:
        write_gitignore(path.parent)
    except OSError:
        messages.append(f"Could not write {path.parent / '.gitignore'}; keep .onetool out of git")
    config = ["--config", str(path)]
    messages.extend(
        [
            f"Created {path}",
            "Next:",
            "  " + shlex.join(["onetool", "check-config", *config]),
            "  then add OneTool to your MCP client, for example Claude Code:",
            "  " + shlex.join(["claude", "mcp", "add", "ot", "--", "onetool", "serve", *config]),
        ]
    )
    return messages
