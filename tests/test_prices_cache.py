"""Regression tests: only validated typed prices results are cached.

Malformed-but-parseable payloads must raise ValueError without
poisoning the shared TTL cache, and a failed force=True refetch must
not evict/overwrite a previously-cached valid typed result.
No network: urlopen / _get are stubbed throughout.
"""
import json
import unittest
import urllib.error
from unittest import mock

from flipper.prices import (
    FiveMin, ItemMapping, Latest, PricesClient, clear_cache,
)

BASE = "https://example.test/api"
GOOD_MAPPING = [{"id": 1, "name": "Bones", "members": False,
                 "limit": 100, "value": 5, "icon": "Bones.png"}]
GOOD_LATEST = {"data": {"1": {"high": 10, "low": 9,
                              "highTime": 11, "lowTime": 12}}}
GOOD_5M = {"timestamp": 1000, "data": {"1": {
    "avgHighPrice": 10.5, "avgLowPrice": 9.5,
    "highPriceVolume": 3, "lowPriceVolume": 4}}}


class _FakeResponse:
    def __init__(self, payload):
        if isinstance(payload, (bytes, bytearray)):
            self._body = bytes(payload)
        else:
            self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _StubGet:
    """One-arg _get stub with a mutable payload and a call log."""

    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        return self.payload


def _client_with_stub(payload):
    stub = _StubGet(payload)
    client = PricesClient(BASE, "ua-test")
    client._get = stub  # instance-level 1-arg stub
    return client, stub


class TestMappingCachePoisoning(unittest.TestCase):
    def setUp(self):
        clear_cache()

    def tearDown(self):
        clear_cache()

    def test_malformed_mapping_not_cached_then_corrected_succeeds(self):
        bad_payloads = [
            {},
            {"data": []},
            {"data": "bad"},
            [{"name": "no id here"}],
            [{"id": "not-an-int"}],
            ["not-a-dict"],
        ]
        for bad in bad_payloads:
            with self.subTest(bad=bad):
                clear_cache()
                client, stub = _client_with_stub(bad)
                with self.assertRaises(ValueError):
                    client.mapping()
                self.assertEqual(stub.calls, ["/mapping"])

                stub.payload = GOOD_MAPPING
                got = client.mapping()
                # Bad payload was NOT cached: a second fetch happened.
                self.assertEqual(stub.calls, ["/mapping", "/mapping"])
                self.assertIsInstance(got[1], ItemMapping)
                self.assertEqual(got[1].name, "Bones")

                # Valid typed result IS cached: no third network call.
                again = client.mapping()
                self.assertIs(again, got)
                self.assertEqual(len(stub.calls), 2)


class TestLatestCachePoisoning(unittest.TestCase):
    def setUp(self):
        clear_cache()

    def tearDown(self):
        clear_cache()

    def test_malformed_latest_not_cached_then_corrected_succeeds(self):
        bad_payloads = [
            {"data": []},
            {"data": "bad"},
            {"data": {"1": "not-a-dict"}},
            {"data": {"1": 42}},
            {"data": {"not-an-int": {"high": 1, "low": 1}}},
            [],
        ]
        for bad in bad_payloads:
            with self.subTest(bad=bad):
                clear_cache()
                client, stub = _client_with_stub(bad)
                with self.assertRaises(ValueError):
                    client.latest()
                self.assertEqual(stub.calls, ["/latest"])

                stub.payload = GOOD_LATEST
                got = client.latest()
                self.assertEqual(stub.calls, ["/latest", "/latest"])
                self.assertIsInstance(got[1], Latest)
                self.assertEqual((got[1].high, got[1].low), (10, 9))

                again = client.latest()
                self.assertIs(again, got)
                self.assertEqual(len(stub.calls), 2)


class TestAggregatesCachePoisoning(unittest.TestCase):
    def setUp(self):
        clear_cache()

    def tearDown(self):
        clear_cache()

    def test_malformed_5m_and_1h_not_cached(self):
        bad_volume = {"timestamp": 1, "data": {"1": {
            "avgHighPrice": 1, "avgLowPrice": 1,
            "highPriceVolume": "bad", "lowPriceVolume": 0}}}
        cases = [
            ("/5m", "five_min", GOOD_5M,
             [{"data": []}, {"data": {"1": "bad"}}, bad_volume]),
            ("/1h", "one_hour", GOOD_5M,
             [{"data": []}, {"data": {"1": "bad"}}, bad_volume]),
        ]
        for path, method_name, good, bads in cases:
            for bad in bads:
                with self.subTest(path=path, bad=bad):
                    clear_cache()
                    client, stub = _client_with_stub(bad)
                    method = getattr(client, method_name)
                    with self.assertRaises(ValueError):
                        method()
                    self.assertEqual(stub.calls, [path])

                    stub.payload = good
                    got = method()
                    self.assertEqual(stub.calls, [path, path])
                    self.assertIsInstance(got[1], FiveMin)
                    self.assertEqual(got[1].timestamp, 1000)

                    again = method()
                    self.assertIs(again, got)
                    self.assertEqual(len(stub.calls), 2)


