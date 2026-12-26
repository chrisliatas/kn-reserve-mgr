import base64
import csv
import hashlib
import hmac
import json
import logging
import os
import urllib.parse
from datetime import timedelta
from functools import wraps
from time import sleep, time
from timeit import default_timer as timer
from typing import Any, Callable

import requests.models
from requests import PreparedRequest, Request, Response

from kyberReserve.endpoints import ReserveEndpoints
from kyberReserve.reserveTypes import (
    AssetClass,
    AssetGroupLinkType,
    AssetGroupSettingType,
    AssetGroupType,
    AssetLinkType,
    AssetType,
    ChangeList,
)
from kyberReserve.tokens import kn_traded_full
from kyberReserve.utils import (
    AuthContext,
    AuthenticationData,
    convert_float_to_twei,
    convert_rate_to_binance,
    dates_gen,
    dt_ts_milis,
    str_to_dtime,
    ts_millis,
)

lgr = logging.getLogger(__name__)

KNRESERVE_GATEWAY_HOST = "https://gateway.kipseli.win"


def response_stats(func) -> Callable:
    """Decorator to record request - response statistics."""

    @wraps(func)
    def wrapper(*args, **kwargs) -> dict[str, Any]:
        start = timer()
        resp = func(*args, **kwargs)
        end = timer()
        stats = {"roundtrip": f"{end - start}", "local_time": time()}
        if isinstance(resp, dict) and "success" in resp and (r := resp["success"]):
            if isinstance(r, Response):
                stats.update(
                    {
                        "elapsed": f"{r.elapsed}",
                        "srv_time": r.headers.get("Date", "-"),
                    }
                )
        resp["stats"] = stats
        return resp

    return wrapper


