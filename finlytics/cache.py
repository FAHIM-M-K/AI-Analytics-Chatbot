"""Cache only values produced after a database permission check."""

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from functools import lru_cache
from uuid import uuid4

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from opentelemetry import metrics, trace
from redis import Redis
from redis.exceptions import RedisError
from redis.retry import Retry
from redis.backoff import NoBackoff
from sqlalchemy import text

tracer = trace.get_tracer(__name__)
lookups = metrics.get_meter(__name__).create_counter("finlytics.cache.lookups")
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
                custom_encoder={
                    datetime: lambda date: date.astimezone(timezone.utc).isoformat()
                },
            ),
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        self.key = (
            "fin:department-policy-v1:"
            + kind
            + ":"
            + hashlib.sha256(encoded).hexdigest()
        )
        self.token = uuid4().hex
        self.locked = False

    def read(self):
        with tracer.start_as_current_span("cache.lookup") as span:
            outcome = "unavailable"
            try:
                deadline = time.monotonic() + 0.4
                while True:
                    value = client().get(self.key)
                    if value is not None:
                        outcome = "hit"
                        return json.loads(value)
                    self.locked = bool(
                        client().eval("""
                            if redis.call('EXISTS',KEYS[1]) == 0 then
                                return redis.call('SET',KEYS[2],ARGV[1],'NX','EX',5)
                            end
                            return false
                        """,2,self.key,self.key+":lock",self.token)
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
                span.set_attribute("cache.outcome", outcome)
                lookups.add(1, {"outcome": outcome})

    def release(self):
        if self.locked:
            try:
                client().eval(
                    "if redis.call('GET',KEYS[1]) == ARGV[1] then return redis.call('DEL',KEYS[1]) end",
                    1, self.key + ":lock", self.token,
                )
            except RedisError:
                pass
            finally:
                self.locked = False

    def save(self, value):
        if self.locked:
            try:
                client().eval(
                    """
                    if redis.call('GET',KEYS[2]) == ARGV[1] then
                        redis.call('SET',KEYS[1],ARGV[2],'EX',300)
                        redis.call('DEL',KEYS[2])
                    end
                """,
                    2,
                    self.key,
                    self.key + ":lock",
                    self.token,
                    json.dumps(jsonable_encoder(value)),
                )
                self.locked = False
            except RedisError:
                pass


def reserve_read(connection):
    for slot in range(SLOTS):
        if connection.scalar(text(SLOT), {"slot": slot}):
            return
    raise HTTPException(
        503, "Report read capacity reached", headers={"Retry-After": "1"}
    )
