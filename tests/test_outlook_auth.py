"""The Outlook browser sign-in listener, driven over a real localhost socket."""

from __future__ import annotations

import http.client
import socket
import threading
import time
import unittest
import urllib.parse
from unittest.mock import patch

import support  # noqa: F401  (puts lib/ on sys.path)

import outlook_auth


class BrowserLoginListenerTests(unittest.TestCase):
    def _login(self, visit, timeout: float = 10):
        """Run browser_login; visit(port, state) plays the browser and others."""
        posted: list[dict] = []
        failures: list[BaseException] = []
        visitors: list[threading.Thread] = []

        def fake_open(url: str) -> bool:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            redirect = urllib.parse.urlsplit(query["redirect_uri"][0])
            self.assertEqual(redirect.hostname, "localhost")

            def run() -> None:
                try:
                    visit(redirect.port, query["state"][0])
                except BaseException as exc:  # surfaced after the login returns
                    failures.append(exc)

            visitor = threading.Thread(target=run, daemon=True)
            visitors.append(visitor)
            visitor.start()
            return True

        def fake_post(url: str, data: dict) -> dict:
            posted.append(data)
            return {"refresh_token": "r", "access_token": "a"}

        with patch.object(outlook_auth.webbrowser, "open", side_effect=fake_open), patch.object(
            outlook_auth, "_post", side_effect=fake_post
        ), patch.object(outlook_auth, "LOGIN_TIMEOUT", timeout), patch.object(
            outlook_auth.sys, "stderr"
        ):
            try:
                return outlook_auth.browser_login("client", "consumers"), posted
            finally:
                # The visitor's own checks and statuses count only once it is done.
                for visitor in visitors:
                    visitor.join(timeout=10)
                    self.assertFalse(visitor.is_alive(), "the visitor did not finish")
                for exc in failures:
                    raise exc

    @staticmethod
    def _get(port: int, path: str) -> int:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            resp.read()
            return resp.status
        finally:
            conn.close()

    def test_only_the_matching_state_ends_the_wait(self) -> None:
        statuses: list[int] = []

        def visit(port: int, state: str) -> None:
            # Another local program: none of these may end or decide sign-in.
            for path in (
                "/?code=planted&state=wrong",
                "/?code=planted",
                "/?error=access_denied&error_description=Forged",
                "/?error=access_denied&state=",
                f"/elsewhere?code=planted&state={state}",
                f"/?state={state}",
                "/favicon.ico",
            ):
                statuses.append(self._get(port, path))
            statuses.append(self._get(port, f"/?code=real&state={state}"))

        token, posted = self._login(visit)
        self.assertEqual(statuses, [400] * 7 + [200])
        self.assertEqual(token["refresh_token"], "r")
        self.assertEqual([p["code"] for p in posted], ["real"])

    def test_a_silent_connection_does_not_hold_the_listener(self) -> None:
        held: list[socket.socket] = []

        def visit(port: int, state: str) -> None:
            # Connects and never sends a request line.
            held.append(socket.create_connection(("127.0.0.1", port), timeout=5))
            self.assertEqual(self._get(port, f"/?code=real&state={state}"), 200)

        try:
            token, posted = self._login(visit)
        finally:
            for sock in held:
                sock.close()
        self.assertEqual([p["code"] for p in posted], ["real"])

    def test_forged_requests_alone_time_out_without_their_error(self) -> None:
        def visit(port: int, state: str) -> None:
            self.assertEqual(self._get(port, "/?error=x&error_description=Forged+message"), 400)

        with self.assertRaises(RuntimeError) as caught:
            self._login(visit, timeout=1)
        self.assertEqual(str(caught.exception), "Outlook sign-in timed out or was cancelled")

    def test_a_cancel_from_microsoft_with_the_state_ends_sign_in(self) -> None:
        def visit(port: int, state: str) -> None:
            path = f"/?error=access_denied&error_description=The+user+cancelled&state={state}"
            self.assertEqual(self._get(port, path), 400)

        with self.assertRaises(RuntimeError) as caught:
            self._login(visit)
        self.assertEqual(str(caught.exception), "The user cancelled")

    def test_a_broken_connection_prints_nothing_to_the_terminal(self) -> None:
        import io

        server = outlook_auth._CallbackServer("s")
        try:
            with patch.object(outlook_auth.sys, "stderr", new_callable=io.StringIO) as err, patch(
                "sys.stderr", new=err
            ):
                try:
                    raise ConnectionResetError("peer reset")
                except ConnectionResetError:
                    server.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual(err.getvalue(), "")
        finally:
            server.server_close()

    def test_the_listener_owns_its_port_from_the_start(self) -> None:
        # No port is picked, released and bound again for another program to take.
        self.assertFalse(hasattr(outlook_auth, "_free_port"))
        server = outlook_auth._CallbackServer("s")
        try:
            host, port = server.server_address[:2]
            self.assertEqual(host, "127.0.0.1")
            self.assertGreater(port, 0)
        finally:
            server.server_close()
        self.assertEqual(outlook_auth._CallbackHandler.timeout, outlook_auth.CONNECTION_TIMEOUT)


