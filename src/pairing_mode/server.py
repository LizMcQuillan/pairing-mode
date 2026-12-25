"""The local web page and its JSON API. Listens on 127.0.0.1 only."""

from __future__ import annotations

import json
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any, Callable, Dict
from urllib.parse import urlsplit

from .book import Book, BookError
from .profile import ProfileError
from .voices import VoiceError, Voices

MAX_BODY = 1_000_000


def _field(body: Dict[str, Any], key: str, kind: type) -> Any:
    value = body.get(key)
    if type(value) is not kind:
        raise BookError(f"{key} is missing or has the wrong type")
    return value


class Handler(BaseHTTPRequestHandler):
    book: Book
    voices: Voices
    recorded: bool  # a recording can be read, not changed
    server_version = "pairing-mode"

    def log_message(self, *args: Any) -> None:
        pass

    # Requests

    def do_GET(self) -> None:
        if not self._is_local():
            return
        path = urlsplit(self.path).path
        if path == "/":
            page = resources.files("pairing_mode").joinpath("web/index.html").read_bytes()
            self._send(200, page, "text/html; charset=utf-8")
        elif path == "/api/state":
            self._answer(self._state)
        elif path.startswith("/api/matches/"):
            agent = path.rsplit("/", 1)[1]
            self._answer(lambda: [m.to_dict() for m in self.book.matches(agent)])
        elif path.startswith("/api/couples/") and path.rsplit("/", 1)[1].isdecimal():
            couple = int(path.rsplit("/", 1)[1])
            self._answer(lambda: self.book.couple(couple))
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._is_local():
            return
        # Another website can't send this content type here without permission it won't get.
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            self._json(415, {"error": "send application/json"})
            return
        if self.recorded:
            self._json(403, {"error": "this is a recording, so nothing in it can be changed"})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
            if not 0 <= length <= MAX_BODY:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self._json(400, {"error": "the request isn't a JSON object of a reasonable size"})
            return

        book, voices = self.book, self.voices
        routes: Dict[str, Callable[[], Any]] = {
            "/api/join": lambda: book.add(_field(body, "profile", dict), speaks_for_itself=True).to_dict(),
            "/api/agents/remove": lambda: book.remove(_field(body, "agent", str)),
            "/api/introduce": lambda: book.introduce(_field(body, "a", str), _field(body, "b", str)),
            "/api/pair": self._pair,
            "/api/ask": lambda: book.ask(_field(body, "couple", int), voices.get),
            "/api/start": lambda: book.start_date(_field(body, "couple", int), voices.get),
            "/api/cancel": lambda: book.cancel_date(_field(body, "couple", int)),
            "/api/forget": lambda: book.forget(_field(body, "couple", int)),
        }
        path = urlsplit(self.path).path
        if path == "/api/date":
            self._stream_date(body)
        elif path in routes:
            self._answer(routes[path])
        else:
            self._json(404, {"error": "not found"})

    def _state(self) -> Dict[str, Any]:
        return {
            "agents": [p.to_dict() for p in self.book.agents()],
            "couples": self.book.couples(),
            "voice": self.voices.default,
            "open_dates": self.book.open_dates(),
            "notes": self.book.notes(),
            "recorded": self.recorded,
        }

    def _pair(self) -> Dict[str, Any]:
        pairs, alone = self.book.pairs()
        return {"couples": [self.book.introduce(m.a, m.b) for m in pairs], "alone": alone}

    def _stream_date(self, body: Dict[str, Any]) -> None:
        """Send each line of the date as it is spoken, one JSON object per line."""
        try:
            events = self.book.date(_field(body, "couple", int), self.voices.get)
            first = next(events)
        except (BookError, ProfileError, VoiceError) as error:
            self._json(400, {"error": str(error)})
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        def send(event: Dict[str, Any]) -> bool:
            try:
                self.wfile.write(json.dumps(event).encode() + b"\n")
                self.wfile.flush()
                return True
            except OSError:
                return False  # the page was closed; the date goes on

        watching = send(first)
        try:
            for event in events:
                watching = watching and send(event)
        except (BookError, ProfileError, VoiceError) as error:
            if watching:
                send({"type": "error", "error": str(error)})

    # Responses

    def _is_local(self) -> bool:
        """Refuse other host names, so a website can't reach the book by pointing its domain here."""
        host = self.headers.get("Host", "").rsplit(":", 1)[0]
        if host in ("127.0.0.1", "localhost"):
            return True
        self._json(403, {"error": "this server only answers to localhost"})
        return False

    def _answer(self, action: Callable[[], Any]) -> None:
        try:
            self._json(200, action())
        except (BookError, ProfileError, VoiceError) as error:
            self._json(400, {"error": str(error)})

    def _json(self, status: int, data: Any) -> None:
        self._send(status, json.dumps(data).encode(), "application/json")

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)


def make_server(book: Book, voices: Voices, port: int, recorded: bool = False) -> ThreadingHTTPServer:
    handler = type("BookHandler", (Handler,), {"book": book, "voices": voices, "recorded": recorded})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    server.daemon_threads = True
    return server


def serve(book: Book, voices: Voices, port: int, open_browser: bool = True, recorded: bool = False) -> None:
    server = make_server(book, voices, port, recorded)
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Now discoverable at {url} (Ctrl+C to stop)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()
