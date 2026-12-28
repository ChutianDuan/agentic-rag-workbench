"""Serve deterministic upstream responses for the gateway integration tests."""

import json
import subprocess
import sys
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socket import socket
from tempfile import TemporaryDirectory
from threading import Thread


def event(event_id: int, kind: str, extra: str = "") -> bytes:
    return f'id: {event_id}\r\ndata: {{"event_id":{event_id},"type":"{kind}"{extra}}}\r\n\r\n'.encode()


class Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def send_body(self, body: bytes, status=200, content_type="application/json") -> None:
        self.send_response(status)
        if self.path in ("/broken", "/internal/sessions/42/messages", "/internal/jobs/chat"):
            self.send_header("Connection", "close")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body) + (10 if self.path == "/broken" else 0)))
        self.end_headers()
        self.wfile.write(body)

    def send_data(self, data: object, status: int = 200) -> None:
        body = json.dumps({"code": 0 if status == 200 else status, "message": "ok", "data": data}).encode()
        self.send_body(body, status)

    def do_GET(self) -> None:
        if self.path == "/internal/health":
            self.send_data({"ok": True})
        elif self.path == "/internal/users/42":
            self.send_data({"id": 42, "name": "reader", "created_at": "2026-01-01T00:00:00"})
        elif self.path == "/internal/users/latest?limit=8":
            self.send_data({"count": 0, "items": []})
        elif self.path in ("/internal/sessions?user_id=42", "/internal/sessions?user_id=42&limit=1"):
            self.send_data({"items": [{
                "session_id": 17, "user_id": 42, "title": "Empty", "message_count": 0,
                "created_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00",
            }]})
        elif self.path in (
            "/internal/sessions", "/internal/sessions?user_id=", "/internal/sessions?user_id=42&limit=",
            "/internal/sessions?user_id=42&limit=101",
        ):
            self.send_data({"errors": ["invalid query"]}, 422)
        elif self.path == "/internal/agent/runs/17":
            self.send_data({"run": {"id": 17}})
        elif self.path == "/internal/agent/runs/17/steps":
            self.send_data({"run_id": 17, "steps": []})
        else:
            self.send_data(None, 404)

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.startswith("/internal/agent/") and "stream" in request:
            self.send_data(None, 422)
            return
        if self.path == "/internal/agent/chat":
            self.send_data({"run_id": 17, "answer": request["message"]})
            return
        if self.path == "/internal/sessions/42/messages":
            self.send_data({"message_id": 123})
            return
        if self.path == "/internal/jobs/chat":
            top_k = request["top_k"]
            if top_k in (5, 6):
                self.send_data({
                    "message_id": 123 if top_k == 5 else 999,
                    "task_id": "uncertain-123", "status_url": "/untrusted", "error": "internal detail",
                }, 502)
            elif top_k == 7:
                self.send_body(b'{"code":5003,"message":"queue error","data":null}', 400)
            else:
                self.send_data([] if top_k == 4 else {"task_id": "task-123"})
            return
        if self.path == "/internal/sessions/42/messages/123/status":
            self.send_data({"status": request["status"]})
            return
        cursor = int(self.headers.get("Last-Event-ID", "0"))
        if self.path == "/internal/agent/chat/stream" and request.get("trace_id") != "trace-17":
            self.send_data(None, 422)
            return
        if self.path in ("/stream", "/internal/agent/chat/stream", "/internal/chat/stream"):
            body = event(cursor + 1, "delta") + event(cursor + 2, "done")
        elif self.path == "/expired":
            body = event(cursor + 1, "error", ',"code":6004')
        elif self.path == "/broken":
            body = event(cursor + 1, "delta") + b'id: 7\ndata: {"type":'
        elif self.path in ("/http-error", "/wrong-content", "/redirect"):
            status = {"/http-error": 503, "/wrong-content": 200, "/redirect": 302}[self.path]
            self.send_body(b'{"message":"private error body"}', status)
            return
        else:
            self.send_data(None, 404)
            return
        self.send_body(body, content_type="Text/Event-Stream; charset=utf-8")


