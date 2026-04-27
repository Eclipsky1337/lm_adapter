#!/usr/bin/env python3
import argparse
import copy
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


def flatten_namespace_tools(payload):
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return payload

    rewritten = []
    changed = False

    for tool in tools:
        if tool.get("type") != "namespace" or not isinstance(tool.get("tools"), list):
            rewritten.append(tool)
            continue

        changed = True
        namespace_name = tool["name"]
        namespace_desc = tool.get("description", "")

        for inner in tool["tools"]:
            if inner.get("type") != "function" or "name" not in inner:
                rewritten.append(inner)
                continue

            inner_tool = dict(inner)
            inner_desc = inner_tool.get("description", "")
            if namespace_name.endswith("__"):
                inner_tool["name"] = f"{namespace_name}{inner['name']}"
            else:
                inner_tool["name"] = f"{namespace_name}__{inner['name']}"
            if namespace_desc:
                inner_tool["description"] = f"[{namespace_name}] {inner_desc}".strip()
            rewritten.append(inner_tool)

    if not changed:
        return payload

    payload = dict(payload)
    payload["tools"] = rewritten
    return payload


def extract_original_tools(payload):
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return None

    if not any(tool.get("type") == "namespace" for tool in tools if isinstance(tool, dict)):
        return None

    return copy.deepcopy(tools)


def restore_namespace_tools(payload, original_tools):
    if not original_tools or not isinstance(payload, dict):
        return payload

    name_map = build_namespace_name_map(original_tools)
    changed = False
    rewritten = dict(payload)

    if isinstance(rewritten.get("tools"), list):
        rewritten["tools"] = copy.deepcopy(original_tools)
        changed = True

    if isinstance(rewritten.get("output"), list):
        output, output_changed = rewrite_output_items(rewritten["output"], name_map)
        if output_changed:
            rewritten["output"] = output
            changed = True

    item = rewritten.get("item")
    if isinstance(item, dict):
        new_item, item_changed = rewrite_function_call_item(item, name_map)
        if item_changed:
            rewritten["item"] = new_item
            changed = True

    response = rewritten.get("response")
    if isinstance(response, dict):
        response_copy = dict(response)
        response_changed = False

        if isinstance(response_copy.get("tools"), list):
            response_copy["tools"] = copy.deepcopy(original_tools)
            response_changed = True

        if isinstance(response_copy.get("output"), list):
            output, output_changed = rewrite_output_items(response_copy["output"], name_map)
            if output_changed:
                response_copy["output"] = output
                response_changed = True

        if response_changed:
            rewritten["response"] = response_copy
            changed = True

    return rewritten if changed else payload


def build_namespace_name_map(original_tools):
    name_map = {}
    for tool in original_tools:
        if tool.get("type") != "namespace" or not isinstance(tool.get("tools"), list):
            continue
        namespace_name = tool.get("name")
        if not namespace_name:
            continue
        for inner in tool["tools"]:
            if inner.get("type") != "function" or "name" not in inner:
                continue
            if namespace_name.endswith("__"):
                flat_name = f"{namespace_name}{inner['name']}"
            else:
                flat_name = f"{namespace_name}__{inner['name']}"
            name_map[flat_name] = (namespace_name, inner["name"])
    return name_map


def rewrite_output_items(items, name_map):
    changed = False
    rewritten = []
    for item in items:
        if not isinstance(item, dict):
            rewritten.append(item)
            continue
        new_item, item_changed = rewrite_function_call_item(item, name_map)
        rewritten.append(new_item)
        changed = changed or item_changed
    return rewritten, changed


