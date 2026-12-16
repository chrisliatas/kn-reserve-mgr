import unittest
from unittest.mock import patch

from kyberReserve.endpoints import EndpointItem
from kyberReserve.reserveClient import ReserveClient


class TestVerifiedAddresses(unittest.TestCase):
    def test_request_mapping(self) -> None:
        client = ReserveClient.__new__(ReserveClient)
        client.endpoints = {
            "setting-v4_v4_verified-addr": EndpointItem(
                path="verified-addr",
                base="setting-v4",
                sub_base="v4",
                url="",
                methods=["GET", "POST", "DELETE"],
                secured=True,
                options={},
                params={},
                description="Verified addresses",
            )
        }
        path = "setting-v4/v4/verified-addr"
        entries = [{"address": "0x123", "description": "test"}]
        with patch.object(client, "requestGET", return_value={"success": []}) as get:
            self.assertEqual(client.get_verified_addresses(), {"success": []})
            get.assert_called_once_with(path)
        with patch.object(client, "requestPOST") as post:
            client.set_verified_addresses(entries)
            post.assert_called_once_with(path, json=entries)
        with patch.object(client, "requestDELETE") as delete:
            client.delete_verified_addresses(["0x123"])
            delete.assert_called_once_with(path, json=["0x123"])
