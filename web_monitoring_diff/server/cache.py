"""
Caching support for the web-monitoring-diff server.

Two separate caches are provided:

* A response cache that stores the raw HTTP response body and headers
  for a given URL. This avoids repeated upstream fetches when the same
  URL appears across successive diff requests (e.g. a user switching
  between differ types, or comparing capture X->Y then X->Z).

* A diff cache that stores the result of a completed diff keyed on the
  differ name, both URLs, and any extra query parameters.

Both caches use dogpile.cache as the underlying interface, which
supports pluggable backends. Redis is used when ``CACHE_REDIS_URL`` is
set in the environment; otherwise an in-memory cache is used.

dogpile.cache is synchronous, but the server is async, so all cache
operations run in a worker thread via ``asyncio.to_thread`` to keep
network calls to Redis off the event loop.

Cached values are stored as JSON (response bodies are base64-encoded).
Pickle is deliberately not used: the cache may live outside this
application's control, so deserializing pickled data from it would be
unsafe.

Environment variables
---------------------
CACHE_REDIS_URL
    Full Redis connection URL, e.g. ``redis://localhost:6379/0``.
    When not set, an in-memory cache is used instead.
CACHE_RESPONSE_EXPIRATION_SECONDS
    TTL for cached HTTP responses, in seconds (default: 3600).
    Set to 0 to disable response caching entirely.
CACHE_DIFF_EXPIRATION_SECONDS
    TTL for cached diff results, in seconds (default: 86400).
    Set to 0 to disable diff result caching entirely.
CACHE_MAX_SIZE
    Maximum number of entries in the in-memory backend (default: 500).
    Ignored when Redis is used.
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import threading
from collections import OrderedDict

from dogpile.cache import make_region
from dogpile.cache.api import NO_VALUE, CantDeserializeException

logger = logging.getLogger(__name__)

def _env_int(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning('Ignoring invalid %s=%r; using default %d',
                       name, raw, default)
        return default


CACHE_REDIS_URL = os.environ.get('CACHE_REDIS_URL', '')
CACHE_RESPONSE_EXPIRATION_SECONDS = _env_int(
    'CACHE_RESPONSE_EXPIRATION_SECONDS', 3600)
CACHE_DIFF_EXPIRATION_SECONDS = _env_int(
    'CACHE_DIFF_EXPIRATION_SECONDS', 86400)
CACHE_MAX_SIZE = _env_int('CACHE_MAX_SIZE', 500)


class CachedResponse:
    """A lightweight stand-in for a Tornado HTTPResponse.

    Stores only the parts of a response that the server actually needs
    for diffing (URL, body, headers) and exposes the same
    ``.request.url`` attribute that the rest of the server code
    depends on.
    """

    __slots__ = ('url', 'body', 'headers')

    def __init__(self, url, body, headers):
        self.url = url
        self.body = body
        # Normalise header names (e.g. "content-type" -> "Content-Type")
        # so lookups behave the same as Tornado's case-insensitive
        # HTTPHeaders, which fresh responses carry.
        self.headers = {
            '-'.join(part.capitalize() for part in str(key).split('-')):
                str(value)
            for key, value in dict(headers or {}).items()
        }

    class _FakeRequest:
        __slots__ = ('url',)

        def __init__(self, url):
            self.url = url

    @property
    def request(self):
        return self._FakeRequest(self.url)

    def to_json(self):
        return json.dumps({
            'url': self.url,
            'body': base64.b64encode(self.body).decode('ascii'),
            'headers': self.headers,
        }).encode('utf-8')

    @classmethod
    def from_json(cls, data):
        parsed = json.loads(data)
        return cls(
            url=parsed['url'],
            body=base64.b64decode(parsed['body'], validate=True),
            headers=parsed['headers'],
        )


def _serialize_value(payload):
    """Serialize a cached value for dogpile's byte-oriented backends.

    dogpile's Redis backend defaults to pickle, which would defeat the
    JSON serialization above: a compromised cache could then achieve
    code execution here. Our payloads are already JSON bytes, so they
    are stored as-is. dogpile itself prepends its metadata as JSON.
    """
    if not isinstance(payload, bytes):
        raise TypeError(f'cache payloads must be bytes, not {type(payload)}')
    return payload


def _deserialize_value(data):
    try:
        # Validate that the stored value really is JSON. Anything else
        # (e.g. a pickle written by an older version, or injected into
        # the cache) is treated as a cache miss, never deserialized.
        json.loads(data)
    except ValueError as exc:
        raise CantDeserializeException(str(exc)) from exc
    return data


class _BoundedCacheDict(OrderedDict):
    """An OrderedDict with a maximum size, evicting oldest entries.

    dogpile's in-memory backend has no size management of its own (the
    ``cache_size`` argument it is sometimes given is ignored), so
    without this the cache would grow without bound.
    """

    def __init__(self, max_size):
        super().__init__()
        self.max_size = max_size
        self._lock = threading.Lock()

    def get(self, key, default=None):
        with self._lock:
            value = super().get(key, default)
            if value is not default:
                self.move_to_end(key)
            return value

    def __setitem__(self, key, value):
        with self._lock:
            super().__setitem__(key, value)
            self.move_to_end(key)
            while len(self) > self.max_size:
                self.popitem(last=False)


def _make_region(name, expiration_seconds):
    """Configure and return a dogpile.cache region."""
    if expiration_seconds <= 0:
        # Caching disabled: the null backend stores nothing.
        return make_region(name=name).configure('dogpile.cache.null')

    region = make_region(name=name, serializer=_serialize_value,
                         deserializer=_deserialize_value)

    if CACHE_REDIS_URL:
        logger.info('Cache "%s" using Redis backend (TTL %ds)',
                    name, expiration_seconds)
        return region.configure(
            'dogpile.cache.redis',
            expiration_time=expiration_seconds,
            arguments={
                'url': CACHE_REDIS_URL,
                # Expire keys in Redis itself, not just logically in
                # dogpile, so stale entries do not accumulate forever.
                'redis_expiration_time': expiration_seconds,
                # A stalled Redis must not hang requests (or the
                # threads serving them) indefinitely.
                'socket_timeout': 2,
                'socket_connect_timeout': 2,
            },
        )

    logger.info('Cache "%s" using in-memory backend (max size %d, TTL %ds)',
                name, CACHE_MAX_SIZE, expiration_seconds)
    return region.configure(
        'dogpile.cache.memory',
        expiration_time=expiration_seconds,
        arguments={'cache_dict': _BoundedCacheDict(CACHE_MAX_SIZE)},
    )


# Lazily-created singletons, keyed by region name.
_regions = {}
_regions_lock = threading.Lock()


def _get_region(name, expiration_seconds):
    with _regions_lock:
        if name not in _regions:
            _regions[name] = _make_region(name, expiration_seconds)
        return _regions[name]


# Thin wrappers used as interception points in tests.
def _get_response_region():
    return _get_region('responses', CACHE_RESPONSE_EXPIRATION_SECONDS)


def _get_diff_region():
    return _get_region('diffs', CACHE_DIFF_EXPIRATION_SECONDS)


def _cache_get(region_getter, key, label):
    """Read *key* from a region, returning raw bytes or None.

    Cache errors are logged and swallowed so they never break a
    request. This is synchronous (dogpile is sync); callers run it in
    a thread.
    """
    try:
        raw = region_getter().get(key)
        if raw is None or raw is NO_VALUE:
            return None
        logger.debug('%s cache HIT for %s', label, key)
        return raw
    except Exception as exc:
        logger.warning('Error reading from %s cache: %s', label.lower(), exc)
        return None


def _cache_set(region_getter, key, value, label):
    """Write raw bytes *value* to a region, swallowing errors."""
    try:
        region_getter().set(key, value)
        logger.debug('%s cache SET for %s', label, key)
    except Exception as exc:
        logger.warning('Error writing to %s cache: %s', label.lower(), exc)


def make_response_cache_key(url):
    """Return the cache key for a given URL's response."""
    return 'response:' + hashlib.sha256(url.encode()).hexdigest()