def rewrite_function_call_item(item, name_map):
    if item.get("type") != "function_call":
        return item, False

    name = item.get("name")
    mapped = name_map.get(name)
    if not mapped:
        return item, False

    namespace_name, inner_name = mapped
    rewritten = dict(item)
    rewritten["name"] = inner_name
    rewritten["namespace"] = namespace_name
    return rewritten, True


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self._proxy()

    def do_POST(self):
        self._proxy()

    def do_PUT(self):
        self._proxy()

    def do_DELETE(self):
        self._proxy()

    def do_PATCH(self):
        self._proxy()

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - - [%s] %s\n" % (self.client_address[0], self.log_date_time_string(), fmt % args))

    def _proxy(self):
        raw_body = self._read_body()
        body = raw_body
        original_tools = None

        if raw_body and self.server.rewrite_namespace_tools:
            rewritten, original_tools = self._maybe_rewrite_json(raw_body)
            if rewritten is not None:
                body = rewritten

        upstream_url = urllib.parse.urljoin(self.server.upstream_base.rstrip("/") + "/", self.path.lstrip("/"))
        headers = self._prepare_upstream_headers(body)
        req = urllib.request.Request(upstream_url, data=body, headers=headers, method=self.command)

        try:
            with urllib.request.urlopen(req, timeout=self.server.upstream_timeout) as resp:
                self._relay_response(resp.status, resp.headers, resp, original_tools=original_tools)
        except urllib.error.HTTPError as exc:
            self._relay_response(exc.code, exc.headers, exc, original_tools=original_tools)
        except BrokenPipeError:
            return
        except Exception as exc:
            try:
                self.send_error(502, explain=str(exc))
            except BrokenPipeError:
                return

    def _read_body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _maybe_rewrite_json(self, raw_body):
        content_type = self.headers.get("Content-Type", "")
        if "application/json" not in content_type:
            return None, None

        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError:
            return None, None

        original_tools = extract_original_tools(payload)

        rewritten = flatten_namespace_tools(payload)
        if rewritten is payload:
            return None, original_tools

        before = len(payload.get("tools", [])) if isinstance(payload.get("tools"), list) else 0
        after = len(rewritten.get("tools", [])) if isinstance(rewritten.get("tools"), list) else 0
        sys.stderr.write(f"rewrote tools: {before} -> {after}\n")
        return json.dumps(rewritten, ensure_ascii=False).encode("utf-8"), original_tools

    def _prepare_upstream_headers(self, body):
        headers = {}
        for key, value in self.headers.items():
            lowered = key.lower()
            if lowered in HOP_BY_HOP_HEADERS or lowered == "host" or lowered == "content-length":
                continue
            headers[key] = value

        headers["Host"] = urllib.parse.urlparse(self.server.upstream_base).netloc
        headers["Content-Length"] = str(len(body or b""))
        return headers

    def _relay_response(self, status, headers, body_stream, original_tools=None):
        content_type = headers.get("Content-Type", "")

        if original_tools and "application/json" in content_type:
            raw = body_stream.read()
            self._relay_json_response(status, headers, raw, original_tools)
            return

        if original_tools and "text/event-stream" in content_type:
            self._relay_sse_response(status, headers, body_stream, original_tools)
            return

        self.send_response(status)
        has_length = False
        for key, value in headers.items():
            lowered = key.lower()
            if lowered in HOP_BY_HOP_HEADERS:
                continue
            if lowered == "content-length":
                has_length = True
            self.send_header(key, value)
        if not has_length:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()

        while True:
            chunk = body_stream.read(65536)
            if not chunk:
                break
            try:
                self.wfile.write(chunk)
                self.wfile.flush()
            except BrokenPipeError:
                self.close_connection = True
                break

    def _relay_json_response(self, status, headers, raw_body, original_tools):
        body = raw_body

        try:
            payload = json.loads(raw_body)
            rewritten = restore_namespace_tools(payload, original_tools)
            if rewritten is not payload:
                body = json.dumps(rewritten, ensure_ascii=False).encode("utf-8")
        except json.JSONDecodeError:
            pass

        self.send_response(status)
        for key, value in headers.items():
            lowered = key.lower()
            if lowered in HOP_BY_HOP_HEADERS or lowered == "content-length":
                continue
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _relay_sse_response(self, status, headers, body_stream, original_tools):
        self.send_response(status)
        for key, value in headers.items():
            lowered = key.lower()
            if lowered in HOP_BY_HOP_HEADERS or lowered == "content-length":
                continue
            self.send_header(key, value)
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()

        event_lines = []
        while True:
            line = body_stream.readline()
            if not line:
                if event_lines:
                    self._write_sse_event(event_lines, original_tools)
                break

            if line in (b"\n", b"\r\n"):
                self._write_sse_event(event_lines, original_tools)
                event_lines = []
                continue

            event_lines.append(line)

    def _write_sse_event(self, event_lines, original_tools):
        if not event_lines:
            try:
                self.wfile.write(b"\n")
                self.wfile.flush()
            except BrokenPipeError:
                self.close_connection = True
            return

        data_parts = []
        other_lines = []

        for raw_line in event_lines:
            if raw_line.startswith(b"data:"):
                data_parts.append(raw_line[5:].lstrip())
            else:
                other_lines.append(raw_line)

        rewritten_lines = event_lines
        if data_parts:
            data_blob = b"".join(data_parts).decode("utf-8")
            try:
                payload = json.loads(data_blob)
                rewritten = restore_namespace_tools(payload, original_tools)
                if rewritten is not payload:
                    encoded = json.dumps(rewritten, ensure_ascii=False).encode("utf-8")
                    rewritten_lines = list(other_lines)
                    for part in encoded.splitlines() or [b""]:
                        rewritten_lines.append(b"data: " + part + b"\n")
            except json.JSONDecodeError:
                pass

        try:
            for raw_line in rewritten_lines:
                self.wfile.write(raw_line)
            self.wfile.write(b"\n")
            self.wfile.flush()
        except BrokenPipeError:
            self.close_connection = True


class ThreadedServer(ThreadingHTTPServer):
    daemon_threads = True


def parse_args():
    parser = argparse.ArgumentParser(description="Rewrite Codex namespace tools for LM Studio.")
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--listen-port", type=int, default=4000)
    parser.add_argument("--upstream", default="http://127.0.0.1:1234")
    parser.add_argument("--timeout", type=float, default=600.0)
    parser.add_argument("--no-rewrite", action="store_true")
    return parser.parse_args()


def main():
    args = parse_args()
    server = ThreadedServer((args.listen_host, args.listen_port), ProxyHandler)
    server.upstream_base = args.upstream
    server.upstream_timeout = args.timeout
    server.rewrite_namespace_tools = not args.no_rewrite

    print(
        f"lm_adapter listening on http://{args.listen_host}:{args.listen_port} -> {args.upstream}",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
