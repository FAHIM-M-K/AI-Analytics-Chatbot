import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from redis.exceptions import TimeoutError

from finlytics import admission


def test_admission_reports_retry_and_fails_closed(monkeypatch):
    def evaluate(*args):
        assert args[2].startswith("finlytics:admission:") and "alice" not in args[2]
        return 3

    monkeypatch.setattr(admission, "limiter", lambda: SimpleNamespace(eval=evaluate))
    identity = {"issuer": "local", "subject": "alice"}
    with pytest.raises(HTTPException) as rejection:
        admission.charge(identity)
    assert rejection.value.status_code == 429
    assert rejection.value.headers["Retry-After"] == "3"

    def unavailable(*_):
        raise TimeoutError()

    monkeypatch.setattr(admission, "limiter", lambda: SimpleNamespace(eval=unavailable))
    with pytest.raises(HTTPException) as failure:
        admission.charge(identity)
    assert failure.value.status_code == 503


@pytest.mark.skipif(not os.getenv("ADMISSION_REDIS_URL"), reason="Redis integration")
def test_token_bucket_uses_real_redis(monkeypatch):
    monkeypatch.setenv("ADMISSION_BURST", "2")
    monkeypatch.setenv("ADMISSION_PER_MINUTE", "1")
    identity = {"issuer": "rate-test", "subject": str(uuid4())}
    admission.charge(identity)
    admission.charge(identity)
    with pytest.raises(HTTPException) as rejection:
        admission.charge(identity)
    assert rejection.value.status_code == 429
    assert 1 <= int(rejection.value.headers["Retry-After"]) <= 60
