import json
import html
import re
import hashlib
import asyncio
import time
from datetime import datetime
from typing import TYPE_CHECKING, Dict, Any, Optional, List, Union
from inspect import isawaitable
from typing import Any, Awaitable, Callable, Dict, Optional

from astrbot.api import logger
from astrbot.api import AstrBotConfig
import astrbot.api.message_components as Comp

from .api_catalog import api_level
from .request import APIClient, APIErrorResponse
from .sqlite import AsyncSQLiteDB
from .token_pool import (
    SLOT_LV1,
    SLOT_LV2,
    TokenPool,
    is_invalid_token_error,
    nonnegative_int,
    token_error_reason,
)
from .fun_basic import (
    load_template,
    gold_to_parts,
    week_to_num,
    compare_date_str,
    format_time,
    format_remaining,
    format_duration,
    clean_jx3_text,
)

if TYPE_CHECKING:
    from .cache import CacheService


JX3API_BASE_URL = "https://www.jx3api.com"
JX3BOX_ICON_BASE_URL = "https://icon.jx3box.com/icon"


def icon_url(icon: Any) -> str:
    """把 JX3API 返回的图标编号转换为可访问的 JX3BOX 图标地址。"""
    value = str(icon or "").strip()
    if not value:
        return ""
    if value.startswith(("http://", "https://", "data:")):
        return value
    return f"{JX3BOX_ICON_BASE_URL}/{value}.png"


_RAID_QUALITIES = frozenset({1, 2, 3, 4, 5})