def check_routes(port: int) -> None:
    def call(path: str, payload=None, status=200, cursor=None, close=False):
        client = HTTPConnection("127.0.0.1", port, timeout=7 if path == "/health" else 3)
        headers = {"Content-Type": "application/json"}
        if close:
            headers["Connection"] = "close"
        if cursor is not None:
            headers["Last-Event-ID"] = str(cursor)
        try:
            if payload is None:
                client.request("GET", path, headers=headers)
            else:
                client.request("POST", path, body=json.dumps(payload), headers=headers)
            response = client.getresponse()
            body = response.read().decode()
            assert response.status == status, (path, status, response.status, body)
            assert len(response.headers.get_all("Content-Type", [])) == 1, response.headers
            if response.getheader("Content-Type", "").startswith("text/event-stream"):
                if path == "/v1/chat/stream":
                    assert response.getheader("X-User-Message-ID") == "123"
                    assert "X-User-Message-ID" in response.getheader("Access-Control-Expose-Headers", "")
                return [json.loads(line[5:]) for line in body.splitlines() if line.startswith("data:")]
            envelope = json.loads(body)
            assert set(envelope) == {"code", "message", "data"}
            assert (envelope["code"] == 0) == (status == 200), envelope
            return envelope["data"]
        finally:
            client.close()

    plain = {"session_id": 42, "message": "hello"}
    traced = {**plain, "trace_id": "trace-17"}
    chat = "/v1/agent/chat"
    stream = chat + "/stream"
    assert call(chat, plain) == {"run_id": 17, "answer": "hello"}
    assert call("/v1/agent/runs/17") == {"run": {"id": 17}}
    assert call("/v1/agent/runs/17/steps") == {"run_id": 17, "steps": []}
    assert [e["type"] for e in call(stream, traced)] == ["gateway_metrics", "delta", "done"]
    assert [e["event_id"] for e in call(stream, traced, cursor=7)] == [8, 9]
    call(stream, traced, 400, close=True)
    call(stream, plain, 400)
    call(stream, plain, 400, cursor=0)
    call(chat, {**plain, "stream": True}, 400)
    call(stream, {**traced, "stream": False}, 400)
    call("/v1/agent/runs/0", status=400)
    call("/v1/missing", status=404)
    call("/private.html", status=404)
    call("/private/", status=403)
    assert call("/v1/users/42")["name"] == "reader"
    assert call("/v1/users/latest?limit=8") == {"count": 0, "items": []}
    call("/v1/users/43", status=404)
    call("/v1/users/0", status=400)
    for path in ("/health", "/v1/users", "/v1/users/latest", "/v1/users/42",
                 "/v1/sessions", "/v1/sessions/42/messages", "/v1/tasks", "/v1/tasks/task-123",
                 "/v1/documents", "/v1/documents/web", "/v1/documents/42", "/v1/monitor/overview",
                 "/v1/chat/stream", chat, stream, "/v1/agent/runs/17", "/v1/agent/runs/17/steps"):
        client = HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            client.request("OPTIONS", path, headers={"Origin": "http://localhost:5173"})
            response = client.getresponse()
            assert response.status == 204 and not response.read(), (path, response.status)
            assert "Last-Event-ID" in response.getheader("Access-Control-Allow-Headers", "")
            methods = response.getheader("Access-Control-Allow-Methods", "")
            assert "POST" in methods and "DELETE" in methods and "GET" in methods
            assert response.getheader("Access-Control-Allow-Origin") == "http://localhost:5173"
        finally:
            client.close()
    recent = call("/v1/sessions?user_id=42")
    assert recent["items"][0]["message_count"] == 0
    assert call("/v1/sessions?limit=1&user_id=42&ignored=1") == recent
    for query in ("", "?user_id=42&limit=", "?user_id=42&limit=101"):
        assert call("/v1/sessions" + query, status=422) == {"errors": ["invalid query"]}
    first = {"session_id": 42, "content": "question"}
    resume = {"session_id": 42, "user_message_id": 123}
    assert [e["event_id"] for e in call("/v1/chat/stream", first)] == [0, 1, 2]
    assert [e["event_id"] for e in call("/v1/chat/stream", resume, cursor=2)] == [3, 4]
    call("/v1/chat/stream", first, 400, close=True)
    call("/v1/chat/stream", first, 400, cursor=1)
    queued = "/v1/sessions/42/messages"
    task = call(queued, {"content": "hello"})
    assert task["message_id"] == 123 and task["status_url"] == "/v1/tasks/task-123"
    assert call(queued, {"content": "hello", "top_k": 4}, 502) == {"message_id": 123}
    assert call(queued, {"content": "hello", "top_k": 5}, 502) == {
        "message_id": 123, "task_id": "uncertain-123",
    }
    for top_k in (6, 7):
        assert call(queued, {"content": "hello", "top_k": top_k}, 502) == {"message_id": 123}
    health = call("/health", status=503)
    assert health["ok"] is False and health["python"] == {"ok": True, "error": ""}
    for name in ("mysql", "redis"):
        assert health[name] == {"ok": False, "error": f"{name} health check failed"}


def check_gateway(executable: str, upstream: str, database_port: int) -> None:
    with TemporaryDirectory() as folder, subprocess.Popen(
        [executable, "--gateway", upstream, str(database_port)], cwd=folder, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, text=True,
    ) as gateway:
        try:
            Path(folder, "private.html").write_text("not public", encoding="utf-8")
            private = Path(folder, "private")
            private.mkdir()
            (private / "index.html").write_text("not public", encoding="utf-8")
            ready = next(line for line in gateway.stdout if line.startswith("READY "))
            check_routes(int(ready.split()[1]))
        finally:
            gateway.communicate("\n", timeout=5)
        assert gateway.returncode == 0


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            upstream = f"http://127.0.0.1:{server.server_port}"
            if "--gateway" in sys.argv:
                # A silent listener simulates databases that never reply.
                with socket() as databases:
                    databases.bind(("127.0.0.1", 0))
                    databases.listen()
                    check_gateway(sys.argv[1], upstream, databases.getsockname()[1])
            else:
                subprocess.run([sys.argv[1], upstream], check=True)
        finally:
            server.shutdown()
            worker.join()
