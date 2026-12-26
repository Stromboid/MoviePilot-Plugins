# -*- coding: utf-8 -*-
"""FreePromoGuard 促销守卫插件单测（v3 固定槽位 VSelect 规则）。"""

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


def test_parse_rule_slots(plugin):
    cfg = {
        "rule_1_promo": "免费", "rule_1_state": "未完成", "rule_1_action": "开始",
        "rule_2_promo": "2X免费", "rule_2_state": "未完成", "rule_2_action": "限流",
        "rule_2_dl": "1024", "rule_2_ul": "512",
        "rule_3_promo": "50%", "rule_3_state": "未完成", "rule_3_action": "暂停",
        "rule_4_promo": "", "rule_4_state": "", "rule_4_action": "",
    }
    rules = plugin.parse_rule_slots(cfg)
    assert len(rules) == 3
    assert rules[0] == {"promo": "免费", "state": "未完成", "action": "开始"}
    assert rules[1]["action"] == "限流" and rules[1]["dl_limit"] == 1024.0 and rules[1]["ul_limit"] == 512.0
    assert rules[2]["action"] == "暂停"


def test_parse_rule_slots_skip(plugin):
    cfg = {"rule_1_promo": "免费", "rule_1_state": "未完成", "rule_1_action": "不处理"}
    assert plugin.parse_rule_slots(cfg) == []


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


def test_get_form_slots(plugin):
    form, default = plugin.get_form()
    assert default["rule_1_promo"] == ""
    assert "rule_8_action" in default
    s = repr(form)
    assert "VSelect" in s and "rule_1_promo" in s and "rule_8_promo" in s
    assert "rules_text" not in default
