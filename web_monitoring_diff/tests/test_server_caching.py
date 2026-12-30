"""
Tests for the server caching layer (web_monitoring_diff.server.cache).

These tests exercise the cache module in isolation using dogpile.cache's
in-memory backend, so no Redis instance is required. They also include
integration-style tests that verify the full server request path hits the
cache correctly.
"""

import asyncio
import json
import pickle
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from dogpile.cache import make_region
from dogpile.cache.api import NO_VALUE
from tornado.testing import AsyncHTTPTestCase

import web_monitoring_diff.server.server as df
from web_monitoring_diff.server import cache as cache_module
from web_monitoring_diff.server.cache import (
    CachedResponse,
    make_diff_cache_key,
    make_response_cache_key,
)
from web_monitoring_diff.server.mock_http import MockResponse


def fixture_path(name):
    return Path(__file__).resolve().parent / 'fixtures' / name


@pytest.fixture
def memory_region():
    """A fresh dogpile.cache in-memory region."""
    return make_region().configure(
        'dogpile.cache.memory',
        expiration_time=60,
        arguments={'cache_size': 100},
    )


@pytest.fixture
def response_region(memory_region, monkeypatch):
    monkeypatch.setattr(cache_module, '_get_response_region',
                        lambda: memory_region)
    return memory_region


@pytest.fixture
def diff_region(memory_region, monkeypatch):
    monkeypatch.setattr(cache_module, '_get_diff_region',
                        lambda: memory_region)
    return memory_region


# ---------------------------------------------------------------------------
# Unit tests – cache module in isolation
# ---------------------------------------------------------------------------

class TestCacheKeys:
    def test_response_key_is_stable(self):
        url = 'https://example.org/page'
        assert make_response_cache_key(url) == make_response_cache_key(url)

    def test_response_key_differs_for_different_urls(self):
        assert (make_response_cache_key('https://a.org')
                != make_response_cache_key('https://b.org'))

    def test_response_key_has_prefix(self):
        key = make_response_cache_key('https://example.org')
        assert key.startswith('response:')

    def test_diff_key_is_stable(self):
        params = {'format': 'json', 'include': 'all'}
        k1 = make_diff_cache_key('html_token', 'http://a', 'http://b', params)
        k2 = make_diff_cache_key('html_token', 'http://a', 'http://b', params)
        assert k1 == k2

    def test_diff_key_differs_for_different_differs(self):
        k1 = make_diff_cache_key('html_token', 'http://a', 'http://b', {})
        k2 = make_diff_cache_key('html_source_dmp', 'http://a', 'http://b', {})
        assert k1 != k2

    def test_diff_key_differs_for_different_urls(self):
        k1 = make_diff_cache_key('html_token', 'http://a', 'http://b', {})
        k2 = make_diff_cache_key('html_token', 'http://a', 'http://c', {})
        assert k1 != k2

    def test_diff_key_params_order_independent(self):
        """Extra params must produce the same key regardless of dict order."""
        k1 = make_diff_cache_key('d', 'a', 'b', {'x': '1', 'y': '2'})
        k2 = make_diff_cache_key('d', 'a', 'b', {'y': '2', 'x': '1'})
        assert k1 == k2

    def test_diff_key_has_prefix(self):
        assert make_diff_cache_key('d', 'a', 'b', {}).startswith('diff:')


class TestCachedResponse:
    def test_body_and_headers_round_trip(self):
        body = b'<html>hello</html>'
        headers = {'Content-Type': 'text/html', 'X-Custom': 'value'}
        resp = CachedResponse('https://example.org', body, headers)
        assert resp.body == body
        assert resp.headers == headers

    def test_url_accessible_via_request_property(self):
        resp = CachedResponse('https://example.org', b'', {})
        assert resp.request.url == 'https://example.org'

    def test_header_names_are_normalised(self):
        # Upstream servers may send lower-case header names (HTTP/2);
        # lookups must behave like Tornado's case-insensitive headers.
        resp = CachedResponse('https://example.org', b'',
                              {'content-type': 'text/html'})
        assert resp.headers.get('Content-Type') == 'text/html'

    def test_json_serialization_round_trip(self):
        resp = CachedResponse('https://example.org', b'\x00\xffhello',
                              {'CT': 'text/plain'})
        restored = CachedResponse.from_json(resp.to_json())
        assert restored.url == resp.url
        assert restored.body == resp.body
        assert restored.headers == resp.headers


