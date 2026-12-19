"""Cache only values produced after a database permission check."""

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from functools import lru_cache
from uuid import uuid4
from contextlib import suppress

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from redis import Redis
from redis.exceptions import RedisError
from redis.retry import Retry
from redis.backoff import NoBackoff
from sqlalchemy import text

from .telemetry import cache_lookups, span

REVISION = "SELECT namespace,revision FROM reporting.cache_revision"
SLOT = "SELECT pg_try_advisory_xact_lock(610006, :slot)"
SLOTS = 4


@lru_cache(maxsize=1)
def client():
    return Redis.from_url(
        os.getenv("REDIS_URL", "redis://127.0.0.1:56379/0"),
        socket_connect_timeout=0.1,
        socket_timeout=0.2,
        retry=Retry(NoBackoff(), 0),
        max_connections=16,
    )


class CacheEntry:
    def __init__(self, kind, *parts):
        encoded = json.dumps(
            jsonable_encoder(
                parts,
                custom_encoder={datetime: lambda date: date.astimezone(timezone.utc).isoformat()},
            ),
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        self.key = f"fin:department-policy-v1:{kind}:{hashlib.sha256(encoded).hexdigest()}"
        self.lock_key = self.key + ":lock"
        self.token = uuid4().hex
        self.locked = False

    def read(self):
        with span("cache.lookup") as current:
            outcome = "unavailable"
            try:
                deadline = time.monotonic() + 0.4
                while True:
                    value = client().get(self.key)
                    if value is not None:
                        outcome = "hit"
                        return json.loads(value)
                    self.locked = bool(
                        client().eval(
                            """
                            if redis.call('EXISTS',KEYS[1]) == 0 then
                                return redis.call('SET',KEYS[2],ARGV[1],'NX','EX',5)
                            end
                            return false
                        """,
                            2,
                            self.key,
                            self.lock_key,
                            self.token,
                        )
                    )
                    if self.locked:
                        outcome = "miss"
                        return None
                    if time.monotonic() >= deadline:
                        raise HTTPException(
                            503,
                            "Matching report is being prepared",
                            headers={"Retry-After": "1"},
                        )
                    time.sleep(0.025)
            except RedisError:
                return None
            finally:
                current.set_attribute("cache.outcome", outcome)
                cache_lookups.add(1, {"outcome": outcome})

    def release(self):
        self._complete()

    def save(self, value):
        self._complete(json.dumps(jsonable_encoder(value)))

    def _complete(self, value=None):
        if not self.locked:
            return
        # Save and unlock only if this reader still owns the lock.
        with suppress(RedisError):
            client().eval(
                """
                if redis.call('GET',KEYS[2]) == ARGV[1] then
                    if ARGV[2] ~= '' then
                        redis.call('SET',KEYS[1],ARGV[2],'EX',300)
                    end
                    redis.call('DEL',KEYS[2])
                end
            """,
                2,
                self.key,
                self.lock_key,
                self.token,
                value or "",
            )
            self.locked = False


def reserve_read(connection):
    for slot in range(SLOTS):
        if connection.scalar(text(SLOT), {"slot": slot}):
            return
    raise HTTPException(503, "Report read capacity reached", headers={"Retry-After": "1"})
