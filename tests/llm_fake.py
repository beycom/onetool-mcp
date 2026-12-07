"""A local fake of the OpenAI Chat Completions and Anthropic Messages APIs for ot_util.llm tests.

It records each request and answers a planned status, a fixed reply with thinking beside
the text, and an optional delay. Keep-alive, as the real APIs are.
"""

import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

THOUGHT = "SECRET-THOUGHT"


@dataclass
class Fake:
    base: str = ""
    requests: list[dict[str, Any]] = field(default_factory=list)
    statuses: list[int] = field(default_factory=list)  # Answered in order, then 200.
    reply: str = "fake answer"
    error: str = ""  # An error's message; "fake <status>" when empty.
    cached: tuple[int, int] = (0, 0)  # Cache-read and cache-write input tokens to report.
    connections: int = 0
    delay: float = 0.0
    active: int = 0
    most_active: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def url(self, kind: str) -> str:
        """The base_url for a type: Anthropic's is the root, the others end in /v1."""
        return self.base if kind == "anthropic" else self.base + "/v1"


def handler(fake: Fake) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:
            pass

        def setup(self) -> None:
            super().setup()  # One handler per connection: keep-alive reuses it.
            with fake.lock:
                fake.connections += 1

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            with fake.lock:
                fake.requests.append(
                    {"path": self.path, "headers": dict(self.headers.items()), "body": body}
                )
                fake.active += 1
                fake.most_active = max(fake.most_active, fake.active)
                status = fake.statuses.pop(0) if fake.statuses else 200
            time.sleep(fake.delay)
            with fake.lock:
                fake.active -= 1
            anthropic = self.path.endswith("/messages")
            if status != 200:
                kinds = {401: "authentication_error", 429: "rate_limit_error"}
                kind = kinds.get(status, "api_error")
                message = fake.error or f"fake {status}"
                reply: dict[str, Any] = (
                    {"type": "error", "error": {"type": kind, "message": message}}
                    if anthropic
                    else {"error": {"type": kind, "message": message}}
                )
            elif anthropic:
                reply = {
                    "id": "m1",
                    "type": "message",
                    "role": "assistant",
                    "model": body["model"],
                    "content": [
                        {"type": "thinking", "thinking": THOUGHT, "signature": "s"},
                        {"type": "text", "text": fake.reply},
                    ],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {
                        "input_tokens": 11,
                        "output_tokens": 7,
                        "cache_read_input_tokens": fake.cached[0],
                        "cache_creation_input_tokens": fake.cached[1],
                    },
                }
            else:
                reply = {
                    "id": "c1",
                    "object": "chat.completion",
                    "created": 0,
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": fake.reply,
                                "reasoning_content": THOUGHT,
                            },
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 11,
                        "completion_tokens": 7,
                        "total_tokens": 18,
                        "prompt_tokens_details": {"cached_tokens": fake.cached[0]},
                    },
                }
            data = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Handler


@contextmanager
def fake_llm() -> Iterator[Fake]:
    fake = Fake()
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler(fake))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    fake.base = f"http://127.0.0.1:{server.server_port}"
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()
