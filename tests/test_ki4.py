import unittest
from unittest.mock import MagicMock, patch

from kyberReserve.endpoints import EndpointItem
from kyberReserve.reserveClient import ReserveClient


class TestKI4(unittest.TestCase):
    def setUp(self) -> None:
        self.client = ReserveClient.__new__(ReserveClient)
        self.client.timeout = 60
        self.client.endpoints = {
            "ki4_trades": EndpointItem(
                path="trades",
                base="ki4",
                sub_base="",
                url="https://gateway.kipseli.win",
                methods=["GET"],
                secured=True,
                options={},
                params={},
                description="KI4 trades",
            )
        }

    def test_page_and_cursor(self) -> None:
        page = {"trades": [{"trade_id": "a"}], "next_cursor": "next", "revision": 1}
        response = MagicMock()
        response.json.return_value = {"success": True, "data": page}
        with patch.object(
            self.client, "requestGET_url", return_value={"success": response}
        ) as request:
            result = self.client.get_ki4_trades(
                10, 20, limit=20, cursor="prev", venue="fermi"
            )
        self.assertEqual(result, {"success": page})
        request.assert_called_once_with(
            "https://gateway.kipseli.win/ki4/trades",
            params={
                "from_block": 10,
                "to_block": 20,
                "limit": 20,
                "cursor": "prev",
                "venue": "fermi",
            },
            timeout=60,
            secured=True,
        )

    def test_invalid_bounds_and_limit(self) -> None:
        with patch.object(self.client, "requestGET_url") as request:
            for args in [(20, 10, 1), (0, 50000, 1), (1, 2, 1001), (True, 2, 1)]:
                self.assertIn("failed", self.client.get_ki4_trades(*args))
            request.assert_not_called()

    def test_backend_failure(self) -> None:
        response = MagicMock()
        response.json.return_value = {"success": False, "error": "invalid cursor"}
        with patch.object(
            self.client, "requestGET_url", return_value={"success": response}
        ):
            self.assertEqual(
                self.client.get_ki4_trades(1, 2), {"failed": "invalid cursor"}
            )
