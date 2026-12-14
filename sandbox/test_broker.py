"""Bounded local transport tests. Run with python -m unittest discover -s sandbox."""

import struct
import unittest
from unittest.mock import Mock, call, patch

from broker import read_request


class BrokerDeadlineTests(unittest.TestCase):
    def test_header_and_body_share_one_deadline(self):
        channel = Mock()
        channel.recv.side_effect = [struct.pack("!I", 2), b"{", b"}"]
        with patch("broker.time.monotonic", side_effect=[10, 10, 13, 19]):
            self.assertEqual(read_request(channel), {})
        self.assertEqual(channel.settimeout.call_args_list, [call(15), call(12), call(6)])
        channel.reset_mock()
        channel.recv.side_effect = [struct.pack("!I", 2)]
        with patch("broker.time.monotonic", side_effect=[10, 10, 25]):
            with self.assertRaisesRegex(TimeoutError, "deadline"):
                read_request(channel)
        channel.recv.assert_called_once_with(4)
