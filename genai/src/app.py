"""Local-only restaurant explorer, JSON API and bounded background jobs."""

from __future__ import annotations

import argparse
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

from pipeline import (
    DEFAULT_DB,
    DEFAULT_SOURCE,
    GENAI,
    Workflow,
    load_environment,
    validate_tag_limit,
)
from repository import Repository

WEB = GENAI / "web"


class Jobs:
    def __init__(self):
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="genai-job")
        self.records = {}
        self.lock = threading.Lock()
        self.data_lock = threading.Lock()

    def start(self, kind, operation):
        with self.lock:
            if any(job["status"] in ("queued", "running") for job in self.records.values()):
                raise ValueError("Another data job is running; wait for it to finish.")
            identifier = uuid4().hex
            job = {"id": identifier, "kind": kind, "status": "queued",
                   "message": "Queued", "processed": 0, "total": 0, "error": None}
            self.records[identifier] = job

        def progress(processed, total, message):
            with self.lock:
                job.update(processed=processed, total=total, message=message)

        def run():
            with self.data_lock:
                with self.lock:
                    job.update(status="running", message="Running")
                try:
                    result = operation(progress)
                    with self.lock:
                        job.update(status="completed", message="Completed", result=result)
                except Exception as exc:
                    with self.lock:
                        job.update(status="failed", message=str(exc), error=str(exc))
        self.executor.submit(run)
        return dict(job)

    def get(self, identifier):
        with self.lock:
            if identifier not in self.records:
                raise LookupError("Job not found")
            return dict(self.records[identifier])

    def active(self):
        with self.lock:
            job = next(reversed(self.records.values()), None)
            return dict(job) if job and job["status"] in ("queued", "running") else None


def make_handler(workflow, jobs):
    class Handler(BaseHTTPRequestHandler):
        server_version = "BostonInspectionExplorer/1.0"

        def log_message(self, template, *args):
            # No request payloads, API keys, or model prompts are logged.
            print(f"HTTP {self.command} {urlsplit(self.path).path} {args[1] if len(args) > 1 else ''}", flush=True)

        def send_json(self, value, status=200):
            body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def body(self):
            if self.headers.get_content_type() != "application/json":
                raise ValueError("POST requests must use application/json")
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > 256_000:
                raise ValueError("Request body is too large")
            value = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(value, dict):
                raise ValueError("Request body must be a JSON object")
            origin = self.headers.get("Origin")
            if origin and urlsplit(origin).netloc != self.headers.get("Host"):
                raise ValueError("Cross-origin writes are not allowed by this local service")
            return value

        def dispatch_get(self):
            parsed = urlsplit(self.path)
            path = parsed.path
            params = parse_qs(parsed.query)
            parts = [unquote(part) for part in path.split("/") if part]
            if path == "/api/status":
                return self.send_json({**workflow.status(), "active_job": jobs.active()})
            if path == "/api/restaurants":
                return self.send_json({"restaurants": workflow.repo.search(
                    params.get("q", [""])[0], params.get("limit", ["30"])[0],
                )})
            if len(parts) == 3 and parts[:2] == ["api", "restaurants"]:
                cutoff = params.get("as_of", [datetime.now(timezone.utc).date().isoformat()])[0]
                return self.send_json(workflow.detail(parts[2], cutoff))
            if len(parts) == 3 and parts[:2] == ["api", "jobs"]:
                return self.send_json(jobs.get(parts[2]))
            if path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            static = {"/": ("index.html", "text/html"), "/index.html": ("index.html", "text/html"),
                      "/styles.css": ("styles.css", "text/css"), "/app.js": ("app.js", "text/javascript")}
            if path in static:
                filename, content_type = static[path]
                body = (WEB / filename).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", f"{content_type}; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)
                return
            raise LookupError("Route not found")

        def dispatch_post(self):
            parts = [unquote(part) for part in urlsplit(self.path).path.split("/") if part]
            value = self.body()
            if parts == ["api", "jobs", "index"]:
                return self.send_json(jobs.start("index", lambda progress: workflow.repo.index_csv(workflow.source_path, progress)), 202)
            if parts == ["api", "jobs", "tag"]:
                if not workflow.client.live_enabled:
                    raise RuntimeError("Configure a real LLM on the server before tagging.")
                limit = value.get("limit", 10)
                validate_tag_limit(limit)
                return self.send_json(jobs.start("tag", lambda progress: workflow.tag(limit, progress)), 202)
            if len(parts) == 4 and parts[:2] == ["api", "restaurants"] and parts[3] == "generate-summary":
                cutoff = value.get("as_of", datetime.now(timezone.utc).date().isoformat())
                summary = workflow.generate_summary(parts[2], cutoff)
                return self.send_json({"summary": summary})
            if len(parts) == 4 and parts[:2] == ["api", "claims"] and parts[3] == "review":
                summary = workflow.review(
                    parts[2], value.get("decision"), value.get("reviewer"), value.get("note", ""),
                )
                return self.send_json({"summary": summary})
            if parts == ["api", "ml-comparison"]:
                try:
                    result = workflow.compare(value.get("train_end"), value.get("validation_end"))
                except ValueError as exc:
                    return self.send_json({"status": "blocked", "message": str(exc)}, 422)
                return self.send_json({"result": result})
            raise LookupError("Route not found")

        def handle_error(self, exc):
            if isinstance(exc, LookupError):
                status = 404
            elif isinstance(exc, (ValueError, TypeError, KeyError)):
                status = 400
            elif isinstance(exc, RuntimeError):
                status = 409
            else:
                status = 500
            message = str(exc) if status != 500 else "Unexpected server error. See local terminal."
            if status == 500:
                import traceback
                traceback.print_exc()
            self.send_json({"message": message}, status)

        def do_GET(self):
            try:
                self.dispatch_get()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                self.handle_error(exc)

        def do_POST(self):
            try:
                self.dispatch_post()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                self.handle_error(exc)

    return Handler


def main():
    load_environment()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--index", action="store_true", help="Rebuild source snapshot before serving")
    args = parser.parse_args()
    workflow = Workflow(Repository(args.db), args.source)
    if args.index:
        print("Building local inspection index...", flush=True)
        workflow.repo.index_csv(args.source, lambda n, total, msg: print(msg, flush=True) if n % 100000 == 0 else None)
    jobs = Jobs()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(workflow, jobs))
    print(f"Boston Inspection Explorer: http://{args.host}:{args.port}", flush=True)
    print(f"LLM provider: {workflow.client.provider}; live calls enabled: {workflow.client.live_enabled}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        jobs.executor.shutdown(wait=False, cancel_futures=True)


if __name__ == "__main__":
    main()