class TestResponseCache:
    def test_miss_returns_none(self, response_region):
        result = asyncio.run(
            cache_module.get_cached_response('https://example.org/miss'))
        assert result is None

    def test_hit_returns_cached_response(self, response_region):
        url = 'https://example.org/hit'
        original = CachedResponse(url, b'data', {'CT': 'text/html'})
        response_region.set(make_response_cache_key(url), original.to_json())

        result = asyncio.run(cache_module.get_cached_response(url))

        assert result is not None
        assert result.body == b'data'

    def test_cache_response_stores_value(self, response_region):
        url = 'https://example.org/store'
        mock_resp = MockResponse(url, b'<html>test</html>')

        asyncio.run(cache_module.cache_response(url, mock_resp))
        result = asyncio.run(cache_module.get_cached_response(url))

        assert result is not None
        assert result.body == b'<html>test</html>'

    def test_pickled_value_is_not_deserialized(self, response_region):
        """A compromised cache must not be able to inject pickled objects."""
        url = 'https://example.org/evil'
        evil = CachedResponse(url, b'data', {})
        response_region.set(make_response_cache_key(url), pickle.dumps(evil))

        result = asyncio.run(cache_module.get_cached_response(url))

        assert result is None

    def test_error_in_region_is_silenced(self, monkeypatch):
        """Cache errors should never propagate to the caller."""
        broken_region = MagicMock()
        broken_region.get.side_effect = RuntimeError('Redis is down')
        monkeypatch.setattr(cache_module, '_get_response_region',
                            lambda: broken_region)

        result = asyncio.run(
            cache_module.get_cached_response('https://example.org'))

        assert result is None

    def test_cache_response_error_is_silenced(self, monkeypatch):
        broken_region = MagicMock()
        broken_region.set.side_effect = RuntimeError('Redis is down')
        monkeypatch.setattr(cache_module, '_get_response_region',
                            lambda: broken_region)
        mock_resp = MockResponse('https://example.org', b'data')

        # Should not raise.
        asyncio.run(
            cache_module.cache_response('https://example.org', mock_resp))


class TestDiffCache:
    def test_miss_returns_none(self, diff_region):
        result = asyncio.run(cache_module.get_cached_diff('d', 'a', 'b', {}))
        assert result is None

    def test_hit_returns_result(self, diff_region):
        diff_result = {'change_count': 3, 'diff': []}
        key = make_diff_cache_key('html_token', 'http://a', 'http://b', {})
        diff_region.set(key, json.dumps(diff_result).encode('utf-8'))

        result = asyncio.run(cache_module.get_cached_diff(
            'html_token', 'http://a', 'http://b', {}))

        assert result == diff_result

    def test_cache_diff_stores_value(self, diff_region):
        asyncio.run(cache_module.cache_diff('d', 'a', 'b', {},
                                            {'change_count': 0}))
        result = asyncio.run(cache_module.get_cached_diff('d', 'a', 'b', {}))

        assert result == {'change_count': 0}

    def test_null_backend_disables_caching(self, monkeypatch):
        """An expiration of 0 configures the null backend, storing nothing."""
        null_region = cache_module._make_region('test-null', 0)
        monkeypatch.setattr(cache_module, '_get_diff_region',
                            lambda: null_region)

        asyncio.run(cache_module.cache_diff('d', 'a', 'b', {}, {'x': 1}))
        result = asyncio.run(cache_module.get_cached_diff('d', 'a', 'b', {}))

        assert result is None


# ---------------------------------------------------------------------------
# Integration tests – server endpoints hit the caches
# ---------------------------------------------------------------------------

