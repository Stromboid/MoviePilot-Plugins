# -*- coding: utf-8 -*-
"""FreePromoGuard 促销守卫插件单测。

插件类 import 放在 fixture 体内延迟执行（conftest 顶层 import 早于
pytest_configure 的 plugins.v3 目录注入 app.plugins.__path__）。
"""

from datetime import datetime, timedelta, timezone

import pytest


@pytest.fixture
def plugin(monkeypatch):
    """隔离存储的插件实例。"""
    from app.plugins.freepromoguard import FreePromoGuard
    from unittest.mock import Mock

    instance = object.__new__(FreePromoGuard)
    for name in ("update_config", "save_data", "post_message"):
        monkeypatch.setattr(instance, name, Mock())
    monkeypatch.setattr(instance, "get_data", Mock(return_value=None))
    instance._enabled = False
    instance._notify = False
    instance._downloaders = []
    instance._only_tag = None
    instance._protect_uploading = True
    instance._interval_minutes = 10
    instance._records = {}
    return instance


def test_is_dl_free(plugin):
    assert plugin._is_dl_free(0) is True
    assert plugin._is_dl_free(0.0) is True
    assert plugin._is_dl_free(1) is False
    assert plugin._is_dl_free(0.5) is False
    assert plugin._is_dl_free(None) is False


def test_is_expired(plugin):
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    assert plugin._is_expired(past) is True
    assert plugin._is_expired(future) is False
    assert plugin._is_expired(None) is False
    assert plugin._is_expired("not-a-date") is False


def test_record_is_free(plugin):
    plugin._store_record("qb", "hash1", 0, 1, None)
    assert plugin._record_is_free("qb", "hash1") is True
    plugin._store_record("qb", "hash2", 1, 1, None)
    assert plugin._record_is_free("qb", "hash2") is False
    assert plugin._record_is_free("qb", "missing") is None


def test_record_free_expired(plugin):
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    plugin._store_record("qb", "hash3", 0, 2, past)
    assert plugin._record_is_free("qb", "hash3") is False
