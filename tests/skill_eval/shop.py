"""Deterministic data for the skill evaluation: a parts catalogue and its open orders."""

CATEGORIES = ["cable", "adapter", "sensor", "board", "tool"]
RECALLED = {4, 11, 19, 27, 33}
ITEMS = {
    i: {
        "id": i,
        "name": f"Item {i:02d} {CATEGORIES[i * 3 % 5]}",
        "category": CATEGORIES[i * 3 % 5],
        "price": round(5 + (i * 7919 % 49500) / 100, 2),
        "stock": [0, 0, 3, 7, 12, 25, 40][i * 5 % 7],
        "supplier": f"SUP-{i * 37 % 1000:03d}",
        "status": "recalled" if i in RECALLED else "active",
    }
    for i in range(1, 41)
}
ORDERS = [
    {"order": f"O-{n}", "item": n * 11 % 40 + 1, "qty": n % 5 + 1, "state": "open"}
    for n in range(1, 13)
]
EXPECTED = {
    "stock_18": ITEMS[18]["stock"],
    "orders_total": round(sum(o["qty"] * ITEMS[o["item"]]["price"] for o in ORDERS), 2),
    "recalled_suppliers": sorted(ITEMS[i]["supplier"] for i in RECALLED),
    "dearest": max(ITEMS.values(), key=lambda item: item["price"])["id"],
    "note_lines": {"standup.md": 42, "retro.md": 117, "roadmap.md": 63},
}
