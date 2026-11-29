"""JX3API 令牌池：按接口等级选择 LV1 / LV2 令牌并处理失效回退。

规则：
- LV0 免费接口不传令牌；
- LV1 接口优先使用 LV1 令牌；
- LV1 令牌未配置或已判定失效时，回退使用 LV2 令牌；
- LV2 接口只使用 LV2 令牌，不回退到 LV1 令牌。

令牌是否失效来自两处：启动时 ``/token/stats`` 的校验结果，以及实际
接口返回 ``401 token 无效``。失效状态保存在内存中，令牌或插件配置
发生变更后随插件重载重新判定。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from astrbot.api import logger

CONFIG_KEY_LV1 = "jx3api_token_lv1"
CONFIG_KEY_LV2 = "jx3api_token_lv2"
LEGACY_CONFIG_KEY = "jx3api_token"

SLOT_LV1 = "lv1"
SLOT_LV2 = "lv2"

# 401 是 JX3API 对无效令牌的明确业务错误码。
INVALID_TOKEN_CODES = frozenset({401, "401"})


def _text(value: Any) -> str:
    """把配置值规范化为去掉首尾空白的字符串。"""
    return str(value or "").strip()


def nonnegative_int(value: Any) -> int | None:
    """解析非负整数，无法解析时返回 ``None``。"""
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def is_invalid_token_error(error: Any) -> bool:
    """判断接口错误是否表示令牌无效。

    Args:
        error: ``APIErrorResponse`` 或任意带 ``code`` / ``message`` 的对象。

    Returns:
        错误码为 401，或错误文本明确说明令牌无效时返回 ``True``。
    """
    code = getattr(error, "code", None)
    if code in INVALID_TOKEN_CODES:
        return True
    message = str(getattr(error, "message", "") or "").strip().lower()
    if not message:
        return False
    return (
        ("token" in message or "令牌" in message)
        and ("无效" in message or "不存在" in message or "失效" in message)
    )


def token_error_reason(error: Any) -> str:
    """生成用于日志的简短错误原因，不包含令牌本身。"""
    code = getattr(error, "code", "")
    message = str(getattr(error, "message", "") or "").strip()
    message = " ".join(message.split())[:120]
    if message:
        return f"接口返回 {code}：{message}" if code else message
    return f"接口返回 {code}" if code else "令牌无效"


@dataclass
class TokenSlot:
    """一个令牌配置档位的运行状态。"""

    name: str
    level: int
    token: str = ""
    usable: bool | None = None
    reason: str = ""
    stats: dict[str, Any] | None = field(default=None, repr=False)

    @property
    def label(self) -> str:
        return f"LV{self.level}"

    @property
    def configured(self) -> bool:
        return bool(self.token)


class TokenPool:
    """管理两个令牌档位，并决定一次请求应使用的令牌。"""

    def __init__(
        self,
        config: Mapping[str, Any],
        *,
        warn: Callable[[str], None] | None = None,
        info: Callable[[str], None] | None = None,
    ):
        self._warn = warn or logger.warning
        self._info = info or logger.info
        self._slots: dict[str, TokenSlot] = {
            SLOT_LV1: TokenSlot(SLOT_LV1, 1),
            SLOT_LV2: TokenSlot(SLOT_LV2, 2),
        }
        self._load(config)

    def _load(self, config: Mapping[str, Any]) -> None:
        lv1 = _text(config.get(CONFIG_KEY_LV1))
        lv2 = _text(config.get(CONFIG_KEY_LV2))
        legacy = _text(config.get(LEGACY_CONFIG_KEY))

        # 旧版只有一个 jx3api_token：分别填入仍为空的档位，保证升级后
        # 原有令牌继续可用；用户可以随后按实际档位拆分填写。
        legacy_slots: list[str] = []
        if legacy and not lv1:
            lv1 = legacy
            legacy_slots.append("LV1")
        if legacy and not lv2:
            lv2 = legacy
            legacy_slots.append("LV2")
        if legacy_slots:
            self._warn(
                "检测到旧版 jx3api_token 配置，已临时作为 "
                f"{'、'.join(legacy_slots)} 令牌使用；建议在插件配置中"
                "分别填写 LV1 与 LV2 令牌。"
            )

        self._slots[SLOT_LV1].token = lv1
        self._slots[SLOT_LV2].token = lv2

        if not lv1 and not lv2:
            self._warn(
                "未配置 JX3API 令牌，请至少填写 LV1 或 LV2 令牌，"
                "否则需要令牌的接口无法正常使用"
            )
        elif not lv1:
            self._info("未配置 LV1 令牌，LV1 级接口将使用 LV2 令牌")

    def slot(self, name: str) -> TokenSlot:
        """按名称返回令牌档位。"""
        return self._slots[name]

    def slots(self) -> tuple[TokenSlot, TokenSlot]:
        """按 LV1、LV2 顺序返回两个档位。"""
        return self._slots[SLOT_LV1], self._slots[SLOT_LV2]

    def token_for(self, api_level: int) -> str:
        """返回指定等级接口应使用的令牌；LV0 免费接口不返回令牌。"""
        if api_level <= 0:
            return ""
        if api_level >= 2:
            return self._slots[SLOT_LV2].token

        lv1 = self._slots[SLOT_LV1]
        lv2 = self._slots[SLOT_LV2]
        if lv1.token and lv1.usable is not False:
            return lv1.token
        if lv2.token and lv2.usable is not False:
            return lv2.token
        # 两个档位都不可用时仍返回已配置的令牌，让接口给出原始错误提示。
        return lv1.token or lv2.token

    def fallback_token(self, api_level: int, used_token: str) -> str:
        """返回失效后应重试的令牌；没有可用回退时返回空字符串。"""
        if api_level <= 0 or api_level >= 2:
            return ""
        lv1 = self._slots[SLOT_LV1]
        lv2 = self._slots[SLOT_LV2]
        if (
            used_token
            and used_token == lv1.token
            and lv2.token
            and lv2.token != used_token
            and lv2.usable is not False
        ):
            return lv2.token
        return ""

    def mark_token_invalid(self, token: str, reason: str) -> None:
        """把使用该令牌的所有档位标记为失效。"""
        for slot in self._slots.values():
            if token and slot.token == token:
                self.mark_invalid(slot.name, reason)

    def mark_invalid(self, name: str, reason: str) -> None:
        """标记指定档位失效，并向 AstrBot 输出一次警告日志。"""
        slot = self._slots[name]
        reason = str(reason or "令牌无效").strip()[:200]
        if slot.usable is False:
            # 同一令牌在启动校验和实际请求中可能先后被判定失效，
            # 只更新原因，避免同一次失效重复输出警告。
            slot.reason = reason
            return
        slot.usable = False
        slot.reason = reason

        if name == SLOT_LV1:
            lv2 = self._slots[SLOT_LV2]
            if lv2.token and lv2.token == slot.token:
                self._warn(
                    f"配置的 LV1 令牌无效（{reason}），且未配置独立的 LV2 令牌，"
                    "LV1 级接口可能无法使用"
                )
            elif lv2.token and lv2.usable is not False:
                self._warn(
                    f"配置的 LV1 令牌无效（{reason}），"
                    "LV1 级接口将回退使用 LV2 令牌"
                )
            elif lv2.token:
                self._warn(
                    f"配置的 LV1 令牌无效（{reason}），且 LV2 令牌同样不可用"
                )
            else:
                self._warn(
                    f"配置的 LV1 令牌无效（{reason}），且未配置 LV2 令牌，"
                    "LV1 级接口可能无法使用"
                )
        else:
            self._warn(f"配置的 LV2 令牌无效（{reason}），LV2 级接口将无法使用")

    def mark_valid(self, name: str) -> None:
        """把指定档位标记为可用。"""
        slot = self._slots[name]
        was_invalid = slot.usable is False
        slot.usable = True
        slot.reason = ""
        if was_invalid:
            self._info(f"{slot.label} 令牌已恢复可用")

    def apply_stats(self, name: str, stats: Mapping[str, Any] | None) -> None:
        """根据 ``/token/stats`` 的返回更新指定档位状态。"""
        slot = self._slots[name]
        if not isinstance(stats, Mapping):
            return

        slot.stats = dict(stats)
        valid = stats.get("valid")
        if valid is False:
            self.mark_invalid(name, str(stats.get("reason") or "令牌校验未通过"))
            return
        if valid is not True:
            # 网络异常或接口未返回有效标记时保持原状态，不误判为失效。
            return

        level = nonnegative_int(stats.get("level"))
        remaining = nonnegative_int(stats.get("remaining"))
        if level is not None and level < slot.level:
            self.mark_invalid(
                name,
                f"令牌等级 LV.{level}，低于该档位要求的 LV.{slot.level}",
            )
            return
        if remaining is not None and remaining <= 0:
            self.mark_invalid(name, "令牌剩余次数为 0")
            return
        self.mark_valid(name)
