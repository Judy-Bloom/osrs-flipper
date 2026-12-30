"""Tests: Wiki /timeseries per-item history on PricesClient.

Fully offline: ``_get`` is stubbed (1-arg, mutable payload, call log),
plus one urlopen-level test.  Covers parsing (incl. null prices),
per-(item, params) caching, force refresh, malformed-payload handling
(no cache poisoning, prior valid entry preserved on failed force),
the v1/v2 query-shape difference, and that no other method fetches
/timeseries.
"""
import json
import unittest
from unittest import mock

from flipper.prices import PricesClient, TimeSeriesPoint, clear_cache

BASE = "https://example.test/api"
BASE_V2 = "https://prices.runescape.wiki/api/v2/osrs"
GOOD = {"itemId": 4151, "timestep": 300, "data": [
    {"timestamp": 1798252500, "avgHighPrice": 732380.29,
     "avgLowPrice": 715500.6, "highPriceVolume": 7, "lowPriceVolume": 10},
    {"timestamp": 1798252800, "avgHighPrice": None, "avgLowPrice": None,
     "highPriceVolume": 0, "lowPriceVolume": 0},
    {"timestamp": 1798253100, "avgHighPrice": 733678,
     "avgLowPrice": 718500},  # int prices, volumes absent -> 0
]}
PATH_DEFAULT = "/timeseries?id=4151&timestep=5m&lookback=24h"
PATH_V2 = "/timeseries?id=4151&lookback=24h"


class _StubGet:
    """One-arg _get stub with a mutable payload and a call log."""

    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        return self.payload


def _client_with_stub(payload, base=BASE):
    stub = _StubGet(payload)
    client = PricesClient(base, "ua-test")
    client._get = stub  # instance-level 1-arg stub
    return client, stub


class _FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestParse(unittest.TestCase):
    def setUp(self):
        clear_cache()

    def tearDown(self):
        clear_cache()

    def test_successful_parse_and_path(self):
        client, stub = _client_with_stub(GOOD)
        got = client.timeseries(4151)
        self.assertEqual(stub.calls, [PATH_DEFAULT])
        self.assertEqual(len(got), 3)
        self.assertIsInstance(got[0], TimeSeriesPoint)
        self.assertEqual(got[0].timestamp, 1798252500)
        self.assertEqual(got[0].avg_high_price, 732380.29)
        self.assertEqual(got[0].avg_low_price, 715500.6)
        self.assertEqual(got[0].high_price_volume, 7)
        self.assertEqual(got[0].low_price_volume, 10)
        # Null prices are valid (no trades in bucket).
        self.assertIsNone(got[1].avg_high_price)
        self.assertIsNone(got[1].avg_low_price)
        # Int prices kept as-is; absent volumes default to 0.
        self.assertEqual(got[2].avg_high_price, 733678)
        self.assertEqual(got[2].high_price_volume, 0)
        self.assertEqual(got[2].low_price_volume, 0)

    def test_v2_base_omits_timestep_param(self):
        # Live-verified: v2 rejects ?timestep= with HTTP 400 and
        # derives the step from lookback.
        client, stub = _client_with_stub(GOOD, base=BASE_V2)
        client.timeseries(4151)
        self.assertEqual(stub.calls, [PATH_V2])

    def test_timestep_none_omits_param_on_any_base(self):
        client, stub = _client_with_stub(GOOD)
        client.timeseries(4151, timestep=None)
        self.assertEqual(stub.calls, [PATH_V2])

    def test_custom_timestep_and_lookback_in_path(self):
        client, stub = _client_with_stub(GOOD)
        client.timeseries(4151, timestep="1h", lookback="7d")
        self.assertEqual(
            stub.calls, ["/timeseries?id=4151&timestep=1h&lookback=7d"])

    def test_empty_data_returns_empty_list(self):
        # Unknown item: live API returns {"data": [], ...}.
        client, stub = _client_with_stub({"itemId": 999999999, "data": []})
        got = client.timeseries(999999999)
        self.assertEqual(got, [])
        # Empty result is a validated typed result: cached.
        self.assertIs(client.timeseries(999999999), got)
        self.assertEqual(len(stub.calls), 1)

    def test_invalid_item_id_raises_without_fetching(self):
        client, stub = _client_with_stub(GOOD)
        for bad in ("abc", None, True, object()):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    client.timeseries(bad)
        self.assertEqual(stub.calls, [])

    def test_urlopen_end_to_end_parse(self):
        client = PricesClient(BASE, "ua-test")
        with mock.patch("urllib.request.urlopen",
                        return_value=_FakeResponse(GOOD)) as urlopen:
            got = client.timeseries(4151)
            self.assertEqual(got[0].avg_high_price, 732380.29)
            req = urlopen.call_args[0][0]
            self.assertEqual(req.full_url, BASE + PATH_DEFAULT)


