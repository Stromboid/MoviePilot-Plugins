"""
FreePromoGuard —— 促销守卫（MoviePilot V3 插件）

按 PT 站点的促销状态 + 任务完成情况，按用户配置的规则表控制下载任务：
- 促销标签：免费 / 2X免费 / 50% / 2X 50% / 2X / 无促销
- 任务状态：未完成 / 已完成
- 动作：开始 / 暂停 / 限流（可指定下载、上传限速 KB/s）

规则表（每行一条，从上到下第一条匹配生效）：
    促销, 状态, 动作[, 下载限速KB/s, 上传限速KB/s]
    免费, 未完成, 开始
    2X免费, 未完成, 限流, 1024, 512
    50%, 未完成, 暂停
    *, 已完成, 开始

促销数据来源：
1. DownloadAdded 事件中的 context.torrent_info（downloadvolumefactor / uploadvolumefactor / freedate）；
2. 兜底：站点种子列表 TorrentsChain.browse，按种子大小反查促销信息；
3. 到期判断：记录 freedate，到期后按无促销处理。
"""

from datetime import datetime, timezone
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple

from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from app.sdk.services import DownloaderHelper
from app.schemas import ServiceInfo
from app.schemas.types import EventType, MessageType

# 下载器「暂停」状态集合（与宿主下载器模块的口径保持一致）
_QB_PAUSED_STATES = {"paused", "pauseddl", "pausedup", "stoppeddl", "stoppedup"}
_TR_PAUSED_STATUS = "stopped"

# 促销类型（统一用中文标签，便于规则表书写）
PROMO_FREE = "免费"
PROMO_FREE_2X = "2X免费"
PROMO_DISCOUNT = "50%"
PROMO_DISCOUNT_2X = "2X 50%"
PROMO_2X = "2X"
PROMO_NONE = "无促销"
PROMO_ANY = "*"
PROMO_DISCOUNT_ANY = "折扣"

STATE_UNFINISHED = "未完成"
STATE_FINISHED = "已完成"

ACTION_START = "开始"
ACTION_PAUSE = "暂停"
ACTION_LIMIT = "限流"
ACTION_SKIP = "不处理"

# 预置规则槽位数量（Vuetify JSON 表单不支持动态行，用固定槽位 VSelect 选择）
_RULE_SLOTS = 8

# 常见别名（兼容用户手写）
_PROMO_ALIASES = {
    "free": PROMO_FREE,
    "2x免费": PROMO_FREE_2X,
    "2x free": PROMO_FREE_2X,
    "免费2x": PROMO_FREE_2X,
    "免费": PROMO_FREE,
    "50%": PROMO_DISCOUNT,
    "50": PROMO_DISCOUNT,
    "2x 50%": PROMO_DISCOUNT_2X,
    "2x": PROMO_2X,
    "2x上传": PROMO_2X,
    "无促销": PROMO_NONE,
    "无": PROMO_NONE,
    "none": PROMO_NONE,
    "*": PROMO_ANY,
    "全部": PROMO_ANY,
}
_STATE_ALIASES = {
    "未完成": STATE_UNFINISHED,
    "下载中": STATE_UNFINISHED,
    "未完成下载": STATE_UNFINISHED,
    "unfinished": STATE_UNFINISHED,
    "已完成": STATE_FINISHED,
    "做种": STATE_FINISHED,
    "做种中": STATE_FINISHED,
    "finished": STATE_FINISHED,
    "*": "*",
    "全部": "*",
}
_ACTION_ALIASES = {
    "开始": ACTION_START,
    "启动": ACTION_START,
    "start": ACTION_START,
    "暂停": ACTION_PAUSE,
    "停止": ACTION_PAUSE,
    "pause": ACTION_PAUSE,
    "限流": ACTION_LIMIT,
    "限速": ACTION_LIMIT,
    "limit": ACTION_LIMIT,
    "不处理": ACTION_SKIP,
    "skip": ACTION_SKIP,
}