def make_diff_cache_key(differ_name, a_url, b_url, extra_params):
    """Return the cache key for a given diff configuration."""
    params_repr = json.dumps(extra_params, sort_keys=True)
    key_data = f'{differ_name}\x00{a_url}\x00{b_url}\x00{params_repr}'
    return 'diff:' + hashlib.sha256(key_data.encode()).hexdigest()


def _get_cached_response(url):
    raw = _cache_get(_get_response_region,
                     make_response_cache_key(url), 'Response')
    if raw is None:
        return None
    try:
        return CachedResponse.from_json(raw)
    except (ValueError, KeyError, TypeError):
        logger.warning('Discarding malformed cached response for %s', url)
        return None


async def get_cached_response(url):
    """Return a cached CachedResponse for *url*, or None on a miss."""
    return await asyncio.to_thread(_get_cached_response, url)


async def cache_response(url, response):
    """Store an HTTP response body and headers in the response cache."""
    cached = CachedResponse(url=url, body=response.body,
                            headers=response.headers)
    await asyncio.to_thread(
        _cache_set, _get_response_region,
        make_response_cache_key(url), cached.to_json(), 'Response')


def _get_cached_diff(differ_name, a_url, b_url, extra_params):
    raw = _cache_get(
        _get_diff_region,
        make_diff_cache_key(differ_name, a_url, b_url, extra_params),
        'Diff')
    if raw is None:
        return None
    try:
        result = json.loads(raw)
    except ValueError:
        logger.warning('Discarding malformed cached diff result')
        return None
    return result if isinstance(result, dict) else None


async def get_cached_diff(differ_name, a_url, b_url, extra_params):
    """Return a cached diff result dict for the given inputs, or None."""
    return await asyncio.to_thread(
        _get_cached_diff, differ_name, a_url, b_url, extra_params)


async def cache_diff(differ_name, a_url, b_url, extra_params, result):
    """Store a diff result dict in the diff cache."""
    try:
        serialized = json.dumps(result).encode('utf-8')
    except (TypeError, ValueError):
        logger.warning('Diff result is not JSON-serializable; not caching')
        return
    await asyncio.to_thread(
        _cache_set, _get_diff_region,
        make_diff_cache_key(differ_name, a_url, b_url, extra_params),
        serialized, 'Diff')
