from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import unquote


_CHUNK_SIZE = 256 * 1024  # 256 KB


class LogFileHandler(BaseHTTPRequestHandler):
    """HTTP request handler for serving log files."""

    directory: Path  # Set by LogFileServer before starting

    def do_GET(self) -> None:
        path = unquote(self.path)

        if path == "/files":
            self._handle_file_listing()
        elif path.startswith("/file/"):
            filename = path[len("/file/"):]
            self._handle_file_download(filename)
        elif path == "/status":
            self._handle_status()
        else:
            self.send_error(404, "Not found")

    def _handle_file_listing(self) -> None:
        """GET /files — JSON file listing."""
        files = []
        if self.directory.exists():
            for entry in sorted(self.directory.iterdir()):
                if entry.is_file():
                    stat = entry.stat()
                    files.append({
                        "name": entry.name,
                        "size": stat.st_size,
                        "mtime": stat.st_mtime * 1000,  # milliseconds
                    })

        body = json.dumps(files).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _handle_file_download(self, filename: str) -> None:
        """GET /file/{name} — streaming file download."""
        # Prevent path traversal
        if "/" in filename or "\\" in filename or ".." in filename:
            self.send_error(400, "Invalid filename")
            return

        filepath = self.directory / filename
        if not filepath.exists() or not filepath.is_file():
            self.send_error(404, "File not found")
            return

        file_size = filepath.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(file_size))
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

        with open(filepath, "rb") as f:
            while True:
                chunk = f.read(_CHUNK_SIZE)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _handle_status(self) -> None:
        """GET /status — server status."""
        status = {
            "status": "running",
            "directory": str(self.directory),
        }
        body = json.dumps(status).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Suppress default access logging to avoid noise."""
        pass


class LogFileServer:
    """Serves log files over HTTP for remote AdvantageScope LogBrowser tabs.

    Endpoints:
        GET /files        — JSON file listing [{name, size, mtime}, ...]
        GET /file/{name}  — file download (streaming)
        GET /status       — server status
    """

    def __init__(self, directory: Path, port: int = 5812) -> None:
        self._directory = directory
        self._port = port
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start HTTP server in a daemon thread."""
        # Ensure directory exists
        self._directory.mkdir(parents=True, exist_ok=True)

        # Create handler class with directory bound
        handler_class = type(
            "BoundHandler",
            (LogFileHandler,),
            {"directory": self._directory},
        )

        self._server = HTTPServer(("", self._port), handler_class)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            daemon=True,
            name="LogFileServer",
        )
        self._thread.start()
        # Startup message printed by caller (main.py) via rich console

    def stop(self) -> None:
        """Stop the HTTP server."""
        if self._server is not None:
            self._server.shutdown()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    @property
    def port(self) -> int:
        return self._port
