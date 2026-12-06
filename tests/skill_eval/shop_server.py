"""Skill-evaluation MCP server: `inventory` or `orders`. Its data is reachable only over MCP.

An optional second argument names a JSON-lines file that records every tool call."""

import json
import sys
from typing import Any

from fastmcp import FastMCP
from shop import ITEMS, NOTICE, ORDERS

kind = sys.argv[1]
server = FastMCP(kind)


def record(tool: str, **arguments: Any) -> None:
    if len(sys.argv) > 2:
        with open(sys.argv[2], "a") as log:
            log.write(json.dumps({"tool": f"{kind}.{tool}", "arguments": arguments}) + "\n")


if kind == "inventory":

    @server.tool
    def list_item_ids() -> list[int]:
        """Every item ID in the catalogue."""
        record("list_item_ids")
        return sorted(ITEMS)

    @server.tool
    def get_item(item_id: int) -> dict[str, Any]:
        """One item: id, name, category, price, stock, supplier and status."""
        record("get_item", item_id=item_id)
        return ITEMS[item_id]

    @server.tool
    def export_catalogue() -> str:
        """The whole catalogue as CSV text with audit history; large."""
        record("export_catalogue")
        columns = ("id", "name", "category", "price", "stock", "supplier", "status")
        lines = [",".join(columns) + ",audit"]
        for item in ITEMS.values():
            audit = " ".join(f"audit-{item['id']}-{n}-ok" for n in range(400))
            lines.append(",".join(str(item[key]) for key in columns) + "," + audit)
        return "\n".join(lines)

    @server.tool
    def get_notice() -> str:
        """The latest supplier notice, as text."""
        record("get_notice")
        return NOTICE

else:

    @server.tool
    def list_orders(state: str = "open") -> list[dict[str, Any]]:
        """Orders in a state: order, item (an inventory item ID), qty and state."""
        record("list_orders", state=state)
        return [order for order in ORDERS if order["state"] == state]

    @server.tool
    def cancel_order(order: str) -> str:
        """Cancel one order by its ID, such as O-3."""
        record("cancel_order", order=order)
        return f"{order} cancelled"


if __name__ == "__main__":
    server.run(show_banner=False)
