# -*- coding: utf-8 -*-
"""FreePromoGuard 促销守卫插件单测（v2 规则引擎）。"""

from unittest.mock import Mock

import pytest


@pytest.fixture
def plugin(monkeypatch):
    """隔离存储的插件实例。"""
    from app.plugins.freepromoguard import FreePromoGuard

    instance = object.__new__(FreePromoGuard)
    for name in ("update_config", "save_data", "post_message"):
        monkeypatch.setattr(instance, name, Mock())
    monkeypatch.setattr(instance, "get_data", Mock(return_value=None))
    instance._enabled = False
    instance._notify = False
    instance._downloaders = []
    instance._interval_minutes = 10
    instance._tag_torrents = False
    instance._tag_prefix = ""
    instance._rules_text = ""
    instance._rules = []
    instance._records = {}
    return instance


def test_promo_label(plugin):
    assert plugin.promo_label(0, 1) == "免费"
    assert plugin.promo_label(0, 2) == "2X免费"
    assert plugin.promo_label(0.5, 1) == "50%"
    assert plugin.promo_label(0.5, 2) == "2X 50%"
    assert plugin.promo_label(1, 2) == "2X"
    assert plugin.promo_label(1, 1) == "无促销"


def test_parse_rules(plugin):
    rules = plugin.parse_rules("""# comment
免费, 未完成, 开始
2X免费, 未完成, 限流, 1024, 512
50%, 未完成, 暂停
*, 已完成, 开始
""")
    assert len(rules) == 4
    assert rules[1]["action"] == "限流"
    assert rules[1]["dl_limit"] == 1024.0
    assert rules[1]["ul_limit"] == 512.0


def test_match_rule(plugin):
    rules = plugin.parse_rules("免费, 未完成, 开始\n50%, 未完成, 暂停\n*, 已完成, 开始")
    assert plugin.match_rule(rules, "免费", "未完成")["action"] == "开始"
    assert plugin.match_rule(rules, "50%", "未完成")["action"] == "暂停"
    assert plugin.match_rule(rules, "2X", "已完成")["action"] == "开始"
    assert plugin.match_rule(rules, "2X", "未完成") is None


def test_discount_wildcard(plugin):
    rules = plugin.parse_rules("折扣, 未完成, 暂停")
    assert plugin.match_rule(rules, "50%", "未完成")["action"] == "暂停"
    assert plugin.match_rule(rules, "2X 50%", "未完成")["action"] == "暂停"
    assert plugin.match_rule(rules, "免费", "未完成") is None