class CallbackServerLimitTests(unittest.TestCase):
    """The listener's cap on open connections and on each one's lifetime."""

    def setUp(self) -> None:
        self.server = outlook_auth._CallbackServer("s")
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()
        self.held: list[socket.socket] = []

    def tearDown(self) -> None:
        for sock in self.held:
            sock.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _open_count(self) -> int:
        return len(getattr(self.server, "_open", ()))

    def _wait(self, condition, limit: float = 3) -> bool:
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.02)
        return condition()

    def _connect(self) -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.held.append(sock)
        return sock

    @staticmethod
    def _closed_by_listener(sock: socket.socket) -> bool:
        try:
            return sock.recv(1) == b""
        except (ConnectionResetError, BrokenPipeError):
            return True

    def test_connections_past_the_cap_are_closed_unread(self) -> None:
        for _ in range(outlook_auth.MAX_CONNECTIONS):
            self._connect()
        self.assertTrue(self._wait(lambda: self._open_count() == outlook_auth.MAX_CONNECTIONS))

        extra = self._connect()
        extra.settimeout(2)
        self.assertTrue(self._closed_by_listener(extra))
        self.assertEqual(self._open_count(), outlook_auth.MAX_CONNECTIONS)

        # Once the held connections go, the redirect gets through.
        for sock in self.held:
            sock.close()
        self.held.clear()
        self.assertTrue(self._wait(lambda: self._open_count() == 0))
        self.assertEqual(BrowserLoginListenerTests._get(self.port, "/?code=real&state=s"), 200)
        self.assertTrue(self.server.finished.wait(timeout=2))
        self.assertEqual(self.server.result["code"], "real")

    def test_closing_the_listener_closes_its_connections(self) -> None:
        # Sign-in has moved on (token exchange, device code) and the serving
        # loop no longer enforces each connection's time.
        sock = self._connect()
        sock.sendall(b"GET /")
        self.assertTrue(self._wait(lambda: self._open_count() == 1))
        self.server.shutdown()
        self.server.server_close()
        sock.settimeout(2)
        self.assertTrue(self._closed_by_listener(sock))

    def test_a_listener_that_cannot_bind_falls_back_to_device_login(self) -> None:
        with patch.object(
            outlook_auth._CallbackServer, "server_bind", side_effect=OSError("in use")
        ), patch.object(outlook_auth, "device_login", return_value={"refresh_token": "d"}) as device, patch.object(
            outlook_auth.sys, "stderr"
        ):
            self.assertEqual(outlook_auth.graph_login("client"), {"refresh_token": "d"})
        device.assert_called_once()

    def test_a_trickling_connection_is_closed_when_its_time_is_up(self) -> None:
        # Each byte resets the per-read timeout, so only the lifetime ends it.
        self.assertGreater(outlook_auth._CallbackHandler.timeout, 2)
        with patch.object(outlook_auth, "CONNECTION_TIMEOUT", 0.5):
            sock = self._connect()
            sock.sendall(b"GET /")
            sock.settimeout(0.1)
            started = time.monotonic()
            closed = False
            while not closed and time.monotonic() - started < 3:
                try:
                    sock.sendall(b"a")
                    closed = sock.recv(1) == b""
                except TimeoutError:
                    pass
                except (ConnectionResetError, BrokenPipeError):
                    closed = True
            self.assertTrue(closed, "the listener kept the connection open")
            self.assertTrue(self._wait(lambda: self._open_count() == 0))


if __name__ == "__main__":
    unittest.main()
