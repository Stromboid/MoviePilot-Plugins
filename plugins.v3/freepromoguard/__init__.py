"""
FreePromoGuard —— 促销守卫（MoviePilot V3 插件）

按 PT 站点的促销状态控制下载任务：
- 免费（downloadvolumefactor == 0）→ 自动开始下载；
- 非免费（原价 / 折扣 / 促销到期）→ 自动暂停；
- 仅处理未完成（< 100%）的任务，已完成的做种任务不做状态改动。

数据来源：
1. DownloadAdded 事件中的 context.torrent_info（含 downloadvolumefactor / uploadvolumefactor / freedate）；
2. 兜底：站点种子列表 TorrentsChain.browse，按种子大小反查促销信息；
3. 到期判断：记录 freedate，到期后按非免费处理。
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


class FreePromoGuard(_PluginBase):
    # 插件基础信息（与 package.v3.json 保持一致）
    plugin_name = "促销守卫"
    plugin_desc = "PT 免费促销自动开始下载，非免费自动暂停；限时促销到期自动暂停，促销恢复自动开始。"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.0.0"
    plugin_author = "Stromboid"
    author_url = "https://github.com/Stromboid"
    plugin_config_prefix = "freepromoguard_"
    plugin_order = 18
    auth_level = 1

    # 插件配置
    _enabled = False
    _notify = False
    _downloaders: List[str] = []
    _only_tag: Optional[str] = None
    _protect_uploading = True
    _interval_minutes = 10

    # 运行状态：key = "downloader:hash" -> 记录（含促销系数、freedate）
    _records: Dict[str, Dict[str, Any]] = {}
    _lock = Lock()

    def __init__(self) -> None:
        super().__init__()
        self._records = {}

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """读取配置，建立本次运行状态；允许重复调用。"""
        config = config or {}
        self._enabled = bool(config.get("enabled"))
        self._notify = bool(config.get("notify"))
        self._downloaders = list(config.get("downloaders") or [])
        self._only_tag = (config.get("only_tag") or "").strip() or None
        self._protect_uploading = bool(config.get("protect_uploading", True))
        try:
            self._interval_minutes = max(1, int(config.get("interval_minutes") or 10))
        except (TypeError, ValueError):
            self._interval_minutes = 10
        self._records = self.get_data("records") or {}
        if not isinstance(self._records, dict):
            self._records = {}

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
    # 配置表单
    # ------------------------------------------------------------------
    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回配置表单及默认值。"""
        downloader_items = [
            {"title": cfg.name, "value": cfg.name}
            for cfg in (DownloaderHelper().get_configs() or {}).values()
        ]
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "enabled", "label": "启用插件"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "notify", "label": "发送通知"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "interval_minutes",
                                            "label": "巡检间隔（分钟）",
                                            "type": "number",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "downloaders",
                                            "label": "生效下载器",
                                            "multiple": True,
                                            "chips": True,
                                            "clearable": True,
                                            "items": downloader_items,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "only_tag",
                                            "label": "只处理带此标签的任务（留空=全部）",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "protect_uploading",
                                            "label": "保护已完成（做种中）的任务，不做暂停/开始操作",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "text": "插件会按站点促销状态控制未完成下载任务：免费则自动开始，非免费则自动暂停；限时促销到期后按非免费处理。",
                        },
                    },
                ],
            }
        ], {
            "enabled": False,
            "notify": False,
            "downloaders": [],
            "only_tag": "",
            "protect_uploading": True,
            "interval_minutes": 10,
        }

    def get_page(self) -> List[dict]:
        """返回插件详情页。"""
        return [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": "促销守卫会按站点促销状态自动开始（免费）或暂停（非免费）未完成的下载任务。",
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

    # ------------------------------------------------------------------
    # 事件：下载添加（可拿到完整促销信息）
    # ------------------------------------------------------------------
    @eventmanager.register(EventType.DownloadAdded)
    def on_download_added(self, event: Event) -> None:
        """下载任务添加后，按促销状态立刻决定开始还是暂停。"""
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
            is_free = self._is_dl_free(dl)
            self._store_record(service.name, _hash, dl, ul, freedate)
            self._apply_state(service, _hash, is_free, reason="下载添加")
        except Exception as err:
            logger.error(f"【促销守卫】处理下载添加事件失败：{err}")

    # ------------------------------------------------------------------
    # 定时巡检：批量判定未完成任务
    # ------------------------------------------------------------------
    def patrol(self, minutes: int = None) -> None:
        """定时巡检所有生效下载器的未完成任务。"""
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
            if self._only_tag and self._only_tag not in self._pick_tags(torrent, service.type):
                continue
            # 已完成的任务（做种中）默认不动，避免打断做种
            if self._is_complete(torrent, service.type) and self._protect_uploading:
                continue
            is_free = self._record_is_free(service.name, _hash)
            if is_free is None:
                # 没有记录，尝试兜底反查站点促销信息
                is_free = self._lookup_promo(service, torrent, _hash)
            if is_free is None:
                continue
            self._apply_state(service, _hash, is_free, reason="定时巡检")

    # ------------------------------------------------------------------
    # 促销判定
    # ------------------------------------------------------------------
    @staticmethod
    def _is_dl_free(dl: Any) -> bool:
        """下载倍率为 0 即免费。"""
        try:
            return dl is not None and float(dl) == 0
        except (TypeError, ValueError):
            return False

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

    def _record_is_free(self, downloader: str, _hash: str) -> Optional[bool]:
        """根据已存记录判断是否免费（考虑 freedate 到期）。"""
        rec = self._records.get(f"{downloader}:{_hash}")
        if not rec:
            return None
        dl = rec.get("dl_factor")
        if not self._is_dl_free(dl):
            return False
        freedate = rec.get("freedate")
        if freedate and self._is_expired(freedate):
            return False
        return True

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

    def _lookup_promo(self, service: ServiceInfo, torrent: Any, _hash: str) -> Optional[bool]:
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
                        is_free = self._is_dl_free(dl)
                        self._store_record(service.name, _hash, dl,
                                           getattr(st, "uploadvolumefactor", None),
                                           getattr(st, "freedate", None))
                        return is_free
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
    # 状态动作
    # ------------------------------------------------------------------
    def _apply_state(self, service: ServiceInfo, _hash: str, is_free: bool,
                     reason: str = "") -> None:
        """免费 → 开始；非免费 → 暂停。重复调用幂等：已处于目标状态时不重复操作。"""
        instance = service.instance
        try:
            torrents, err = instance.get_torrents(ids=[_hash])
            if err or not torrents:
                return
            torrent = torrents[0]
            paused = self._is_paused(torrent, service.type)
            if is_free:
                if paused:
                    instance.start_torrents(ids=[_hash])
                    logger.info(f"【促销守卫】{service.name} {_hash[:12]} 免费，已开始（{reason}）")
                    self._notify_action(f"{service.name} {_hash[:12]} 免费 → 已开始（{reason}）")
            else:
                if not paused:
                    instance.stop_torrents(ids=[_hash])
                    logger.info(f"【促销守卫】{service.name} {_hash[:12]} 非免费，已暂停（{reason}）")
                    self._notify_action(f"{service.name} {_hash[:12]} 非免费 → 已暂停（{reason}）")
        except Exception as err:
            logger.error(f"【促销守卫】切换任务状态失败 {_hash}：{err}")

    def _notify_action(self, text: str) -> None:
        """发送动作通知（按配置）。"""
        if not self._notify:
            return
        try:
            self.post_message(mtype=MessageType.Plugin, title=self.plugin_name, text=text)
        except Exception as err:
            logger.error(f"【促销守卫】发送通知失败：{err}")