class FreePromoGuard(_PluginBase):
    # 插件基础信息（与 package.v3.json 保持一致）
    plugin_name = "促销守卫"
    plugin_desc = "按 PT 站点促销标签（免费/2X免费/50%/2X…）与任务状态（未完成/已完成），自由配置 开始 / 暂停 / 限流。"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "3.0.0"
    plugin_author = "Stromboid"
    author_url = "https://github.com/Stromboid"
    plugin_config_prefix = "freepromoguard_"
    plugin_order = 18
    auth_level = 1

    # 插件配置
    _enabled = False
    _notify = False
    _downloaders: List[str] = []
    _interval_minutes = 10
    _tag_torrents = False
    _tag_prefix = ""
    _rules: List[Dict[str, Any]] = []

    # 运行状态：key = "downloader:hash" -> 记录（含促销系数、freedate）
    _records: Dict[str, Dict[str, Any]] = {}
    _lock = Lock()

    def __init__(self) -> None:
        super().__init__()
        self._records = {}
        self._rules = []

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """读取配置，建立本次运行状态；允许重复调用。"""
        config = config or {}
        self._enabled = bool(config.get("enabled"))
        self._notify = bool(config.get("notify"))
        self._downloaders = list(config.get("downloaders") or [])
        self._tag_torrents = bool(config.get("tag_torrents"))
        self._tag_prefix = (config.get("tag_prefix") or "").strip()
        self._rules = self.parse_rule_slots(config)
        try:
            self._interval_minutes = max(1, int(config.get("interval_minutes") or 10))
        except (TypeError, ValueError):
            self._interval_minutes = 10
        self._records = self.get_data("records") or {}
        if not isinstance(self._records, dict):
            self._records = {}

    @classmethod
    def parse_rule_slots(cls, config: Dict[str, Any]) -> List[Dict[str, Any]]:
        """从固定槽位 rule_N_promo / rule_N_state / rule_N_action / rule_N_dl / rule_N_ul 组装规则。"""
        rules: List[Dict[str, Any]] = []
        has_slot = any(k.startswith("rule_") and k.endswith("_promo") for k in (config or {}).keys())
        for i in range(1, _RULE_SLOTS + 1):
            prefix = f"rule_{i}_"
            promo = str(config.get(prefix + "promo") or "").strip()
            state = str(config.get(prefix + "state") or "").strip()
            action = str(config.get(prefix + "action") or "").strip()
            if not promo and not state and not action:
                continue
            if not promo or not state or not action:
                continue
            act = _ACTION_ALIASES.get(action.lower(), action)
            if act == ACTION_SKIP:
                continue
            if act not in (ACTION_START, ACTION_PAUSE, ACTION_LIMIT):
                continue
            st = _STATE_ALIASES.get(state.lower(), state)
            pr = _PROMO_ALIASES.get(promo.lower().replace(" ", ""), None) or cls._canon_promo(promo)
            if st is None or pr is None:
                continue
            rule: Dict[str, Any] = {"promo": pr, "state": st, "action": act}
            if act == ACTION_LIMIT:
                try:
                    rule["dl_limit"] = float(config.get(prefix + "dl") or 0)
                    rule["ul_limit"] = float(config.get(prefix + "ul") or 0)
                except (TypeError, ValueError):
                    rule["dl_limit"] = 0.0
                    rule["ul_limit"] = 0.0
            rules.append(rule)
        if not has_slot and config.get("rules_text"):
            # 兼容 v2.0.0 的文本规则表
            return cls.parse_rules(config.get("rules_text") or "")
        return rules

    def get_state(self) -> bool:
        """返回插件当前启用状态。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """当前插件不注册远程命令。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """当前插件不注册后端 API。"""
        return []

    def stop_service(self) -> None:
        """释放插件状态。"""
        self._enabled = False

    # ------------------------------------------------------------------
    # 规则表解析
    # ------------------------------------------------------------------
    @staticmethod
    def _norm(s: Any) -> str:
        """小写去空，用于宽松比较。"""
        return str(s or "").strip().lower().replace(" ", "")

    @classmethod
    def parse_rules(cls, text: str) -> List[Dict[str, Any]]:
        """
        解析规则表文本。每行一条：
            促销, 状态, 动作[, 下载限速KB/s, 上传限速KB/s]
        # 开头为注释，空行忽略。动作：开始/暂停/限流/不处理。
        """
        rules: List[Dict[str, Any]] = []
        for raw in (text or "").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.replace("，", ",").split(",")]
            if len(parts) < 3:
                logger.warning(f"【促销守卫】规则格式无效（需要 促销,状态,动作）：{line}")
                continue
            promo = cls._norm(parts[0])
            state = cls._norm(parts[1])
            action = cls._norm(parts[2])
            promo = _PROMO_ALIASES.get(promo, None)
            state = _STATE_ALIASES.get(state, None)
            action = _ACTION_ALIASES.get(action, None)
            if promo is None:
                promo = cls._canon_promo(parts[0])
            if state is None or action is None:
                logger.warning(f"【促销守卫】规则项无效：{line}")
                continue
            rule: Dict[str, Any] = {"promo": promo, "state": state, "action": action}
            if action == ACTION_LIMIT:
                try:
                    rule["dl_limit"] = float(parts[3]) if len(parts) > 3 and parts[3] else 0.0
                    rule["ul_limit"] = float(parts[4]) if len(parts) > 4 and parts[4] else 0.0
                except (TypeError, ValueError):
                    logger.warning(f"【促销守卫】限流数值无效：{line}")
                    continue
            rules.append(rule)
        return rules

    @classmethod
    def _canon_promo(cls, value: str) -> Optional[str]:
        """把用户写的促销名规范成标准标签；未知返回 None。"""
        key = cls._norm(value)
        # 支持 2X50% / 2X 免费 等无空格写法
        key = key.replace(" ", "")
        lookup = {
            "免费": PROMO_FREE, "free": PROMO_FREE,
            "2x免费": PROMO_FREE_2X, "2xfree": PROMO_FREE_2X,
            "50%": PROMO_DISCOUNT, "50": PROMO_DISCOUNT,
            "2x50%": PROMO_DISCOUNT_2X,
            "2x": PROMO_2X,
            "无促销": PROMO_NONE, "none": PROMO_NONE, "": PROMO_NONE,
            "*": PROMO_ANY, "全部": PROMO_ANY, "all": PROMO_ANY,
            "折扣": PROMO_DISCOUNT_ANY, "discount": PROMO_DISCOUNT_ANY, "打折": PROMO_DISCOUNT_ANY,
        }
        return lookup.get(key)

    # ------------------------------------------------------------------
    # 促销标签判定
    # ------------------------------------------------------------------
    @staticmethod
    def promo_label(dl: Any, ul: Any) -> str:
        """
        根据下载/上传因子返回促销标签：
        dl: 0=免费, 0<dl<1=折扣, >=1=原价；ul >= 2 = 双倍上传。
        """
        try:
            dl_f = float(dl) if dl is not None else 1.0
            ul_f = float(ul) if ul is not None else 1.0
        except (TypeError, ValueError):
            return PROMO_NONE
        is_free = dl_f == 0
        is_discount = 0 < dl_f < 1
        is_2x = ul_f >= 2
        discount = f"{round(dl_f * 100):g}%"
        if is_free and is_2x:
            return PROMO_FREE_2X
        if is_free:
            return PROMO_FREE
        if is_discount and is_2x:
            return f"2X {discount}"
        if is_discount:
            return discount
        if is_2x:
            return PROMO_2X
        return PROMO_NONE

    # ------------------------------------------------------------------
    # 配置表单
    # ------------------------------------------------------------------
    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回配置表单及默认值：固定槽位的 VSelect 规则组（不手写文本）。"""
        downloader_items = [
            {"title": cfg.name, "value": cfg.name}
            for cfg in (DownloaderHelper().get_configs() or {}).values()
        ]
        promo_items = [
            {"title": "免费", "value": "免费"},
            {"title": "2X免费", "value": "2X免费"},
            {"title": "50%", "value": "50%"},
            {"title": "2X 50%", "value": "2X 50%"},
            {"title": "2X", "value": "2X"},
            {"title": "无促销", "value": "无促销"},
            {"title": "折扣（任意折扣）", "value": "折扣"},
            {"title": "*（全部）", "value": "*"},
        ]
        state_items = [
            {"title": "未完成", "value": "未完成"},
            {"title": "已完成", "value": "已完成"},
            {"title": "*（全部）", "value": "*"},
        ]
        action_items = [
            {"title": "开始", "value": "开始"},
            {"title": "暂停", "value": "暂停"},
            {"title": "限流", "value": "限流"},
            {"title": "不处理", "value": "不处理"},
        ]

        def slot_row(i: int) -> dict:
            """第 i 个规则槽位：促销 / 状态 / 动作 / 下载限速 / 上传限速（限流时显示）。"""
            p = f"rule_{i}_"
            return {
                "component": "VRow",
                "props": {"class": "align-center"},
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 1},
                        "content": [{"component": "span", "text": f"规则 {i}"}],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 3},
                        "content": [
                            {
                                "component": "VSelect",
                                "props": {
                                    "model": p + "promo",
                                    "label": "促销",
                                    "items": promo_items,
                                    "clearable": True,
                                    "density": "compact",
                                },
                            }
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 2},
                        "content": [
                            {
                                "component": "VSelect",
                                "props": {
                                    "model": p + "state",
                                    "label": "状态",
                                    "items": state_items,
                                    "clearable": True,
                                    "density": "compact",
                                },
                            }
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 2},
                        "content": [
                            {
                                "component": "VSelect",
                                "props": {
                                    "model": p + "action",
                                    "label": "动作",
                                    "items": action_items,
                                    "clearable": True,
                                    "density": "compact",
                                },
                            }
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 6, "md": 2},
                        "content": [
                            {
                                "component": "VTextField",
                                "props": {
                                    "model": p + "dl",
                                    "label": "下载限速 KB/s",
                                    "type": "number",
                                    "density": "compact",
                                    "show": "{{ " + "rule_" + str(i) + "_action === '限流'" + " }}",
                                },
                            }
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 6, "md": 2},
                        "content": [
                            {
                                "component": "VTextField",
                                "props": {
                                    "model": p + "ul",
                                    "label": "上传限速 KB/s",
                                    "type": "number",
                                    "density": "compact",
                                    "show": "{{ " + "rule_" + str(i) + "_action === '限流'" + " }}",
                                },
                            }
                        ],
                    },
                ],
            }

        rule_rows = [slot_row(i) for i in range(1, _RULE_SLOTS + 1)]

        defaults: Dict[str, Any] = {
            "enabled": False,
            "notify": False,
            "downloaders": [],
            "interval_minutes": 10,
            "tag_torrents": False,
            "tag_prefix": "",
        }
        for i in range(1, _RULE_SLOTS + 1):
            defaults[f"rule_{i}_promo"] = ""
            defaults[f"rule_{i}_state"] = ""
            defaults[f"rule_{i}_action"] = ""
            defaults[f"rule_{i}_dl"] = ""
            defaults[f"rule_{i}_ul"] = ""

        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSwitch", "props": {"model": "enabled", "label": "启用插件"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSwitch", "props": {"model": "notify", "label": "发送通知"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VTextField", "props": {"model": "interval_minutes", "label": "巡检间隔（分钟）", "type": "number"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                {"component": "VSelect", "props": {"model": "downloaders", "label": "生效下载器", "multiple": True, "chips": True, "clearable": True, "items": downloader_items}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                {"component": "VSwitch", "props": {"model": "tag_torrents", "label": "给任务打促销标签（免费 / 2X免费 / 50% / 2X …）"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VTextField", "props": {"model": "tag_prefix", "label": "促销标签前缀（可选）", "placeholder": "如 PT"}}]},
                        ],
                    },
                    {
                        "component": "VAlert",
                        "props": {"type": "info", "variant": "tonal", "text": "促销规则（从上到下第一条匹配生效）：选好 促销 + 状态 + 动作 即可。动作选「限流」时再填 下载/上传 限速 KB/s（0=不限）。留空的行不生效。"},
                    },
                    *rule_rows,
                ],
            }
        ], defaults

    def get_page(self) -> List[dict]:
        """返回插件详情页。"""
        return [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": "促销守卫按促销标签与任务状态（未完成/已完成）执行规则表：开始 / 暂停 / 限流。",
                },
            }
        ]

    # ------------------------------------------------------------------
    # 定时服务
    # ------------------------------------------------------------------
    def get_service(self) -> List[Dict[str, Any]]:
        """注册周期巡检任务。"""
        if not self.get_state():
            return []
        return [
            {
                "id": "FreePromoGuard.Patrol",
                "name": "促销守卫巡检",
                "trigger": "interval",
                "func": self.patrol,
                "kwargs": {"minutes": self._interval_minutes},
            }
        ]

    # ------------------------------------------------------------------
    # 下载器辅助
    # ------------------------------------------------------------------
    @property
    def _services(self) -> Dict[Optional[str], ServiceInfo]:
        """获取本插件生效下载器的运行实例。"""
        helper = DownloaderHelper()
        services = helper.get_services(name_filters=self._downloaders or None)
        if self._downloaders:
            services = {k: v for k, v in services.items() if k in self._downloaders}
        return services or {}

    @staticmethod
    def _get_hash(torrent: Any, dl_type: Optional[str]) -> Optional[str]:
        try:
            return torrent.get("hash") if dl_type == "qbittorrent" else torrent.hashString
        except Exception:
            return None

    @staticmethod
    def _get_state(torrent: Any, dl_type: Optional[str]) -> str:
        """读取下载器任务状态（小写字符串）。"""
        try:
            if dl_type == "qbittorrent":
                return str(torrent.get("state") or "").lower()
            return str(getattr(torrent, "status", "") or "").lower()
        except Exception:
            return ""

    @staticmethod
    def _is_paused(torrent: Any, dl_type: Optional[str]) -> bool:
        state = FreePromoGuard._get_state(torrent, dl_type)
        if dl_type == "qbittorrent":
            return state in _QB_PAUSED_STATES
        return state == _TR_PAUSED_STATUS

    @staticmethod
    def _is_complete(torrent: Any, dl_type: Optional[str]) -> bool:
        """任务是否已 100% 完成（做种/已完成）。"""
        try:
            if dl_type == "qbittorrent":
                progress = torrent.get("progress") or 0
                return float(progress) >= 1
            percent = getattr(torrent, "percent_done", None)
            return percent is not None and float(percent) >= 1
        except Exception:
            return False

    def _pick_tags(self, torrent: Any, dl_type: Optional[str]) -> List[str]:
        """读取任务标签。"""
        try:
            if dl_type == "qbittorrent":
                return [t.strip() for t in str(torrent.get("tags") or "").split(",") if t.strip()]
            return list(getattr(torrent, "labels", None) or [])
        except Exception:
            return []

    @staticmethod
    def _get_limits(torrent: Any, dl_type: Optional[str]) -> Tuple[float, float]:
        """读取任务当前限速（KB/s），读不到返回 (0, 0)。"""
        try:
            if dl_type == "qbittorrent":
                return float(torrent.get("dl_limit") or 0) / 1024, float(torrent.get("up_limit") or 0) / 1024
            dl = getattr(torrent, "download_limit", None)
            if dl is None:
                dl = getattr(torrent, "downloadLimit", 0)
            ul = getattr(torrent, "upload_limit", None)
            if ul is None:
                ul = getattr(torrent, "uploadLimit", 0)
            return float(dl or 0), float(ul or 0)
        except Exception:
            return 0.0, 0.0

    # ------------------------------------------------------------------
    # 事件：下载添加（可拿到完整促销信息）
    # ------------------------------------------------------------------
    @eventmanager.register(EventType.DownloadAdded)
    def on_download_added(self, event: Event) -> None:
        """下载任务添加后，按促销状态立刻套用规则表。"""
        if not self.get_state() or not event.event_data:
            return
        try:
            data = event.event_data
            _hash = data.get("hash")
            downloader = data.get("downloader")
            context = data.get("context")
            if not _hash or not downloader or not context:
                return
            service = self._services.get(downloader)
            if not service:
                return
            info = getattr(context, "torrent_info", None)
            if not info:
                return
            dl = getattr(info, "downloadvolumefactor", None)
            ul = getattr(info, "uploadvolumefactor", None)
            freedate = getattr(info, "freedate", None)
            self._store_record(service.name, _hash, dl, ul, freedate)
            self._apply_for_hash(service, _hash, reason="下载添加")
        except Exception as err:
            logger.error(f"【促销守卫】处理下载添加事件失败：{err}")

    # ------------------------------------------------------------------
    # 定时巡检：批量判定未完成任务
    # ------------------------------------------------------------------
    def patrol(self, minutes: int = None) -> None:
        """定时巡检所有生效下载器。"""
        if not self.get_state():
            return
        services = self._services
        if not services:
            return
        for service in services.values():
            try:
                self._patrol_service(service)
            except Exception as err:
                logger.error(f"【促销守卫】巡检下载器 {service.name} 失败：{err}")

    def _patrol_service(self, service: ServiceInfo) -> None:
        instance = service.instance
        try:
            torrents, err = instance.get_torrents()
        except Exception as e:
            logger.error(f"【促销守卫】读取下载器 {service.name} 任务失败：{e}")
            return
        if err or torrents is None:
            return
        for torrent in torrents:
            _hash = self._get_hash(torrent, service.type)
            if not _hash:
                continue
            try:
                self._apply_one(service, torrent, _hash, reason="定时巡检")
            except Exception as err:
                logger.error(f"【促销守卫】处理任务 {_hash} 失败：{err}")

    # ------------------------------------------------------------------
    # 促销记录
    # ------------------------------------------------------------------
    def _store_record(self, downloader: str, _hash: str, dl: Any, ul: Any,
                      freedate: Optional[str]) -> None:
        with self._lock:
            self._records[f"{downloader}:{_hash}"] = {
                "downloader": downloader,
                "hash": _hash,
                "dl_factor": dl,
                "ul_factor": ul,
                "freedate": freedate,
                "ts": datetime.now(timezone.utc).isoformat(),
            }
            self.save_data("records", self._records)

    def _record_promo(self, downloader: str, _hash: str) -> Optional[Tuple[Optional[Any], Optional[Any]]]:
        """按记录返回 (dl_factor, ul_factor)，考虑 freedate 到期。无记录返回 None。"""
        rec = self._records.get(f"{downloader}:{_hash}")
        if not rec:
            return None
        dl = rec.get("dl_factor")
        ul = rec.get("ul_factor")
        freedate = rec.get("freedate")
        if freedate and self._is_expired(freedate):
            # 到期 → 视为无促销
            return 1.0, ul
        return dl, ul

    @staticmethod
    def _is_expired(freedate: Optional[str]) -> bool:
        """判断 freedate 是否已过期。"""
        if not freedate:
            return False
        try:
            fd = datetime.fromisoformat(str(freedate).replace("Z", "+00:00"))
            if fd.tzinfo is None:
                fd = fd.replace(tzinfo=timezone.utc)
            return fd <= datetime.now(timezone.utc)
        except Exception:
            return False

    def _lookup_promo(self, service: ServiceInfo, torrent: Any, _hash: str) -> Optional[Tuple[Any, Any]]:
        """兜底：从站点种子列表按大小反查促销信息。"""
        try:
            from app.chain.torrents import TorrentsChain
            from app.sdk.network import SitesHelper
            from app.sdk.utilities import StringUtils

            trackers = self._get_trackers(torrent, service.type)
            if not trackers:
                return None
            indexers = SitesHelper().get_indexers() or []
            site_domain = None
            for ix in indexers:
                d = ix.get("domain")
                if not d:
                    continue
                reg = StringUtils.get_url_domain(d)
                for tr in trackers:
                    tr_reg = StringUtils.get_url_domain(tr) or ""
                    if tr_reg and (tr_reg == reg or tr_reg.endswith("." + reg) or reg.endswith("." + tr_reg)):
                        site_domain = d
                        break
                if site_domain:
                    break
            if not site_domain:
                return None
            browse_domain = StringUtils.get_url_domain(site_domain) or site_domain
            site_torrents = TorrentsChain().browse(domain=browse_domain) or []
            size = self._get_size(torrent, service.type)
            if size is None:
                return None
            for st in site_torrents:
                try:
                    if st.size and int(st.size) == int(size):
                        dl = getattr(st, "downloadvolumefactor", None)
                        ul = getattr(st, "uploadvolumefactor", None)
                        self._store_record(service.name, _hash, dl, ul,
                                           getattr(st, "freedate", None))
                        return dl, ul
                except Exception:
                    continue
        except Exception as err:
            logger.debug(f"【促销守卫】反查促销信息失败：{err}")
        return None

    @staticmethod
    def _get_trackers(torrent: Any, dl_type: Optional[str]) -> List[str]:
        try:
            if dl_type == "qbittorrent":
                tracker = torrent.get("tracker")
                return [tracker] if tracker else []
            return [t.announce for t in (getattr(torrent, "trackers", None) or [])
                    if getattr(t, "announce", None)]
        except Exception:
            return []

    @staticmethod
    def _get_size(torrent: Any, dl_type: Optional[str]) -> Optional[int]:
        try:
            if dl_type == "qbittorrent":
                return int(torrent.get("size"))
            return int(getattr(torrent, "total_size", 0)) or None
        except Exception:
            return None

    # ------------------------------------------------------------------
    # 规则匹配
    # ------------------------------------------------------------------
    @staticmethod
    def _promo_matches(rule_promo: str, promo: str) -> bool:
        """规则中的促销写法与任务的促销标签是否匹配。支持 * 与 折扣 通配。"""
        if rule_promo in (PROMO_ANY, None):
            return True
        if rule_promo == promo:
            return True
        if rule_promo == PROMO_DISCOUNT_ANY:
            # 折扣：任何 0<dl<1 的促销标签（如 50%、2X 50%）
            return promo.endswith("%")
        return False

    @staticmethod
    def match_rule(rules: List[Dict[str, Any]], promo: str, state: str) -> Optional[Dict[str, Any]]:
        """从上到下匹配第一条规则。promo/state 为规范标签。"""
        for rule in rules or []:
            if not FreePromoGuard._promo_matches(rule.get("promo"), promo):
                continue
            rs = rule.get("state")
            if rs not in ("*", None, state):
                continue
            return rule
        return None

    @staticmethod
    def _state_kind(torrent: Any, dl_type: Optional[str]) -> str:
        return STATE_FINISHED if FreePromoGuard._is_complete(torrent, dl_type) else STATE_UNFINISHED

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    def _apply_for_hash(self, service: ServiceInfo, _hash: str, reason: str = "") -> None:
        """按 hash 读取任务并套用规则（事件触发时使用）。"""
        try:
            torrents, err = service.instance.get_torrents(ids=[_hash])
            if err or not torrents:
                return
            self._apply_one(service, torrents[0], _hash, reason=reason)
        except Exception as err:
            logger.error(f"【促销守卫】处理任务 {_hash} 失败：{err}")

    def _apply_one(self, service: ServiceInfo, torrent: Any, _hash: str, reason: str = "") -> None:
        """对一个任务：计算促销标签 + 状态 → 匹配规则 → 执行动作。"""
        dl_type = service.type
        # 1) 促销标签
        promo_pair = self._record_promo(service.name, _hash)
        if promo_pair is None:
            promo_pair = self._lookup_promo(service, torrent, _hash)
        if promo_pair is not None:
            dl, ul = promo_pair
            promo = self.promo_label(dl, ul)
        else:
            promo = None  # 未知促销

        # 2) 任务状态
        state = self._state_kind(torrent, dl_type)

        # 3) 打促销标签（可选）
        if self._tag_torrents and promo is not None:
            self._apply_promo_tag(service, torrent, promo)

        # 4) 规则匹配（促销未知时按 无促销 处理，但最好不要误判 → 跳过）
        if promo is None:
            return
        rule = self.match_rule(self._rules, promo, state)
        if not rule:
            return
        action = rule.get("action")
        if action == ACTION_SKIP:
            return
        if action == ACTION_START:
            self._do_start(service, torrent, _hash, promo, state, reason)
        elif action == ACTION_PAUSE:
            self._do_pause(service, torrent, _hash, promo, state, reason)
        elif action == ACTION_LIMIT:
            self._do_limit(service, torrent, _hash, promo, state,
                           float(rule.get("dl_limit") or 0), float(rule.get("ul_limit") or 0), reason)

    def _do_start(self, service, torrent, _hash, promo, state, reason):
        if self._is_paused(torrent, service.type):
            service.instance.start_torrents(ids=[_hash])
            logger.info(f"【促销守卫】{service.name} {_hash[:12]} [{promo}/{state}] 开始（{reason}）")
            self._notify_action(f"{service.name} {_hash[:12]} [{promo}/{state}] → 已开始")

    def _do_pause(self, service, torrent, _hash, promo, state, reason):
        if not self._is_paused(torrent, service.type):
            service.instance.stop_torrents(ids=[_hash])
            logger.info(f"【促销守卫】{service.name} {_hash[:12]} [{promo}/{state}] 暂停（{reason}）")
            self._notify_action(f"{service.name} {_hash[:12]} [{promo}/{state}] → 已暂停")

    def _do_limit(self, service, torrent, _hash, promo, state, dl_limit, ul_limit, reason):
        cur_dl, cur_ul = self._get_limits(torrent, service.type)
        if abs(cur_dl - dl_limit) < 1 and abs(cur_ul - ul_limit) < 1:
            return  # 已经是目标限速
        try:
            service.instance.change_torrent(hash_string=_hash,
                                            download_limit=dl_limit or 0,
                                            upload_limit=ul_limit or 0)
            logger.info(f"【促销守卫】{service.name} {_hash[:12]} [{promo}/{state}] 限流 ↓{dl_limit} ↑{ul_limit} KB/s（{reason}）")
            self._notify_action(f"{service.name} {_hash[:12]} [{promo}/{state}] → 限流 ↓{dl_limit} ↑{ul_limit} KB/s")
        except Exception as err:
            logger.error(f"【促销守卫】限流失败 {_hash}：{err}")

    def _apply_promo_tag(self, service: ServiceInfo, torrent: Any, promo: str) -> None:
        """给任务打促销标签（使用宿主的标签 API）。"""
        try:
            label = f"{self._tag_prefix}{promo}"
            existing = self._pick_tags(torrent, service.type)
            if label in existing:
                return
            if service.type == "qbittorrent":
                service.instance.set_torrents_tag(ids=[self._get_hash(torrent, service.type)],
                                                  tags=[label])
            else:
                service.instance.set_torrent_tag(ids=[self._get_hash(torrent, service.type)],
                                                 tags=[label], org_tags=existing)
        except Exception as err:
            logger.error(f"【促销守卫】打促销标签失败：{err}")

    def _notify_action(self, text: str) -> None:
        """发送动作通知（按配置）。"""
        if not self._notify:
            return
        try:
            self.post_message(mtype=MessageType.Plugin, title=self.plugin_name, text=text)
        except Exception as err:
            logger.error(f"【促销守卫】发送通知失败：{err}")
