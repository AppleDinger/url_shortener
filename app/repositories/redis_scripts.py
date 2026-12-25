"""Centralized Redis Lua script registry."""

from __future__ import annotations

from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError

from app.domain.exceptions import ServiceUnavailableError

ID_SEQ_KEY = "id:seq"

# Allocate a contiguous [lo, hi] block only if id:seq is initialized >= min_valid.
# Never sets a TTL so volatile-lru eviction cannot drop the sequence counter.
ALLOC_BLOCK_LUA = """
local cur = tonumber(redis.call("GET", KEYS[1]) or "0")
local min_valid = tonumber(ARGV[2])
if cur == nil or cur < min_valid then
    return {0, 0}
end
local block_size = tonumber(ARGV[1])
local hi = redis.call("INCRBY", KEYS[1], block_size)
local lo = hi - block_size + 1
return {lo, hi}
"""

# Monotonically advance id:seq to safe_floor without ever regressing an active counter.
SEED_FLOOR_LUA = """
local floor = tonumber(ARGV[1])
local cur = tonumber(redis.call("GET", KEYS[1]) or "0")
if cur == nil or cur < floor then
    redis.call("SET", KEYS[1], ARGV[1])
    return floor
end
return cur
"""

# Write a negative/expired sentinel only if no positive or sentinel entry already exists.
SET_NEGATIVE_IF_ABSENT_LUA = """
if redis.call("EXISTS", KEYS[1]) == 0 then
    redis.call("SET", KEYS[1], ARGV[1], "PX", tonumber(ARGV[2]))
    return 1
end
return 0
"""

# Release a distributed lock only if its stored token matches the caller's UUID token.
UNLOCK_IF_MATCH_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0
"""

# Atomically rotate a pending telemetry hash to an inflight key without overwriting existing keys.
SWAP_PENDING_LUA = """
if redis.call("EXISTS", KEYS[1]) == 1 then
    if redis.call("RENAMENX", KEYS[1], KEYS[2]) == 1 then
        redis.call("SADD", KEYS[3], KEYS[2])
        return 1
    end
end
return 0
"""

# Monotonically store the maximum Unix timestamp per short_code without setting any TTL.
HSET_MAX_LUA = """
local cur = redis.call("HGET", KEYS[1], ARGV[1])
local next_val = tonumber(ARGV[2])
if next_val == nil then
    return 0
end
local cur_val = cur and tonumber(cur) or nil
if not cur_val or next_val > cur_val then
    redis.call("HSET", KEYS[1], ARGV[1], ARGV[2])
    return 1
end
return 0
"""


class RedisScripts:
    """Registers and executes atomic Redis Lua scripts via EVALSHA."""

    def __init__(self, redis: Redis) -> None:
        self._redis = redis
        self._alloc_block = redis.register_script(ALLOC_BLOCK_LUA)
        self._seed_floor = redis.register_script(SEED_FLOOR_LUA)
        self._set_negative_if_absent = redis.register_script(SET_NEGATIVE_IF_ABSENT_LUA)
        self._unlock_if_match = redis.register_script(UNLOCK_IF_MATCH_LUA)
        self._swap_pending = redis.register_script(SWAP_PENDING_LUA)
        self._hset_max = redis.register_script(HSET_MAX_LUA)

    async def ensure_loaded(self) -> None:
        """Load all registered Lua scripts into Redis and refresh cached SHAs."""
        scripts = (
            self._alloc_block,
            self._seed_floor,
            self._set_negative_if_absent,
            self._unlock_if_match,
            self._swap_pending,
            self._hset_max,
        )
        try:
            for script in scripts:
                script.sha = await self._redis.script_load(script.script)
        except RedisError as exc:
            raise ServiceUnavailableError("Cache store is unavailable") from exc

    async def alloc_block(self, key: str, block_size: int, min_valid: int) -> tuple[int, int]:
        """Atomically reserve a block of IDs, or return (0, 0) if unseeded."""
        try:
            result = await self._alloc_block(keys=[key], args=[block_size, min_valid])
        except ResponseError as exc:
            if "overflow" in str(exc).lower():
                raise ServiceUnavailableError(
                    "Allocated ID block exceeds valid BIGINT bounds"
                ) from exc
            raise
        except RedisError as exc:
            raise ServiceUnavailableError("ID allocator sequence store is unavailable") from exc
        return int(result[0]), int(result[1])

    async def seed_floor(self, key: str, safe_floor: int) -> int:
        """Advance key to at least safe_floor and return the resulting value."""
        try:
            result = await self._seed_floor(keys=[key], args=[safe_floor])
        except RedisError as exc:
            raise ServiceUnavailableError("ID allocator sequence store is unavailable") from exc
        return int(result)

    async def set_negative_if_absent(self, key: str, sentinel: str, ttl_ms: int) -> bool:
        """Set a negative cache sentinel with PX TTL only if key does not exist."""
        try:
            result = await self._set_negative_if_absent(keys=[key], args=[sentinel, ttl_ms])
        except RedisError as exc:
            raise ServiceUnavailableError("Cache store is unavailable") from exc
        return bool(int(result))

    async def unlock_if_match(self, key: str, token: str) -> bool:
        """Delete lock key only when its value matches token."""
        try:
            result = await self._unlock_if_match(keys=[key], args=[token])
        except RedisError as exc:
            raise ServiceUnavailableError("Cache store is unavailable") from exc
        return bool(int(result))

    async def swap_pending(
        self,
        pending_key: str,
        inflight_key: str,
        inflight_set_key: str,
    ) -> bool:
        """Atomically rename pending_key to inflight_key and add it to inflight_set_key."""
        try:
            result = await self._swap_pending(
                keys=[pending_key, inflight_key, inflight_set_key],
            )
        except RedisError as exc:
            raise ServiceUnavailableError("Telemetry store is unavailable") from exc
        return bool(int(result))

    async def hset_max(
        self,
        key: str,
        field: str,
        value: float | str,
        *,
        client: Any = None,
    ) -> bool:
        """Set hash field to value only if larger than the existing numeric value."""
        try:
            if client is not None:
                await self._hset_max(keys=[key], args=[field, str(value)], client=client)
                return True
            result = await self._hset_max(keys=[key], args=[field, str(value)])
        except RedisError as exc:
            raise ServiceUnavailableError("Telemetry store is unavailable") from exc
        return bool(int(result))