class TestCaching(unittest.TestCase):
    def setUp(self):
        clear_cache()

    def tearDown(self):
        clear_cache()

    def test_cached_no_second_fetch(self):
        client, stub = _client_with_stub(GOOD)
        got = client.timeseries(4151)
        self.assertIs(client.timeseries(4151), got)
        self.assertEqual(stub.calls, [PATH_DEFAULT])

    def test_cache_keyed_per_item_and_params(self):
        # No itemId in the stub payload: it serves every requested id.
        client, stub = _client_with_stub({"data": GOOD["data"]})
        client.timeseries(4151)
        client.timeseries(4152)
        client.timeseries(4151, timestep="1h")
        client.timeseries(4151, lookback="7d")
        self.assertEqual(len(stub.calls), 4)
        # All four now cached: no further fetches.
        client.timeseries(4151)
        client.timeseries(4152)
        client.timeseries(4151, timestep="1h")
        client.timeseries(4151, lookback="7d")
        self.assertEqual(len(stub.calls), 4)

    def test_force_refresh_refetches_and_replaces(self):
        client, stub = _client_with_stub(GOOD)
        first = client.timeseries(4151)
        refreshed = {"itemId": 4151, "data": [
            {"timestamp": 1, "avgHighPrice": 1.5, "avgLowPrice": 1.0,
             "highPriceVolume": 2, "lowPriceVolume": 3}]}
        stub.payload = refreshed
        got = client.timeseries(4151, force=True)
        self.assertIsNot(got, first)
        self.assertEqual(got[0].timestamp, 1)
        self.assertEqual(len(stub.calls), 2)
        # Refreshed result is the cached one now.
        self.assertIs(client.timeseries(4151), got)
        self.assertEqual(len(stub.calls), 2)


class TestMalformed(unittest.TestCase):
    def setUp(self):
        clear_cache()

    def tearDown(self):
        clear_cache()

    def test_malformed_payloads_raise_and_are_not_cached(self):
        bad_payloads = [
            [],                                   # top-level not object
            "bad",
            {},                                   # no data
            {"data": {}},                         # data not a list
            {"data": "bad"},
            {"data": None},
            {"itemId": 999, "data": []},          # itemId mismatch
            {"data": ["not-a-dict"]},
            {"data": [{"avgHighPrice": 1}]},      # missing timestamp
            {"data": [{"timestamp": "bad"}]},
            {"data": [{"timestamp": True}]},
            {"data": [{"timestamp": 1, "avgHighPrice": "bad"}]},
            {"data": [{"timestamp": 1, "avgLowPrice": []}]},
            {"data": [{"timestamp": 1, "highPriceVolume": "bad"}]},
            {"data": [{"timestamp": 1, "lowPriceVolume": 1.5}]},
        ]
        for bad in bad_payloads:
            with self.subTest(bad=repr(bad)):
                clear_cache()
                client, stub = _client_with_stub(bad)
                with self.assertRaises(ValueError):
                    client.timeseries(4151)
                self.assertEqual(stub.calls, [PATH_DEFAULT])
                # Not cached: corrected payload fetches and succeeds.
                stub.payload = GOOD
                got = client.timeseries(4151)
                self.assertEqual(stub.calls, [PATH_DEFAULT, PATH_DEFAULT])
                self.assertIsInstance(got[0], TimeSeriesPoint)
                # Valid result IS cached.
                self.assertIs(client.timeseries(4151), got)
                self.assertEqual(len(stub.calls), 2)

    def test_force_failure_preserves_prior_valid_cache(self):
        client, stub = _client_with_stub(GOOD)
        valid = client.timeseries(4151)
        stub.payload = {"data": "bad"}
        with self.assertRaises(ValueError):
            client.timeseries(4151, force=True)
        self.assertIs(client.timeseries(4151), valid)
        self.assertEqual(len(stub.calls), 2)

    def test_other_methods_never_fetch_timeseries(self):
        payload_by_path = {
            "/mapping": [{"id": 4151, "name": "Abyssal whip"}],
            "/latest": {"data": {"4151": {"high": 1, "low": 1}}},
            "/5m": {"timestamp": 1000, "data": {"4151": {
                "avgHighPrice": 1, "avgLowPrice": 1,
                "highPriceVolume": 0, "lowPriceVolume": 0}}},
            "/1h": {"timestamp": 1000, "data": {"4151": {
                "avgHighPrice": 1, "avgLowPrice": 1,
                "highPriceVolume": 0, "lowPriceVolume": 0}}},
        }
        calls = []

        def fake_get(path):
            calls.append(path)
            return payload_by_path[path]

        client = PricesClient(BASE, "ua-test")
        client._get = fake_get
        client.mapping()
        client.latest()
        client.five_min()
        client.one_hour()
        self.assertEqual(
            calls, ["/mapping", "/latest", "/5m", "/1h"])
        self.assertFalse(any(c.startswith("/timeseries") for c in calls))


if __name__ == "__main__":
    unittest.main()
