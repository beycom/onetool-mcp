"""Skill-evaluation MCP server: `inventory` or `orders`. Its data is reachable only over MCP."""

import sys
from typing import Any

from fastmcp import FastMCP
from shop import ITEMS, ORDERS

kind = sys.argv[1]
server = FastMCP(kind)

if kind == "inventory":

    @server.tool
    def list_item_ids() -> list[int]:
        """Every item ID in the catalogue."""
        return sorted(ITEMS)

    @server.tool
    def get_item(item_id: int) -> dict[str, Any]:
        """One item: id, name, category, price, stock, supplier and status."""
        return ITEMS[item_id]

    @server.tool
    def export_catalogue() -> str:
        """The whole catalogue as CSV text with audit history; large."""
        columns = ("id", "name", "category", "price", "stock", "supplier", "status")
        lines = [",".join(columns) + ",audit"]
        for item in ITEMS.values():
            audit = " ".join(f"audit-{item['id']}-{n}-ok" for n in range(400))
            lines.append(",".join(str(item[key]) for key in columns) + "," + audit)
        return "\n".join(lines)

else:

    @server.tool
    def list_orders(state: str = "open") -> list[dict[str, Any]]:
        """Orders in a state: order, item (an inventory item ID), qty and state."""
        return [order for order in ORDERS if order["state"] == state]


if __name__ == "__main__":
    server.run(show_banner=False)
