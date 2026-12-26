"""Forwarding proxy between OpenCode and the MoE API that records evidence.

It injects the API key, so neither OpenCode nor its tools ever see it.
"""
from __future__ import annotations

import http.server
import json
import threading
import time

import httpx


class Recorder:
    def __init__(self, upstream: str, api_key: str):
        self.records: list[dict] = []
        self.no_cache = False  # control runs: neither served from the cache nor stored
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("content-length", 0)))
                body = json.loads(raw or b"{}")
                if outer.no_cache:
                    body["no_cache"] = True
                    raw = json.dumps(body).encode()
                messages = body.get("messages") or []
                rec = {"started": time.time(), "model": body.get("model"), "tools": len(body.get("tools") or []),
                       "tool_messages": sum(m.get("role") == "tool" for m in messages), "chat_id": "",
                       "agent_cache": "", "status": 0, "usage": {}, "done": False}
                outer.records.append(rec)
                headers = {k: v for k, v in self.headers.items()
                           if k.lower() not in ("host", "content-length", "authorization", "accept-encoding")}
                headers["Authorization"] = f"Bearer {api_key}"
                try:
                    with httpx.stream("POST", upstream + self.path, content=raw, headers=headers, timeout=900) as up:
                        rec["status"] = up.status_code
                        rec["agent_cache"] = up.headers.get("x-moe-agent-cache", "")
                        self.send_response(up.status_code)
                        self.send_header("content-type", up.headers.get("content-type", "application/json"))
                        self.send_header("connection", "close")
                        self.end_headers()
                        for line in up.iter_lines():
                            self.wfile.write((line + "\n").encode())
                            self.wfile.flush()
                            payload = line[5:].strip() if line.startswith("data:") else line
                            rec["done"] = rec["done"] or payload == "[DONE]"
                            if payload.startswith("{"):
                                try:
                                    event = json.loads(payload)
                                except ValueError:
                                    continue
                                rec["chat_id"] = rec["chat_id"] or event.get("id", "")
                                rec["usage"] = event.get("usage") or rec["usage"]
                                if event.get("error"):
                                    rec["error"] = str(event["error"])[:300]
                except Exception as exc:  # recorded, the run is then "not measurable"
                    if not rec["done"]:
                        rec["error"] = type(exc).__name__
                rec["seconds"] = round(time.time() - rec["started"], 1)
                self.close_connection = True

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        self._upstream = upstream
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
