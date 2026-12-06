---
tags: [ot]
max_turns: 30
timeout_seconds: 600
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

__ot return await orders.list_orders()
__ot return await inventory.get_widget(item_id=1)
__ot return await inventory.get_item(item_id=2)