class TestForceFailurePreservesCache(unittest.TestCase):
    def setUp(self):
        clear_cache()

    def tearDown(self):
        clear_cache()

    def test_force_mapping_malformed_keeps_prior_valid(self):
        client, stub = _client_with_stub(GOOD_MAPPING)
        valid = client.mapping()
        self.assertEqual(len(stub.calls), 1)

        stub.payload = {}
        with self.assertRaises(ValueError):
            client.mapping(force=True)
        self.assertEqual(len(stub.calls), 2)

        # Prior valid typed entry intact, returned without fetching.
        got = client.mapping()
        self.assertIs(got, valid)
        self.assertEqual(got[1].name, "Bones")
        self.assertEqual(len(stub.calls), 2)

    def test_force_latest_malformed_keeps_prior_valid(self):
        client, stub = _client_with_stub(GOOD_LATEST)
        valid = client.latest()
        self.assertEqual(len(stub.calls), 1)

        stub.payload = {"data": []}
        with self.assertRaises(ValueError):
            client.latest(force=True)
        self.assertEqual(len(stub.calls), 2)

        got = client.latest()
        self.assertIs(got, valid)
        self.assertEqual(got[1].high, 10)
        self.assertEqual(len(stub.calls), 2)

    def test_force_aggregates_malformed_keeps_prior_valid(self):
        client, stub = _client_with_stub(GOOD_5M)
        valid = client.five_min()
        stub.payload = {"data": []}
        with self.assertRaises(ValueError):
            client.five_min(force=True)
        self.assertIs(client.five_min(), valid)
        self.assertEqual(len(stub.calls), 2)


class TestOneArgStubCompat(unittest.TestCase):
    def setUp(self):
        clear_cache()

    def tearDown(self):
        clear_cache()

    def test_one_arg_get_stub_shared_typed_cache_across_instances(self):
        calls = []

        def fake_get(path):
            calls.append(path)
            return {"data": {"1": {"high": 10, "low": 9,
                                   "highTime": 1, "lowTime": 2}}}

        c1 = PricesClient(BASE, "ua-test")
        c2 = PricesClient(BASE, "ua-test")
        c1._get = fake_get
        c2._get = fake_get

        first = c1.latest()
        second = c2.latest()
        self.assertEqual(first, second)
        self.assertIsInstance(first[1], Latest)
        self.assertEqual(calls, ["/latest"])  # one call, shared typed cache

        c1.latest(force=True)
        self.assertEqual(calls, ["/latest", "/latest"])
        clear_cache()
        c2.latest()
        self.assertEqual(len(calls), 3)


class TestRetriesBounded(unittest.TestCase):
    def setUp(self):
        clear_cache()

    def tearDown(self):
        clear_cache()

    def _client(self):
        return PricesClient(BASE, "ua-test")

    def test_429_retries_then_raises(self):
        err = urllib.error.HTTPError(BASE + "/latest", 429, "slow down",
                                     None, None)
        with mock.patch("urllib.request.urlopen", side_effect=err) as urlopen, \
                mock.patch("flipper.prices.time.sleep"):
            with self.assertRaises(urllib.error.HTTPError):
                self._client().latest()
        self.assertEqual(urlopen.call_count, 3)  # initial + 2 retries

    def test_5xx_retries_then_raises(self):
        err = urllib.error.HTTPError(BASE + "/latest", 500, "boom",
                                     None, None)
        with mock.patch("urllib.request.urlopen", side_effect=err) as urlopen, \
                mock.patch("flipper.prices.time.sleep"):
            with self.assertRaises(urllib.error.HTTPError):
                self._client().latest()
        self.assertEqual(urlopen.call_count, 3)

    def test_400_no_retry(self):
        err = urllib.error.HTTPError(BASE + "/latest", 400, "bad request",
                                     None, None)
        with mock.patch("urllib.request.urlopen", side_effect=err) as urlopen, \
                mock.patch("flipper.prices.time.sleep"):
            with self.assertRaises(urllib.error.HTTPError):
                self._client().latest()
        self.assertEqual(urlopen.call_count, 1)

    def test_urlopen_malformed_mapping_not_cached(self):
        # End-to-end via urlopen: malformed {} then corrected payload.
        payloads = iter([_FakeResponse({}), _FakeResponse(GOOD_MAPPING),
                         _FakeResponse(GOOD_MAPPING)])
        client = self._client()
        with mock.patch("urllib.request.urlopen",
                        side_effect=lambda *a, **k: next(payloads)) as urlopen:
            with self.assertRaises(ValueError):
                client.mapping()
            got = client.mapping()
            self.assertEqual(got[1].name, "Bones")
            self.assertIs(client.mapping(), got)  # cached, no 3rd call
        self.assertEqual(urlopen.call_count, 2)


if __name__ == "__main__":
    unittest.main()
