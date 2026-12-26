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
            ),
            "ki4_address-markouts": EndpointItem(
                path="address-markouts",
                base="ki4",
                sub_base="",
                url="https://gateway.kipseli.win",
                methods=["GET"],
                secured=True,
                options={},
                params={},
                description="KI4 address markouts",
            ),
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

    def test_address_markouts_page_and_cursor(self) -> None:
        page = {"address_markouts": [{"status": "unscored"}], "next_cursor": "next"}
        response = MagicMock()
        response.json.return_value = {"success": True, "data": page}
        with patch.object(
            self.client, "requestGET_url", return_value={"success": response}
        ) as request:
            result = self.client.get_ki4_address_markouts(
                100, 200, limit=5000, cursor="prev", address="0xabc", status="unscored"
            )
        self.assertEqual(result, {"success": page})
        request.assert_called_once_with(
            "https://gateway.kipseli.win/ki4/address-markouts",
            params={
                "from_block": 100,
                "to_block": 200,
                "limit": 5000,
                "cursor": "prev",
                "address": "0xabc",
                "status": "unscored",
            },
            timeout=60,
            secured=True,
        )

    def test_address_markouts_rejects_range_and_limit(self) -> None:
        with patch.object(self.client, "requestGET_url") as request:
            self.assertIn("failed", self.client.get_ki4_address_markouts(1, 5001))
            self.assertIn(
                "failed", self.client.get_ki4_address_markouts(1, 2, limit=5001)
            )
            request.assert_not_called()

    def test_address_markouts_accepts_5000_inclusive_blocks_and_default_limit(
        self,
    ) -> None:
        response = MagicMock()
        response.json.return_value = {"success": True, "data": {"address_markouts": []}}
        with patch.object(
            self.client, "requestGET_url", return_value={"success": response}
        ) as request:
            result = self.client.get_ki4_address_markouts(1000, 5999)
        self.assertIn("success", result)
        self.assertEqual(request.call_args.kwargs["params"]["limit"], 200)
