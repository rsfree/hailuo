#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""号池选号策略：round_robin / sequential_exhaust 的公平性。

判据抄自 workbuddy2api `internal/pool/strategy.go::pickOrderedLocked`：
游标的「读 → 算 → 推进」必须在同一临界区。拆开时并发请求会读到同一个游标、
选出同一个账号，轮询退化成"谁先写谁赢"（其实测：7 账号 200 轮偏差 ≤1 → 12）。
"""
from __future__ import annotations

import base64
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine

from app.accounts import (
    STRATEGY_LRU,
    STRATEGY_ROUND_ROBIN,
    STRATEGY_SEQUENTIAL_EXHAUST,
    AccountCipher,
    AccountStore,
)
from app.credentials import JwtClaims
from tests.conftest import FAKE_JWT, FAKE_JWT_B

KEY = base64.urlsafe_b64encode(b"k" * 32).decode()


def _claims(subject: str) -> JwtClaims:
    return JwtClaims(exp=time.time() + 86400, device_id="dev-1", subject=subject)


@pytest.fixture()
def cipher() -> AccountCipher:
    return AccountCipher.from_key_text(KEY)


def _store(tmp_path, strategy: str) -> AccountStore:
    #: `check_same_thread=False`：并发用例要从多个线程用同一个 engine。
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path}/{strategy}.db",
                           future=True,
                           connect_args={"check_same_thread": False})
    return AccountStore(engine, strategy=strategy)


def _seed(store: AccountStore, cipher: AccountCipher, n: int = 2) -> list[dict]:
    out = []
    for i, token in enumerate([FAKE_JWT, FAKE_JWT_B][:n]):
        out.append(store.add(token=token, claims=_claims(f"u{i}"),
                             cipher=cipher, label=f"acc{i}"))
    return out


def test_round_robin_alternates_strictly(tmp_path, cipher) -> None:
    store = _store(tmp_path, STRATEGY_ROUND_ROBIN)
    _seed(store, cipher, 2)

    picks = [store.pick_and_mark()["label"] for _ in range(10)]
    assert picks.count("acc0") == 5 and picks.count("acc1") == 5
    assert all(picks[i] != picks[i + 1] for i in range(9)), f"未严格交替：{picks}"


def test_round_robin_concurrent_stays_fair(tmp_path, cipher) -> None:
    """8 线程 × 20 轮（共 160 次），两号偏差 ≤ 1。"""
    store = _store(tmp_path, STRATEGY_ROUND_ROBIN)
    _seed(store, cipher, 2)

    def one(_: int) -> str:
        return store.pick_and_mark()["label"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        labels = list(pool.map(one, range(160)))

    a, b = labels.count("acc0"), labels.count("acc1")
    assert abs(a - b) <= 1, f"并发下轮询偏差过大：acc0={a} acc1={b}"


def test_sequential_exhaust_reuses_until_blocked(tmp_path, cipher) -> None:
    store = _store(tmp_path, STRATEGY_SEQUENTIAL_EXHAUST)
    _seed(store, cipher, 2)

    first = store.pick_and_mark()
    assert first is not None
    for _ in range(5):
        assert store.pick_and_mark()["id"] == first["id"], "顺序耗尽策略不应换号"

    # 该号在途打满 ⇒ 换下一个
    other = store.pick_and_mark(busy_fps={first["fp"]})
    assert other is not None and other["id"] != first["id"]


def test_lru_remains_default(tmp_path, cipher) -> None:
    store = AccountStore(create_engine(f"sqlite+pysqlite:///{tmp_path}/d.db",
                                       future=True))
    assert store.strategy == STRATEGY_LRU
    #: 非法值回落 lru（不因配置写错把服务打挂）
    assert AccountStore(store.engine, strategy="nonsense").strategy == STRATEGY_LRU


def test_pick_is_readonly_and_does_not_advance(tmp_path, cipher) -> None:
    store = _store(tmp_path, STRATEGY_ROUND_ROBIN)
    _seed(store, cipher, 2)

    a = store.pick()
    b = store.pick()
    assert a is not None and b is not None
    assert a["id"] == b["id"], "只读 pick 不应推进游标"
