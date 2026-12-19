"""Bound new work per employee across API replicas."""

import json
import os
from functools import lru_cache
from hashlib import sha256

from fastapi import HTTPException
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from .telemetry import throttled

BUCKET = """
local time = redis.call('TIME')
local now = time[1] * 1000 + math.floor(time[2] / 1000)
local capacity, rate = tonumber(ARGV[1]), tonumber(ARGV[2])
local state = redis.call('HMGET', KEYS[1], 'tokens', 'at')
local previous = tonumber(state[2]) or now
now = math.max(now, previous)
local tokens = math.min(capacity, (tonumber(state[1]) or capacity) + (now - previous) * rate / 60000)
if tokens < 1 then return math.ceil((1 - tokens) * 60 / rate) end
redis.call('HSET', KEYS[1], 'tokens', tokens - 1, 'at', now)
redis.call('PEXPIRE', KEYS[1], math.ceil(capacity * 60000 / rate))
return 0
"""


@lru_cache(maxsize=1)
def limiter():
    return Redis.from_url(
        os.getenv("ADMISSION_REDIS_URL", "redis://127.0.0.1:56380/0"),
        socket_connect_timeout=0.15,
        socket_timeout=0.15,
        retry=Retry(NoBackoff(), 0),
    )


def charge(employee):
    principal = json.dumps([employee["issuer"], employee["subject"]], ensure_ascii=False)
    key = "finlytics:admission:" + sha256(principal.encode()).hexdigest()
    try:
        retry_after = limiter().eval(
            BUCKET,
            1,
            key,
            int(os.getenv("ADMISSION_BURST", "5")),
            int(os.getenv("ADMISSION_PER_MINUTE", "10")),
        )
    except RedisError as error:
        raise HTTPException(503, "Admission temporarily unavailable", headers={"Retry-After": "1"}) from error
    if retry_after:
        throttled.add(1, {"source": "employee"})
        raise HTTPException(429, "Request limit reached", headers={"Retry-After": str(retry_after)})