def mock_http_client_decorator(test_func):
    """
    Replaces the server's HTTP client with a mock async HTTP client.
    """
    import re
    from io import BytesIO

    from tornado.httpclient import AsyncHTTPClient, HTTPResponse
    from tornado.httputil import HTTPHeaders

    class SimpleMockClient(AsyncHTTPClient):
        def __init__(self):
            self.call_count = 0
            self._responses = {}

        def respond_to(self, url_pattern, body=b'<html>test</html>', code=200):
            self._responses[url_pattern] = (code, body)

        def fetch_impl(self, request, callback):
            self.call_count += 1
            for pattern, (code, body) in self._responses.items():
                if re.search(pattern, request.url):
                    buf = BytesIO(body)
                    headers = HTTPHeaders({'Content-Type': 'text/html'})
                    callback(HTTPResponse(request, code, buffer=buf,
                                          headers=headers))
                    return
            raise ValueError(f'No stub for {request.url}')

    def wrapper(self_, *args, **kwargs):
        mock = SimpleMockClient()
        with patch.object(df, 'get_http_client', return_value=mock):
            return test_func(self_, mock, *args, **kwargs)

    return wrapper


def _memory_region(expiration=3600):
    return make_region().configure(
        'dogpile.cache.memory',
        expiration_time=expiration,
        arguments={'cache_size': 200},
    )


class DiffServerCachingIntegrationTest(AsyncHTTPTestCase):

    def get_app(self):
        return df.make_app()

    @mock_http_client_decorator
    def test_response_cache_prevents_second_upstream_fetch(self, mock_client):
        """
        When the same URL appears in two successive diff requests (e.g. a
        user switching from html_token to html_source_dmp), the upstream
        server should only be contacted once.
        """
        url_a = 'https://example.org/page-a'
        url_b = 'https://example.org/page-b'
        mock_client.respond_to(r'page-a', body=b'<html>A</html>')
        mock_client.respond_to(r'page-b', body=b'<html>B</html>')

        with patch.object(cache_module, '_get_response_region',
                          return_value=_memory_region()), \
             patch.object(cache_module, '_get_diff_region',
                          return_value=_memory_region()):

            # First request – fetches both URLs.
            r1 = self.fetch(f'/identical_bytes?a={url_a}&b={url_b}')
            assert r1.code == 200
            calls_after_first = mock_client.call_count
            assert calls_after_first == 2  # both URLs fetched

            # Second request with same URLs – served from response cache.
            r2 = self.fetch(f'/html_source_dmp?a={url_a}&b={url_b}')
            assert r2.code == 200
            assert mock_client.call_count == calls_after_first

    @mock_http_client_decorator
    def test_diff_cache_prevents_second_diff_computation(self, mock_client):
        """
        Identical diff requests should return the cached result without
        fetching upstream content again.
        """
        url_a = 'https://example.org/page-a'
        url_b = 'https://example.org/page-b'
        mock_client.respond_to(r'page-a', body=b'<html>A</html>')
        mock_client.respond_to(r'page-b', body=b'<html>B</html>')

        with patch.object(cache_module, '_get_response_region',
                          return_value=_memory_region()), \
             patch.object(cache_module, '_get_diff_region',
                          return_value=_memory_region()):

            r1 = self.fetch(f'/identical_bytes?a={url_a}&b={url_b}')
            assert r1.code == 200
            calls_after_first = mock_client.call_count

            r2 = self.fetch(f'/identical_bytes?a={url_a}&b={url_b}')
            assert r2.code == 200
            assert mock_client.call_count == calls_after_first
            assert json.loads(r1.body)['type'] == json.loads(r2.body)['type']

    @mock_http_client_decorator
    def test_cached_response_still_validates_hash(self, mock_client):
        """A hash mismatch must be reported even for cached content."""
        url_a = 'https://example.org/page-a'
        url_b = 'https://example.org/page-b'
        mock_client.respond_to(r'page-a', body=b'<html>A</html>')
        mock_client.respond_to(r'page-b', body=b'<html>B</html>')

        with patch.object(cache_module, '_get_response_region',
                          return_value=_memory_region()), \
             patch.object(cache_module, '_get_diff_region',
                          return_value=_memory_region()):

            r1 = self.fetch(f'/identical_bytes?a={url_a}&b={url_b}')
            assert r1.code == 200

            wrong_hash = '0' * 64
            r2 = self.fetch(
                f'/html_source_dmp?a={url_a}&b={url_b}&a_hash={wrong_hash}')
            assert r2.code == 502

    @mock_http_client_decorator
    def test_pass_headers_requests_are_not_cached(self, mock_client):
        """
        Responses fetched with passed-through headers (e.g. cookies) may
        depend on header values, so they must never enter the cache.
        """
        url_a = 'https://example.org/page-a'
        url_b = 'https://example.org/page-b'
        mock_client.respond_to(r'page-a', body=b'<html>A</html>')
        mock_client.respond_to(r'page-b', body=b'<html>B</html>')

        response_region = _memory_region()
        with patch.object(cache_module, '_get_response_region',
                          return_value=response_region), \
             patch.object(cache_module, '_get_diff_region',
                          return_value=_memory_region()):

            r1 = self.fetch(
                f'/identical_bytes?a={url_a}&b={url_b}&pass_headers=Cookie',
                headers={'Cookie': 'session=secret'})
            assert r1.code == 200
            assert (response_region.get(make_response_cache_key(url_a))
                    is NO_VALUE)

    def test_file_urls_are_not_cached(self):
        """
        Responses from file:// URLs must not be stored in the response
        cache (it only makes sense to cache HTTP responses).
        """
        region = _memory_region()
        with patch.object(cache_module, '_get_response_region',
                          return_value=region), \
             patch.object(cache_module, '_get_diff_region',
                          return_value=_memory_region()):

            path = fixture_path('empty.txt')
            url = f'file://{path}'
            response = self.fetch(f'/identical_bytes?a={url}&b={url}')
            assert response.code == 200
            assert region.get(make_response_cache_key(url)) is NO_VALUE


