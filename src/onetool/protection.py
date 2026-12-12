"""What must never be logged or returned: both redactors, their one writer and one walker."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastmcp.tools import ToolResult
from mcp import types as mt

from onetool.diagnostics import Redactor

if TYPE_CHECKING:
    from onetool.gateway import Gateway


def walk(value: Any, clean: Callable[[str], str], keep: Callable[[dict[str, Any]], bool]) -> Any:
    """Clean every string in a JSON-like value, keys included. A dict that `keep` accepts
    keeps its handle, path and sha256 as they are: they name a stored result."""
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, list):
        return [walk(part, clean, keep) for part in value]
    if isinstance(value, dict):
        owned = keep(value)
        return {
            clean(key): (
                part if owned and key in {"handle", "path", "sha256"} else walk(part, clean, keep)
            )
            for key, part in value.items()
        }
    return value


class Protection:
    """`redact` masks logs and error text: the config's credential values and every live
    server's masks. `protector` keeps secrets-file values out of every result."""

    def __init__(self, gateway: Gateway, redact: Redactor):
        self.gateway = gateway
        self.redact = redact
        self.protector = Redactor(())

    def snapshots(self) -> list[Any]:
        gateway = self.gateway
        snapshots = [gateway.config.variables]
        snapshots.extend(
            backend.loaded_config.variables for backend in getattr(gateway, "backends", {}).values()
        )
        return [snapshot for snapshot in snapshots if snapshot is not None]

    def refresh(self) -> None:
        """The only writer of both redactors' values. Recompiles only on a change.

        Called whenever the values can change: at start, after a server's definition
        resolves, and on reload or a server change."""
        snapshots = self.snapshots()
        masks = set(self.gateway.config.secret_values)
        for snapshot in snapshots:
            masks.update(snapshot.masks)
        protected = {secret for snapshot in snapshots for secret in snapshot.protected}
        if self.gateway.listener is not None:
            # The gateway's own bearer token is a secret like any other.
            masks.add(self.gateway.listener.token)
            protected.add(self.gateway.listener.token)
        self.redact.values = tuple(sorted(masks, key=len, reverse=True))
        self.protector.values = tuple(sorted(protected, key=len, reverse=True))

    def protect_value(self, value: Any) -> Any:
        if not self.protector.values:
            return value
        entries = self.gateway.results.entries

        def owned(item: dict[str, Any]) -> bool:
            handle = item.get("handle")
            return isinstance(handle, str) and handle in entries

        return walk(value, self.protector, owned)

    def protect_block(self, block: mt.ContentBlock) -> mt.ContentBlock:
        """Every text field of a content block; images, audio and binary blobs stay."""
        if isinstance(block, mt.TextContent):
            return block.model_copy(update={"text": self.protect_value(block.text)})
        if isinstance(block, mt.ResourceLink | mt.EmbeddedResource) and self.protector.values:
            data = block.model_dump(mode="json", by_alias=True, exclude_none=True)
            blob = data.get("resource", {}).pop("blob", None)
            data = self.protect_value(data)
            if blob is not None:
                data["resource"]["blob"] = blob
            return type(block).model_validate(data)
        return block

    def protect_result(self, result: ToolResult) -> ToolResult:
        return result.model_copy(
            update={
                "content": [self.protect_block(block) for block in result.content],
                "structured_content": self.protect_value(result.structured_content),
                "meta": self.protect_value(result.meta),
            }
        )

    def sanitize_error(self, result: ToolResult) -> ToolResult:
        """Error text can contain configured credential values supplied by a backend. A
        validation error's link to the Pydantic docs is dropped: it helps no model."""
        if not result.is_error:
            return result
        content = [
            block.model_copy(update={"text": PYDANTIC_LINK.sub("", self.redact(block.text))})
            if isinstance(block, mt.TextContent)
            else block
            for block in result.content
        ]
        return result.model_copy(
            update={
                "content": content,
                "structured_content": walk(result.structured_content, self.redact, never),
                "meta": walk(result.meta, self.redact, never),
            }
        )


# The line Pydantic adds to each validation error, such as "For further information visit
# https://errors.pydantic.dev/2.14/v/missing".
PYDANTIC_LINK = re.compile(r"\n *For further information visit https://errors\.pydantic\.dev/\S*")


def never(_: dict[str, Any]) -> bool:
    return False
