"""Unit tests for RedirectService Cache-Aside, stampede lock, expiry, and fail-open."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.config import Settings
from app.core.logging import configure_logging
from app.domain.exceptions import (
    DomainValidationError,
    NotFoundError,
    ServiceUnavailableError,
    UrlGoneError,
)
from app.domain.models import EXPIRED_410_SENTINEL, NEGATIVE_404_SENTINEL, UrlRecord
from app.repositories.cache import RedisCacheRepository, url_cache_key, url_lock_key
from app.repositories.redis_scripts import RedisScripts
from app.repositories.telemetry import (
    CLICKS_PENDING_KEY,
    HITS_PENDING_KEY,
    LAST_ACCESS_PENDING_KEY,
    MISSES_PENDING_KEY,
    RedisTelemetryRepository,
)
from app.services.id_allocator import HiLoIdAllocator
from app.services.redirect_service import RedirectService
from app.services.url_service import UrlService
from tests.fakes import InMemoryUrlRepository


def _make_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "replica_id": "api-test-1",
        "base_url": "http://localhost:8080",
        "id_block_size": 10,
        "id_recovery_margin": 100,
        "redirect_status_code": 302,
        "redirect_301_max_age": 300,
        "cache_positive_ttl_seconds": 3600,
        "cache_negative_404_ttl_seconds": 45,
        "cache_expired_410_ttl_seconds": 300,
        "cache_ttl_jitter_ratio": 0.1,
        "lock_ttl_ms": 2000,
        "lock_wait_attempts": 4,
        "lock_wait_sleep_ms": 25,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)  # type: ignore[arg-type]


def _make_deps(
    settings: Settings | None = None,
) -> tuple[
    RedirectService,
    InMemoryUrlRepository,
    RedisCacheRepository,
    fakeredis.aioredis.FakeRedis,
]:
    cfg = settings or _make_settings()
    url_repo = InMemoryUrlRepository()
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    cache_repo = RedisCacheRepository(redis_client, RedisScripts(redis_client))
    service = RedirectService(url_repo, cache_repo, cfg)
    return service, url_repo, cache_repo, redis_client


@pytest.mark.parametrize(
    "bad_slug",
    ["", "ab", "a" * 33, "bad!slug", "bad slug", "bad.slug", "good\n"],
)
async def test_invalid_slug_returns_404_bypass_without_hitting_stores(bad_slug: str) -> None:
    url_repo = InMemoryUrlRepository()
    url_repo.get_by_short_code = AsyncMock()  # type: ignore[method-assign]
    cache_repo = AsyncMock()
    service = RedirectService(url_repo, cache_repo, _make_settings())

    with pytest.raises(NotFoundError) as exc_info:
        await service.resolve_redirect(bad_slug)

    assert exc_info.value.status_code == 404
    assert exc_info.value.headers == {"X-Cache": "BYPASS", "Cache-Control": "no-store"}
    url_repo.get_by_short_code.assert_not_called()
    cache_repo.get_url_entry.assert_not_called()


@pytest.mark.parametrize("bad_redirect", [0, 200, 303, 307, 999, True])
async def test_invalid_redirect_override_raises_validation_error(bad_redirect: int) -> None:
    service, url_repo, _, _ = _make_deps()
    url_repo.get_by_short_code = AsyncMock()  # type: ignore[method-assign]

    with pytest.raises(DomainValidationError) as exc_info:
        await service.resolve_redirect("abc123", redirect_override=bad_redirect)

    assert exc_info.value.status_code == 422
    assert exc_info.value.error_code == "validation_error"
    url_repo.get_by_short_code.assert_not_called()


async def test_positive_cache_hit_and_301_max_age_capping() -> None:
    service, url_repo, cache_repo, _ = _make_deps(_make_settings(redirect_301_max_age=300))
    url_repo.get_by_short_code = AsyncMock()  # type: ignore[method-assign]

    await cache_repo.set_positive_url("noexp", "https://example.com/noexp", None, ttl_ms=60_000)
    res_302 = await service.resolve_redirect("noexp")
    assert res_302.status_code == 302
    assert res_302.cache_status == "HIT"
    assert res_302.cache_control == "private, no-store"
    assert res_302.long_url == "https://example.com/noexp"

    res_301 = await service.resolve_redirect("noexp", redirect_override=301)
    assert res_301.status_code == 301
    assert res_301.cache_status == "HIT"
    assert res_301.cache_control == "public, max-age=300"

    short_exp = datetime.now(UTC) + timedelta(seconds=60)
    await cache_repo.set_positive_url(
        "short", "https://example.com/short", short_exp, ttl_ms=60_000
    )
    res_capped = await service.resolve_redirect("short", redirect_override=301)
    assert res_capped.status_code == 301
    assert res_capped.cache_status == "HIT"
    assert res_capped.cache_control in {"public, max-age=59", "public, max-age=60"}
    url_repo.get_by_short_code.assert_not_called()


async def test_positive_cache_hit_expired_in_app_writes_410_sentinel() -> None:
    service, url_repo, cache_repo, redis_client = _make_deps()
    url_repo.get_by_short_code = AsyncMock()  # type: ignore[method-assign]
    past = datetime.now(UTC) - timedelta(seconds=1)
    await cache_repo.set_positive_url("exp1", "https://example.com/exp", past, ttl_ms=60_000)

    with pytest.raises(UrlGoneError) as exc_info:
        await service.resolve_redirect("exp1")

    assert exc_info.value.status_code == 410
    assert exc_info.value.headers == {"X-Cache": "EXPIRED-HIT", "Cache-Control": "no-store"}
    assert await redis_client.get(url_cache_key("exp1")) == EXPIRED_410_SENTINEL
    url_repo.get_by_short_code.assert_not_called()


async def test_sentinel_hits_404_and_410_skip_pg() -> None:
    service, url_repo, cache_repo, _ = _make_deps()
    url_repo.get_by_short_code = AsyncMock()  # type: ignore[method-assign]
    await cache_repo.set_negative_if_absent("miss1", NEGATIVE_404_SENTINEL, ttl_ms=45_000)
    await cache_repo.set_negative_if_absent("gone1", EXPIRED_410_SENTINEL, ttl_ms=300_000)

    with pytest.raises(NotFoundError) as not_found_exc:
        await service.resolve_redirect("miss1")
    assert not_found_exc.value.headers == {"X-Cache": "NEG-HIT", "Cache-Control": "no-store"}

    with pytest.raises(UrlGoneError) as gone_exc:
        await service.resolve_redirect("gone1")
    assert gone_exc.value.headers == {"X-Cache": "EXPIRED-HIT", "Cache-Control": "no-store"}
    url_repo.get_by_short_code.assert_not_called()


async def test_cache_miss_lifecycle_active_missing_and_expired() -> None:
    service, url_repo, _, redis_client = _make_deps()
    now = datetime.now(UTC)

    await url_repo.insert_url(
        id=1,
        short_code="live1",
        long_url="https://example.com/live",
        is_custom_alias=True,
        created_at=now,
        expires_at=None,
    )
    await url_repo.insert_url(
        id=2,
        short_code="exp2",
        long_url="https://example.com/exp2",
        is_custom_alias=True,
        created_at=now - timedelta(minutes=10),
        expires_at=now - timedelta(seconds=5),
    )

    # Active miss -> MISS, then HIT
    first = await service.resolve_redirect("live1")
    assert first.cache_status == "MISS"
    assert first.status_code == 302
    assert first.long_url == "https://example.com/live"
    assert await redis_client.get(url_lock_key("live1")) is None
    assert await redis_client.get(url_cache_key("live1")) is not None

    second = await service.resolve_redirect("live1")
    assert second.cache_status == "HIT"

    # Missing miss -> MISS, then NEG-HIT
    with pytest.raises(NotFoundError) as miss_exc:
        await service.resolve_redirect("none1")
    assert miss_exc.value.headers == {"X-Cache": "MISS", "Cache-Control": "no-store"}
    assert await redis_client.get(url_cache_key("none1")) == NEGATIVE_404_SENTINEL

    with pytest.raises(NotFoundError) as neg_hit_exc:
        await service.resolve_redirect("none1")
    assert neg_hit_exc.value.headers == {"X-Cache": "NEG-HIT", "Cache-Control": "no-store"}

    # Expired PG record miss -> MISS, then EXPIRED-HIT
    with pytest.raises(UrlGoneError) as exp_miss_exc:
        await service.resolve_redirect("exp2")
    assert exp_miss_exc.value.headers == {"X-Cache": "MISS", "Cache-Control": "no-store"}
    assert await redis_client.get(url_cache_key("exp2")) == EXPIRED_410_SENTINEL

    with pytest.raises(UrlGoneError) as exp_hit_exc:
        await service.resolve_redirect("exp2")
    assert exp_hit_exc.value.headers == {"X-Cache": "EXPIRED-HIT", "Cache-Control": "no-store"}


async def test_stampede_lock_coalesces_concurrent_cold_requests() -> None:
    service, url_repo, _, redis_client = _make_deps(
        _make_settings(lock_ttl_ms=2000, lock_wait_attempts=10, lock_wait_sleep_ms=15)
    )
    now = datetime.now(UTC)
    await url_repo.insert_url(
        id=1,
        short_code="hot1",
        long_url="https://example.com/hot",
        is_custom_alias=True,
        created_at=now,
        expires_at=None,
    )

    pg_calls = 0
    orig_get = url_repo.get_by_short_code

    async def slow_get(code: str) -> UrlRecord | None:
        nonlocal pg_calls
        pg_calls += 1
        await asyncio.sleep(0.04)
        return await orig_get(code)

    url_repo.get_by_short_code = slow_get  # type: ignore[method-assign]

    results = await asyncio.gather(*(service.resolve_redirect("hot1") for _ in range(20)))

    assert pg_calls == 1
    statuses = [r.cache_status for r in results]
    assert statuses.count("MISS") == 1
    assert statuses.count("HIT") == 19
    assert all(r.long_url == "https://example.com/hot" for r in results)
    assert await redis_client.get(url_lock_key("hot1")) is None


async def test_lock_loser_falls_back_to_pg_when_wait_budget_exhausted() -> None:
    service, url_repo, cache_repo, _ = _make_deps(
        _make_settings(lock_wait_attempts=2, lock_wait_sleep_ms=1)
    )
    now = datetime.now(UTC)
    await url_repo.insert_url(
        id=1,
        short_code="held1",
        long_url="https://example.com/held",
        is_custom_alias=True,
        created_at=now,
        expires_at=None,
    )
    assert await cache_repo.acquire_url_lock("held1", "external-owner", ttl_ms=2000) is True

    result = await service.resolve_redirect("held1")
    assert result.cache_status == "MISS"
    assert result.long_url == "https://example.com/held"


async def test_negative_cache_poisoning_race_prevented_by_lua_guard() -> None:
    cfg = _make_settings()
    url_repo = InMemoryUrlRepository()
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    cache_repo = RedisCacheRepository(redis_client, RedisScripts(redis_client))
    allocator = HiLoIdAllocator(cache_repo, url_repo, block_size=10, recovery_margin=100)

    url_service = UrlService(url_repo, allocator, cfg, cache_repo=cache_repo)
    redirect_service = RedirectService(url_repo, cache_repo, cfg)

    entered_set_neg = asyncio.Event()
    release_set_neg = asyncio.Event()
    orig_set_neg = cache_repo.set_negative_if_absent

    async def paused_set_negative(code: str, sentinel: str, ttl_ms: int) -> bool:
        entered_set_neg.set()
        await release_set_neg.wait()
        return await orig_set_neg(code, sentinel, ttl_ms)

    cache_repo.set_negative_if_absent = paused_set_negative  # type: ignore[method-assign]

    async def delayed_get() -> None:
        with pytest.raises(NotFoundError):
            await redirect_service.resolve_redirect("race1")

    get_task = asyncio.create_task(delayed_get())
    await entered_set_neg.wait()

    # While GET is paused before writing __404__, POST /shorten creates and warms "race1".
    await url_service.create_short_url(
        long_url="https://example.com/race-winner",
        custom_alias="race1",
    )
    release_set_neg.set()
    await get_task

    # Lua guard refused to overwrite the newly warmed positive entry.
    after = await redirect_service.resolve_redirect("race1")
    assert after.cache_status == "HIT"
    assert after.long_url == "https://example.com/race-winner"


async def test_redis_error_fails_open_to_pg_with_bypass_and_warning_log(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO")
    cfg = _make_settings()
    url_repo = InMemoryUrlRepository()
    now = datetime.now(UTC)
    await url_repo.insert_url(
        id=1,
        short_code="ok1",
        long_url="https://example.com/ok",
        is_custom_alias=True,
        created_at=now,
        expires_at=None,
    )
    await url_repo.insert_url(
        id=2,
        short_code="old1",
        long_url="https://example.com/old",
        is_custom_alias=True,
        created_at=now - timedelta(minutes=5),
        expires_at=now - timedelta(seconds=10),
    )

    failing_cache = AsyncMock()
    failing_cache.get_url_entry = AsyncMock(side_effect=RedisConnectionError("redis down"))
    service = RedirectService(url_repo, failing_cache, cfg)

    res = await service.resolve_redirect("ok1")
    assert res.cache_status == "BYPASS"
    assert res.long_url == "https://example.com/ok"

    with pytest.raises(NotFoundError) as nf_exc:
        await service.resolve_redirect("absent1")
    assert nf_exc.value.headers == {"X-Cache": "BYPASS", "Cache-Control": "no-store"}

    with pytest.raises(UrlGoneError) as gone_exc:
        await service.resolve_redirect("old1")
    assert gone_exc.value.headers == {"X-Cache": "BYPASS", "Cache-Control": "no-store"}

    logs = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    assert any(entry.get("event") == "redis_cache_bypass" for entry in logs)


async def test_pg_unavailable_is_not_swallowed_by_redis_bypass() -> None:
    service, url_repo, _, _ = _make_deps()
    url_repo.get_by_short_code = AsyncMock(  # type: ignore[method-assign]
        side_effect=ServiceUnavailableError("pg down")
    )

    with pytest.raises(ServiceUnavailableError):
        await service.resolve_redirect("pgdown1")


async def test_redirect_telemetry_records_only_active_redirects_and_never_404_or_410() -> None:
    cfg = _make_settings()
    url_repo = InMemoryUrlRepository()
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    cache_repo = RedisCacheRepository(redis_client, scripts)
    telemetry_repo = RedisTelemetryRepository(redis_client, scripts)
    service = RedirectService(url_repo, cache_repo, cfg, telemetry_repo=telemetry_repo)

    now = datetime.now(UTC)
    await url_repo.insert_url(
        id=1,
        short_code="act1",
        long_url="https://example.com/act1",
        is_custom_alias=True,
        created_at=now,
        expires_at=None,
    )
    await url_repo.insert_url(
        id=2,
        short_code="exp410",
        long_url="https://example.com/exp410",
        is_custom_alias=True,
        created_at=now - timedelta(minutes=10),
        expires_at=now - timedelta(seconds=5),
    )

    # MISS then HIT on active link
    miss_res = await service.resolve_redirect("act1")
    assert miss_res.cache_status == "MISS"
    hit_res = await service.resolve_redirect("act1", redirect_override=301)
    assert hit_res.cache_status == "HIT"

    # BYPASS when cache_repo is None still counts as miss
    bypass_service = RedirectService(url_repo, None, cfg, telemetry_repo=telemetry_repo)
    bypass_res = await bypass_service.resolve_redirect("act1")
    assert bypass_res.cache_status == "BYPASS"

    assert await redis_client.hget(CLICKS_PENDING_KEY, "act1") == "3"
    assert await redis_client.hget(HITS_PENDING_KEY, "act1") == "1"
    assert await redis_client.hget(MISSES_PENDING_KEY, "act1") == "2"
    assert await redis_client.hget(LAST_ACCESS_PENDING_KEY, "act1") is not None

    # 404 (invalid slug, PG miss, NEG-HIT) and 410 (PG expired, EXPIRED-HIT, cache expired-in-app)
    with pytest.raises(NotFoundError):
        await service.resolve_redirect("bad!slug")
    with pytest.raises(NotFoundError):
        await service.resolve_redirect("missing404")
    with pytest.raises(NotFoundError):
        await service.resolve_redirect("missing404")

    with pytest.raises(UrlGoneError):
        await service.resolve_redirect("exp410")
    with pytest.raises(UrlGoneError):
        await service.resolve_redirect("exp410")

    await cache_repo.set_positive_url(
        "expcache",
        "https://example.com/expcache",
        now - timedelta(seconds=1),
        ttl_ms=60_000,
    )
    with pytest.raises(UrlGoneError):
        await service.resolve_redirect("expcache")

    for forbidden_code in ("bad!slug", "missing404", "exp410", "expcache"):
        assert await redis_client.hget(CLICKS_PENDING_KEY, forbidden_code) is None
        assert await redis_client.hget(HITS_PENDING_KEY, forbidden_code) is None
        assert await redis_client.hget(MISSES_PENDING_KEY, forbidden_code) is None
        assert await redis_client.hget(LAST_ACCESS_PENDING_KEY, forbidden_code) is None


async def test_redirect_succeeds_when_telemetry_write_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO")
    cfg = _make_settings()
    url_repo = InMemoryUrlRepository()
    now = datetime.now(UTC)
    await url_repo.insert_url(
        id=1,
        short_code="telerr1",
        long_url="https://example.com/telerr1",
        is_custom_alias=True,
        created_at=now,
        expires_at=None,
    )

    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    telemetry_repo = RedisTelemetryRepository(redis_client, scripts)
    # Break telemetry pipeline while keeping url_repo working
    from unittest.mock import MagicMock

    broken_pipe = redis_client.pipeline(transaction=False)
    broken_pipe.execute = AsyncMock(side_effect=RedisConnectionError("telemetry down"))  # type: ignore[method-assign]
    redis_client.pipeline = MagicMock(return_value=broken_pipe)  # type: ignore[method-assign]

    service = RedirectService(url_repo, None, cfg, telemetry_repo=telemetry_repo)
    result = await service.resolve_redirect("telerr1")
    assert result.status_code == 302
    assert result.long_url == "https://example.com/telerr1"

    logs = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    assert any(entry.get("event") == "telemetry_record_failed" for entry in logs)