class TestRegionSerialization:
    """dogpile's Redis backend defaults to pickle; ours must not."""

    def test_serializer_round_trip_is_json(self):
        payload = json.dumps({'x': 1}).encode('utf-8')
        data = cache_module._serialize_value(payload)
        assert data == payload
        assert cache_module._deserialize_value(data) == payload

    def test_deserializer_rejects_pickle(self):
        from dogpile.cache.api import CantDeserializeException

        evil = pickle.dumps({'x': 1})
        with pytest.raises(CantDeserializeException):
            cache_module._deserialize_value(evil)

    def test_redis_region_uses_json_serializer_and_timeouts(self, monkeypatch):
        monkeypatch.setattr(cache_module, 'CACHE_REDIS_URL',
                            'redis://localhost:6379/0')
        region = cache_module._make_region('test-redis', 60)
        assert region.serializer is cache_module._serialize_value
        assert region.deserializer is cache_module._deserialize_value
        assert region.backend.socket_timeout == 2
        assert region.backend.socket_connect_timeout == 2
        assert region.backend.redis_expiration_time == 60

    def test_negative_expiration_disables_caching(self, monkeypatch):
        null_region = cache_module._make_region('test-negative', -5)
        monkeypatch.setattr(cache_module, '_get_diff_region',
                            lambda: null_region)
        asyncio.run(cache_module.cache_diff('d', 'a', 'b', {}, {'x': 1}))
        result = asyncio.run(cache_module.get_cached_diff('d', 'a', 'b', {}))
        assert result is None


class TestBoundedCacheDict:
    def test_evicts_oldest_beyond_max_size(self):
        cache = cache_module._BoundedCacheDict(max_size=2)
        cache['a'] = 1
        cache['b'] = 2
        cache['c'] = 3
        assert list(cache.keys()) == ['b', 'c']

    def test_get_refreshes_recency(self):
        cache = cache_module._BoundedCacheDict(max_size=2)
        cache['a'] = 1
        cache['b'] = 2
        assert cache.get('a') == 1
        cache['c'] = 3
        assert list(cache.keys()) == ['a', 'c']


class TestEnvParsing:
    def test_invalid_env_value_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv('CACHE_TEST_VALUE', 'not-a-number')
        assert cache_module._env_int('CACHE_TEST_VALUE', 42) == 42

    def test_valid_env_value_is_used(self, monkeypatch):
        monkeypatch.setenv('CACHE_TEST_VALUE', '7')
        assert cache_module._env_int('CACHE_TEST_VALUE', 42) == 7

    def test_missing_env_value_uses_default(self, monkeypatch):
        monkeypatch.delenv('CACHE_TEST_VALUE', raising=False)
        assert cache_module._env_int('CACHE_TEST_VALUE', 42) == 42
