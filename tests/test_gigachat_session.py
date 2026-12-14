"""Transport invariants with no real credentials or network calls."""
import unittest
from unittest.mock import Mock, patch
from urllib import request

from finmodel_audit.gigachat import API_BASE_URL, OAUTH_URL, _GigaChatHTTPSHandler, _GigaChatConnection


class GigaChatSessionTests(unittest.TestCase):
    def setUp(self):
        self.handler = _GigaChatHTTPSHandler()
        self.req = request.Request(API_BASE_URL + "/chat/completions", data=b"{}")
        self.req.timeout = 120
        self.addCleanup(self.handler.close)

    @patch("finmodel_audit.gigachat.select.select", return_value=([], [], []))
    @patch("finmodel_audit.gigachat._GigaChatConnection")
    def test_api_reuses_one_connection_but_oauth_and_proxies_do_not(self, factory, select):
        conn = factory.return_value
        conn.getresponse.return_value = Mock(status=200, will_close=False, reason="OK")
        for _ in range(2):
            self.handler.https_open(self.req)
        factory.assert_called_once()
        self.assertEqual(conn.request.call_count, 2)
        conn.request.assert_called_with("POST", "/v1/chat/completions", b"{}", {})
        with patch.object(self.handler, "do_open") as standard:
            self.handler.https_open(request.Request(OAUTH_URL))
            self.req.set_proxy("example.test", "https")
            self.handler.https_open(self.req)
        self.assertEqual(standard.call_count, 2)
        self.assertEqual(conn.request.call_count, 2)

    @patch("finmodel_audit.gigachat._GigaChatConnection")
    def test_transport_never_reposts_after_uncertain_delivery(self, factory):
        conn = factory.return_value
        conn.getresponse.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.handler.https_open(self.req)
        conn.request.assert_called_once()
        conn.close.assert_called_once()
        self.assertIsNone(self.handler._connection)

    @patch("finmodel_audit.gigachat._GigaChatConnection")
    def test_server_close_and_http_errors_are_not_reused(self, factory):
        for status, will_close in ((200, True), (429, False), (302, False)):
            factory.return_value.getresponse.return_value = Mock(status=status,will_close=will_close)
            self.handler.https_open(self.req)
            self.assertIsNone(self.handler._connection)

    @patch("finmodel_audit.gigachat.select.select", return_value=([1], [], []))
    @patch("finmodel_audit.gigachat._GigaChatConnection")
    def test_discard_idle_socket_closed_by_peer_before_sending(self, factory, select):
        conn = factory.return_value
        conn.getresponse.return_value = Mock(status=200,will_close=False)
        self.handler.https_open(self.req)
        self.handler.https_open(self.req)
        conn.close.assert_called_once()
        self.assertEqual(factory.call_count, 2)
        self.assertEqual(conn.request.call_count, 2)

    def test_handshake_has_a_deadline_and_restores_response_timeout(self):
        conn = _GigaChatConnection("example.test", timeout=30)
        with patch("http.client.HTTPSConnection.connect", side_effect=TimeoutError()) as connect:
            with patch("finmodel_audit.gigachat.time.monotonic", side_effect=[0, 0, 4, 9, 17, 31]):
                with self.assertRaises(TimeoutError):
                    conn.connect()
            self.assertEqual(connect.call_count, 4)
            self.assertEqual(conn.timeout, 30)