class ReserveClient:
    """Kyber Reserve API client."""

    def __init__(
        self,
        key_file: str,
        authContext: AuthContext,
        endpoints_json: str,
        get_data: bool = True,
        incl_disabled: bool = True,
        timeout: int = 60,
    ) -> None:
        """Initialize Reserve API client.
        Args:
            key_file: path to json file with authentication data.
            authContext: context for authentication data.
            endpoints_json: path to json file with endpoints.
            get_data: if True, get tokens and exchanges data.
            timeout: timeout for requests. Default 60 seconds.
        """
        self.auth_data = AuthenticationData(key_file)
        self.auth_ctx = authContext
        self.host, self.key_id, self.secret = self.auth_data.get_ctx(self.auth_ctx)
        self.fallback_host = self._knstats_host(self.host)
        if self.fallback_host:
            self.host = KNRESERVE_GATEWAY_HOST
        self.endpoints = ReserveEndpoints(endpoints_json).endpoints
        lgr.info(f"ReserveClient initialized with auth context: {self.auth_ctx}")
        self.timeout = timeout
        if get_data:
            (
                self.tokens,
                self.exchanges,
                self.tokens_addr,
                self.tokens_decimals,
            ) = self.get_tokens_exchanges_from_asset_info(incl_disabled=incl_disabled)
        else:
            self.tokens = {}
            self.exchanges = {}
            self.tokens_addr = {}
            self.tokens_decimals = {}

    def get_assetID(self, asset: str) -> int:
        return self.tokens.get(asset, 0)

    def get_decimals(self, asset: str) -> int:
        return self.tokens_decimals.get(asset, 0)

    def sign(
        self,
        request: PreparedRequest,
        headers: list[str] = ["(request-target)", "nonce", "digest"],
    ) -> PreparedRequest:
        self._add_date(request)
        if "digest" in headers:
            self._add_digest(request)
        msg = self._get_string_to_sign(request, headers)
        raw_sig = hmac.new(self.secret, msg, hashlib.sha512).digest()
        sig = base64.b64encode(raw_sig).decode()
        sig_struct = [
            ("keyId", self.key_id),
            ("algorithm", "hmac-sha512"),
            ("headers", " ".join(headers)),
            ("signature", sig),
        ]
        request.headers["Signature"] = ",".join(f'{k}="{v}"' for k, v in sig_struct)
        return request

    @staticmethod
    def _add_digest(request: PreparedRequest) -> None:
        if request.body is not None and "Digest" not in request.headers:
            digest = hashlib.sha256(request.body).digest()  # pyre-ignore
            request.headers["Digest"] = "SHA-256=" + base64.b64encode(digest).decode()

    @staticmethod
    def _add_date(request: PreparedRequest) -> None:
        if "nonce" not in request.headers:
            request.headers["nonce"] = ts_millis()

    @staticmethod
    def _get_string_to_sign(request: PreparedRequest, headers: list[str]) -> bytes:
        sts = []
        for header in headers:
            if header == "(request-target)":
                path_url = requests.models.RequestEncodingMixin.path_url.fget(request)
                sts.append(f"(request-target): {request.method.lower()} {path_url}")
            else:
                if header.lower() == "host":
                    value = request.headers.get(
                        "host", urllib.parse.urlparse(request.url).hostname
                    )
                else:
                    value = request.headers.get(header, "")
                sts.append(f"{header.lower()}: {value}")
        return "\n".join(sts).encode()

    @staticmethod
    def _knstats_host(url: str) -> str | None:
        parsed = urllib.parse.urlparse(url)
        hostname = parsed.hostname or ""
        if hostname != "knstats.com" and not hostname.endswith(".knstats.com"):
            return None
        return urllib.parse.urlunparse(
            parsed._replace(path="", params="", query="", fragment="")
        )

    @staticmethod
    def _gateway_url_for_knstats_url(url: str) -> str | None:
        if not ReserveClient._knstats_host(url):
            return None
        parsed = urllib.parse.urlparse(url)
        gateway = urllib.parse.urlparse(KNRESERVE_GATEWAY_HOST)
        return urllib.parse.urlunparse(
            parsed._replace(scheme=gateway.scheme, netloc=gateway.netloc)
        )

    def _request(
        self,
        method: str,
        url: str,
        data: Any | None = None,
        params: Any | None = None,
        json: Any | None = None,
        timeout: int | None = None,
        secured: bool = True,
    ) -> Response:
        custom_headers = {}
        if params and isinstance(params, dict):
            params = params.copy()
        if params and isinstance(params, dict) and "integration" in params:
            if "0x/quote" in url:
                if params["integration"] == "0x":
                    custom_headers["0x-api-key"] = self.auth_data.data["0x-api-key"]
                elif params["integration"] == "paraswap":
                    custom_headers["api-key"] = "API-KEY"
            params.pop("integration")

        req = Request(method, url, data=data, params=params, json=json)
        with requests.sessions.Session() as session:
            prep = session.prepare_request(req)
            if secured:
                sreq = self.sign(prep)
                for key, value in custom_headers.items():
                    sreq.headers[key] = value
            else:
                sreq = prep
            # Send the request.
            send_kwargs = {
                "timeout": timeout,
                "allow_redirects": True,
            }
            return session.send(sreq, **send_kwargs)

    def request(
        self,
        method: str,
        endpoint: str,
        data: Any | None = None,
        params: Any | None = None,
        json: Any | None = None,
        timeout: int | None = None,
        fallback_host: str | None = None,
    ) -> dict[str, Any]:
        endpoint_path = endpoint.lstrip("/")
        url = f"{self.host}/{endpoint_path}"
        try:
            resp = self._request(
                method=method,
                url=url,
                data=data,
                params=params,
                json=json,
                timeout=timeout or self.timeout,
                secured=True,
            )
            if resp.status_code == 200:
                resp_data = resp.json()
                return {"success": resp_data}
            else:
                reason = (
                    f" bad http status {resp.status_code} reply:{resp.text} for request"
                    f" to {endpoint_path}, params:{params}, data: {data}, json: {json}"
                )
                return {"failed": reason}
        except requests.exceptions.RequestException as e:
            fallback_url = (
                f"{fallback_host}/{endpoint_path}"
                if fallback_host
                else (
                    f"{self.fallback_host}/{endpoint_path}"
                    if getattr(self, "fallback_host", None)
                    else None
                )
            )
            if fallback_url and isinstance(e, requests.exceptions.ConnectionError):
                lgr.warning(
                    "connection error for %s, retrying via %s: %r",
                    url,
                    fallback_url,
                    e,
                )
                try:
                    resp = self._request(
                        method=method,
                        url=fallback_url,
                        data=data,
                        params=params,
                        json=json,
                        timeout=timeout or self.timeout,
                        secured=True,
                    )
                    if resp.status_code == 200:
                        resp_data = resp.json()
                        return {"success": resp_data}
                    reason = (
                        f" bad http status {resp.status_code} reply:{resp.text} for"
                        f" request to {fallback_url}, params:{params},"
                        f" data: {data}, json: {json}"
                    )
                    return {"failed": reason}
                except requests.exceptions.RequestException as fallback_e:
                    reason = (
                        f"Cannot make request to fallback host: {endpoint_path} "
                        f"{fallback_e.__repr__()}"
                    )
                    return {"failed": reason}
            reason = f"Cannot make request to host: {endpoint_path} {e.__repr__()}"
            return {"failed": reason}

    def requestGET(
        self,
        endpoint: str,
        data: Any | None = None,
        params: Any | None = None,
        json: Any | None = None,
        timeout: int | None = None,
        fallback_host: str | None = None,
    ) -> dict[str, Any]:
        return self.request(
            "GET",
            endpoint,
            data=data,
            params=params,
            json=json,
            timeout=timeout,
            fallback_host=fallback_host,
        )

    def requestPOST(
        self,
        endpoint: str,
        data: Any | None = None,
        params: Any | None = None,
        json: Any | None = None,
        timeout: int | None = None,
        fallback_host: str | None = None,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            endpoint,
            data=data,
            params=params,
            json=json,
            timeout=timeout,
            fallback_host=fallback_host,
        )

    def requestDELETE(
        self,
        endpoint: str,
        data: Any | None = None,
        params: Any | None = None,
        json: Any | None = None,
        timeout: int | None = None,
        fallback_host: str | None = None,
    ) -> dict[str, Any]:
        return self.request(
            "DELETE",
            endpoint,
            data=data,
            params=params,
            json=json,
            timeout=timeout,
            fallback_host=fallback_host,
        )

    def requestGET_url(
        self, url: str, params: dict, timeout: int, secured: bool = True
    ) -> dict[str, Any]:
        """Used to request **out-of-context URL**."""
        original_url = url
        fallback_url = original_url if self._knstats_host(url) else None
        request_url = self._gateway_url_for_knstats_url(url) or url
        try:
            resp: Response = self._request(
                "GET", request_url, params=params, timeout=timeout, secured=secured
            )
            resp.raise_for_status()
        except Exception as ex:
            if fallback_url and isinstance(ex, requests.exceptions.ConnectionError):
                try:
                    resp = self._request(
                        "GET",
                        fallback_url,
                        params=params,
                        timeout=timeout,
                        secured=secured,
                    )
                    resp.raise_for_status()
                except Exception as fallback_ex:
                    return {"failed": str(fallback_ex)}
                return {"success": resp}
            url = original_url
            if (
                isinstance(ex, requests.exceptions.HTTPError)
                and ex.response is not None
            ):
                body = ex.response.text.strip()
                if body:
                    return {"failed": f"{ex}; response: {body}"}
            return {"failed": str(ex)}
        return {"success": resp}

    def get_authdata(self) -> dict[str, Any]:
        return self.requestGET(self.endpoints["core-v4_v4_authdata"].full_path())

    def get_balances(self) -> dict[str, Any]:
        resp = self.get_authdata()
        try:
            return resp["success"]["data"]["balances"]
        except KeyError as e:
            return {"failed": f"KeyError - {e}"}

    def get_currentBalance(self, assetID: int) -> float:
        """Get current balance for the given assetID."""
        balances = self.get_balances()
        if "failed" in balances:
            return 0.0
        balance_i: dict[str, Any] = {}
        for i in balances:
            if i["asset_id"] == assetID:
                balance_i = i
                break
        return balance_i["exchanges"][0]["available"] + balance_i["reserve"]

    def get_asset_info(
        self,
        asset_class: AssetClass = AssetClass.ALL,
        asset_type: AssetType = AssetType.ALL,
        incl_disabled: bool = True,
    ) -> dict[str, Any]:
        params = {
            "asset_class": asset_class,
            "asset_type": asset_type,
            "include_disabled": incl_disabled,
        }
        return self.requestGET(
            self.endpoints["setting-v4_v4_asset"].full_path(), params=params
        )

    def get_asset_link(
        self,
        asset_link_type: AssetLinkType = AssetLinkType.ALL,
        incl_disabled: bool = True,
    ) -> dict[str, Any]:
        """Get asset link data."""
        params = {"asset_link_type": asset_link_type, "include_disabled": incl_disabled}
        return self.requestGET(
            self.endpoints["setting-v4_v4_asset-link"].full_path(), params=params
        )

    def get_asset_group(
        self,
        asset_group_type: AssetGroupType = AssetGroupType.ALL,
        incl_disabled: bool = True,
    ) -> dict[str, Any]:
        """Get asset group data."""
        params = {
            "asset_group_type": asset_group_type,
            "include_disabled": incl_disabled,
        }
        return self.requestGET(
            self.endpoints["setting-v4_v4_asset-group"].full_path(), params=params
        )

    def get_asset_group_link(
        self,
        asset_group_link_type: AssetGroupLinkType = AssetGroupLinkType.ALL,
        incl_disabled: bool = True,
    ) -> dict[str, Any]:
        """Get asset group link data."""
        params = {
            "asset_group_link_type": asset_group_link_type,
            "include_disabled": incl_disabled,
        }
        return self.requestGET(
            self.endpoints["setting-v4_v4_asset-group-link"].full_path(), params=params
        )

    def get_asset_group_setting(
        self,
        asset_group_setting_type: AssetGroupSettingType = AssetGroupSettingType.ALL,
        incl_disabled: bool = True,
    ) -> dict[str, Any]:
        """Get asset group setting data."""
        params = {
            "asset_group_setting_type": asset_group_setting_type,
            "include_disabled": incl_disabled,
        }
        return self.requestGET(
            self.endpoints["setting-v4_v4_asset-group-setting"].full_path(),
            params=params,
        )

    def get_0x_rate(self, params: dict) -> dict[str, Any]:
        return self.requestGET(self.endpoints["0x_quote"].full_path(), params=params)

    def get_0x_rate_check_nr(self, params: dict) -> dict[str, Any]:
        for i in range(2):
            if i == 1:
                params["nr"] = True
            resp = self.requestGET(
                self.endpoints["0x_price"].full_path(), params=params
            )
        return resp

    def get_pricing_details(self, params: dict | None = None) -> dict[str, Any]:
        """Get pricing details for reserve. Previously known as `get_analytic_rate`."""
        return self.requestGET(
            self.endpoints["0x_current-pricing"].full_path(), params=params
        )

    def get_asset_pricing(
        self, assetID: int, all_rates: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Get rate for the given assetID. If `all_rates` is None, get all rates first.
        `all_rates` should be the response from `get_pricing_details`."""
        asset_rate: dict[str, Any] = {}
        analytic_rate = all_rates
        if not analytic_rate:
            analytic_rate = self.get_pricing_details()
            if not (
                analytic_rate.get("success") and "data" in analytic_rate["success"]
            ):
                return asset_rate
        for i in analytic_rate["success"]["data"]:
            if i["asset"] == assetID:
                asset_rate = i
                break
        return asset_rate

    def get_0x_levels(self, params: dict | None = None) -> dict[str, Any]:
        return self.requestGET(self.endpoints["0x_levels"].full_path(), params=params)

    def get_0x_mid_prices(self, params: dict) -> dict[str, Any]:
        return self.requestGET(
            self.endpoints["0x_mid-prices"].full_path(), params=params
        )

    def get_addresses(self) -> dict[str, Any]:
        return self.requestGET(self.endpoints["v3_addresses"].full_path())

    def get_current_rfq_pricing(self, params: dict | None = None) -> dict[str, Any]:
        return self.requestGET(
            self.endpoints["rfq_current-base-pricing"].full_path(), params=params
        )

    def get_rfq_order_info(self, orderHash: str) -> dict[str, Any]:
        """Get RFQ order information by order hash."""
        params = {"orderHash": orderHash}
        return self.requestGET(
            self.endpoints["rfq_order-info"].full_path(),
            params=params,
        )

    def get_rfq_orders(
        self, from_time: int, to_time: int, force: bool = False
    ) -> dict[str, Any]:
        """Get RFQ orders for a time range (milliseconds).

        Performance sensitive: recommended window is 5 minutes, max 10 minutes.
        Requests over 10 minutes require force=True.
        """
        if from_time >= to_time:
            return {"failed": "from_time must be < to_time (milliseconds)"}
        window_ms = to_time - from_time
        max_window_ms = 10 * 60 * 1000
        if window_ms > max_window_ms and not force:
            return {
                "failed": (
                    "Requested window > 10 minutes. "
                    "Set force=True to proceed (perf-sensitive)."
                )
            }
        if window_ms > max_window_ms and force:
            lgr.warning(
                "get_rfq_orders: force=True for window %sms (>%sms)",
                window_ms,
                max_window_ms,
            )
        params = {"from_time": from_time, "to_time": to_time}
        return self.requestGET(
            self.endpoints["rfq_orders"].full_path(),
            params=params,
        )

    def get_tokens_exchanges_from_asset_info(
        self,
        asset_class: AssetClass = AssetClass.ALL,
        asset_type: AssetType = AssetType.ALL,
        incl_disabled: bool = True,
        incl_WETH: bool = True,
    ) -> tuple[dict, dict, dict, dict]:
        # TODO: add support for asset_class and asset_type
        resp = self.get_asset_info(asset_class, asset_type, incl_disabled)
        # Handle case where the request failed or returned no data
        if "success" not in resp:
            failed_info = resp.get("failed", resp)
            lgr.error(
                "cannot get asset info - request failed: %s",
                failed_info,
            )
            return {}, {}, {}, {}

        # resp['success'] is expected to be a dict containing 'data'
        success_obj = resp["success"] if isinstance(resp["success"], dict) else None
        assets = success_obj.get("data") if success_obj else None
        if not assets:
            lgr.error(
                "cannot get asset info - missing data field in response: %s",
                resp.get("success"),
            )
            return {}, {}, {}, {}
        tokens = {}
        exchanges = {}  # TODO: fix exchange extraction
        tokens_addr = {}
        tokens_decimals = {}
        # print(assets)
        for i in assets:
            if i["symbol"] not in tokens:
                tokens[i["symbol"]] = i["id"]
                tokens[i["id"]] = i["symbol"]
                tokens_addr[i["symbol"]] = i["onchain_address"]
                tokens_addr[i["onchain_address"]] = i["symbol"]
                tokens_decimals[i["symbol"]] = i["decimals"]
                tokens_decimals[i["onchain_address"]] = i["decimals"]
                if "exchanges" in i:
                    for _ in i["exchanges"]:
                        if _["exchange_id"] not in exchanges:
                            exchanges[_["exchange_id"]] = {}
                        if "trading_pairs" in _:
                            for pair in _["trading_pairs"]:
                                exchanges[_["exchange_id"]][pair["id"]] = [
                                    pair["base"],
                                    pair["quote"],
                                ]
        if incl_WETH:
            weth = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2".lower()
            tokens["WETH"] = weth
            tokens_decimals["WETH"] = 18
            tokens_decimals[weth] = 18
            tokens[weth] = "WETH"
            tokens_addr[weth] = "WETH"
            tokens_addr["WETH"] = weth

        for e in exchanges:
            new_pairs = {}
            for pair in exchanges[e]:
                p = f"{tokens[exchanges[e][pair][0]]}{tokens[exchanges[e][pair][1]]}"
                new_pairs[p] = exchanges[e][pair]
                # print(p)
                exchanges[e][pair].append(p)
            for np in new_pairs:
                exchanges[e][np] = new_pairs[np]
        return tokens, exchanges, tokens_addr, tokens_decimals

    def get_RFQ_params(self, incl_disabled: bool = True) -> dict[str, Any]:
        """Get tokens RFQ params after migration to new format."""
        t_params = {}
        resp = self.get_asset_info(incl_disabled)
        assets = resp["success"].get("success")
        if not assets:
            raise BaseException(f"cannot get `asset_info` {resp['success']['reason']}")
        for i in assets:
            id = i["id"]
            symbol = i["symbol"]
            exch = i["rfq_params_base"]
            enabled = exch["enabled"]
            if not enabled and not incl_disabled:
                continue
            data = {
                "a": exch["a"],
                "b": exch["b"],
                "c": exch["c"],
                "max_sell": exch["max_eth_size_sell"],
                "max_buy": exch["max_eth_size_buy"],
                "min_min": exch["min_min"],
                "ref_eth_amount": exch["ref_eth_amount"],
                "step_multiplier": exch["step_multiplier"],
                "ask_offset": exch["ask_offset"] if "ask_offset" in exch else 0,
                "bid_offset": exch["bid_offset"] if "bid_offset" in exch else 0,
                "enabled": enabled,
                "transfer_gas": exch["transfer_gas"] if "transfer_gas" in exch else 0,
                "id": id,
                "symbol": symbol,
                "target_total": i["target"]["total"],
            }
            t_params[id] = data
            t_params[symbol] = data
        return t_params

    def get_0x_price(
        self,
        token_in: str,
        token_out: str,
        token_amount: float,
        integration="0x",
        side="sell",
        fake_ib=True,
    ) -> dict[str, Any]:
        token_in_addr, token_out_addr = None, None
        for i in kn_traded_full:
            if i.name.upper() == token_in.upper():
                token_in_addr = i.addresses[-1]
                decimals_in = i.decimals
            if i.name.upper() == token_out.upper():
                token_out_addr = i.addresses[-1]
                decimals_out = i.decimals
            if isinstance(token_in_addr, str) and isinstance(token_out_addr, str):
                break
        if not (isinstance(token_in_addr, str) and isinstance(token_out_addr, str)):
            print(f"can't find token addresses for {token_in} and {token_out}")
            return {"failed": "can't find token addresses"}

        params_add = {}
        if integration == "paraswap":
            if side == "sell":
                params_add = {
                    "amount": str(convert_float_to_twei(token_amount, decimals_in))
                }
            elif side == "buy":
                params_add = {
                    "amount": str(convert_float_to_twei(token_amount, decimals_out))
                }
            if len(params_add) == 0:
                raise BaseException(
                    f"cannot calculate token amount {token_amount} side{side}"
                )

            params = {
                "from": token_in_addr,
                "to": token_out_addr,
                "takerAddress": "0x0000000000000000000000000000000000000000",
                "txOrigin": "0xBA6a9d57D22889630FB731f80625d7786EE36157",
                "side": side.upper(),
                "integration": integration,
            }
            for key, value in params_add.items():
                params[key] = value
        elif integration == "0x":
            params = {
                "sellTokenAddress": token_in_addr,
                "buyTokenAddress": token_out_addr,
                "sellAmountBaseUnits": str(
                    convert_float_to_twei(token_amount, decimals_in)
                ),
                "takerAddress": "0x0000000000000000000000000000000000000000",
                "txOrigin": "0xBA6a9d57D22889630FB731f80625d7786EE36157",
                "comparisonPrice": "10000000",
                "protocolVersion": "4",
                "ib": str(fake_ib),
                "integration": integration,
            }

        return self.get_0x_rate(params)

    def get_0x_rate_out_to_in(
        self,
        token_in: str,
        token_out: str,
        token_in_amount: int,
    ) -> float:
        resp = self.get_0x_price(token_in, token_out, token_in_amount)
        if not (p := resp.get("success")):
            return 0
        if not isinstance(p, dict) and "signedOrder" in p:
            return 0
        token_in_decimals = self.tokens_decimals[p["signedOrder"]["takerToken"]]
        token_out_decimals = self.tokens_decimals[p["signedOrder"]["makerToken"]]
        token_in_amount = int(p["signedOrder"]["takerAmount"]) / 10**token_in_decimals
        token_out_amount = int(p["signedOrder"]["makerAmount"]) / 10**token_out_decimals
        return token_out_amount / token_in_amount

    def get_0x_price_two_sided(self, token: str, eth_amount: float, integration="0x"):
        t_address, w_address = None, None
        for t in kn_traded_full:
            if t.name.upper() == token:
                t_address = t.addresses[-1]
                t_decimals = t.decimals
            if t.name.upper() == "WETH":
                w_address = t.addresses[-1]
                w_decimals = t.decimals
        if not isinstance(t_address, str) or not isinstance(w_address, str):
            print(f"can't get two sides rate for {token}")
            return
        # buy rate
        resp = self.get_0x_price("WETH", token, eth_amount, integration=integration)
        if not (b_r := resp.get("success")):
            print("missing buy rate")
            return
        # print(b_r)
        buy_amount = (
            int(b_r["makerAmount"])
            if "makerAmount" in b_r
            else int(b_r["signedOrder"]["makerAmount"])
        )
        # sell rate
        resp = self.get_0x_price(token, "WETH", buy_amount / 10**t_decimals)
        if not (s_r := resp.get("success")):
            print("missing sell rate")
            return
        # print(s_r)

        sell_amount = (
            int(s_r["makerAmount"])
            if "makerAmount" in s_r
            else int(s_r["signedOrder"]["makerAmount"])
        )
        print(f"buy_amount:{buy_amount} sell_amount:{sell_amount}")
        side1_rate = convert_rate_to_binance(
            eth_amount, buy_amount / 10**t_decimals, "ETH", token
        )[2]
        side2_rate = convert_rate_to_binance(
            buy_amount / 10**t_decimals, sell_amount / 10**w_decimals, token, "ETH"
        )[2]
        side1_side = convert_rate_to_binance(
            eth_amount, buy_amount / 10**t_decimals, "ETH", token
        )[1]
        side2_side = convert_rate_to_binance(
            buy_amount / 10**t_decimals, sell_amount / 10**w_decimals, token, "ETH"
        )[1]
        if side1_side.lower() == "ask" and side2_side.lower() == "bid":
            ask, bid = side1_rate, side2_rate
        elif side2_side.lower() == "ask" and side1_side.lower() == "bid":
            ask, bid = side2_rate, side1_rate
        else:
            ask, bid = 0, 0
            print("cannot convert")
            return
        print(
            f"{self.auth_ctx}:{integration}\nask:{ask}\nbid:{bid}\nspread percent is "
            f"{round(100*(ask-bid)/((ask+bid)/2),3)}"
        )

    def get_rate_trigger(
        self, from_time=ts_millis() - 3600 * 1000, to_time=ts_millis()
    ):
        endpoint = self.endpoints["v3_token-rate-trigger"].full_path()
        past_triggers = {}
        while from_time < to_time:
            params = {
                "fromTime": from_time,
                "toTime": min(from_time + 86399999, to_time),
            }
            print(f"getting triggers from:{from_time} to:{to_time}")
            from_time += 86400000
            x = 0
            while x < 3:
                x += 1
                try:
                    resp = self.requestGET(endpoint, params=params)
                    if not (r := resp.get("success")):
                        print("missing triggers")
                        return
                    if (
                        isinstance(r, dict)
                        and "data" in r.keys()
                        and r["data"]
                        and r["success"]
                    ):
                        for id in r["data"]:
                            if id not in past_triggers:
                                past_triggers[id] = r["data"][id]
                            else:
                                past_triggers[id] += r["data"][id]

                    break
                except Exception as e:
                    print(f"exception {e.__repr__(), e} in {endpoint}")
                    if x == 3:
                        return
        return past_triggers

    def get_trade_history_new(
        self, from_time=ts_millis() - 86400 * 1000, to_time=ts_millis()
    ) -> list[dict[str, Any]]:
        endpoint = self.endpoints["v3_tradehistory"].full_path()
        past_trades = []
        while from_time < to_time:
            params = {
                "fromTime": from_time,
                "toTime": min(from_time + 86399999, to_time),
            }
            from_time += 86400000
            x = 0
            while x < 3:
                x += 1
                try:
                    resp = self.requestGET(endpoint, params=params)
                    if not (r := resp.get("success")):
                        print("missing trades")
                        return past_trades
                    if (
                        isinstance(r, dict)
                        and "data" in r.keys()
                        and r["data"]
                        and ("data" in r["data"])
                        and r["data"]["data"]
                    ):
                        for e in r["data"]["data"]:
                            if bool(r["data"]["data"][e]):
                                for pair_id in r["data"]["data"][e]:
                                    for trade in r["data"]["data"][e][pair_id]:
                                        trade["pair_id"] = int(pair_id)
                                        # print(int(e),int(pair_id))
                                        trade["pair"] = self.exchanges[int(e)][
                                            int(pair_id)
                                        ][2]
                                        trade["pair"] = trade["pair"].replace(
                                            f"-{int(e)}", ""
                                        )
                                        trade["exchange_id"] = int(e)
                                        past_trades.append(trade)
                    break
                except Exception as e:
                    print(trade, pair_id, e)
                    print(f"exception {e.__repr__(), e} in trade_history_3")
                    if x == 3:
                        return past_trades
        return past_trades

    def get_open_orders(self) -> dict[str, Any]:
        endpoint = self.endpoints["v3_open-orders"].full_path()
        params = None
        x = 0
        while x < 3:
            x += 1
            try:
                resp = self.requestGET(endpoint, params=params)
                if not (r := resp.get("success")):
                    print("missing open orders")
                    return {"failed": "missing open orders"}
                # print(r)
                if isinstance(r, dict) and "success" in r and r["success"]:
                    return r
                break
            except Exception as e:
                print(f"exception {e.__repr__(), e} in open_orders")
                if x == 3:
                    return {"failed": e.__repr__()}
        return {"failed": "unknown error"}

    def get_price_from_0x_levels(
        self, zerox_levels: dict, token_in: str, token_out: str, amount_in: float
    ) -> float:
        token_in_addr = self.tokens_addr[token_in].lower()
        token_in_decimals = self.tokens_decimals[token_in]
        token_out_addr = self.tokens_addr[token_out].lower()
        price = zerox_levels[f"{token_in_addr}_{token_out_addr}"]
        total_in_amount = 0
        total_out_amount = 0
        for level in price:
            in_amount = level[0] / 10**token_in_decimals
            total_out_amount += (in_amount - total_in_amount) * level[1] / 10**18
            total_in_amount = in_amount
            if total_in_amount > amount_in:
                excess_in_amount = total_in_amount - amount_in
                excess_out_amount = excess_in_amount * level[1] / 10**18
                total_out_amount -= excess_out_amount
                break
        if total_in_amount < amount_in:
            return 0
        return total_out_amount / amount_in if amount_in > 0 else 0

    def _requestGET_retry(
        self, endpoint: str, params: dict, results: list, retries: int = 3
    ):
        """Retry requestGET in case of exception"""
        x = 0
        while x < retries:
            x += 1
            try:
                resp = self.requestGET(endpoint, params=params)
                if not (r := resp.get("success")):
                    print(f"Cannot get: {endpoint}")
                    return
                if isinstance(r, dict) and "data" in r.keys() and r["data"]:
                    results += r["data"]
                break
            except Exception as e:
                print(f"exception {e.__repr__(), e} in {endpoint}")
                if x == retries:
                    return

    def get_activities(
        self,
        from_time=ts_millis() - 86400 * 1000,
        to_time=ts_millis(),
        action="set_rates",
    ):
        """Get activities from the reserve."""
        endpoint = self.endpoints["v3_activities"].full_path()
        list_activities = []
        while from_time < to_time:
            params = {
                "actions": action,
                "fromTime": from_time,
                "toTime": min(from_time + 86399999, to_time),
            }
            from_time += 86400000
            self._requestGET_retry(endpoint, params, list_activities)
        return list_activities

    def get_0x_quote_logs(
        self,
        from_time=ts_millis() - 86400 * 1000,
        to_time=ts_millis(),
        action="quote",
    ) -> list[dict[str, Any]]:
        print(from_time, to_time, type(from_time), type(to_time))
        time_unit_to_split_requests_ms = 3600_000
        endpoint = self.endpoints["0x_activity_logs"].full_path()
        quote_logs = []
        while from_time < to_time:
            params = {
                "type": action,
                "fromTime": from_time,
                "toTime": min(from_time + time_unit_to_split_requests_ms - 1, to_time),
                # "cut":2
            }
            from_time += time_unit_to_split_requests_ms
            self._requestGET_retry(endpoint, params, quote_logs)
        return quote_logs

    def get_quotes(
        self, from_time: int, to_time: int, cut: int = 2, verbose: bool = False
    ) -> list[dict[str, Any]]:
        """Get RFQs for 0x, Paraswap, Hashflow. See also `get_all_quotes` for a more
        convenient way to get quotes."""
        params = {
            "type": "quote",
            "fromTime": from_time,
            "toTime": to_time,
            "cut": cut,
        }
        resp_with_stats = response_stats(self.requestGET)
        resp = resp_with_stats(
            self.endpoints["0x_activity_logs"].full_path(), params=params, timeout=120
        )
        rfqs = []
        stats = (
            {"fromTime": params["fromTime"], "toTime": params["toTime"]}
            if verbose
            else {}
        )
        if "success" in resp.keys():
            reply = resp["success"]
            if verbose:
                stats["success"] = True
                print(resp["stats"] | stats)
            rfqs = sorted(reply["data"], key=lambda d: d["id"])
        else:
            # stats["success"] = False
            msg = f"Request failed for [{from_time}, {to_time}], with: {resp['failed']}"
            raise ValueError(msg)
        return rfqs

    def get_all_quotes(
        self, start_dt: str, end_dt: str, step: timedelta, verbose: bool = False
    ) -> list[dict[str, Any]]:
        """Get quote logs for 0x, paraswap, hashflow RFQs, using the given time range
        and step.
        Args:
            start_dt: start date-time in format: "DD-MM-DD HH:MM:SS"
            end_dt: end date-time in format: "YYYY-MM-DD HH:MM:SS"
            tep: time step in hours or minutes or else
            verbose: print progress
        Example:
            start_dt = "15/2/24 13:00:00.0+00:00"
            end_dt = "15/2/24 15:25:59.999+00:00"
            q_logs =  get_all_quotes(start_dt, end_dt, timedelta(hours=3))
        Returns:
            list of quote logs
        """
        from_time = str_to_dtime(start_dt)
        to_time = str_to_dtime(end_dt)
        almost_step = step - timedelta(seconds=0.001)
        rfqs = []
        _timer_start_run = timer()
        for date in dates_gen(step, from_time, to_time):
            _rfqs = self.get_quotes(dt_ts_milis(date), dt_ts_milis(date + almost_step))
            rfqs += _rfqs
            if verbose:
                print(f"{date}, rfqs number: {len(_rfqs)}")
        if verbose:
            _timer_end_run = timer()
            # _dt_finished = datetime.now()
            print(
                f"Download took: {timedelta(seconds=_timer_end_run - _timer_start_run)}"
            )
            # print(f"Finished at: {_dt_finished}")
        return rfqs

    def blacklist_get(self, from_time: int | None = None) -> dict[str, Any]:
        """Get a blacklist snapshot or records updated since ``from_time``."""
        if from_time is not None and (
            isinstance(from_time, bool)
            or not isinstance(from_time, int)
            or from_time < 0
        ):
            return {"failed": "from_time must be a non-negative integer (milliseconds)"}
        params = {"from_time": from_time} if from_time is not None else None
        return self.requestGET(
            self.endpoints["setting-v4_v4_blacklist-addr"].full_path(),
            params=params,
        )

    @staticmethod
    def _blacklist_records(response: dict[str, Any]) -> list[Any] | None:
        payload = response.get("success")
        if not isinstance(payload, dict) or payload.get("success") is not True:
            return None
        records = payload.get("data")
        return records if isinstance(records, list) else None

    @staticmethod
    def _blacklist_entry_key(entry: Any) -> str:
        if isinstance(entry, str):
            return f"address:{entry.lower()}"
        if isinstance(entry, dict):
            for field in ("address", "a", "addr"):
                if field in entry:
                    return f"address:{str(entry[field]).lower()}"
            if "id" in entry:
                return f"id:{str(entry['id']).lower()}"
        return f"value:{str(entry).lower()}"

    @classmethod
    def _blacklist_addresses(cls, entries: list[Any]) -> list[str]:
        addresses: list[str] = []
        for entry in entries:
            if isinstance(entry, str):
                address = entry
            elif isinstance(entry, dict):
                address = entry.get("address", entry.get("a", ""))
            else:
                address = ""
            if isinstance(address, str) and address:
                addresses.append(address.lower())
        return addresses

    @staticmethod
    def _blacklist_expiry(entry: Any) -> int | None:
        if not isinstance(entry, dict):
            return None
        expiry = entry.get("e", entry.get("expiryAt", entry.get("expiry_at")))
        if isinstance(expiry, bool) or not isinstance(expiry, int):
            return None
        return expiry

    def blacklist_sync(self) -> dict[str, Any]:
        """Initialize or incrementally update the in-memory RFQ blacklist.

        The first call fetches a full snapshot. Later calls request records
        updated since the prior local cursor. Entries with expired ``e`` values
        revoke existing entries; all other entries are active. Callers should
        normally invoke this no more often than once per minute.
        """
        state: dict[str, Any] | None = getattr(self, "_blacklist_state", None)
        cursor = state.get("next_from_time") if state else None
        request_started_at = ts_millis()
        response = self.blacklist_get(from_time=cursor)
        if "failed" in response:
            return response

        records = self._blacklist_records(response)
        if records is None:
            return {"failed": "blacklist response must contain success=true and data"}

        now = ts_millis()
        active: list[Any] = []
        revoked: list[Any] = []
        for record in records:
            expiry = self._blacklist_expiry(record)
            if expiry is None:
                return {"failed": "blacklist record missing valid expiry"}
            if expiry == 0 or expiry > now:
                active.append(record)
            else:
                revoked.append(record)

        if state is None:
            by_key = {self._blacklist_entry_key(entry): entry for entry in active}
        else:
            by_key = {
                self._blacklist_entry_key(entry): entry for entry in state["blacklist"]
            }
            for entry in revoked:
                by_key.pop(self._blacklist_entry_key(entry), None)
            for entry in active:
                by_key[self._blacklist_entry_key(entry)] = entry
        current_entries = list(by_key.values())

        self._blacklist_state = {
            "blacklist": current_entries,
            # Start the next query at this request's start time to avoid gaps
            # for updates that occurred while this response was in flight.
            "next_from_time": request_started_at,
        }
        return {
            "success": {
                "blacklist": current_entries,
                "revoked": revoked,
                "from_time": cursor,
                "next_from_time": request_started_at,
                "record_count": len(records),
                "is_delta": cursor is not None,
            }
        }

    def get_banned_addresses(self) -> list[str]:
        """Get only banned addresses from the merged RFQ blacklist snapshot."""
        response = self.blacklist_sync()
        if "failed" in response:
            lgr.error("Cannot get banned addresses: %s", response["failed"])
            return []
        banned = response["success"]["blacklist"]
        return self._blacklist_addresses(banned)

    def get_verified_addresses(self) -> dict[str, Any]:
        """Get verified addresses and their descriptions."""
        return self.requestGET(
            self.endpoints["setting-v4_v4_verified-addr"].full_path()
        )

    def set_verified_addresses(self, addresses: list[dict[str, str]]) -> dict[str, Any]:
        """Add verified addresses using address/description objects."""
        return self.requestPOST(
            self.endpoints["setting-v4_v4_verified-addr"].full_path(), json=addresses
        )

    def delete_verified_addresses(self, addresses: list[str]) -> dict[str, Any]:
        """Remove verified addresses using a list of address strings."""
        return self.requestDELETE(
            self.endpoints["setting-v4_v4_verified-addr"].full_path(), json=addresses
        )

    def blacklist_set(
        self, list_of_addresses_and_desc: list, list_type="add"
    ) -> dict[str, Any]:
        """
        :param list_of_addresses_and_desc:
            [[address1, desc1, exp1],...,[addressN, descN, expN]]
        :param list_type: "add" adds, "remove" removes
        Expire time is in milliseconds since epoch. 0 means no expiration.
        Example: [["0xabc...", "malicious", 1700000000000],
        """
        if list_type not in ["add", "remove"]:
            return {"failed": "list_type must be 'add' or 'remove'"}
        endpoint = self.endpoints["setting-v4_v4_blacklist-addr"].full_path()
        if list_type == "add":
            payload: list[dict[str, Any]] = []
            for addr, desc, exp in list_of_addresses_and_desc:
                payload.append(
                    {
                        "address": addr,
                        "description": desc,
                        "expire_at": exp if exp else 0,
                    }
                )
            return self.requestPOST(endpoint, json=payload)

        # remove: send array of addresses
        addrs = [
            (item if isinstance(item, str) else item[0])
            for item in list_of_addresses_and_desc
        ]
        return self.requestDELETE(endpoint, json=addrs)

    def whitelist_0x_get(self) -> dict[str, Any]:
        return self.requestGET(self.endpoints["0x_whitelist"].full_path())

    def whitelist_0x_set(
        self, list_of_addresses_and_desc: list, list_type="add"
    ) -> dict[str, Any]:
        """
        :param list_of_addresses_and_desc: [[address1, desc1],...,[addressN, descN]]
        :param list_type: "add" adds, "remove" removes
        :return:
        """
        endpoint = self.endpoints["0x_whitelist"].full_path()
        params: dict[str, list] = {}
        params[list_type] = []
        for add, desc in list_of_addresses_and_desc:
            bl = {"address": add, "description": desc}
            params[list_type].append(bl)
        return self.requestPOST(endpoint, json=params)

    def get_feed_configuration(self) -> dict[str, Any]:
        return self.requestGET(self.endpoints["v3_feed-configurations"].full_path())

    def get_setting_change(self, change_id: int) -> dict[str, Any]:
        """Get specific setting change by ID."""
        endpoint = (
            f"{self.endpoints['setting-v4_v4_setting-change'].full_path()}/{change_id}"
        )
        return self.requestGET(endpoint)

    def get_setting_changes(self, catalog: str = "main") -> dict[str, Any]:
        """Get all setting changes for a specific catalog."""
        params = {"catalog": catalog}
        return self.requestGET(
            self.endpoints["setting-v4_v4_setting-change"].full_path(), params=params
        )

    def create_setting_change(
        self, change_list: list[dict[str, Any]], change_catalog: str = "main"
    ) -> dict[str, Any]:
        """Create a new setting change with the specified change list.

        Args:
            change_list: List of changes to apply
            change_catalog: Catalog name (default: "main")

        Returns:
            dict with success/failed status
        """
        data = {"change_catalog": change_catalog, "change_list": change_list}
        return self.requestPOST(
            self.endpoints["setting-v4_v4_setting-change"].full_path(), json=data
        )

    def get_all_integration(self) -> dict[str, Any]:
        """Get all integration data."""
        return self.requestGET(
            self.endpoints["setting-v4_v4_all-integration"].full_path()
        )

    def get_integration_source_setting(self) -> dict[str, Any]:
        """Get integration source setting list."""
        return self.requestGET(
            self.endpoints["setting-v4_v4_integration-source-setting"].full_path()
        )

    def set_integration_source_setting(
        self, payload: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Create or update integration source setting(s).

        payload example:
        [
          {"integration": "bebop", "source": "dzap", "is_ban": true}
        ]
        """
        return self.requestPOST(
            self.endpoints["setting-v4_v4_integration-source-setting"].full_path(),
            json=payload,
        )

    def delete_integration_source_setting(
        self, payload: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Delete integration source setting(s).

        payload example same as POST
        """
        return self.requestDELETE(
            self.endpoints["setting-v4_v4_integration-source-setting"].full_path(),
            json=payload,
        )

    def get_supported_integrations(self) -> dict[str, Any]:
        """Get list of supported integrations from RFQ service."""
        return self.requestGET(self.endpoints["rfq_supported_integration"].full_path())

    def get_market_calendar_events(
        self,
        period: str | None = None,
        min_severity: str = "high",
        date: str | None = None,
    ) -> dict[str, Any]:
        """Get market calendar events; the market-calendar service requires VPN."""
        if date is not None and period is not None:
            return {"failed": "date cannot be combined with period"}
        params = {"min_severity": min_severity}
        if date is not None:
            params["date"] = date
        else:
            params["period"] = period or "upcoming"
        endpoint = self.endpoints["events"]
        response = self.requestGET_url(
            endpoint.full_url(),
            params=params,
            timeout=self.timeout,
            secured=False,
        )
        if "failed" in response:
            return response
        try:
            return {"success": response["success"].json()}
        except requests.exceptions.JSONDecodeError as exc:
            return {"failed": f"Invalid JSON from market-calendar: {exc}"}

    def get_all_pair_rfq(self) -> dict[str, Any]:
        """Get all pair RFQ data."""
        return self.requestGET(self.endpoints["setting-v4_v4_all-pair-rfq"].full_path())

    def get_trading_pair(self) -> dict[str, Any]:
        """Get trading pair data."""
        return self.requestGET(self.endpoints["setting-v4_v4_trading-pair"].full_path())

    def get_rfq_params_linear(self) -> dict[str, Any]:
        """Config server linear RFQ params per asset; dynamically allocated."""
        return self.requestGET(
            self.endpoints["setting-v4_v4_rfq-params-linear"].full_path()
        )

    @staticmethod
    def _rfq_changelog_chunks(
        from_time: int, to_time: int, max_window_sec: int
    ) -> list[tuple[int, int]]:
        chunks: list[tuple[int, int]] = []
        chunk_from = from_time
        while chunk_from < to_time:
            chunk_to = min(chunk_from + max_window_sec, to_time)
            chunks.append((chunk_from, chunk_to))
            chunk_from = chunk_to
        return chunks

    @staticmethod
    def _time_chunks(
        from_time: int, to_time: int, max_window: int
    ) -> list[tuple[int, int]]:
        chunks: list[tuple[int, int]] = []
        chunk_from = from_time
        while chunk_from < to_time:
            chunk_to = min(chunk_from + max_window, to_time)
            chunks.append((chunk_from, chunk_to))
            chunk_from = chunk_to
        return chunks

    @staticmethod
    def _extract_rfq_changelog_rows(payload: Any) -> list[dict[str, Any]]:
        raw_rows: list[Any]
        if isinstance(payload, list):
            raw_rows = payload
        elif isinstance(payload, dict):
            if isinstance(payload.get("data"), list):
                raw_rows = payload["data"]
            else:
                raw_rows = [payload]
        else:
            return []

        rows: list[dict[str, Any]] = []
        for row in raw_rows:
            if isinstance(row, dict):
                rows.append(row)
            else:
                rows.append({"value": row})
        return rows

    @staticmethod
    def _flatten_row_for_csv(row: dict[str, Any], prefix: str = "") -> dict[str, Any]:
        flattened: dict[str, Any] = {}
        for key, value in row.items():
            col = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, dict):
                flattened.update(ReserveClient._flatten_row_for_csv(value, col))
            elif isinstance(value, list):
                flattened[col] = json.dumps(
                    value, ensure_ascii=False, separators=(",", ":")
                )
            else:
                flattened[col] = value
        return flattened

    def _write_rows_to_csv_incremental(
        self,
        output_path: str,
        rows: list[dict[str, Any]],
        csv_state: dict[str, Any],
    ) -> None:
        if not rows:
            return

        incoming_columns: list[str] = []
        for row in rows:
            for column in row:
                if column not in incoming_columns:
                    incoming_columns.append(column)

        existing_columns: list[str] = csv_state["columns"]
        if not existing_columns:
            csv_state["columns"] = incoming_columns[:]
            with open(output_path, "w", newline="") as outfile:
                writer = csv.DictWriter(outfile, fieldnames=csv_state["columns"])
                writer.writeheader()
                for row in rows:
                    writer.writerow(
                        {column: row.get(column, "") for column in csv_state["columns"]}
                    )
            return

        new_columns = [col for col in incoming_columns if col not in existing_columns]
        if not new_columns:
            with open(output_path, "a", newline="") as outfile:
                writer = csv.DictWriter(outfile, fieldnames=existing_columns)
                for row in rows:
                    writer.writerow(
                        {column: row.get(column, "") for column in existing_columns}
                    )
            return

        existing_rows: list[dict[str, Any]] = []
        if os.path.getsize(output_path) > 0:
            with open(output_path, "r", newline="") as infile:
                reader = csv.DictReader(infile)
                existing_rows = list(reader)

        updated_columns = existing_columns + new_columns
        csv_state["columns"] = updated_columns
        with open(output_path, "w", newline="") as outfile:
            writer = csv.DictWriter(outfile, fieldnames=updated_columns)
            writer.writeheader()
            for row in existing_rows:
                writer.writerow(
                    {column: row.get(column, "") for column in updated_columns}
                )
            for row in rows:
                writer.writerow(
                    {column: row.get(column, "") for column in updated_columns}
                )

    def _run_chunked_trade_log_fetch(
        self,
        *,
        method_name: str,
        log_prefix: str,
        endpoint_key: str,
        from_time: int,
        to_time: int,
        output_path: str | None,
        include_data: bool,
        default_output_prefix: str,
        from_param: str,
        to_param: str,
        max_window_ms: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        if (
            isinstance(from_time, bool)
            or isinstance(to_time, bool)
            or not isinstance(from_time, int)
            or not isinstance(to_time, int)
        ):
            return {"failed": "from_time and to_time must be integers (milliseconds)"}
        if 0 <= from_time < 10**11 and 0 < to_time < 10**11:
            return {
                "failed": (
                    "from_time and to_time appear to be Unix timestamps in seconds; "
                    f"{method_name} expects milliseconds"
                )
            }
        if from_time >= to_time:
            return {"failed": "from_time must be < to_time (milliseconds)"}
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0
        ):
            return {"failed": "limit must be a positive integer or None"}
        if not isinstance(include_data, bool):
            return {"failed": "include_data must be a boolean"}
        if output_path is not None and not isinstance(output_path, str):
            return {"failed": "output_path must be a string or None"}

        day_ms = 24 * 60 * 60 * 1000
        max_window_ms = max_window_ms if max_window_ms is not None else 7 * day_ms
        use_file_output = output_path is not None or (to_time - from_time) > day_ms
        output_file: str | None = None
        if use_file_output:
            output_file = os.path.abspath(
                output_path or f"{default_output_prefix}_{from_time}_{to_time}.csv"
            )
            if os.path.exists(output_file):
                return {
                    "failed": (
                        "output file already exists; choose another output_path or "
                        f"remove existing file: {output_file}"
                    )
                }
            try:
                with open(output_file, "x"):
                    pass
            except OSError as ex:
                return {"failed": f"cannot create output file {output_file}: {ex}"}

        chunks = self._time_chunks(from_time, to_time, max_window_ms)
        ep = self.endpoints[endpoint_key]
        total_chunks = len(chunks)
        completed_chunks = 0
        total_rows = 0
        retries_used = 0
        csv_state: dict[str, Any] = {"columns": []}
        all_rows: list[dict[str, Any]] = []
        start_ts = timer()

        print(
            f"[{log_prefix}] start from={from_time} to={to_time} "
            f"chunks={total_chunks} file_mode={use_file_output}"
            + (f" output={output_file}" if output_file else "")
            + (f" limit={limit}" if limit is not None else "")
        )
        for idx, (chunk_from, chunk_to) in enumerate(chunks, start=1):
            print(
                f"[{log_prefix}] chunk {idx}/{total_chunks} "
                f"from={chunk_from} to={chunk_to}"
            )
            params: dict[str, Any] = {from_param: chunk_from, to_param: chunk_to}
            if limit is not None:
                params["limit"] = limit
            chunk_resp: dict[str, Any] | None = None
            fail_reason = "unknown error"

            for attempt in range(3):
                if attempt > 0:
                    retries_used += 1
                chunk_resp = self.requestGET_url(
                    ep.full_url(),
                    params=params,
                    timeout=120,
                    secured=ep.secured,
                )
                if "success" in chunk_resp:
                    break
                fail_reason = str(chunk_resp.get("failed", "unknown error"))
                if attempt < 2:
                    backoff = 2**attempt
                    print(
                        f"[{log_prefix}] chunk {idx}/{total_chunks} failed "
                        f"(attempt {attempt + 1}/3): {fail_reason}; retry in {backoff}s"
                    )
                    sleep(backoff)

            if not chunk_resp or "success" not in chunk_resp:
                elapsed_sec = round(timer() - start_ts, 3)
                print(
                    f"[{log_prefix}] failed chunk {idx}/{total_chunks} "
                    f"from={chunk_from} to={chunk_to}: {fail_reason}"
                )
                return {
                    "failed": fail_reason,
                    "meta": {
                        "output_path": output_file,
                        "total_chunks": total_chunks,
                        "completed_chunks": completed_chunks,
                        "failed_chunk_from": chunk_from,
                        "failed_chunk_to": chunk_to,
                        "total_rows_saved": total_rows,
                        "retries_used": retries_used,
                        "elapsed_sec": elapsed_sec,
                    },
                }

            try:
                payload = chunk_resp["success"].json()
            except Exception as ex:
                elapsed_sec = round(timer() - start_ts, 3)
                return {
                    "failed": f"cannot decode trade logs response json: {ex}",
                    "meta": {
                        "output_path": output_file,
                        "total_chunks": total_chunks,
                        "completed_chunks": completed_chunks,
                        "failed_chunk_from": chunk_from,
                        "failed_chunk_to": chunk_to,
                        "total_rows_saved": total_rows,
                        "retries_used": retries_used,
                        "elapsed_sec": elapsed_sec,
                    },
                }

            rows = self._extract_rfq_changelog_rows(payload)
            fetch_ts = int(time())
            if use_file_output and output_file:
                rows_for_csv = [
                    self._flatten_row_for_csv(
                        {
                            **row,
                            "chunk_from": chunk_from,
                            "chunk_to": chunk_to,
                            "fetch_ts": fetch_ts,
                        }
                    )
                    for row in rows
                ]
                try:
                    self._write_rows_to_csv_incremental(
                        output_file, rows_for_csv, csv_state
                    )
                except OSError as ex:
                    elapsed_sec = round(timer() - start_ts, 3)
                    return {
                        "failed": f"cannot write output file {output_file}: {ex}",
                        "meta": {
                            "output_path": output_file,
                            "total_chunks": total_chunks,
                            "completed_chunks": completed_chunks,
                            "failed_chunk_from": chunk_from,
                            "failed_chunk_to": chunk_to,
                            "total_rows_saved": total_rows,
                            "retries_used": retries_used,
                            "elapsed_sec": elapsed_sec,
                        },
                    }

            completed_chunks += 1
            total_rows += len(rows)
            if include_data or not use_file_output:
                all_rows += rows

            print(
                f"[{log_prefix}] chunk {idx}/{total_chunks} success rows={len(rows)} "
                f"total_rows={total_rows}"
            )
            if idx < total_chunks:
                print(f"[{log_prefix}] waiting 0.5s before next chunk")
                sleep(0.5)

        elapsed_sec = round(timer() - start_ts, 3)
        if not use_file_output:
            print(
                f"[{log_prefix}] completed chunks={completed_chunks}/{total_chunks} "
                f"rows={total_rows} returned_in_memory=True"
            )
            return {"success": all_rows}

        success_payload: dict[str, Any] = {
            "from_time": from_time,
            "to_time": to_time,
            "output_path": output_file,
            "total_chunks": total_chunks,
            "completed_chunks": completed_chunks,
            "total_rows": total_rows,
            "retries_used": retries_used,
            "elapsed_sec": elapsed_sec,
        }
        if include_data:
            success_payload["data"] = all_rows
        print(
            f"[{log_prefix}] completed chunks={completed_chunks}/{total_chunks} "
            f"rows={total_rows} output={output_file}"
        )
        return {"success": success_payload}

    def get_rfq_params_linear_changelogs(
        self,
        from_time: int,
        to_time: int,
        output_path: str | None = None,
        include_data: bool = False,
    ) -> dict[str, Any]:
        """Get linear RFQ params changelogs for a time range (seconds).

        Max allowed duration is 168h (7 days) per request, method auto-splits bigger
        ranges and saves each successful chunk incrementally to CSV.
        """
        if (
            isinstance(from_time, bool)
            or isinstance(to_time, bool)
            or not isinstance(from_time, int)
            or not isinstance(to_time, int)
        ):
            return {"failed": "from_time and to_time must be integers (seconds)"}
        if from_time >= to_time:
            return {"failed": "from_time must be < to_time (seconds)"}

        if not isinstance(include_data, bool):
            return {"failed": "include_data must be a boolean"}
        if output_path is not None and not isinstance(output_path, str):
            return {"failed": "output_path must be a string or None"}

        output_file = output_path or f"rfq_changes_{from_time}_{to_time}.csv"
        output_file = os.path.abspath(output_file)
        if os.path.exists(output_file):
            return {
                "failed": (
                    "output file already exists; choose another output_path or remove "
                    f"existing file: {output_file}"
                )
            }
        try:
            with open(output_file, "x"):
                pass
        except OSError as ex:
            return {"failed": f"cannot create output file {output_file}: {ex}"}

        max_window_sec = 168 * 3600
        chunks = self._rfq_changelog_chunks(from_time, to_time, max_window_sec)
        endpoint = self.endpoints[
            "setting-v4_v4_rfq-params-linear-changelogs"
        ].full_path()
        total_chunks = len(chunks)
        completed_chunks = 0
        total_rows = 0
        retries_used = 0
        csv_state: dict[str, Any] = {"columns": []}
        all_rows: list[dict[str, Any]] = []
        start_ts = timer()

        print(
            f"[rfq-changelogs] start from={from_time} to={to_time} "
            f"chunks={total_chunks} output={output_file}"
        )
        for idx, (chunk_from, chunk_to) in enumerate(chunks, start=1):
            print(
                f"[rfq-changelogs] chunk {idx}/{total_chunks} "
                f"from={chunk_from} to={chunk_to}"
            )
            params = {"from": chunk_from, "to": chunk_to}
            chunk_resp: dict[str, Any] | None = None
            fail_reason = "unknown error"

            for attempt in range(3):
                if attempt > 0:
                    retries_used += 1
                chunk_resp = self.requestGET(endpoint, params=params)
                if "success" in chunk_resp:
                    break
                fail_reason = str(chunk_resp.get("failed", "unknown error"))
                if attempt < 2:
                    backoff = 2**attempt
                    print(
                        f"[rfq-changelogs] chunk {idx}/{total_chunks} failed "
                        f"(attempt {attempt + 1}/3): {fail_reason}; retry in {backoff}s"
                    )
                    sleep(backoff)

            if not chunk_resp or "success" not in chunk_resp:
                elapsed_sec = round(timer() - start_ts, 3)
                print(
                    f"[rfq-changelogs] failed chunk {idx}/{total_chunks} "
                    f"from={chunk_from} to={chunk_to}: {fail_reason}"
                )
                return {
                    "failed": fail_reason,
                    "meta": {
                        "output_path": output_file,
                        "total_chunks": total_chunks,
                        "completed_chunks": completed_chunks,
                        "failed_chunk_from": chunk_from,
                        "failed_chunk_to": chunk_to,
                        "total_rows_saved": total_rows,
                        "retries_used": retries_used,
                        "elapsed_sec": elapsed_sec,
                    },
                }

            rows = self._extract_rfq_changelog_rows(chunk_resp["success"])
            fetch_ts = int(time())
            rows_for_csv = [
                self._flatten_row_for_csv(
                    {
                        **row,
                        "chunk_from": chunk_from,
                        "chunk_to": chunk_to,
                        "fetch_ts": fetch_ts,
                    }
                )
                for row in rows
            ]
            try:
                self._write_rows_to_csv_incremental(
                    output_file, rows_for_csv, csv_state
                )
            except OSError as ex:
                elapsed_sec = round(timer() - start_ts, 3)
                return {
                    "failed": f"cannot write output file {output_file}: {ex}",
                    "meta": {
                        "output_path": output_file,
                        "total_chunks": total_chunks,
                        "completed_chunks": completed_chunks,
                        "failed_chunk_from": chunk_from,
                        "failed_chunk_to": chunk_to,
                        "total_rows_saved": total_rows,
                        "retries_used": retries_used,
                        "elapsed_sec": elapsed_sec,
                    },
                }

            completed_chunks += 1
            total_rows += len(rows)
            if include_data:
                all_rows += rows

            print(
                f"[rfq-changelogs] chunk {idx}/{total_chunks} success rows={len(rows)} "
                f"total_rows={total_rows}"
            )
            if idx < total_chunks:
                print("[rfq-changelogs] waiting 0.5s before next chunk")
                sleep(0.5)

        elapsed_sec = round(timer() - start_ts, 3)
        success_payload: dict[str, Any] = {
            "from_time": from_time,
            "to_time": to_time,
            "output_path": output_file,
            "total_chunks": total_chunks,
            "completed_chunks": completed_chunks,
            "total_rows": total_rows,
            "retries_used": retries_used,
            "elapsed_sec": elapsed_sec,
        }
        if include_data:
            success_payload["data"] = all_rows
        print(
            f"[rfq-changelogs] completed chunks={completed_chunks}/{total_chunks} "
            f"rows={total_rows} output={output_file}"
        )
        return {"success": success_payload}

    def get_rates(
        self, from_time=ts_millis() - 86400 * 1000, to_time=ts_millis()
    ) -> dict[str, Any]:
        activities = self.get_activities(from_time, to_time, "set_rates")
        # print(activities)
        result: dict[str, Any] = {}
        for actitvity in activities:
            # print(actitvity)
            params = actitvity["params"]
            if actitvity["action"] == "set_rates":
                is_mining_ok = (
                    1 if actitvity["mining_status"].lower() != "failed" else 0
                )
                rates = zip(
                    params["assets"],
                    params["buys"],
                    params["sells"],
                    params["afpMid"],
                    params["triggers"],
                )
                timestamp = int(actitvity["timestamp"])
                for token, buy, sell, afpMid, trigger in rates:
                    if token not in result:
                        result[token] = []
                    result[token].append(
                        {
                            "buy": 1 / (buy / 10**18) if buy != 0 else 0,
                            "sell": sell / 10**18,
                            "afpmid": afpMid / 10**18,
                            "timestamp": timestamp,
                            "trigger": 1 if trigger else 0,
                            "mining_ok": 1 if is_mining_ok else 0,
                        }
                    )
        return result

    def get_past_prices(
        self, symbols: list[str], from_ts: int, to_ts: int, interval: int | None = None
    ) -> dict[str, Any]:
        """Get historic prices for a symbol or multiple symbols. Prices are in USDT."""
        params = {"symbols": ",".join(symbols), "from": from_ts, "to": to_ts}
        if interval:
            params["interval"] = interval
        return self.requestGET(
            self.endpoints["price-volatility_price"].full_path(),
            params=params,
        )

    def get_volatility(self, pairs: list[str]) -> dict[str, Any]:
        """Get volatility for the given pairs. Returns fixed params volatility. For
        custom params use `get_custom_volatility`."""
        params = {"pairs": ",".join(pairs)}
        return self.requestGET(
            self.endpoints["price-volatility-v4_v4_price-volatility"].full_path(),
            params=params,
        )

    def get_ewma_volatility(
        self, pairs: list[str], volatility_period_second: int
    ) -> dict[str, Any]:
        """Get EWMA volatility for pairs using HL period in seconds.
        Endpoint currently available only in STAGING backend."""
        if not isinstance(pairs, list) or len(pairs) == 0:
            return {"failed": "pairs must be a non-empty list[str]"}
        if any(not isinstance(pair, str) or not pair.strip() for pair in pairs):
            return {"failed": "pairs must contain non-empty strings"}
        if (
            isinstance(volatility_period_second, bool)
            or not isinstance(volatility_period_second, int)
            or volatility_period_second <= 0
        ):
            return {"failed": "volatility_period_second must be a positive integer"}
        params = {
            "pairs": ",".join(pairs),
            "volatility_period_second": volatility_period_second,
        }
        return self.requestGET(
            self.endpoints["price-volatility-v4_v4_ewma-volatility"].full_path(),
            params=params,
        )

    def get_symbol_tiers(self) -> dict[str, Any]:
        """Get current tradable pair liquidity tier classification (A/B/C)."""
        return self.requestGET(
            self.endpoints["price-volatility-v4_v4_symbol-tiers"].full_path()
        )

    def get_near_prop_amm_config(self) -> dict[str, Any]:
        """Get propAMM config settings for the Near protocol."""
        return self.requestGET(self.endpoints["near-prop-amm_api_config"].full_path())

    def get_near_prop_amm_pnl(self, from_time: int, to_time: int) -> dict[str, Any]:
        """Get Near propAMM PnL per pair for the given time range.

        Args:
            from_time: start timestamp in milliseconds.
            to_time: end timestamp in milliseconds.
        Returns:
            {'success': dict} keyed by pair (e.g. "BTC-USDT") plus "_total", each
            with "Volume", "MarkoutPNL", "PositionPNL", or {'failed': reason}.
        """
        params = {"from": from_time, "to": to_time}
        return self.requestGET(
            self.endpoints["near-prop-amm_api_pnl"].full_path(), params=params
        )

    def get_near_prop_amm_balances(self) -> dict[str, Any]:
        """Get Near propAMM pool balances (pool name -> balance)."""
        return self.requestGET(self.endpoints["near-prop-amm_api_balances"].full_path())

    def get_near_prop_amm_fair_price(self) -> dict[str, Any]:
        """Get Near propAMM fair prices per pool (afp_ask/afp_bid)."""
        return self.requestGET(
            self.endpoints["near-prop-amm_api_fair-price"].full_path()
        )

    def get_near_prop_amm_public_price(self) -> dict[str, Any]:
        """Get Near propAMM public prices per pool (afp_ask/afp_bid)."""
        return self.requestGET(
            self.endpoints["near-prop-amm_api_public-price"].full_path()
        )

    def get_near_prop_amm_market_price(self) -> dict[str, Any]:
        """Get Near propAMM market prices per pool (afp_ask/afp_bid)."""
        return self.requestGET(
            self.endpoints["near-prop-amm_api_market-price"].full_path()
        )

    def get_near_prop_amm_trades(self, from_time: int, to_time: int) -> dict[str, Any]:
        """Get Near propAMM recent trades for the given time range.

        Args:
            from_time: start timestamp in milliseconds.
            to_time: end timestamp in milliseconds.
        Returns:
            {'success': list[dict]} of trade records, or {'failed': reason}.
        """
        params = {"from": from_time, "to": to_time}
        return self.requestGET(
            self.endpoints["near-prop-amm_api_trades"].full_path(), params=params
        )

    def near_prop_amm_calc_y(
        self, x: float, xv: list[float], yv: list[float]
    ) -> dict[str, Any]:
        """Test helper: interpolate slippage on the propAMM curve.

        Args:
            x: query x value.
            xv: x-axis breakpoints of the curve.
            yv: y-axis values matching ``xv``.
        Returns:
            {'success': dict} with "slippage_bps" (and echoed inputs), or
            {'failed': reason}.
        """
        params = {
            "x": x,
            "xv": ",".join(str(v) for v in xv),
            "yv": ",".join(str(v) for v in yv),
        }
        return self.requestGET(
            self.endpoints["near-prop-amm_api_calc-y"].full_path(), params=params
        )

    def near_prop_amm_calc_integral(
        self, a: float, b: float, target: float, start: float, end: float
    ) -> dict[str, Any]:
        """Test helper: compute the propAMM integral for the given bounds.

        Returns:
            {'success': dict} with "integral" (and echoed inputs), or
            {'failed': reason}.
        """
        params = {"a": a, "b": b, "target": target, "start": start, "end": end}
        return self.requestGET(
            self.endpoints["near-prop-amm_api_calc-integral"].full_path(),
            params=params,
        )

    def near_prop_amm_market_price_test(
        self, token_in: str, token_out: str, amount_in: int, deadline: int
    ) -> dict[str, Any]:
        """Test helper: fetch a forward-quote market price for a swap.

        Args:
            token_in: input token NEP-141 asset id.
            token_out: output token NEP-141 asset id.
            amount_in: input amount in raw token units.
            deadline: quote deadline timestamp in milliseconds.
        Returns:
            {'success': dict} with the forward quote, or {'failed': reason}.
        """
        params = {
            "token_in": token_in,
            "token_out": token_out,
            "amount_in": amount_in,
            "deadline": deadline,
        }
        return self.requestGET(
            self.endpoints["near-prop-amm_api_market-price-test"].full_path(),
            params=params,
        )

    def get_legacy_volatility(
        self,
        pairs: list[str],
        sample_number: int,
        horizon_multi: float,
        sample_interval_sec: int,
        period_sec: int,
        weight: float,
        ddof: int = 0,
    ) -> dict[str, Any]:
        """Get legacy volatility for the given pairs.

        This uses the legacy price-volatility endpoint that applies an exponential
        weighting with a configurable horizon multiplier.
        Args:
            pairs: list of pairs, eg. ["ETH-USDT", "BTC-USDT"]
            sample_number: number of samples in the window
            horizon_multi: multiplier for the target horizon (legacy behaviour)
            sample_interval_sec: interval between samples (seconds)
            period_sec: target period (seconds) used for volatility calculation
            weight: lambda parameter for exponential weighting
            ddof: degrees of freedom for std calculation, defaults to 0
        """
        params = {
            "pairs": ",".join(pairs),
            "sample_number": sample_number,
            "horizon_multi": horizon_multi,
            "sample_interval_sec": sample_interval_sec,
            "period_sec": period_sec,
            "weight": weight,
            "ddof": ddof,
        }
        return self.requestGET(
            self.endpoints["price-volatility-v4_v4_legacy-volatility"].full_path(),
            params=params,
        )

    def get_custom_volatility(
        self,
        pairs: list[str],
        samples_size: int,
        sample_interval: int,
        target_period: int,
        weight: float,
        ddof: int = 0,
        target_adjust: float = 1.0,
    ) -> dict[str, Any]:
        """Get custom (weighted) volatility for the given pairs.
        Args:
            pairs: list of pairs, eg. ["ETH-USDT", "BTC-USDT"]
            samples_size:  This parameter specifies the number of samples for each
                sampling interval.
            sample_interval: Raw price data are sampled per 1 sec. This is the window
                size (in seconds) for the sampling.
            target_period: This is the period for which the volatility is calculated.
            weight: Lambda parameter for exponential weighting.
            ddof: Degrees of freedom for the standard deviation calculation.
                Default is 1.
            target_adjust: Adjust the target period to reduce the volatility value.
        Example:
            get_custom_volatility(["ETH-USDT", "BTC-USDT"], 21, 15, 45, 0.95), will
            return the 45 sec volatility for the given pairs, sampled every 15 sec, for
            21 samples, with a weight of 0.95. So, it is 45sec volatility for the last
            300 sec (5 min).
        Response example:
            {
                "success": true,
                "data": [
                    {
                    "pair": "ETH-USDT",
                    "extrapolate_value": 0.05704396204193875,
                    "timestamp": 1700117743375,
                    "mean": 14.897714285714285
                    },
                    {
                    "pair": "BTC-USDT",
                    "extrapolate_value": 0.00028899507502396095,
                    "timestamp": 1700117743375,
                    "mean": 0.22533668113798677
                    }
                ]
            }
        """
        params = {
            "pairs": ",".join(pairs),
            "sample_number": samples_size,
            "sample_interval_sec": sample_interval,
            "period_sec": target_period,
            "weight": weight,
            "ddof": ddof,
            "target_adjust": target_adjust,
        }
        return self.requestGET(
            self.endpoints["price-volatility-v4_v4_custom-volatility"].full_path(),
            params=params,
        )

    def multi_integration_volatility(
        self, pairs: list[str], all_tokens: dict[Any, Any] | None = None
    ) -> dict[str, Any]:
        """Get volatility for the given pairs for multiple integrations.
        Returns fixed params volatility.
        Args:
            pairs: list of pairs, eg. ["ETH-USDT", "BTC-USDT"]
        """
        # pairs must be in the format 1-7, where 1 is the base and 7 is the quote
        _pairs = []
        tokens = all_tokens if all_tokens else self.tokens
        for pair in pairs:
            base, quote = pair.split("-")
            # get asset number
            base = tokens[base]
            quote = tokens[quote]
            _pairs.append(f"{base}-{quote}")
        params = {"pairs": ",".join(_pairs)}
        lgr.debug(f"ReserveClient - multi_integration_volatility: pairs {params}")
        ep = "price-volatility-v4_price-volatility_multiple-integration"
        return self.requestGET(
            self.endpoints[ep].full_path(),
            params=params,
        )

    def m_t_m(self, base: str, quote: str, timestamp_sec: int | None = None) -> float:
        if base == "WETH":
            base = "ETH"
        if quote == "WETH":
            quote = "ETH"
        params: dict[str, Any] = dict(base=base, quote=quote)
        if timestamp_sec is None:
            url = self.endpoints["mark-to-market_rate"].full_url()
        else:
            params["time"] = timestamp_sec
            url = self.endpoints["mark-to-market_historical/rate"].full_url()
        resp_with_stats = response_stats(self.requestGET_url)
        resp = resp_with_stats(url, params, timeout=120)
        reply = Response()
        mtm = 0.0
        if "success" in resp.keys():
            reply = resp["success"]
            stats = {"base": params["base"], "quote": params["quote"], "success": True}
            print(resp["stats"] | stats)
            try:
                mtm = reply.json()["data"]["rate"]
            except KeyError:
                print(f"No rate for [{base}, {quote}], data: {reply.json()}")
        else:
            print(
                f"Request failed for [{base}, {quote}], with: {resp['failed']}, "
                f"stats: {resp['stats']}"
            )
        return mtm

    def reserve_pnl_report(self, start_ts: int, end_ts: int) -> dict[str, Any]:
        """Get PnL report for the given time range
        Args:
            start_ts: start timestamp in seconds
            end_ts: end timestamp in seconds
        Returns:
            dict: success or failed, if success, the value in the the response object.
            The successful response object contains the pnl report in text format."""
        params = {"from": start_ts, "to": end_ts}
        ep = self.endpoints["mmalert_reserve_pnl"]
        return self.requestGET_url(
            ep.full_url(),
            params=params,
            timeout=10,
            secured=ep.secured,
        )

    def fusion_promotees(self, chain_id: int | None = None) -> list[dict[str, Any]]:
        """Get the list of fusion promotees. By default, it returns the list of all
        fusion promotees. If `chain_id` is provided, it returns the list of fusion
        promotees for the given chain."""
        params = {"chain_id": chain_id} if chain_id else {}
        ep = self.endpoints["tradelogs-v2-promotees_promotees"]
        resp = self.requestGET_url(
            ep.full_url(),
            params=params,
            timeout=10,
            secured=ep.secured,
        )
        reply = Response()
        if "success" in resp.keys():
            reply = resp["success"]
            try:
                return reply.json()["data"]
            except KeyError:
                lgr.error(f"Cannot get fusion promotees, data: {reply.text}")
        else:
            lgr.error(f"Request failed, with: {resp['failed']}")
        return []

    def get_ki4_trades(
        self,
        from_block: int,
        to_block: int,
        limit: int = 100,
        cursor: str | None = None,
        *,
        tx_hash: str | None = None,
        level: str | None = None,
        venue: str | None = None,
        maker: str | None = None,
        taker: str | None = None,
        execution_taker: str | None = None,
        asset: str | None = None,
    ) -> dict[str, Any]:
        """Get one page of published KI4 Ethereum trades and 1s/5s markouts.

        Block bounds are inclusive (at most 50,000 blocks). Pass next_cursor
        from the response data to read the next page at the same revision.
        """
        if any(
            isinstance(v, bool) or not isinstance(v, int)
            for v in (from_block, to_block, limit)
        ):
            return {"failed": "block bounds and limit must be integers"}
        if from_block < 0 or to_block < from_block or to_block - from_block + 1 > 50000:
            return {"failed": "block range must contain 1 to 50000 blocks"}
        if not 1 <= limit <= 1000:
            return {"failed": "limit must be between 1 and 1000"}
        params: dict[str, Any] = {
            "from_block": from_block,
            "to_block": to_block,
            "limit": limit,
        }
        filters = {
            "cursor": cursor,
            "tx_hash": tx_hash,
            "level": level,
            "venue": venue,
            "maker": maker,
            "taker": taker,
            "execution_taker": execution_taker,
            "asset": asset,
        }
        params.update(
            {key: value for key, value in filters.items() if value is not None}
        )
        ep = self.endpoints["ki4_trades"]
        response = self.requestGET_url(
            ep.full_url(), params=params, timeout=self.timeout, secured=ep.secured
        )
        if "failed" in response:
            return response
        try:
            payload = response["success"].json()
        except requests.exceptions.JSONDecodeError as exc:
            return {"failed": f"Invalid KI4 JSON: {exc}"}
        if not isinstance(payload, dict) or payload.get("success") is not True:
            return {
                "failed": (
                    str(payload.get("error", "Invalid KI4 response"))
                    if isinstance(payload, dict)
                    else "Invalid KI4 response"
                )
            }
        return (
            {"success": payload["data"]}
            if "data" in payload
            else {"failed": "KI4 response missing data"}
        )

    def get_ki4_address_markouts(
        self,
        from_block: int,
        to_block: int,
        limit: int = 200,
        cursor: str | None = None,
        *,
        address: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        """Get one revision-pinned page of KI4 per-address trade balance changes."""
        if any(
            isinstance(value, bool) or not isinstance(value, int)
            for value in (from_block, to_block, limit)
        ):
            return {"failed": "block bounds and limit must be integers"}
        if from_block < 0 or to_block < from_block or to_block - from_block + 1 > 5000:
            return {"failed": "block range must contain 1 to 5000 blocks"}
        if not 1 <= limit <= 5000:
            return {"failed": "limit must be between 1 and 5000"}
        params: dict[str, Any] = {
            "from_block": from_block,
            "to_block": to_block,
            "limit": limit,
        }
        if cursor is not None:
            params["cursor"] = cursor
        if address is not None:
            params["address"] = address
        if status is not None:
            params["status"] = status
        endpoint = self.endpoints["ki4_address-markouts"]
        response = self.requestGET_url(
            endpoint.full_url(),
            params=params,
            timeout=self.timeout,
            secured=endpoint.secured,
        )
        if "failed" in response:
            return response
        try:
            payload = response["success"].json()
        except requests.exceptions.JSONDecodeError as exc:
            return {"failed": f"Invalid KI4 address-markouts JSON: {exc}"}
        if not isinstance(payload, dict) or payload.get("success") is not True:
            reason = (
                str(payload.get("error", "Invalid KI4 response"))
                if isinstance(payload, dict)
                else "Invalid KI4 response"
            )
            return {"failed": reason}
        if "data" not in payload:
            return {"failed": "KI4 address-markouts response missing data"}
        return {"success": payload["data"]}

    def get_general_tradelogs(
        self,
        from_time: int,
        to_time: int,
        output_path: str | None = None,
        include_data: bool = False,
    ) -> dict[str, Any]:
        """Get tradelogs v2 for the given time range in milliseconds.

        Dataset includes all recorded trades from Kipseli, KyberNetwork, and
        competition. Requests are auto-split into 1-day windows for backend
        compatibility. Windows larger than 1 day default to CSV-backed output to
        avoid large in-memory payloads. Second-based Unix timestamps are rejected;
        use milliseconds.
        """
        return self._run_chunked_trade_log_fetch(
            method_name="get_general_tradelogs",
            log_prefix="trade-logs",
            endpoint_key="tradelogs-v2-tradelogs_tradelogs",
            from_time=from_time,
            to_time=to_time,
            output_path=output_path,
            include_data=include_data,
            default_output_prefix="raw_trades",
            from_param="from_time",
            to_param="to_time",
            max_window_ms=24 * 60 * 60 * 1000,
        )

    def get_kipseli_tradelogs(
        self,
        from_time: int,
        to_time: int,
        limit: int = 10000,
        output_path: str | None = None,
        include_data: bool = False,
    ) -> dict[str, Any]:
        """Get xmonitor onchain trades for the given time range in milliseconds.

        Dataset includes only Kipseli/KyberNetwork onchain trades. The endpoint is
        not treated as having a hard 7-day server limit, but this client still
        auto-splits large requests into windows up to 7 days each to go easier on
        the backing DB. Windows larger than 1 day default to CSV-backed output to
        avoid large in-memory payloads. Second-based Unix timestamps are rejected;
        use milliseconds. Results are ordered ASC and include the full xmonitor
        trade fields. limit defaults to 10000 and is passed through per request
        chunk.
        """
        return self._run_chunked_trade_log_fetch(
            method_name="get_kipseli_tradelogs",
            log_prefix="onchain-trade-logs",
            endpoint_key="xmonitor_v2/data_onchaintrades",
            from_time=from_time,
            to_time=to_time,
            output_path=output_path,
            include_data=include_data,
            default_output_prefix="onchain_trades",
            from_param="from",
            to_param="to",
            limit=limit,
        )

    def show_change(self, change_id: int) -> None:
        """
        Retrieve the change details and process them using the appropriate handler.
        Prints analysis of changes by type.
        """
        from collections import defaultdict

        change_resp = self.get_setting_change(change_id)
        if "success" not in change_resp:
            print(
                f"Failed to get change {change_id}: "
                f"{change_resp.get('failed', 'Unknown error')}"
            )
            return

        change_list = change_resp["success"]
        updates_by_asset = defaultdict(dict)

        for change in change_list.get("data", {}).get("change_list", []):
            change_type = change["type"]
            change_data = change["data"]
            data_id = change_data["id"]
            updates_by_asset[change_type][data_id] = change["data"]

        for change_type, change_data in updates_by_asset.items():
            self._analyze_change(change_type, change_data)

    def _analyze_change(self, change_type: str, change_data: dict[str, Any]) -> None:
        """Analyze changes by type and print differences."""
        # Map change types to their corresponding getter methods
        analyze_change_type_func = {
            ChangeList.UPDATE_ASSET_GROUP_V4: (self.get_asset_group, None),
            ChangeList.UPDATE_ASSET_GROUP_SETTING_V4: (
                self.get_asset_group_setting,
                self._get_asset_group_setting_setting_opts,
            ),
            ChangeList.UPDATE_RQF_PARAMS_V4: (self.get_all_pair_rfq, None),
        }

        handler_info = analyze_change_type_func.get(change_type)
        if handler_info:
            self._generic_analyze(change_data, *handler_info)
        else:
            print(f"No handler defined for change type: {change_type}")

    def _generic_analyze(
        self,
        change_data: dict[str, Any],
        data_getter: callable,
        change_opts: callable = None,
    ) -> None:
        """Generic method to analyze changes between current and proposed settings."""
        from copy import deepcopy

        try:
            from jsondiff import diff
        except ImportError:
            print("jsondiff not available. Install with: pip install jsondiff")
            return

        settings_resp = data_getter()
        if "success" not in settings_resp:
            print(
                f"Failed to get current settings: "
                f"{settings_resp.get('failed', 'Unknown error')}"
            )
            return

        settings = settings_resp["success"].get("data", [])
        new_settings = deepcopy(settings)

        for setting in new_settings:
            if setting["id"] not in change_data:
                continue
            change = change_data[setting["id"]]
            for k in setting:
                if k in change and change[k] is not None:
                    setting[k] = change[k]
            if change_opts is not None:
                opts = change_opts(change, setting)
                for k, v in opts.items():
                    setting[k] = v

        changes = diff(settings, new_settings)

        for index, change in changes.items():
            setting = settings[index]
            print(
                f"ID: {setting.get('id')}, Name: {setting.get('name')}, "
                f"Change: {change}"
            )

    @staticmethod
    def _get_asset_group_setting_setting_opts(
        change: dict[str, Any], setting: dict[str, Any]
    ) -> dict[str, Any]:
        """Extract setting options based on setting type."""
        setting_type = change.get("setting_type") or setting["setting_type"]
        if setting_type == AssetGroupSettingType.ONCHAIN_CEX_PAIR_REBALANCE:
            setting_opts = change["onchain_cex_pair_rebalance_setting"]
        elif setting_type == AssetGroupSettingType.ONCHAIN_CEX_PAIR_PRICING:
            setting_opts = change["onchain_cex_pair_pricing_setting"]
        elif setting_type == AssetGroupSettingType.CEX_GROUP_SETTING:
            setting_opts = change["cex_group_setting"]
        else:
            setting_opts = {}
        return {"setting_opts": setting_opts}
