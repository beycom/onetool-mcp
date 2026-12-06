---
tags: [ot]
max_turns: 30
timeout_seconds: 600
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

__ot
```python
ids = inventory.list_item_ids()["result"]
items = [inventory.get_item(item_id=i) for i in ids[:3]]
return [item["stock"] for item in items]
```
What stock do these three items have?