def _raid_int(value: Any, default: int = 0) -> int:
    """把副本掉落接口的数字字段转换为整数，无效时回退默认值。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_raid_drop(item: Any) -> Dict[str, Any] | None:
    """归一单个掉落物品，只保留模板需要的名称、图标与品质。"""
    if not isinstance(item, dict):
        return None

    name = str(
        item.get("name")
        or item.get("item_name")
        or item.get("itemName")
        or ""
    ).strip()
    icon = item.get("icon")
    if icon in (None, ""):
        icon = item.get("icon_id") or item.get("iconId") or item.get("iconID") or ""
    quality = _raid_int(item.get("quality"), 0)
    if quality not in _RAID_QUALITIES:
        quality = 0

    return {
        "name": name or "未知物品",
        "icon": icon_url(icon),
        "quality": quality,
    }


def _normalize_raid_boss(item: Any, index: int) -> Dict[str, Any]:
    """归一单个首领及其掉落列表。"""
    boss = item if isinstance(item, dict) else {}
    drops_source = (
        boss.get("drops")
        or boss.get("awards")
        or boss.get("items")
        or []
    )
    if isinstance(drops_source, dict):
        drops_source = [drops_source]
    drops = [
        drop
        for drop in (
            _normalize_raid_drop(entry)
            for entry in drops_source
            if isinstance(entry, dict)
        )
        if drop is not None
    ]

    raw_index = (
        boss.get("boss_index")
        if boss.get("boss_index") is not None
        else boss.get("index")
    )
    boss_index = _raid_int(raw_index, index)
    if boss_index <= 0:
        boss_index = index

    name = str(
        boss.get("name")
        or boss.get("boss_name")
        or boss.get("bossName")
        or ""
    ).strip()
    raw_count = (
        boss.get("drop_count")
        if boss.get("drop_count") is not None
        else boss.get("count")
    )
    drop_count = max(_raid_int(raw_count, len(drops)), len(drops))

    return {
        "index": boss_index,
        "name": name or f"第 {index} 个首领",
        "drop_count": drop_count,
        "drops": drops,
    }


def _build_raid_reward_data(
    data: Any,
    requested_name: str,
    requested_boss: str,
) -> tuple[Dict[str, Any] | None, str]:
    """把副本掉落与模拟黑本的响应归一成模板数据。"""
    detail = data
    if isinstance(detail, list):
        detail = {"bosses": detail}
    if not isinstance(detail, dict):
        return None, "未获取到副本掉落数据"

    if not any(key in detail for key in ("bosses", "drops", "awards", "data")):
        message = str(detail.get("msg") or detail.get("message") or "").strip()
        if message:
            return None, message

    has_dungeon_meta = any(
        key in detail
        for key in ("map_id", "boss_count", "total_drops", "modes")
    )

    bosses_source = detail.get("bosses")
    if not isinstance(bosses_source, list) or not bosses_source:
        if isinstance(detail.get("drops") or detail.get("awards"), list):
            bosses_source = [detail]
        elif isinstance(detail.get("data"), list):
            bosses_source = detail["data"]
        else:
            bosses_source = []

    all_bosses = [
        _normalize_raid_boss(item, index)
        for index, item in enumerate(bosses_source, 1)
        if isinstance(item, dict)
    ]
    if not all_bosses:
        return None, "未获取到副本掉落数据"

    bosses = all_bosses
    if requested_boss and len(all_bosses) > 1:
        matched = [
            item
            for item in all_bosses
            if requested_boss in item["name"] or item["name"] in requested_boss
        ]
        if not matched:
            return None, f"未找到首领：{requested_boss}"
        bosses = matched

    modes = []
    for mode_item in detail.get("modes") or []:
        if isinstance(mode_item, dict):
            mode_name = str(mode_item.get("mode") or "").strip()
        else:
            mode_name = str(mode_item or "").strip()
        if not mode_name:
            continue
        modes.append(
            {
                "mode": mode_name,
                "map_id": (
                    mode_item.get("map_id")
                    if isinstance(mode_item, dict)
                    else None
                ),
            }
        )

    dungeon_name = (
        str(detail.get("name") or "").strip() if has_dungeon_meta else ""
    )
    if not dungeon_name:
        dungeon_name = requested_name or "当季团队秘境"

    display_drop_count = sum(len(item["drops"]) for item in bosses)
    total_drops = _raid_int(
        detail.get("total_drops"),
        sum(len(item["drops"]) for item in all_bosses),
    )

    return {
        "dungeon_name": dungeon_name,
        "mode": str(detail.get("mode") or "").strip(),
        "version": str(detail.get("version") or "").strip(),
        "class_name": str(detail.get("class_name") or "").strip(),
        "map_id": detail.get("map_id"),
        "boss_count": _raid_int(detail.get("boss_count"), len(all_bosses)),
        "total_drops": total_drops,
        "displayed_boss_count": len(bosses),
        "displayed_drop_count": display_drop_count,
        "filtered_boss": requested_boss,
        "modes": modes,
        "bosses": bosses,
    }, ""

ROLE_RANK_NAMES = {
    "名士五十强",
    "老江湖五十强",
    "兵甲藏家五十强",
    "名师五十强",
    "恶人英雄五十强",
    "浩气英雄五十强",
    "薪火相传五十强",
    "庐园广记一百强",
    "恶人后勤一百强",
    "浩气后勤一百强",
    "本周恶人一百强",
    "本周浩气一百强",
}
TONG_RANK_NAMES0 = {
    "赛季恶人五十强",
    "赛季浩气五十强",
    "本周恶人五十强",
    "本周浩气五十强",
}
TONG_RANK_NAMES1 = {
    "浩气神兵宝甲五十强",
    "恶人神兵宝甲五十强",
    "浩气爱心帮会五十强",
    "恶人爱心帮会五十强",
}
TONG_RANK_NAMES2 = {
    "上周恶人五十强",
    "上周浩气五十强",
}

GUILD_RANK_OPTIONS = {
    "1": "浩气神兵宝甲五十强",
    "2": "恶人神兵宝甲五十强",
    "3": "浩气爱心帮会五十强",
    "4": "恶人爱心帮会五十强",
}
CAMP_RANK_OPTIONS = {
    "1": "赛季恶人五十强",
    "2": "赛季浩气五十强",
    "3": "上周恶人五十强",
    "4": "上周浩气五十强",
    "5": "本周恶人五十强",
    "6": "本周浩气五十强",
}
ROLE_RANK_OPTIONS = {
    "1": "名士五十强",
    "2": "老江湖五十强",
    "3": "兵甲藏家五十强",
    "4": "名师五十强",
    "5": "恶人英雄五十强",
    "6": "浩气英雄五十强",
    "7": "薪火相传五十强",
    "8": "庐园广记一百强",
    "9": "恶人后勤一百强",
    "10": "浩气后勤一百强",
    "11": "本周恶人一百强",
    "12": "本周浩气一百强",
}

CASTLE_RANK_OPTIONS = {
    "1": "不空关",
    "2": "世外坡",
    "3": "凛风堡",
    "4": "凤鸣堡",
    "5": "千岩关",
    "6": "卧龙坡",
    "7": "啖杏林",
    "8": "大理山城",
    "9": "惊虬谷",
    "10": "扶风郡",
    "11": "日月崖",
    "12": "枫湖寨",
    "13": "武王城",
    "14": "澜沧城",
    "15": "激流坞",
    "16": "烈日岗",
    "17": "盘龙坞",
    "18": "神池岭",
    "19": "秋雨堡",
    "20": "红莲岗",
    "21": "逐鹿坪",
    "22": "金门关",
    "23": "霜戈堡",
    "24": "青云坞",
    "25": "飞沙关",
    "26": "龙门镇",
}

BATTLE_RANK_OPTIONS = {
    "1": "绝境名士录",
    "2": "龙门天命榜",
    "3": "荒漠霸王榜",
    "4": "独步尊者榜",
    "5": "喋血枭雄录",
    "6": "佛系圣手榜",
    "7": "瀚海兵甲榜",
}

FORCE_NAMES = {
    1: "少林",
    2: "万花",
    3: "天策",
    4: "纯阳",
    5: "七秀",
    6: "五毒",
    7: "唐门",
    8: "藏剑",
    9: "丐帮",
    10: "明教",
    21: "苍云",
    22: "长歌",
    23: "霸刀",
    24: "蓬莱",
    25: "凌雪",
    211: "衍天",
    212: "药宗",
    213: "刀宗",
    214: "万灵",
    215: "段氏",
    221: "无相",
}

CAMP_NAMES = {
    0: "中立",
    1: "浩气盟",
    2: "恶人谷",
}

_RANK_ITEM_FIELDS = (
    ("szName", "name"),
    ("szForceName", "forceName"),
    ("szCampName", "campName"),
    ("szTongName", "tongName"),
    ("szMasterName", "masterName"),
    ("szCastleName", "castleName"),
    ("nLevel", "level"),
    ("nScore", "totalScore"),
    ("nTotalScore", "totalScore"),
    ("nTitlePoint", "titlePoint"),
    ("nMemberCount", "memberCount"),
    ("nMaxMemberCount", "maxMemberCount"),
    ("nMaxLimit", "maxLimit"),
)


def normalize_rank_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """把榜单接口的缩写字段转换为模板使用的字段名。"""
    normalized = dict(item)
    for source, target in _RANK_ITEM_FIELDS:
        if target not in normalized and source in item:
            normalized[target] = item[source]
    return normalized


def select_rank_group(data: Any, server: str) -> Dict[str, Any] | None:
    """从按区服分组的榜单响应中选出本次查询的区服。"""
    if isinstance(data, list):
        groups = [item for item in data if isinstance(item, dict)]
        if groups and not any(isinstance(item.get("data"), list) for item in groups):
            return {"data": groups}
    elif isinstance(data, dict):
        groups = [data]
    else:
        return None

    if not groups:
        return None

    target = str(server or "").strip()
    if target and target not in {"全区", "全服"}:
        for group in groups:
            if str(group.get("server") or "").strip() == target:
                return group
    return groups[0]


class JX3APIService:
    def __init__(
        self,
        config: AstrBotConfig,
        sqlite: AsyncSQLiteDB,
        cache: Optional["CacheService"] = None,
    ):
        # 引用插件配置文件
        self._config = config
        # 仅显式配置为 false 时关闭证书验证，旧配置默认安全开启。
        self._api: APIClient = APIClient(
            ssl_verify=self._config.get("tls_verify", True) is not False
        )
        # 引用sqlite
        self._sql_db = sqlite
        self._cache = cache
        self._server_search_misses: dict[str, float] = {}
        self._token_stats_cache: dict[str, tuple[float, Dict[str, Any]]] = {}
        self._token_stats_locks: dict[str, asyncio.Lock] = {}
        # 按接口等级选择 LV1 / LV2 令牌，并在失效时自动回退。
        self._tokens = TokenPool(self._config)
        # 获取配置中的 ticket
        self.ticket = self._config.get("jx3api_ticket", "")
        if self.ticket == "":
            logger.warning("获取配置ticket失败，请正确填写ticket,否则部分功能无法正常使用")
        else:
            logger.debug("获取配置ticket成功。")


    async def close(self):
        """释放底层 APIClient 资源"""
        if self._api:
            await self._api.close()

    async def server_list(self, force_refresh: bool = False) -> list[str]:
        """获取当前有效区服名称，供 WebUI 区服下拉框使用。"""
        data, _ = await self._cached_request(
            "/server/status/check",
            {"server": "", "type": 0},
            force_refresh=force_refresh,
        )
        if not isinstance(data, list):
            return []
        return sorted(
            {
                str(item.get("server") or "").strip()
                for item in data
                if isinstance(item, dict) and item.get("server")
            }
        )

    async def server_search(self, value: str) -> Optional[str]:
        """通过官方接口把区服名、别名或次服名解析为标准区服名。

        Args:
            value: 用户输入的主服名、玩家别名或次服名。

        Returns:
            官方标准区服名；查询失败或服务器不存在时返回 ``None``。

        失败结果在进程内短暂缓存，避免同一会话在绑定区服后反复用角色名
        触发无效的区服查询。
        """
        keyword = str(value or "").strip()
        if not keyword:
            return None

        cache_key = keyword.casefold()
        now = time.monotonic()
        miss_until = self._server_search_misses.get(cache_key)
        if miss_until is not None and miss_until > now:
            return None

        data, _ = await self._cached_request(
            "/server/search",
            {"server": keyword},
        )
        if isinstance(data, dict):
            server = str(data.get("server") or "").strip()
            if server:
                self._server_search_misses.pop(cache_key, None)
                return server

        if isinstance(data, APIErrorResponse) and data.code in {400, "400", 404, "404"}:
            if len(self._server_search_misses) >= 1024:
                self._server_search_misses = {
                    key: expires
                    for key, expires in self._server_search_misses.items()
                    if expires > now
                }
            self._server_search_misses[cache_key] = now + 300
        return None

    async def token_stats(self) -> Dict[str, Dict[str, Any]]:
        """读取 LV1、LV2 两个令牌档位的统计与有效状态。

        Returns:
            以 ``lv1``、``lv2`` 为键的统计字典；未配置的档位只包含
            ``{"configured": False}``。结果短时内存复用，避免 WebUI
            刷新与保存配置时重复请求。
        """
        lv1, lv2 = await asyncio.gather(
            self._token_slot_stats(SLOT_LV1),
            self._token_slot_stats(SLOT_LV2),
        )
        return {SLOT_LV1: lv1, SLOT_LV2: lv2}

    async def validate_tokens(self) -> Dict[str, Dict[str, Any]]:
        """启动时校验两个令牌，并按约定输出失效警告。"""
        return await self.token_stats()

    @staticmethod
    def _token_cache_key(token: str) -> str:
        """令牌统计缓存的键；避免在内存索引中直接保存明文令牌。"""
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    async def _token_slot_stats(self, name: str) -> Dict[str, Any]:
        """读取并应用单个令牌档位的统计状态。"""
        slot = self._tokens.slot(name)
        if not slot.configured:
            return {"configured": False}

        key = self._token_cache_key(slot.token)
        now = time.monotonic()
        cached = self._token_stats_cache.get(key)
        if cached and cached[0] > now:
            result = dict(cached[1])
            self._tokens.apply_stats(name, result)
            return result

        lock = self._token_stats_locks.setdefault(key, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            cached = self._token_stats_cache.get(key)
            if cached and cached[0] > now:
                result = dict(cached[1])
            else:
                result = await self._fetch_token_stats(slot.token)
                if result.get("valid") is not None:
                    self._token_stats_cache[key] = (now + 30, dict(result))
                # 插件运行期间令牌不会频繁变化，顺手清理过期项。
                cutoff = time.monotonic()
                self._token_stats_cache = {
                    token_key: item
                    for token_key, item in self._token_stats_cache.items()
                    if item[0] > cutoff
                }

        self._tokens.apply_stats(name, result)
        return dict(result)

    async def _fetch_token_stats(self, token: str) -> Dict[str, Any]:
        """查询指定 JX3API 令牌的等级、用量及有效状态。"""
        result: Dict[str, Any] = {
            "configured": True,
            "level": None,
            "used": None,
            "remaining": None,
            "valid": None,
            "reason": "",
        }
        if not token:
            return {"configured": False}

        try:
            data = await self._api.post(
                f"{JX3API_BASE_URL}/token/stats",
                data={"token": token},
                out_key="data",
                success_codes=(200, "200"),
                return_error=True,
            )
        except Exception as exc:
            logger.warning(f"查询 JX3API 令牌统计失败: {type(exc).__name__}")
            result["reason"] = "网络请求失败"
            return result

        if isinstance(data, APIErrorResponse):
            logger.debug(f"JX3API 令牌统计返回错误: code={data.code}")
            result["valid"] = False
            result["reason"] = data.message or "令牌校验未通过"
            return result
        if not isinstance(data, dict):
            result["reason"] = "接口未返回统计数据"
            return result

        valid = data.get("valid")
        result.update(
            level=nonnegative_int(data.get("level")),
            used=nonnegative_int(data.get("used")),
            remaining=nonnegative_int(data.get("remaining")),
            valid=valid if isinstance(valid, bool) else None,
        )
        return result


    def _init_return_data(self) -> Dict[str, Any]:
            """初始化标准的返回数据结构"""
            return {
                "code": 0,
                "msg": "功能函数未执行",
                "data": {},
                "temp": "",
                "icons": {}
            }


    async def _base_request(
        self,
        api_path: str,
        params: Optional[Dict[str, Any]] = None,
        out: Optional[str] = "data",
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
    ) -> Optional[Any]:
        """
        基础请求封装，处理配置获取和API调用。
        """
        try:
            if not self._api:
                logger.error("API client is not initialized")
                return None

            base_url = JX3API_BASE_URL
            api_url = base_url + api_path
            request_kwargs: Dict[str, Any] = {
                "out_key": out,
                "success_codes": (200, "200"),
                "return_error": True,
            }
            if headers:
                request_kwargs["headers"] = headers
            if method.upper() == "POST":
                data = await self._api.post(
                    api_url, data=params, **request_kwargs
                )
            else:
                data = await self._api.get(
                    api_url, params=params, **request_kwargs
                )

            if not data:
                logger.warning(f"获取接口信息失败或返回空数据: {api_url}")

            return data

        except Exception as e:
            logger.error(f"基础请求调用出错 ({api_path}): {e}")
            return None

    @staticmethod
    def _is_cacheable_response(data: Any) -> bool:
        return bool(data) and not isinstance(data, APIErrorResponse)

    async def _cached_request(
        self,
        api_path: str,
        params: Optional[Dict[str, Any]] = None,
        out: Optional[str] = "data",
        force_refresh: bool = False,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        token_in_header: bool = False,
    ) -> tuple[Any, dict[str, Any]]:
        """按接口等级选择令牌并请求接口。

        Args:
            api_path: JX3API 接口路径，用于查询所需令牌等级。
            params: 业务参数；调用方无需传 ``token``。
            out: 响应中需要提取的字段。
            force_refresh: 是否忽略接口缓存。
            method: HTTP 方法。
            headers: 额外请求头。
            token_in_header: 为 ``True`` 时把令牌放入请求头而不是查询参数。

        Returns:
            接口数据与缓存元数据。LV1 令牌失效时会自动改用 LV2 令牌重试。
        """
        level = api_level(api_path)
        # LV0 为免费接口，官方文档不要求令牌；TokenPool 对 LV0 返回空值。
        token = self._tokens.token_for(level)
        data, metadata = await self._perform_cached_request(
            api_path,
            params,
            out,
            force_refresh,
            method,
            headers,
            token,
            token_in_header,
        )

        if token and isinstance(data, APIErrorResponse) and is_invalid_token_error(data):
            self._tokens.mark_token_invalid(token, token_error_reason(data))
            fallback = self._tokens.fallback_token(level, token)
            if fallback:
                logger.info(
                    f"{api_path} 的 LV1 令牌不可用，改用 LV2 令牌重试"
                )
                return await self._perform_cached_request(
                    api_path,
                    params,
                    out,
                    force_refresh,
                    method,
                    headers,
                    fallback,
                    token_in_header,
                )
        return data, metadata

    async def _perform_cached_request(
        self,
        api_path: str,
        params: Optional[Dict[str, Any]],
        out: Optional[str],
        force_refresh: bool,
        method: str,
        headers: Optional[Dict[str, str]],
        token: str,
        token_in_header: bool,
    ) -> tuple[Any, dict[str, Any]]:
        """注入令牌后执行一次带缓存的接口请求。"""
        request_params = {
            key: value
            for key, value in (params or {}).items()
            if str(key).lower() != "token"
        }
        request_headers = {
            key: value
            for key, value in (headers or {}).items()
            if str(key).lower() != "token"
        }
        if token:
            if token_in_header:
                request_headers["token"] = token
            else:
                request_params["token"] = token

        if not self._cache:
            return await self._base_request(
                api_path, request_params, out, method, request_headers
            ), {
                "endpoint": api_path,
                "hit": False,
                "stale": False,
                "ttl_seconds": 0,
            }

        cache_params = dict(request_params)
        credential_values = [
            str(value)
            for key, value in request_params.items()
            if str(key).lower() in {"token", "ticket"} and value
        ]
        credential_values.extend(
            str(value)
            for key, value in request_headers.items()
            if str(key).lower() in {"token", "ticket"} and value
        )
        if credential_values:
            cache_params["__credential_scope"] = hashlib.sha256(
                "|".join(credential_values).encode("utf-8")
            ).hexdigest()

        try:
            return await self._cache.request_api(
                api_path,
                cache_params,
                lambda: self._base_request(
                    api_path, request_params, out, method, request_headers
                ),
                self._is_cacheable_response,
                force_refresh=force_refresh,
            )
        except Exception as exc:
            logger.warning(f"接口缓存不可用，直接请求 JX3API endpoint={api_path}: {exc}")
            return await self._base_request(
                api_path, request_params, out, method, request_headers
            ), {
                "endpoint": api_path,
                "hit": False,
                "stale": False,
                "ttl_seconds": 0,
            }


    async def _request_api(
        self,
        path: str,
        params: Dict[str, Any],
        processor: Optional[
            Callable[[Any, Dict[str, Any]], Any | Awaitable[Any]]
        ] = None,
        template: Optional[str] = None,
        token_in_header: bool = False,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """通用接口请求与模板处理。"""
        return_data = self._init_return_data()

        data, cache_metadata = await self._cached_request(
            path,
            params,
            force_refresh=force_refresh,
            token_in_header=token_in_header,
        )
        return_data["_cache"] = cache_metadata
        if isinstance(data, APIErrorResponse):
            return_data["msg"] = data.message or "获取接口信息失败"
            return return_data
        if data is None:
            return_data["msg"] = "获取接口信息失败"
            return return_data

        try:
            await processor(data, return_data)
        except Exception as e:
            logger.exception(f"数据处理时出错: {e}")
            return_data["msg"] = "处理接口返回信息时出错"
            return return_data

        # 处理器没有产出数据时只返回提示文本，避免渲染空页面
        if not return_data["data"]:
            return return_data

        # template 为空时不加载模板
        if template:
            try:
                return_data["temp"] = await load_template(template)
            except FileNotFoundError as e:
                logger.error(f"加载模板失败: {e}")
                return_data["msg"] = "系统错误：模板文件不存在"
                return return_data

        return_data["code"] = 200
        return return_data


    # --- 业务功能函数 ---

    async def helps(self) -> Dict[str, Any]:
        """帮助"""
        return_data = self._init_return_data()

        # 加载模板
        try:
            return_data["temp"] = await load_template("helps.html")
        except FileNotFoundError as e:
            logger.error(f"加载模板失败: {e}")
            return_data["msg"] = "系统错误：模板文件不存在"
            return return_data

        return_data["code"] = 200

        return return_data

    async def richang(self, mode: str, num: int) -> Dict[str, Any]:
        """活动日历"""
        mode = "list" if mode == "list" else "day"
        try:
            num = max(0, min(15, int(num)))
        except (TypeError, ValueError):
            num = 0

        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            if mode == "list":
                today = data.get("today") or {}
                total = data.get("total") or []

                items = [
                    {
                        "en": False,
                        "compare": "",
                        "date": "",
                        "war": "",
                        "battle": "",
                    }
                    for _ in range(week_to_num(today.get("week", "")) or 0)
                ]

                items.extend(
                    {
                        "en": True,
                        "compare": compare_date_str(item.get("date", "")),
                        "date": item.get("date", ""),
                        "war": item.get("war", ""),
                        "battle": item.get("battle", ""),
                    }
                    for item in total
                    if isinstance(item, dict)
                )

                return_data["data"]["items"] = items
                return_data["data"]["today"] = today
                return

            weekly = data.get("weekly") or {}

            return_data["data"] = (
                f"{data.get('date', '')} 星期{data.get('week', '')}\n"
                f"大战：{data.get('war', '')}\n"
                f"战场：{data.get('battle', '')}\n"
                f"阵营：{data.get('orecar', '')}\n"
                f"宗门：{data.get('school', '')}\n"
                f"驰援：{data.get('rescue', '')}\n"
                f"【宠物福缘】\n{', '.join(data.get('lucky') or [])}\n"
                f"【家园声望·加倍道具】\n{', '.join(data.get('card') or [])}\n"
                f"【武林通鉴·公共任务】\n{', '.join(weekly.get('conn') or [])}\n"
                f"【武林通鉴·团队秘境】\n{', '.join(weekly.get('raid') or [])}\n"
            )

        return await self._request_api(
            path="/active/calendar",
            params={"mode": mode, "num": num},
            processor=processor,
            template="richangyuche.html" if mode == "list" else None,
        )

    async def xingxiashijian(self,name: str) -> Dict[str, Any]:
        """地图活动"""
        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"]["items"] = data
            return_data["data"]["name"] = name

        return await self._request_api(
            path="/active/celebs",
            params={ "name": name},
            processor=processor,
            template="xingxiashijian.html"
        )

    async def benrichitu(self) -> Dict[str, Any]:
        """本日赤兔"""
        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            if not data or not isinstance(data, list):
                return_data["data"] = "今日赤兔 暂无数据"
                return

            result_lines = ["今日赤兔"]
            for item in data:
                timestamp = format_time(item.get("time"))
                window = item.get("window")
                time_text = (
                    f"{item.get('date') or timestamp[:10]} {window}".strip()
                    if window
                    else timestamp or item.get("date") or "未知"
                )
                result_lines.extend([
                    f"时间：{time_text}",
                    f"区服：{item.get('server') or '未知'}",
                    f"地图：{item.get('mapName') or '未知'}",
                    f"马匹：{item.get('horse') or '赤兔'}",
                    f"状态：{item.get('status') or '未知'}",
                    "",
                ])

            return_data["data"] = "\n".join(result_lines).rstrip()

        return await self._request_api(
            path="/chitu/records",
            params={},
            processor=processor,
            template=""
        )

    async def benzhouchitu(self) -> Dict[str, Any]:
        """本周赤兔"""
        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            if not data or not isinstance(data, list):
                return_data["data"] = "本周赤兔 暂无数据"
                return

            result_lines = ["本周赤兔"]
            for item in data:
                timestamp = format_time(item.get("time"))
                window = item.get("window")
                time_text = (
                    f"{item.get('date') or timestamp[:10]} {window}".strip()
                    if window
                    else timestamp or item.get("date") or "未知"
                )
                result_lines.extend([
                    f"时间：{time_text}",
                    f"区服：{item.get('server') or '未知'}",
                    f"地图：{item.get('mapName') or '未知'}",
                    f"马匹：{item.get('horse') or '赤兔'}",
                    f"状态：{item.get('status') or '未知'}",
                    "",
                ])

            return_data["data"] = "\n".join(result_lines).rstrip()

        return await self._request_api(
            path="/chitu/week/records",
            params={},
            processor=processor,
            template=""
        )

    async def shuma(self,server:str) -> Dict[str, Any]:
        """刷马"""
        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"] = (
                f"【阴山大草原】\n{', '.join(data.get('阴山大草原') or [])}\n"
                f"【鲲鹏岛】\n{', '.join(data.get('鲲鹏岛') or [])}\n"
                f"【黑戈壁】\n{', '.join(data.get('黑戈壁') or [])}\n"
            )

        return await self._request_api(
            path="/ranch/chat",
            params={"server": server},
            processor=processor,
            template=""
        )

    async def machang(self, server: str, expired: int) -> Dict[str, Any]:
        """马场"""
        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            data0 = data.get("data")
            return_data["data"] = (
                f"【区服】：{data.get('server')}\n"
                f"【阴山大草原】\n{', '.join(data0.get('阴山大草原') or [])}\n"
                f"【鲲鹏岛】\n{', '.join(data0.get('鲲鹏岛') or [])}\n"
                f"【黑戈壁】\n{', '.join(data0.get('黑戈壁') or [])}\n"
                f"【龙泉府 / 进图（21:10）】\n{', '.join(data0.get('龙泉府 / 进图（21:10）') or [])}\n"
                f"\n{data.get('note')}\n"
            )

        return await self._request_api(
            path="/ranch/records",
            params={"server": server, "expired": expired},
            processor=processor,
            template=""
        )

    async def yanhuachaxun(self, server: str, name: str, limit: int) -> Dict[str, Any]:
        """烟花记录"""
        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            data = data[:limit]
            for item in data:
                item["time"] = format_time(item.get("time"))

            return_data["data"]["list"] = data

        return await self._request_api(
            path="/firework/records",
            params={"name": name, "server": server},
            processor=processor,
            template="yanhuan.html"
        )

    async def zhanji(self, name: str, server:str, mode:str) -> Dict[str, Any]:
        """战绩"""
        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            performance_key = {
                "22": "2v2",
                "33": "3v3",
                "55": "5v5",
            }.get(str(mode), "3v3")
            data["currentPerformance"] = data["performance"][performance_key]
            return_data["data"] = data

        return await self._request_api(
            path="/arena/recent",
            params={"server": server, "name":name, "mode":mode, "ticket": self.ticket},
            processor=processor,
            template="zhanji.html"
        )

    async def mingjianpaihang(self, limit: str, mode:str) -> Dict[str, Any]:
        """名剑排行"""
        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"]["lists"] = data

        return await self._request_api(
            path="/arena/awesome",
            params={"limit": limit, "mode":mode, "ticket": self.ticket},
            processor=processor,
            template="mingjianpaihang.html"
        )

    async def mingjiantongji(self, mode: str) -> Dict[str, Any]:
        """名剑统计"""
        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"] = {
                "items": data,
                "mode": mode,
                "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }

        return await self._request_api(
            path="/arena/schools",
            params={"mode": mode, "ticket": self.ticket},
            processor=processor,
            template="mingjiantongji.html"
        )

    async def juejingzhanchang_menu(self) -> Dict[str, str]:
        """绝境战场榜选择内容。"""
        return BATTLE_RANK_OPTIONS.copy()

    async def juejingzhanchang_select(self, server: str, selected: Dict[str, Any]) -> Dict[str, Any]:
        """绝境战场次轮：根据榜单名称查询对应榜单。"""
        rank_name = self._selected_name(selected, BATTLE_RANK_OPTIONS)
        if rank_name is None:
            return self._selection_error("无效榜单选项")

        return await self.juejingzhanchang(server, rank_name)

    async def juejingzhanchang(self, server: str, name: str) -> Dict[str, Any]:
        """绝境战场排行。"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            group = select_rank_group(data, server)
            if group is None:
                return_data["msg"] = "未查询到榜单数据"
                return

            raw_items = group.get("data") or []
            if not isinstance(raw_items, list):
                raw_items = []

            items = []
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                items.append(
                    {
                        "name": item.get("szName") or "",
                        "tongName": item.get("szTongName") or "",
                        "forceName": FORCE_NAMES.get(item.get("byForceID"), ""),
                        "matchLevel": item.get("MATCH_LEVEL"),
                        "rounds": item.get("BATTLE_ROUNDS"),
                        "topCount": item.get("TOP_COUNT"),
                        "sumKill": item.get("SUM_KILL_COUNT"),
                        "avgEquipScore": item.get("AVRG_EQUIP_SCORE"),
                    }
                )
            items = items[:50]
            if not items:
                return_data["msg"] = "未查询到榜单数据"
                return

            return_data["data"] = {
                "items": items,
                "name": group.get("label") or name,
                "server": group.get("server") or server or "全区",
                "zone": group.get("zone") or "",
                "update_time": format_time(group.get("time")),
            }

        return await self._request_api(
            path="/rank/battle",
            params={"server": server, "name": name},
            processor=processor,
            template="battle_rank.html",
        )

    async def judiangongxian_menu(self) -> Dict[str, str]:
        """据点贡献榜选择内容。"""
        return CASTLE_RANK_OPTIONS.copy()

    async def judiangongxian_select(self, server: str, selected: Dict[str, Any]) -> Dict[str, Any]:
        """据点贡献榜次轮：根据据点名称查询贡献榜。"""
        castle = self._selected_name(selected, CASTLE_RANK_OPTIONS)
        if castle is None:
            return self._selection_error("无效据点选项")

        return await self.judiangongxian(server, castle)

    async def judiangongxian(self, server: str, name: str) -> Dict[str, Any]:
        """据点贡献榜。"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            group = select_rank_group(data, server)
            if group is None:
                return_data["msg"] = "未查询到榜单数据"
                return

            raw_items = group.get("data") or []
            if not isinstance(raw_items, list):
                raw_items = []

            items = []
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                items.append(
                    {
                        "name": item.get("szName") or "",
                        "tongName": item.get("szTongName") or "",
                        "forceName": FORCE_NAMES.get(item.get("byForceID"), ""),
                        "contribution": item.get("nContribution"),
                    }
                )
            items = items[:50]
            if not items:
                return_data["msg"] = "未查询到榜单数据"
                return

            return_data["data"] = {
                "items": items,
                "name": f"{group.get('label') or name}贡献榜",
                "server": group.get("server") or server or "全区",
                "zone": group.get("zone") or "",
                "update_time": format_time(group.get("time")),
            }

        return await self._request_api(
            path="/rank/castle",
            params={"server": server, "name": name},
            processor=processor,
            template="castle_rank.html",
        )

    async def banghui_rank_menu(self) -> Dict[str, str]:
        """帮会排行榜选择内容。"""
        return GUILD_RANK_OPTIONS.copy()

    async def zhenying_rank_menu(self) -> Dict[str, str]:
        """阵营排行榜选择内容。"""
        return CAMP_RANK_OPTIONS.copy()

    async def geren_rank_menu(self) -> Dict[str, str]:
        """个人排行榜选择内容。"""
        return ROLE_RANK_OPTIONS.copy()

    async def rank_statistical_select(self, server: str, selected: Dict[str, Any],) -> Dict[str, Any]:
        """排行榜次轮：根据单项选择数据查询对应榜单。"""
        rank_name = self._selected_name(
            selected,
            GUILD_RANK_OPTIONS,
            CAMP_RANK_OPTIONS,
            ROLE_RANK_OPTIONS,
        )
        if rank_name is None:
            return self._selection_error("无效排行榜选项")

        return await self.rank_statistical(rank_name, server)

    async def rank_statistical(self, name: str, server: str) -> Dict[str, Any]:
        """排行榜单"""

        if name in ROLE_RANK_NAMES:
            path = "/rank/records"
            template_name = "rank_role.html"
        elif name in TONG_RANK_NAMES0:
            path = "/rank/guild"
            template_name = "rank_tong0.html"
        elif name in TONG_RANK_NAMES1:
            path = "/rank/guild"
            template_name = "rank_tong1.html"
        else:
            path = "/rank/guild"
            template_name = "rank_tong2.html"

        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            group = select_rank_group(data, server)
            if group is None:
                return_data["msg"] = "未查询到榜单数据"
                return

            raw_items = group.get("data") or []
            if not isinstance(raw_items, list):
                raw_items = []
            items = [
                normalize_rank_item(item)
                for item in raw_items
                if isinstance(item, dict)
            ][:50]
            if not items:
                return_data["msg"] = "未查询到榜单数据"
                return

            return_data["data"] = {
                "items": items,
                "server": group.get("server") or server or "全区",
                "rank_name": group.get("label") or group.get("name") or name,
                "update_time": format_time(group.get("time"))
                or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }

        return await self._request_api(
            path=path,
            params={"server": server, "name": name},
            processor=processor,
            template=template_name
        )

    def _selection_error(self, message: str) -> Dict[str, Any]:
        """两轮菜单选择校验失败时的返回结构。"""
        return_data = self._init_return_data()
        return_data["msg"] = message
        return return_data

    @staticmethod
    def _selected_name(selected: Any, *options: Dict[str, str]) -> str | None:
        """取出两轮菜单中唯一的选项名称，并校验它属于给定菜单。"""
        if not isinstance(selected, dict) or len(selected) != 1:
            return None
        name = str(next(iter(selected.values())) or "").strip()
        allowed = {value for option in options for value in option.values()}
        return name if name in allowed else None

    async def shilianpaixing(self, kungfu: str, server: str) -> Dict[str, Any]:
        """试炼之地排行。"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            group = select_rank_group(data, server)
            if group is None:
                return_data["msg"] = "未查询到榜单数据"
                return

            raw_items = group.get("data") or []
            if not isinstance(raw_items, list):
                raw_items = []

            items = []
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                # 试炼之地榜单沿用游戏原始结构：1 角色名、2 最高层数、
                # 3 排名积分、4 装备分数。
                items.append(
                    {
                        "roleName": item.get("1") or "",
                        "maxLevel": item.get("2"),
                        "totalScore": item.get("3"),
                        "equipScore": item.get("4"),
                    }
                )

            if not items:
                return_data["msg"] = "未查询到榜单数据"
                return

            return_data["data"] = {
                "items": items,
                "name": group.get("label") or kungfu,
                "server": group.get("server") or server or "全区",
                "zone": group.get("zone") or "",
                "update_time": format_time(group.get("time")),
            }

        return await self._request_api(
            path="/rank/trials",
            params={"server": server, "kungfu": kungfu},
            processor=processor,
            template="shilianpaixing.html",
        )

    async def wulinzhengba(self, server: str, camp: int = 1) -> Dict[str, Any]:
        """武林争霸赛帮会榜。"""
        camp_names = {1: "浩气盟", 2: "恶人谷"}

        def format_match_time(value: Any) -> str:
            try:
                total_seconds = int(value)
            except (TypeError, ValueError):
                return ""
            if total_seconds < 0:
                return ""

            hours, remainder = divmod(total_seconds, 3600)
            minutes, seconds = divmod(remainder, 60)
            if hours:
                return f"{hours}时{minutes:02d}分{seconds:02d}秒"
            return f"{minutes}分{seconds:02d}秒"

        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            group = select_rank_group(data, server)
            if group is None:
                return_data["msg"] = "未查询到榜单数据"
                return

            raw_items = group.get("data") or []
            if not isinstance(raw_items, list):
                raw_items = []

            group_server = group.get("server") or server or "全区"
            rank_items = []
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                rank_item = normalize_rank_item(item)
                rank_item["tongName"] = item.get("szTongName") or ""
                rank_item["masterName"] = item.get("szMasterName") or ""
                rank_item["serverName"] = group_server
                rank_item["campName"] = CAMP_NAMES.get(item.get("eCamp"), "")
                rank_item["winCount"] = item.get("nWin")
                rank_item["loseCount"] = item.get("nLose")
                rank_item["lastMatchTimeText"] = format_match_time(
                    item.get("nLastMatchTime")
                )
                rank_items.append(rank_item)

            if not rank_items:
                return_data["msg"] = "未查询到榜单数据"
                return

            return_data["data"] = {
                "items": rank_items,
                "name": group.get("label")
                or f"武林争霸·{camp_names.get(camp, '浩气盟')}",
                "server": group_server,
                "zone": group.get("zone") or "",
                "update_time": format_time(group.get("time")),
            }

        return await self._request_api(
            path="/rank/contest",
            params={"server": server, "camp": camp},
            processor=processor,
            template="wulinzhengba.html",
        )

    async def _bounty_rank(
        self,
        server: str,
        rank_name: str,
        show_hostile_count: bool,
    ) -> Dict[str, Any]:
        """处理捕快荣誉和江湖浪客共用的榜单结构。"""

        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            group = select_rank_group(data, server)
            if group is None:
                return_data["msg"] = "未查询到榜单数据"
                return

            raw_items = group.get("data") or []
            if not isinstance(raw_items, list):
                raw_items = []

            items = []
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                normalized = normalize_rank_item(item)
                normalized.setdefault("score", item.get("nScore"))
                normalized.setdefault("customValue0", item.get("dwCustomValue0"))
                normalized.setdefault(
                    "campName", CAMP_NAMES.get(item.get("eCamp"), "")
                )
                normalized.setdefault(
                    "forceName", FORCE_NAMES.get(item.get("dwForceID"), "")
                )
                items.append(normalized)
            items = items[:50]
            if not items:
                return_data["msg"] = "未查询到榜单数据"
                return

            return_data["data"] = {
                "items": items,
                "name": group.get("label") or rank_name,
                "server": group.get("server") or server or "全区",
                "show_hostile_count": show_hostile_count,
                "update_time": format_time(group.get("time")),
            }

        return await self._request_api(
            path="/rank/jianghu",
            params={"server": server, "name": rank_name},
            processor=processor,
            template="bounty_rank.html",
        )

    async def bukairongyu(self, server: str) -> Dict[str, Any]:
        """捕快荣誉榜。"""
        return await self._bounty_rank(
            server=server,
            rank_name="捕快荣誉榜",
            show_hostile_count=False,
        )

    async def jianghulangke(self, server: str) -> Dict[str, Any]:
        """江湖浪客榜。"""
        return await self._bounty_rank(
            server=server,
            rank_name="江湖浪客榜",
            show_hostile_count=True,
        )

    async def kuafumingjian(self, server: str, mode: int = 1) -> Dict[str, Any]:
        """跨服名剑榜。"""
        mode_names = {0: "2v2", 1: "3v3", 2: "5v5"}

        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            group = select_rank_group(data, server)
            if group is None:
                return_data["msg"] = "未查询到榜单数据"
                return

            raw_items = group.get("data") or []
            if not isinstance(raw_items, list):
                raw_items = []

            items = []
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                rank_item = dict(item)
                rank_item["corpsName"] = item.get("szCorpsName") or ""
                rank_item["corpsLevel"] = item.get("nCorpsLevel")
                rank_item["seasonWinCount"] = item.get("dwSeasonWinCount")
                rank_item["seasonLoseCount"] = item.get("dwSeasonLoseCount")
                rank_item["seasonTotalCount"] = item.get("dwSeasonTotalCount")
                rank_item["mobileSeasonWinCount"] = item.get(
                    "dwMobileSeasonWinCount"
                )
                rank_item["mobileSeasonTotalCount"] = item.get(
                    "dwMobileSeasonTotalCount"
                )
                items.append(rank_item)

            if not items:
                return_data["msg"] = "未查询到榜单数据"
                return

            label = str(group.get("label") or "").strip()
            return_data["data"] = {
                "items": items,
                "name": f"跨服名剑 · {label or mode_names.get(mode, '3v3')}",
                "server": group.get("server") or server or "全区",
                "zone": group.get("zone") or "",
                "update_time": format_time(group.get("time")),
            }

        return await self._request_api(
            path="/rank/ladder",
            params={"server": server, "mode": mode},
            processor=processor,
            template="kuafumingjian.html",
        )

    async def juedoutiaozhan(self,server: str,mode: int = 1,) -> Dict[str, Any]:
        """决斗挑战榜。"""
        mode_names = {1: "公开", 2: "私密"}

        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            items = data.get("data") or []
            if not isinstance(items, list):
                items = []

            now_timestamp = int(datetime.now().timestamp())
            rank_items = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                rank_item = dict(item)
                rank_item["name"] = item.get("szName") or item.get("name") or ""
                rank_item["forceName"] = FORCE_NAMES.get(
                    item.get("dwForceID"), ""
                )
                rank_item["money"] = item.get("nMoney", item.get("money", ""))
                rank_item["payerName"] = item.get("szPayerName") or ""
                rank_item["tongName"] = item.get("szTongName") or ""
                timeout_value = item.get("nTimeOut", item.get("timeOut"))
                try:
                    timeout = int(timeout_value)
                except (TypeError, ValueError):
                    remaining_time = ""
                else:
                    remaining_time = (
                        format_remaining(timeout)
                        if timeout > now_timestamp
                        else "已结束"
                    )
                rank_item["remainingTime"] = remaining_time
                rank_items.append(rank_item)

            return_data["data"] = {
                "items": rank_items,
                "name": "决斗挑战榜",
                "server": data.get("server") or server or "全区",
                "mode_name": mode_names[mode],
                "update_time": format_time(data.get("time")),
            }

        return await self._request_api(
            path="/rank/wanted",
            params={"server": server, "mode": mode},
            processor=processor,
            template="juedoutiaozhan.html",
        )

    async def zili_menu(self) -> Dict[str, str]:
        """资历选择内容。"""
        return {
            "1": "总览",
            "2": "杂闻",
            "3": "武学",
            "4": "修为",
            "5": "装备",
            "6": "技艺",
            "7": "阅读",
            "8": "任务",
            "9": "足迹",
            "10": "战斗",
            "11": "声望",
            "12": "秘境",
            "13": "帮会",
            "14": "阵营",
            "15": "节日",
            "16": "活动",
            "17": "风雨江湖路",
            "18": "家园",
            "19": "剑侠录"
        }

    async def zili(self,server: str,name: str,selected: Dict[str, Any],) -> Dict[str, Any]:
        """资历分布"""
        if not isinstance(selected, dict) or len(selected) != 1:
            return_data = self._init_return_data()
            return_data["msg"] = "资历选项数据格式异常"
            return return_data

        selected_name = str(next(iter(selected.values())) or "").strip()
        selected_subclass = "" if selected_name == "总览" else selected_name

        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            statistics = data.get("data") or {}
            categories = statistics.get("total") or {}
            if not isinstance(categories, dict) or not categories:
                raise ValueError("接口未返回资历统计")

            # 查询总览时 total 为“大类 -> 小类 -> 统计”；指定 subclass 后，
            # JX3API 会去掉大类这一层，total 直接变成“小类 -> 统计”。
            data["subclass"] = selected_subclass
            return_data["data"] = data

        return await self._request_api(
            path="/role/achievement",
            params={"server": server,"name": name,"class": 1,"subclass": selected_subclass,},
            processor=processor,
            template="zili.html",
        )

    async def zilipaixing(self,server: str, school: str) -> Dict[str, Any]:
        """资历排行"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"] = {
                "items": data,
                "school": school,
                "server": server,
                "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }

        return await self._request_api(
            path="/school/seniority",
            params= {"server": server,"school": school,"ticket": self.ticket,},
            processor=processor,
            template="zilipaixing.html"
        )

    async def jinjia(self, server: str, limit:str) -> Dict[str, Any]:
        """金价行情"""
        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"]["items"] = data

        return await self._request_api(
            path="/trade/demon",
            params={"server": server, "limit": limit},
            processor=processor,
            template="jinjia.html"
        )

    async def wujia(self, Name: str, server:str) -> Dict[str, Any]:
        """物价查询"""
        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"] = data

        return await self._request_api(
            path="/trade/records",
            params={"name": Name, "server": server},
            processor=processor,
            template="wujia.html"
        )

    async def chengbeng(self, server: str, name: str) -> Dict[str, Any]:
        """配方成本。

        2026-12-05 起接口返回 ``product``/``materials``/``summary`` 结构，
        这里归一化成本页模板使用的字段；缺失的可选字段按空值处理。
        """

        def money(value: Any) -> int:
            try:
                return int(value)
            except (TypeError, ValueError, OverflowError):
                return 0

        def price_item(price: Any) -> Dict[str, Any]:
            """交易行价格；无行情时全部按 0 处理。"""
            if not isinstance(price, dict):
                price = {}
            return {
                "lowestPrice": money(price.get("lowest")),
                "avgPrice": money(price.get("avg")),
                "highestPrice": money(price.get("highest")),
                "sampleSize": money(price.get("sample")),
                "updatedAt": money(price.get("updated_at")),
                "source": price.get("source") or "",
            }

        def tip_text(value: Any) -> str:
            """配方说明是 <text>text="..." font=18</text>，只保留引号内文本。"""
            text = clean_jx3_text(value)
            match = re.search(r'text\s*=\s*"([^"]*)"', text)
            return (match.group(1) if match else text).strip()

        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            if not isinstance(data, dict):
                return_data["msg"] = "配方数据格式异常"
                return

            product = data.get("product")
            if not isinstance(product, dict) or not product:
                return_data["msg"] = "未找到该配方"
                return

            materials = []
            for item in data.get("materials") or []:
                if not isinstance(item, dict):
                    continue

                price_type = str(item.get("price_type") or "")
                price = item.get("price")
                if price_type == "trading":
                    price_value: Any = price_item(price)
                elif price_type == "store":
                    price_value = money(
                        price.get("lowest") if isinstance(price, dict) else price
                    )
                else:
                    price_value = price_item(price) if isinstance(price, dict) else 0

                sources = []
                for source in item.get("sources") or []:
                    if not isinstance(source, dict):
                        continue
                    source_name = str(source.get("name") or "").strip()
                    if source_name and source_name not in sources:
                        sources.append(source_name)

                materials.append(
                    {
                        "name": item.get("name") or "",
                        "iconId": item.get("icon") or 0,
                        "quality": item.get("quality") or 1,
                        "quantity": money(item.get("quantity")),
                        "type": price_type,
                        "price": price_value,
                        "sources": sources,
                    }
                )

            summary = data.get("summary")
            summary = summary if isinstance(summary, dict) else {}
            total = summary.get("total")
            total = total if isinstance(total, dict) else {}
            subtotal = summary.get("subtotal")
            subtotal = subtotal if isinstance(subtotal, dict) else {}

            tip = tip_text(data.get("tip"))

            return_data["data"] = {
                "server": data.get("server") or server,
                "craft": data.get("craft") or "",
                "craftId": data.get("craft_id") or 0,
                "recipeId": data.get("recipe_id") or 0,
                "recipeName": data.get("recipe_name") or "",
                "group": data.get("group") or "",
                "level": money(data.get("level")),
                "exp": money(data.get("exp")),
                "costVigor": money(data.get("vigor")),
                "needExpertise": bool(data.get("need_expertise")),
                "name": product.get("name") or "",
                "iconId": product.get("icon") or 0,
                "quality": product.get("quality") or 1,
                "createItemMin": money(product.get("min_count")),
                "createItemMax": money(product.get("max_count")),
                "createItemIndex": product.get("item_id") or "",
                "tipInfo": [{"text": tip}] if tip else [],
                "price": price_item(product.get("price")),
                "items": materials,
                "materialCount": money(summary.get("material_count"))
                or len(materials),
                "complete": bool(summary.get("complete", True)),
                "total": {
                    "lowestTotal": money(total.get("lowest")),
                    "avgTotal": money(total.get("avg")),
                    "highestTotal": money(total.get("highest")),
                    "subtotalLowest": money(subtotal.get("lowest")),
                    "subtotalAvg": money(subtotal.get("avg")),
                    "subtotalHighest": money(subtotal.get("highest")),
                },
            }

        return await self._request_api(
            path="/trade/manufacture",
            params={"name": name, "server": server},
            processor=processor,
            template="chengbeng.html"
        )

    async def bianhao(self, id: str) -> Dict[str, Any]:
        """编号搜索"""
        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            if not isinstance(data, dict):
                return_data["data"] = "账号角色数据格式错误"
                return

            # 同时兼容完整接口数据和直接传入 data 字段
            data = data.get("data", data)

            if not isinstance(data, dict):
                return_data["data"] = "账号角色数据为空"
                return

            # 将 replyContent 中的 HTML 转换为纯文本
            detail = str(data.get("replyContent") or "")
            detail = re.sub(r"<br\s*/?>", "\n", detail, flags=re.IGNORECASE)
            detail = re.sub(r"<[^>]+>", "", detail)
            detail = html.unescape(detail).strip() or "暂无账号详细信息"

            # 交易状态
            trade_status = {
                1: "公示中",
                2: "出售中",
                3: "出售中",
                4: "已售出",
                5: "已下架",
            }.get(data.get("tradeStatus"), f"状态码 {data.get('tradeStatus', '未知')}")

            # 调价记录，接口中的时间为毫秒时间戳
            update_prices = data.get("updatePrices") or []
            update_price_text = "\n".join(
                f"{index}. {format_time(int(item.get('updateTime') or 0) // 1000)}："
                f"{item.get('updatePrice', 0)} 元"
                for index, item in enumerate(update_prices, start=1)
                if isinstance(item, dict)
            ) or "暂无调价记录"

            return_data["data"] = (
                f"【万宝楼账号】\n"
                f"{data.get('replyTitle') or '暂无标题'}\n\n"

                f"【角色信息】\n"
                f"区服：{data.get('serverName') or '未知'}\n"
                f"角色：{data.get('roleName') or '未知'}\n"
                f"等级：{data.get('roleLevel') or 0}\n"
                f"门派：{data.get('forceName') or '未知'}\n"
                f"体型：{data.get('bodyName') or '未知'}\n"
                f"阵营：{data.get('campName') or '未知'}\n\n"

                f"【账号数据】\n"
                f"装备分数：{data.get('equipScore') or 0}\n"
                f"江湖资历：{data.get('seniorityNum') or 0}\n"
                f"约见次数：{data.get('meetingNum') or 0}\n"
                f"关注人数：{data.get('followNum') or 0}\n\n"

                f"【交易信息】\n"
                f"挂牌价格：{data.get('priceNum') or 0} 元\n"
                f"交易状态：{trade_status}\n"
                f"商品编号：{data.get('id') or '未知'}\n"
                f"发布时间：{format_time(data.get('replyTime') or 0)}\n\n"

                f"【调价记录】\n"
                f"{update_price_text}\n\n"

                f"【账号详情】\n"
                f"{detail}"
            )

        return await self._request_api(
            path="/trade/wanbaolou",
            params={"id": id},
            processor=processor,
            template=""
        )

    async def zhengyingpaimai(self, server: str, name: str, limit: int) -> Dict[str, Any]:
        """阵营拍卖"""
        # 数据处理
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            for item in data:
                item["time"] =  format_time(item["time"])
            return_data["data"]["list"] = data

        return await self._request_api(
            path="/auction/records",
            params={"server": server, "name": name, "limit": limit},
            processor=processor,
            template="zhengyingpaimai.html"
        )

    async def dilujilu(self, server: str) -> Dict[str, Any]:
        """的卢拍卖"""
        # 数据处理：部分记录可能缺少拍卖相关字段（如未被竞拍），缺失时留空
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            items = []
            for item in data if isinstance(data, list) else []:
                if not isinstance(item, dict):
                    continue
                items.append(
                    {
                        "zone": item.get("zone") or "",
                        "server": item.get("server") or "",
                        "mapName": item.get("mapName") or "",
                        "refreshTime": format_time(item.get("refreshTime")),
                        "captureTime": format_time(item.get("captureTime")),
                        "captureRoleName": item.get("captureRoleName") or "",
                        "captureCampName": item.get("captureCampName") or "",
                        "auctionTime": format_time(item.get("auctionTime")),
                        "auctionAmount": item.get("auctionAmount") or "",
                        "auctionRoleName": item.get("auctionRoleName") or "",
                        "auctionCampName": item.get("auctionCampName") or "",
                    }
                )
            return_data["data"]["list"] = items

        return await self._request_api(
            path="/steed/records",
            params={"server": server},
            processor=processor,
            template="dilujilu.html"
        )

    async def bangzhanjilu(self, server: str) -> Dict[str, Any]:
        """帮战记录"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            if isinstance(data, dict):
                records = data.get("data") or data.get("detail") or []
            else:
                records = data if isinstance(data, list) else []
            items = []
            for item in records:
                if not isinstance(item, dict):
                    continue
                items.append(
                    {
                        "declaringName": item.get("declaringName") or "",
                        "acceptingName": item.get("acceptingName") or "",
                        "type": (
                            item.get("type")
                            or item.get("battleType")
                            or item.get("battlefieldType")
                            or ""
                        ),
                        "startTime": format_time(item.get("startTime")),
                        "endTime": (
                            format_time(item.get("endTime"))
                            if item.get("endTime")
                            else ""
                        ),
                        "duration": format_duration(item.get("durationSeconds")),
                        "winnerName": (
                            item.get("winnerName")
                            or item.get("victoryTongName")
                            or ""
                        ),
                    }
                )

            if not items:
                return_data["msg"] = "未查询到帮战记录"
                return

            return_data["data"] = {
                "items": items,
                "server": server,
                "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }

        return await self._request_api(
            path="/battle/records",
            params={"server": server},
            processor=processor,
            template="bangzhanjilu.html"
        )

    async def shapan(self, server: str) -> Dict[str, Any]:
        """阵营沙盘。"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            if not isinstance(data, dict):
                raise ValueError("沙盘接口返回的数据结构无效")

            records = data.get("data")
            if not isinstance(records, list) or not records:
                raise ValueError("沙盘接口未返回据点数据")

            items = []
            for record in records:
                if not isinstance(record, dict):
                    continue

                camp_id = record.get("campId")
                if camp_id not in (1, 2):
                    continue

                castle_name = str(record.get("castleName") or "").strip()
                if not castle_name:
                    continue

                items.append(
                    {
                        "castle_name": castle_name,
                        "camp_key": "浩" if camp_id == 1 else "恶",
                        "camp_name": str(record.get("campName") or ""),
                        "tong_name": str(record.get("tongName") or ""),
                        "master_name": str(record.get("masterName") or ""),
                        "ride_piece": int(record.get("ridePiece") or 0),
                        "defend_count": int(record.get("defendCount") or 0),
                    }
                )

            if not items:
                raise ValueError("沙盘接口未返回有效据点")

            update_time = format_time(data.get("update"))
            return_data["data"] = {
                "zone": str(data.get("zone") or ""),
                "server": str(data.get("server") or server),
                "reset": int(data.get("reset") or 0),
                "update_time": update_time,
                "items": items,
            }

        return await self._request_api(
            path="/sand/records",
            params={"server": server},
            processor=processor,
            template="shapan.html",
        )

    async def zhueevent(self,server: str,limit: str) -> Dict[str, Any]:
        """诛恶事件"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            for item in data:
                item["time"] = format_time(item["time"])

            return_data["data"] = {
                "items": data,
                "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }

        return await self._request_api(
            path="/wicked/records",
            params={"server": server, "limit": limit},
            processor=processor,
            template="zhueevent.html"
        )

    async def qiyuhuizong(self, server: str, num: int) -> Dict[str, Any]:
        """奇遇汇总"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            for item in data:
                latest = item.get("last")
                item["latest_name"] = latest.get("name")
                item["latest_time"] = format_time(latest.get("time"))

            return_data["data"] = {
                "items": data,
                "server": server,
                "num": num,
                "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }

        return await self._request_api(
            path="/event/collect",
            params={"server": server, "num": num},
            processor=processor,
            template="qiyuhuizong.html"
        )

    async def jinqiqiyu(self, server: str, limit: int) -> Dict[str, Any]:
        """近期奇遇"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            for item in data:
                item["time"] = format_time(item.get("time"))

            return_data["data"] = {
                "items": data,
                "server": server,
                "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }

        return await self._request_api(
            path="/event/recent",
            params={"server": server, "limit": limit},
            processor=processor,
            template="jinqiqiyu.html"
        )

    async def juesheqiyu(self, server: str, name: str, full: int) -> Dict[str, Any]:
        """角色奇遇"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"]["ptqy"] = []
            return_data["data"]["jsqy"] = []
            return_data["data"]["cwqy"] = []

            for item in data:
                item["time"] = datetime.fromtimestamp(item["time"]).strftime("%Y-%m-%d %H:%M:%S")
                if item["level"] == 1:
                    return_data["data"]["ptqy"].append(item)
                if item["level"] == 2:
                    return_data["data"]["jsqy"].append(item)
                if item["level"] == 3:
                    return_data["data"]["cwqy"].append(item)

        return await self._request_api(
            path="/event/records",
            params= {"server": server, "name": name, "full": full},
            processor=processor,
            template="juesheqiyu.html"
        )

    async def qiyutongji(self, name: str, server: str, limit: int) -> Dict[str, Any]:
        """奇遇统计"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            for item in data:
                item["time"] = format_time(item.get("time"))

            return_data["data"] = {
                "items": data,
                "server": server,
                "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "qiyuname": name
            }

        return await self._request_api(
            path="/event/statistics",
            params={"name": name, "server": server, "limit": limit},
            processor=processor,
            template="qiyuliebiao.html"
        )

    async def jueshe(self, server: str, name: str) -> Dict[str, Any]:
        """角色详情；JX3API 固定返回角色名与帮会历史。"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            role_history = data.get("roleHistory") or {}
            role_names = role_history.get("roleNames") or []
            tong_names = role_history.get("TongNames") or []

            # 角色名称历史
            role_history_lines = []

            for item in role_names:
                if not isinstance(item, dict):
                    continue

                item_server = item.get("server") or "未知服务器"
                item_name = item.get("name") or "未知角色名"
                time_text = format_time(item.get("time", 0))

                role_history_lines.append(
                    f"{time_text}　{item_server}·{item_name}"
                )

            if role_history_lines:
                role_history_text = "\n".join(role_history_lines)
            else:
                role_history_text = "暂无角色历史记录"

            # 帮会历史
            tong_history_lines = []

            for item in tong_names:
                if not isinstance(item, dict):
                    continue

                item_server = item.get("server") or "未知服务器"
                tong_name = item.get("name") or "无帮会"
                time_text = format_time(item.get("time", 0))

                tong_history_lines.append(
                    f"{time_text}　{item_server}·{tong_name}"
                )

            if tong_history_lines:
                tong_history_text = "\n".join(tong_history_lines)
            else:
                tong_history_text = "暂无帮会历史记录"

            return_data["data"] = (
                f"服务器：{data.get('zoneName') or '未知'}·"
                f"{data.get('serverName') or '未知'}\n"
                f"名称：{data.get('roleName') or '未知'}\n"
                f"角色ID：{data.get('roleId') or '未知'}\n"
                f"推栏ID：{data.get('globalId') or '未知'}\n"
                f"职业：{data.get('forceName') or '未知'}·"
                f"{data.get('bodyName') or '未知'}\n"
                f"帮会：{data.get('tongName') or '无帮会'}\n"
                f"阵营：{data.get('campName') or '未知'}\n"
                f"\n"
                f"【角色历史】\n"
                f"{role_history_text}\n"
                f"\n"
                f"【帮会历史】\n"
                f"{tong_history_text}"
            )

        return await self._request_api(
            path="/role/detail",
            params={"server": server, "name": name},
            processor=processor,
            template=""
        )

    async def _fetch_role_online_record(
        self, server: str, name: str
    ) -> tuple[dict[str, Any] | None, str]:
        """请求角色在线接口并返回第一条角色记录与错误提示。"""
        if not str(self.ticket or "").strip():
            return None, "请先在插件配置中填写推栏标识"

        data, _ = await self._cached_request(
            "/role/online/status",
            {
                "query": [{"server": server, "name": name}],
                "ticket": self.ticket,
            },
            method="POST",
            token_in_header=True,
        )
        if isinstance(data, APIErrorResponse):
            return None, data.message or "查询角色在线状态失败"
        if not isinstance(data, list):
            return None, "未找到有效角色数据"

        record = next((item for item in data if isinstance(item, dict)), None)
        if record is None:
            return None, "未找到有效角色数据"
        return record, ""

    async def role_online_status(
        self, server: str, name: str
    ) -> dict[str, bool] | None:
        """查询角色在线状态。

        Args:
            server: 服务器全名。
            name: 角色名或角色 ID。

        Returns:
            含 ``onlineStatus``、``gameLogin``、``appLogin`` 的字典；不可用时为 ``None``。
        """
        record, _ = await self._fetch_role_online_record(server, name)
        if record is None:
            return None
        return {
            "onlineStatus": bool(record.get("onlineStatus")),
            "gameLogin": bool(record.get("gameLogin")),
            "appLogin": bool(record.get("appLogin")),
        }

    async def role_online(self, server: str, name: str) -> Dict[str, Any]:
        """查询角色在线状态并返回文本结果。"""
        return_data = self._init_return_data()
        record, error = await self._fetch_role_online_record(server, name)
        if record is None:
            return_data["msg"] = error or "查询角色在线状态失败"
            return return_data

        online = bool(record.get("onlineStatus"))
        game_login = bool(record.get("gameLogin"))
        app_login = bool(record.get("appLogin"))
        return_data["data"] = (
            f"【角色在线】\n"
            f"区服：{record.get('serverName') or server}\n"
            f"角色：{record.get('roleName') or name}\n"
            f"在线状态：{'在线' if online else '离线'}\n"
            f"游戏登录：{'已登录' if game_login else '未登录'}\n"
            f"推栏登录：{'已登录' if app_login else '未登录'}"
        )
        return_data["code"] = 200
        return return_data

    async def shuxing(
        self, server: str, name: str, selected: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Query calculated attributes and attach the optional role card.

        Args:
            server: Server name accepted by JX3API.
            name: Role name to query.
            selected: Optional single equipment record chosen in the first round.

        Returns:
            Standard image response with equipment, panel data and template.
        """
        path = "/calcd/attribute"
        params = {
            "server": server,
            "name": name,
            "format": "calcd",
        }
        if selected is not None:
            record = (
                next(iter(selected.values()))
                if isinstance(selected, dict) and len(selected) == 1
                else None
            )
            if (
                not isinstance(record, dict)
                or not record.get("kungfuName")
                or not record.get("equipType")
            ):
                result = self._init_return_data()
                result["msg"] = "装备选项数据格式异常"
                return result
            server = record.get("serverName") or server
            name = record.get("roleName") or name
            path = "/calcd/detail"
            params.update(
                server=server,
                name=name,
                kungfu=record["kungfuName"],
                type=record["equipType"],
            )

        async def processor(data: Any, return_data: dict[str, Any]) -> None:
            if not isinstance(data, dict) or not data:
                return_data["msg"] = "未获取到角色属性数据"
                return

            payload = dict(data)
            for field in (
                "zoneName",
                "forceName",
                "kungfuName",
                "kungfuType",
                "bodyName",
                "campName",
                "tongName",
                "equipType",
            ):
                payload.setdefault(field, "")
            payload["serverName"] = data.get("serverName") or server
            payload["roleName"] = data.get("roleName") or name
            payload["attributeTime"] = format_time(data.get("cacheTime")) or "暂无记录"
            payload["equipList"] = [
                item for item in (data.get("equipList") or []) if isinstance(item, dict)
            ]
            panel = [
                item
                for item in (data.get("panelList") or [])
                if isinstance(item, dict) and item.get("name")
            ]
            basic_names = {"会心等级", "破防等级", "无双等级", "破招值"}
            payload["basicPanel"] = [
                item for item in panel if item["name"] in basic_names
            ]
            payload["detailPanel"] = [
                item for item in panel if item["name"] not in basic_names
            ]
            payload["cardUrl"] = ""
            payload["onlineStatus"] = None
            payload["gameLogin"] = None
            payload["appLogin"] = None
            try:
                card, _ = await self._cached_request(
                    "/card/record",
                    {
                        "server": payload["serverName"],
                        "name": payload["roleName"],
                    },
                )
                if isinstance(card, dict):
                    payload["cardUrl"] = card.get("showAvatar") or ""
            except Exception:
                logger.warning("获取角色属性附带名片失败，继续展示属性与装备")
            try:
                online = await self.role_online_status(
                    payload["serverName"], payload["roleName"]
                )
                if online is not None:
                    payload.update(online)
            except Exception:
                logger.warning("获取角色在线状态失败，继续展示属性与装备")
            return_data["data"] = payload

        result = await self._request_api(
            path=path,
            params=params,
            processor=processor,
            template="shuxing.html",
        )
        if result["code"] == 200 and not result["data"]:
            result["code"] = 0
        return result

    async def zhuangbei_menu(self, server: str, name: str) -> dict[str, Any]:
        """Build a selection menu from the role's recorded equipment sets.

        Args:
            server: Server name accepted by JX3API.
            name: Role name whose records are queried.

        Returns:
            Menu title and numbered options retaining the detail query fields.

        Raises:
            ValueError: The API fails or returns no selectable equipment records.
        """
        data, _ = await self._cached_request(
            "/calcd/records", {"server": server, "name": name}
        )
        if isinstance(data, APIErrorResponse):
            raise ValueError(data.message or "获取角色装备记录失败")
        if not isinstance(data, dict):
            raise ValueError("未获取到角色装备记录")
        server_name = data.get("serverName") or server
        role_name = data.get("roleName") or name
        options = {}
        for record in data.get("equipList") or []:
            if not isinstance(record, dict):
                continue
            if not record.get("kungfuName") or not record.get("equipType"):
                continue
            options[str(len(options) + 1)] = {
                **record,
                "label": f"{record['kungfuName']} {record['equipType']}",
                "serverName": server_name,
                "roleName": role_name,
            }
        if not options:
            raise ValueError("未搜索到装备记录")
        return {"title": f"{server_name}-{role_name}", "options": options}

    async def zhenyan(self, kungfu: str) -> Dict[str, Any]:
        """阵眼"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            # 新版接口返回 detail 列表，每项是一套阵法；旧版曾返回
            # {name, skillName, data: [...]}，这里一并兼容。
            if isinstance(data, dict):
                if isinstance(data.get("levels"), list):
                    matrices = [data]
                else:
                    matrices = data.get("data") or data.get("detail") or []
            else:
                matrices = data

            if not isinstance(matrices, list) or not matrices:
                return_data["msg"] = "未查询到该心法阵眼信息"
                return

            blocks = []
            for matrix in matrices:
                if not isinstance(matrix, dict):
                    continue

                name = str(matrix.get("name") or "阵眼")
                desc = clean_jx3_text(matrix.get("desc"))
                lines = [f"{name}：{desc}" if desc else name]

                levels = matrix.get("levels")
                if isinstance(levels, list):
                    for level in levels:
                        if not isinstance(level, dict):
                            continue
                        level_desc = clean_jx3_text(level.get("desc"))
                        if not level_desc:
                            continue
                        level_no = level.get("level")
                        label = (
                            f"{level_no}重"
                            if level_no not in (None, "")
                            else "效果"
                        )
                        lines.append(f"{label}：{level_desc}")

                blocks.append("\n".join(lines))

            if not blocks:
                return_data["msg"] = "未查询到该心法阵眼信息"
                return

            return_data["data"] = f"{kungfu}\n" + "\n\n".join(blocks)

        return await self._request_api(
            path="/school/matrix",
            params= {"kungfu": kungfu},
            processor=processor,
            template=""
        )

    async def jineng(self, kungfu: str) -> Dict[str, Any]:
        """技能"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            if isinstance(data, dict):
                items = data.get("data") or data.get("detail") or []
            else:
                items = data
            if not isinstance(items, list):
                items = []

            groups: List[Dict[str, Any]] = []
            group_index: Dict[str, Dict[str, Any]] = {}
            for group in items:
                if not isinstance(group, dict):
                    continue

                # 新版接口是一层扁平技能列表，按 group 字段分组；旧版
                # 接口返回 [{class, data: [...]}]，继续兼容。
                if isinstance(group.get("data"), list) and group.get("class"):
                    raw_skills = group["data"]
                    group_name = str(group.get("class") or "其他技能")
                else:
                    raw_skills = [group]
                    group_name = str(group.get("group") or "其他技能")

                bucket = group_index.get(group_name)
                if bucket is None:
                    bucket = {"title": group_name, "skills": []}
                    group_index[group_name] = bucket
                    groups.append(bucket)

                for skill in raw_skills:
                    if not isinstance(skill, dict):
                        continue

                    interval_text = ""
                    try:
                        interval = int(skill.get("interval"))
                    except (TypeError, ValueError):
                        interval = 0
                    if interval > 0:
                        interval_text = f"{interval}秒"

                    distance_text = ""
                    try:
                        distance = int(skill.get("distance"))
                    except (TypeError, ValueError):
                        distance = 0
                    if distance > 0:
                        distance_text = f"{distance}尺"

                    bucket["skills"].append({
                        "name": skill.get("name", ""),
                        "icon": icon_url(skill.get("icon")),
                        "desc": clean_jx3_text(skill.get("desc")),
                        "interval": interval_text,
                        "distance": distance_text,
                        "release_type": (
                            "被动"
                            if skill.get("passive")
                            else skill.get("releaseType", "")
                        ),
                        "weapon": skill.get("weapon", ""),
                    })

            groups = [group for group in groups if group["skills"]]
            if not groups:
                return_data["msg"] = "未查询到该心法技能信息"
                return

            return_data["data"] = {
                "name": kungfu,
                "groups": groups,
                "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }

        return await self._request_api(
            path="/school/skills",
            params= {"kungfu": kungfu},
            processor=processor,
            template="jineng.html"
        )

    async def qixue(self, kungfu: str) -> Dict[str, Any]:
        """奇穴"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            if isinstance(data, dict):
                items = data.get("data") or data.get("detail") or []
            else:
                items = data
            if not isinstance(items, list):
                items = []

            parsed_groups: List[Dict[str, Any]] = []
            for index, group in enumerate(items):
                if not isinstance(group, dict):
                    continue

                options = group.get("options")
                if not isinstance(options, list):
                    options = group.get("data")
                if not isinstance(options, list):
                    continue

                slot = group.get("slot")
                if slot is None:
                    slot = group.get("level")
                try:
                    slot_no = int(slot)
                except (TypeError, ValueError):
                    slot_no = index + 1

                talents = []
                for item in options:
                    if not isinstance(item, dict):
                        continue

                    interval_text = ""
                    try:
                        interval = int(item.get("interval"))
                    except (TypeError, ValueError):
                        interval = 0
                    if interval > 0:
                        interval_text = f"{interval}秒"

                    if "passive" in item:
                        class_text = "被动" if item.get("passive") else "主动"
                    else:
                        # 旧版奇穴接口用 class=1 表示主动。
                        class_value = item.get("class")
                        class_text = (
                            "主动" if class_value in (1, "1") else "被动"
                        )

                    talents.append({
                        "name": item.get("name", ""),
                        "icon": icon_url(item.get("icon")),
                        "desc": clean_jx3_text(item.get("desc")),
                        "class_text": class_text,
                        "interval": interval_text,
                    })

                if talents:
                    parsed_groups.append({
                        "slot": slot_no,
                        "signature": tuple(talent["name"] for talent in talents),
                        "talents": talents,
                    })

            if not parsed_groups:
                return_data["msg"] = "未查询到该心法奇穴信息"
                return

            parsed_groups.sort(key=lambda item: item["slot"])

            # 新版的第七重之后是混选池：多个层会返回完全相同的选项集合。
            signature_counts: Dict[tuple, int] = {}
            for group in parsed_groups:
                signature = group["signature"]
                signature_counts[signature] = signature_counts.get(signature, 0) + 1

            chinese_numbers = "一二三四五六七八九十"
            pool_index = 0
            groups = []
            for group in parsed_groups:
                is_pool = (
                    signature_counts[group["signature"]] > 1
                    or len(group["talents"]) > 6
                )
                if is_pool:
                    pool_index += 1
                    if pool_index <= len(chinese_numbers):
                        title = f"混选{chinese_numbers[pool_index - 1]}"
                    else:
                        title = f"混选{pool_index}"
                elif group["slot"] == 1:
                    title = "第一重（核心）"
                else:
                    slot_no = group["slot"]
                    slot_text = (
                        chinese_numbers[slot_no - 1]
                        if 1 <= slot_no <= len(chinese_numbers)
                        else str(slot_no)
                    )
                    title = f"第{slot_text}重"

                groups.append({
                    "level": group["slot"],
                    "title": title,
                    "talents": group["talents"],
                })

            return_data["data"] = {
                "name": kungfu,
                "groups": groups,
                "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }

        return await self._request_api(
            path="/school/talent",
            params= {"kungfu": kungfu},
            processor=processor,
            template="qixue.html"
        )

    def _card_components(
        self,
        data: Any,
        server: str,
        name: str,
        *,
        caption: str = "",
        include_like: bool = True,
    ) -> Optional[List[Any]]:
        """把名片响应整理为文本与远程图片组成的消息链。"""
        if isinstance(data, list):
            data = next(
                (item for item in data if isinstance(item, dict)),
                None,
            )
        if not isinstance(data, dict):
            return None

        url = data.get("showAvatar")
        if isinstance(url, str):
            url = url.strip()
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return None

        server_name = data.get("serverName") or server
        role_name = data.get("roleName") or name
        components: List[Any] = [
            Comp.Plain(caption or f"{server_name}-{role_name}"),
            Comp.Image.fromURL(url),
        ]
        if include_like:
            like_count = data.get("showLike")
            if like_count in (None, ""):
                like_count = 0
            components.append(Comp.Plain(f"点赞：{like_count}"))
        return components

    def _card_success_result(
        self,
        chain: List[Any],
        cache_metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return_data = self._init_return_data()
        return_data["code"] = 200
        return_data["msg"] = "获取名片成功"
        return_data["data"] = chain
        if cache_metadata:
            return_data["_cache"] = cache_metadata
        return return_data

    def _card_error_result(self, message: str) -> Dict[str, Any]:
        return_data = self._init_return_data()
        return_data["msg"] = message
        return return_data

    @staticmethod
    def _card_failure_message(*responses: Any) -> str:
        for response in responses:
            if isinstance(response, APIErrorResponse) and response.message:
                return response.message
        return "未获取到名片图片"

    async def _cached_card_request(
        self,
        path: str,
        params: Dict[str, Any],
    ) -> tuple[Any, Optional[Dict[str, Any]]]:
        """请求名片接口；任何异常都按失败处理，以便调用方回退。"""
        try:
            return await self._cached_request(path, params)
        except Exception as exc:
            logger.warning(f"请求名片接口失败 endpoint={path}: {type(exc).__name__}")
            return None, None

    async def jueshemingpian(self, server: str, name: str) -> Dict[str, Any]:
        """名片详情：优先获取最新名片，失败时回退至已缓存的名片记录。"""
        params = {"server": server, "name": name}
        detail, detail_cache = await self._cached_card_request("/card/detail", params)
        chain = self._card_components(detail, server, name)
        if chain is not None:
            return self._card_success_result(chain, detail_cache)

        logger.info("名片详情获取失败，回退到名片记录")
        record, record_cache = await self._cached_card_request("/card/record", params)
        chain = self._card_components(record, server, name)
        if chain is not None:
            return self._card_success_result(chain, record_cache)

        return self._card_error_result(self._card_failure_message(record, detail))

    async def mingpianjilu(self, server: str, name: str) -> Dict[str, Any]:
        """名片记录：查询已缓存的角色名片。"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            chain = self._card_components(data, server, name)
            if chain is None:
                return_data["msg"] = "未获取到名片图片"
                return
            return_data["data"] = chain

        return await self._request_api(
            path="/card/record",
            params={"server": server, "name": name},
            processor=processor,
            template=""
        )

    async def shuijimingpian(
        self,
        server: str = "",
        force: str = "",
        body: str = "",
    ) -> Dict[str, Any]:
        """随机名片；``force`` 为门派筛选，``body`` 为体型筛选。"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            chain = self._card_components(
                data,
                server,
                "",
                include_like=False,
            )
            if chain is None:
                return_data["msg"] = "未获取到名片图片"
                return
            return_data["data"] = chain

        return await self._request_api(
            path="/card/random",
            params={"server": server, "body": body, "force": force},
            processor=processor,
            template=""
        )

    async def shuoyoumingpian(self, server: str, name: str) -> Dict[str, Any]:
        """名片历史：多张名片时以合并转发发送，单张时保持普通图文。"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            records = data if isinstance(data, list) else []
            entries: List[tuple[str, List[Any], Dict[str, Any]]] = []
            for m in records:
                if not isinstance(m, dict):
                    continue
                status = "当前展示" if m.get("showActive") else "未展示"
                caption = f"第{m.get('showIndex')}张 {status}"
                components = self._card_components(
                    m,
                    server,
                    name,
                    caption=caption,
                    include_like=False,
                )
                if components is None:
                    logger.warning(f"第{m.get('showIndex')}张名片缺少图片URL，已跳过")
                    continue
                entries.append((caption, components, m))

            if not entries:
                return_data["msg"] = "未获取到有效的名片数据"
                return

            flat_chain: List[Any] = []
            for _caption, components, _record in entries:
                flat_chain.extend(components)
            return_data["_card_fallback"] = flat_chain

            if len(entries) == 1:
                return_data["data"] = entries[0][1]
                return

            nodes = []
            for _caption, components, record in entries:
                server_name = record.get("serverName") or server
                role_name = record.get("roleName") or name
                nodes.append(
                    Comp.Node(
                        content=components,
                        name=f"{server_name}-{role_name}",
                        uin="0",
                    )
                )
            return_data["data"] = [Comp.Nodes(nodes=nodes)]

        return await self._request_api(
            path="/card/records",
            params={"server": server, "name": name},
            processor=processor,
            template=""
        )

    async def jingnai(self, name: str, server: str) -> Dict[str, Any]:
        """角色百战"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            items = data.get("skillList", [])
            if not isinstance(items, list) or not items:
                return_data["msg"] = "未查询到技能信息"
                return return_data

            color_map = {
                7: "黑色",
                6: "紫色",
                5: "红色",
                4: "绿色",
                3: "蓝色",
                2: "黄色",
                0: "无",
            }

            for item in items:
                if not isinstance(item, dict):
                    continue

                color = item.get("nColor")
                try:
                    color_key = int(color)
                except (TypeError, ValueError):
                    color_key = None
                item["skill_color_text"] = color_map.get(color_key, str(color) if color is not None else "")

            return_data["data"] = {
                "server": data.get("server", server),
                "role_name": data.get("roleName", name),
                "skill_energy": data.get("skillEnergy", ""),
                "skill_stamina": data.get("skillStamina", ""),
                "skill_count": data.get("skillCount", len(items)),
                "items": items,
                "update_time": format_time( data.get("updateTime"))
            }

        return await self._request_api(
            path="/monster/records",
            params={"server": server, "name": name},
            processor=processor,
            template="jingnai.html"
        )

    async def baizhan(self) -> Dict[str, Any]:
        """百战首领"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"] = data
            return_data["data"]["start"]  = format_time(data["start"])
            return_data["data"]["end"]  = format_time(data["end"])

        return await self._request_api(
            path="/monster/forward",
            params={},
            processor=processor,
            template="baizhan.html"
        )

    async def dunchong(self, server: str) -> Dict[str, Any]:
        """蹲宠查询。"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            items = []
            for item in data if isinstance(data, list) else []:
                if not isinstance(item, dict):
                    continue
                detail = item.get("data") or {}
                items.append(
                    {
                        "name": item.get("name") or "",
                        "map_name": detail.get("map_name") or "",
                        "npc_name": detail.get("npc_name") or "",
                        "min_time": detail.get("min_time"),
                        "max_time": detail.get("max_time"),
                        "time": format_time(item.get("time")),
                    }
                )
            if not items:
                return_data["msg"] = "未获取到蹲宠数据"
                return
            return_data["data"] = {
                "server": server,
                "items": items,
                "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }

        return await self._request_api(
            path="/share/stay",
            params={"server": server},
            processor=processor,
            template="dunchong.html",
        )

    async def daanzhishu(self) -> Dict[str, Any]:
        """答案之书"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"] = (
                f"答案：{data.get('answer', '')}\n"
                f"鼓励：{data.get('hearten', '')}\n"
            )

        return await self._request_api(
            path="/choice/answer",
            params= {},
            processor=processor,
            template=""
        )

    async def heshengme(self) -> Dict[str, Any]:
        """喝什么"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"] = (
                f"{', '.join(data or [])}\n"
            )

        return await self._request_api(
            path="/choice/drink",
            params= {},
            processor=processor,
            template=""
        )

    async def chishengme(self) -> Dict[str, Any]:
        """吃什么"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"] = (
                f"{', '.join(data or [])}\n"
            )

        return await self._request_api(
            path="/choice/food",
            params= {},
            processor=processor,
            template=""
        )

    async def xiaoyao(self, name:str) -> Dict[str, Any]:
        """小吃小药"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            result = {}

            for item in data:
                k = item["kungfu"]
                color = item["color"]
                cls = item["class"]
                name = item["name"]

                if k not in result:
                    result[k] = {
                        "kungfu": k,
                        "purple": {},
                        "blue": {}
                    }

                if color == "紫":
                    result[k]["purple"][cls] = name
                else:
                    result[k]["blue"][cls] = name

            return_data["data"]["items"] = list(result.values())

        return await self._request_api(
            path="/food/list",
            params= {"name": name},
            processor=processor,
            template="xiaoyao.html"
        )

    async def huajia(self,server: str, name: str, map: str) -> Dict[str, Any]:
        """家园鲜花"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"]["data"] = data
            return_data["data"]["server"] = server

        return await self._request_api(
            path="/home/flower",
            params= {"server": server, "name": name,  "map": map},
            processor=processor,
            template="huajia.html"
        )

    async def weihu(self, limit:int) -> Dict[str, Any]:
        """维护公告"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            result = data[0]
            result_msg = "维护公告\n"
            # 仅展示前1条，避免消息过长
            for i, item in enumerate(data[:limit], 1):
                result_msg += f"{i}. 【{item.get('type', '无类型')}】\n"
                result_msg += f"标题：{item.get('title', '未知时间')}\n"
                result_msg += f"时间：{item.get('date', '未知时间')}\n"
                result_msg += f"链接：{item.get('url', '无链接')}\n"

            return_data["data"] = result_msg

        return await self._request_api(
            path="/news/announce",
            params= {"limit": limit},
            processor=processor,
            template=""
        )

    async def xinwen(self, limit:int) -> Dict[str, Any]:
        """新闻资讯"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            result = data[0]
            result_msg = "新闻资讯\n"
            # 仅展示前1条，避免消息过长
            for i, item in enumerate(data[:limit], 1):
                result_msg += f"{i}. 【{item.get('type', '无类型')}】\n"
                result_msg += f"标题：{item.get('title', '未知时间')}\n"
                result_msg += f"时间：{item.get('date', '未知时间')}\n"
                result_msg += f"链接：{item.get('url', '无链接')}\n"

            return_data["data"] = result_msg

        return await self._request_api(
            path="/news/records",
            params= {"limit": limit},
            processor=processor,
            template=""
        )

    async def tiangou(self) -> Dict[str, Any]:
        """舔狗日志"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"] = data.get('text')

        return await self._request_api(
            path="/saohua/content",
            params= {},
            processor=processor,
            template=""
        )

    async def fengleiyulu(self, name:str) -> Dict[str, Any]:
        """分类语录"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"] = data.get('content')

        return await self._request_api(
            path="/saohua/context",
            params= { "name": name},
            processor=processor,
            template=""
        )

    async def shaohua(self) -> Dict[str, Any]:
        """随机骚话"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"] = data.get('text')

        return await self._request_api(
            path="/saohua/random",
            params= {},
            processor=processor,
            template=""
        )

    async def zhananyulu(self) -> Dict[str, Any]:
        """渣男语录"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"] = data.get('text')

        return await self._request_api(
            path="/saohua/zhanan",
            params= {},
            processor=processor,
            template=""
        )

    async def tongzhanyy(self, server: str) -> Dict[str, Any]:
        """统战歪歪"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            lines = ["【统战歪歪】"]
            for group in data:
                group_server = group.get("server", "")
                channels = group.get("data", [])

                if len(lines) > 1:
                    lines.append("")
                lines.append(f"服务器：{group_server}")

                for item in channels:
                    if not isinstance(item, dict):
                        continue

                    short_id = item.get("esid") or item.get("asid", "")
                    lines.extend([
                        f"阵营：{item.get('campName', '')}",
                        f"频道ID：{item.get('sid', '')}",
                        f"短位ID：{short_id}",
                        f"在线人数：{item.get('users', '')}",
                        f"频道名：{item.get('snick', '')}",
                        "",
                    ])

                    return_data["data"] = "\n".join(lines)

        return await self._request_api(
            path="/voice/channels",
            params= {"server": server},
            processor=processor,
            template=""
        )

    async def pianzhi(self, server:str, uid: str) -> Dict[str, Any]:
        """骗子查询"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            records = data["records"]

            if not records:
                result_msg = "未找到该用户行骗记录，很棒！继续保持！"
            else:
                result_msg = ""

                for record in records:
                    result_msg += f"区服：{record['server']}  标签：{record['tieba']}\n\n"

                    for item in record["data"]:
                        result_msg += f"标题：{item['title']}\n"
                        result_msg += f"地址：{item['url']}\n"
                        result_msg += f"ID：{item['tid']}\n"
                        result_msg += f"内容：{item['text']}\n"
                        result_msg += (
                            f"时间：{datetime.fromtimestamp(item['time']).strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                        )

                    result_msg += "\n\n"
            return_data["data"] = result_msg

        return await self._request_api(
            path="/fraud/detail",
            params= {"server": server, "uid": uid},
            processor=processor,
            template=""
        )

    async def shitu(self, label: int, server: str, keyword: str, limit:int) -> Dict[str, Any]:
        """师徒招募"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            items = data
            if not items:
                return_data["msg"] = "未查询到师徒招募信息"
                return return_data

            title = "收徒信息" if label == 1 else "拜师信息"
            return_data["data"] = {
                "items": items,
                "server": server,
                "keyword": keyword,
                "type_value": label,
                "title": title,
                "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }

        return await self._request_api(
            path="/mentor/search",
            params= {"label": label, "server": server, "keyword": keyword, "limit": limit},
            processor=processor,
            template="shitu.html"
        )

    async def tuanduizhaomu(self, server: str, label:int, keyword: str, limit:int) -> Dict[str, Any]:
        """团队招募"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            for item in data:
                item["createTime"] = format_time(item["createTime"])
                item["maxMemberCount"] = f"{item['currentMemberCount']}/{item['maxMemberCount']}"
                return_data["data"]["list"] = data

        return await self._request_api(
            path="/recruit/search",
            params= {"server": server, "label": label, "keyword": keyword, "limit": limit},
            processor=processor,
            template="tuanduizhaomu.html"
        )

    async def tiebawujia(self, name: str, server: str, limit: int ) -> Dict[str, Any]:
        """贴吧物价"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            lines = [
                f"贴吧物价：{name}",
                f"服务器：{server}",
                f"记录数：{len(data)}",
                "",
            ]

            for index, item in enumerate(data, start=1):
                if not isinstance(item, dict):
                    continue

                item_time = item.get("time", "")
                if item_time:
                    try:
                        item_time = datetime.fromtimestamp(int(item_time)).strftime("%Y-%m-%d %H:%M:%S")
                    except (TypeError, ValueError, OSError):
                        item_time = str(item_time)

                lines.extend([
                    f"{index}. {item.get('name', '')}",
                    f"区服：{item.get('zone', '')}  服务器：{item.get('server', '')}",
                    f"内容：{item.get('context', '')}",
                    f"回复：{item.get('reply', '')}  楼层：{item.get('floor', '')}",
                    f"时间：{item_time}",
                    f"链接：https://tieba.baidu.com/p/{item.get('url', '')}",
                    "",
                ])

            if len(lines) <= 4:
                return_data["msg"] = "未查询到贴吧物价记录"
                return return_data

            return_data["data"] = "\n".join(lines).rstrip()

        return await self._request_api(
            path="/tieba/item/records",
            params= {"server": server,"name": name,"limit": limit,},
            processor=processor,
            template=""
        )

    async def bagua(self, tags: str, server:str, limit:str ) -> Dict[str, Any]:
        """随机帖子"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            if not data:
                result_msg = f"未找到相关 {tags} 记录。\n"
                result_msg += f"可选范围：818 616 鬼网三 鬼网3 树洞 记录 教程 街拍 故事 避雷 吐槽 提问"
            else:
                result_msg = f"类型：【{tags}】\n\n"

                for item in data:
                    result_msg += f"{item['title']}\n"
                    result_msg += f"服务器：{item['server']}\n"
                    result_msg += f"所属吧：{item['name']}\n"
                    result_msg += f"链接：https://tieba.baidu.com/p/{item['url']}\n"
                    result_msg += f"日期：{item['date']}\n\n"
            return_data["data"] = result_msg

        return await self._request_api(
            path="/tieba/random",
            params= {"server": server,"tags": tags,"limit": limit,},
            processor=processor,
            template=""
        )

    async def juesheliaotian(self, server:str, name: str, limit:int, page:int) -> Dict[str, Any]:
        """角色聊天"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            chat_list = data.get("list", [])

            for item in chat_list:
                item["time"] = format_time(item.get("time", 0))

            return_data["data"] = data

        return await self._request_api(
            path="/chat/records",
            params= {"server": server,"name": name, "limit": limit, "page": page},
            processor=processor,
            template="juesheliaotian.html"
        )

    async def keju(self,subject: str, limit: int) -> Dict[str, Any]:
        """科举"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            result_msg = ""
            for m in data:
                result_msg += f"{m['id']}.{m['question']}\n"
                result_msg += f"答案：{m['answer']}\n\n"

            return_data["data"] = result_msg

        return await self._request_api(
            path="/exam/search",
            params= {"subject": subject, "limit": limit},
            processor=processor,
            template=""
        )

    async def zhuangtai(self,server:str) -> Dict[str, Any]:
        """区服状态"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            server_wj = []
            server_dx = []
            server_sx = []

            for itme in data:
                if itme['zone'] == "无界区":
                    server_wj.append(itme)
                elif itme['zone'] == "电信区":
                    server_dx.append(itme)
                elif itme['zone'] == "双线区":
                    server_sx.append(itme)

            return_data["data"]["server_wj"] = server_wj
            return_data["data"]["server_dx"] = server_dx
            return_data["data"]["server_sx"] = server_sx

        return await self._request_api(
            path="/server/status/check",
            params= {"server": server, "type": 0},
            processor=processor,
            template="qufuzhuangtai.html"
        )

    async def kaifu(self, server: str) -> Dict[str, Any]:
        """开服状态查询"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            list_data = data[0]
            status = list_data.get("status")

            if status == 1:
                status_str = f"{server}服务器已开服，快冲，快冲！"
                status_bool = True
            else:
                status_str = f"{server}服务器当前维护中，等会再来吧！"
                status_bool = False

            return_data["status"] = status_bool
            return_data["data"] = status_str

        return await self._request_api(
            path="/server/status/check",
            params= {"server": server, "type": 1},
            processor=processor,
            template="qufuzhuangtai.html"
        )

    async def jigai(self) -> Dict[str, Any]:
        """技改记录"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            result_msg = "最近技改\n"

            for i, item in enumerate(data[:3], 1):
                result_msg += f"{i}. {item.get('title', '无标题')}\n"
                result_msg += f"时间：{item.get('time', '未知时间')}\n"
                result_msg += f"链接：{item.get('url', '无链接')}\n\n"

            return_data["data"] = result_msg

        return await self._request_api(
            path="/skill/rework",
            params= {},
            processor=processor,
            template=""
        )

    async def jiemi(self) -> Dict[str, Any]:
        """解密"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            return_data["data"] = "\n".join([
                "解密",
                f"当前时间：{data.get('nowTime', '')}",
                f"当前节点：{data.get('nowNode', '')}",
                f"当前结果：{data.get('nowResult', '')}",
                f"下轮节点：{data.get('nextNode', '')}",
                f"下轮结果：{data.get('nextResult', '')}",
                f"剩余时间：{data.get('intervalTime', '')}",
            ])

        return await self._request_api(
            path="/mech/decrypt",
            params= {},
            processor=processor,
            template=""
        )

    async def diaoluo(self, name: str, server: str, limit: int) -> Dict[str, Any]:
        """物品掉落记录"""
        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            for item in data:
                item["time"] = format_time(item.get("time"))

            return_data["data"] = {
                "items": data,
                "name": name,
                "limit": limit,
                "server": server,
                "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }

        return await self._request_api(
            path="/reward/statistics",
            params={"server": server, "name": name, "limit": limit},
            processor=processor,
            template="diaoluo.html"
        )

    async def raid_rewards(self, name: str = "", boss: str = "") -> Dict[str, Any]:
        """副本掉落：按副本名称与可选首领返回完整掉落清单。"""
        requested_name = str(name or "").strip()
        requested_boss = " ".join(str(boss or "").split())

        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            payload, message = _build_raid_reward_data(
                data,
                requested_name,
                requested_boss,
            )
            if payload is None:
                return_data["msg"] = message
                return
            return_data["data"] = payload

        params: Dict[str, Any] = {}
        if requested_name:
            params["name"] = requested_name
        if requested_boss:
            params["boss"] = requested_boss

        return await self._request_api(
            path="/raid/rewards",
            params=params,
            processor=processor,
            template="raid_rewards.html",
            token_in_header=True,
        )

    async def raid_simulate(self, name: str = "", boss: str = "") -> Dict[str, Any]:
        """模拟黑本：模拟一次副本通关的首领掉落。"""
        requested_name = str(name or "").strip()
        requested_boss = " ".join(str(boss or "").split())

        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            payload, message = _build_raid_reward_data(
                data,
                requested_name,
                requested_boss,
            )
            if payload is None:
                return_data["msg"] = message
                return

            column_count = max(1, len(payload["bosses"]))
            payload["column_count"] = column_count
            payload["page_width"] = min(
                1500,
                max(720, 280 * column_count + 40),
            )
            payload["board_width"] = min(
                1440,
                max(520, 260 * column_count + 20 * (column_count - 1)),
            )
            return_data["data"] = payload

        params: Dict[str, Any] = {}
        if requested_name:
            params["name"] = requested_name
        if requested_boss:
            params["boss"] = requested_boss

        # 模拟结果是随机的，默认缓存时间为 0（见 cache._NO_CACHE_API_DEFAULTS），
        # 这里不要再传 force_refresh，否则会绕过 WebUI 上的缓存时间配置。
        return await self._request_api(
            path="/raid/simulate",
            params=params,
            processor=processor,
            template="raid_simulate.html",
            token_in_header=True,
        )

    async def miaoshang(self, floor: int = 1) -> Dict[str, Any]:
        """秒伤计算。"""
        try:
            floor = max(1, min(120, int(floor)))
        except (TypeError, ValueError):
            floor = 1

        async def processor(data: Any, return_data: Dict[str, Any]) -> None:
            if not isinstance(data, dict):
                return_data["msg"] = "未获取到秒伤数据"
                return

            group_names = {"short": "短轴", "main": "主线", "clone": "分身"}
            bosses = []
            for item in data.get("bosses") or []:
                if not isinstance(item, dict):
                    continue
                clear_dps = item.get("clearDps")
                perfect_dps = item.get("perfectDps")
                bosses.append(
                    {
                        "boss": item.get("boss") or "未知首领",
                        "group": group_names.get(item.get("group"), item.get("group") or ""),
                        "hp": f"{int(item.get('hp') or 0):,}",
                        "clear_dps": f"{int(clear_dps):,}" if clear_dps is not None else "—",
                        "perfect_dps": (
                            f"{int(perfect_dps):,}" if perfect_dps is not None else "—"
                        ),
                        "note": item.get("note") or "",
                    }
                )
            if not bosses:
                return_data["msg"] = "未获取到秒伤数据"
                return

            growth = data.get("hpGrowth")
            return_data["data"] = {
                "season": data.get("season") or "当前赛季",
                "floor": data.get("floor") or floor,
                "hp_growth": (
                    f"{round(float(growth) * 100, 2)}%" if growth is not None else "—"
                ),
                "bosses": bosses,
            }

        return await self._request_api(
            path="/trial/bosses",
            params={"floor": floor},
            processor=processor,
            template="miaoshang.html",
        )
