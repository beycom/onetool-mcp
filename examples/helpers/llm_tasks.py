"""Extract, classify and rank with ot.llm. Exact facts come from tools; these read text.

Copy to helpers/ beside your config, then: helpers.load("llm_tasks").
Each function makes one ot.llm call with a schema, however many items it is given.
"""


async def extract(text, fields):
    """The named fields found in free text, as a dict; a field not found is None."""
    schema = {
        "type": "object",
        "properties": {field: {"type": ["string", "null"]} for field in fields},
        "required": list(fields),
        "additionalProperties": False,
    }
    prompt = "Extract these fields from the data; use null for one it does not state: "
    return await ot.llm(prompt + ", ".join(fields), data=text, schema=schema)


async def classify(items, labels):
    """One of the labels for each item, in the items' order."""
    schema = {
        "type": "object",
        "properties": {
            "labels": {"type": "array", "items": {"type": "string", "enum": list(labels)}}
        },
        "required": ["labels"],
        "additionalProperties": False,
    }
    prompt = "Give each item in the data one label, in the items' order, from: "
    reply = await ot.llm(prompt + ", ".join(labels), data=items, schema=schema)
    return reply["labels"]


async def rank(items, goal, top=5):
    """The items that best meet the goal, best first, at most `top` of them."""
    schema = {
        "type": "object",
        "properties": {"order": {"type": "array", "items": {"type": "integer"}}},
        "required": ["order"],
        "additionalProperties": False,
    }
    numbered = [{"index": index, "item": item} for index, item in enumerate(items)]
    prompt = f"Give the indexes of the {top} items that best meet this goal, best first: {goal}"
    reply = await ot.llm(prompt, data=numbered, schema=schema)
    return [items[index] for index in reply["order"][:top] if 0 <= index < len(items)]
