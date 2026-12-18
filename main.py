# -*- coding: utf-8 -*-
"""
astrbot_plugin_group_poke —— 群聊指定戳一戳

在群里「指定某位群友」戳一戳（QQ 的戳一戳 / 拍一拍）：

    /戳 @张三            —— 直接 @ 目标
    /戳 123456789        —— 按 QQ 号
    /戳 张三 3           —— 按群名片 / 昵称，连戳 3 下
    引用对方消息后 /戳    —— 戳被引用的人
    /戳 我               —— 戳自己

另外注册了一个 LLM 工具 poke_group_member，群里直接说「戳一下张三」也能被
大模型调用（可在配置里关闭）。

实现要点：
1. 通过 OneBot v11 的 send_poke 动作戳人，失败时依次尝试 group_poke / friend_poke；
2. 全部接口都不可用时，按配置降级为「@ 对方 + 文字提醒」；
3. 带冷却、每群限流、黑白名单、管理员限定，避免被刷爆接口触发风控。
"""

import asyncio
import random
import re
import time
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import At, Plain, Reply
from astrbot.api.star import Context, Star, register

PLUGIN_NAME = "astrbot_plugin_group_poke"
PLUGIN_VERSION = "1.0.3"
HANDLED_FLAG = "_group_poke_handled"

USAGE_TEXT = (
    "戳一戳用法：\n"
    "· /戳 @群友 —— 戳他一下\n"
    "· /戳 123456789 —— 按 QQ 号戳\n"
    "· /戳 小明 3 —— 按群名片/昵称戳 3 下（也可写「三下」「五次」）\n"
    "· 引用对方消息后发 /戳 —— 戳被引用的人\n"
    "· /戳 我 —— 戳自己"
)

PRIVATE_USAGE_TEXT = (
    "私聊戳人要带上群：\n"
    "· /戳 123456789 87654321 —— 群号 + QQ 号\n"
    "· /戳 摸鱼群 小明 3 —— 群名 + 群名片/昵称，戳 3 下\n"
    "· /戳 群列表 —— 看看机器人在哪些群\n"
    "（群名写不准就用群号，最保险）"
)

DEFAULT_TEMPLATES = [
    "{sender} 戳了戳 {target}",
    "{sender} 轻轻地戳了戳 {target}",
    "{target} 被 {sender} 戳了戳",
]

# 「戳中笑点」「戳到痛处」这类不是指令，命中后静默忽略，免得误触发
_NON_COMMAND_PREFIX = (
    "中", "了", "到", "破", "穿", "进", "出", "疼", "痛", "死",
    "爆", "开", "醒", "起",
)
# 「戳一下」里这种填充词不算目标
_FILLER_TOKENS = {"一下", "一下下", "下", "次", "下下", "一", "个"}

_LEAD_PUNCT_RE = re.compile(r"^[\s/／!！.。,，]+")
_CMD_STRIP_RE = re.compile(r"^(?:戳一戳|戳戳|戳一下|戳|poke)\s*", re.IGNORECASE)
_TIMES_RE = re.compile(r"^[xX×*]?(\d{1,3})\s*(?:次|下)?$")
_CN_TIMES_RE = re.compile(r"^([一二两三四五六七八九十]{1,3})(?:次|下)?$")
# 「张三5下」「红红两次」这种把名字和次数粘在一起的写法
_EMBED_TIMES_RE = re.compile(
    r"^(?P<name>.+?)(?P<num>[xX×*]?\d{1,3}|[一二两三四五六七八九十]{1,3})(?:次|下)$"
)
_QQ_RE = re.compile(r"^\d{5,12}$")
_SPLIT_RE = re.compile(r"[\s,，、;；]+")

_CN_DIGITS = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}

# QQ 侧限流类报错的关键词，命中后翻译成人话
_THROTTLE_HINTS = (
    "频繁", "太快", "操作太", "稍后", "too fast", "too frequent",
    "frequent", "rate limit", "flood",
)


def _cn_to_int(text: str) -> Optional[int]:
    """中文数字转整数：三 -> 3、两 -> 2、十二 -> 12、二十 -> 20。"""
    text = str(text or "").strip()
    if not text:
        return None
    if text in _CN_DIGITS:
        return _CN_DIGITS[text]
    if "十" in text:
        head, _, tail = text.partition("十")
        if head and head not in _CN_DIGITS:
            return None
        if tail and tail not in _CN_DIGITS:
            return None
        tens = _CN_DIGITS[head] if head else 1
        ones = _CN_DIGITS[tail] if tail else 0
        return tens * 10 + ones
    return None


def _parse_times(token: str) -> Optional[int]:
    """解析「3」「x3」「3下」「五次」「两下」这类次数写法。"""
    token = str(token or "").strip()
    if not token:
        return None
    matched = _TIMES_RE.match(token)
    if matched:
        return int(matched.group(1))
    matched = _CN_TIMES_RE.match(token)
    if matched:
        return _cn_to_int(matched.group(1))
    return None


def _to_int(value: Any) -> Optional[int]:
    """把 "123456" / 123456 统一转成 int，转不了返回 None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if text.isdigit():
        try:
            return int(text)
        except ValueError:
            return None
    return None


def _safe_llm_tool(name: str):
    """注册 LLM 工具；老版本 AstrBot 没有 filter.llm_tool 时降级为普通方法。"""

    def decorator(func):
        tool = getattr(filter, "llm_tool", None)
        if tool is None:
            logger.warning("[GroupPoke] 当前 AstrBot 不支持 llm_tool，LLM 工具未注册")
            return func
        try:
            return tool(name=name)(func)
        except TypeError:
            try:
                return tool(name)(func)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[GroupPoke] 注册 LLM 工具失败: {exc}")
                return func
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[GroupPoke] 注册 LLM 工具失败: {exc}")
            return func

    return decorator


@register(
    PLUGIN_NAME,
    "Norharbor",
    "群聊指定戳一戳：/戳 @群友、QQ 号、群名片或引用回复，支持连戳次数、冷却限流与 LLM 工具调用",
    PLUGIN_VERSION,
    "https://github.com/Norharbor/astrbot_plugin_group_poke",
)
class GroupPokePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

        # ---------------- 功能开关 ----------------
        self.enable_command = self._cfg_bool("enable_command", True)
        self.enable_llm_tool = self._cfg_bool("enable_llm_tool", True)
        self.allow_private = self._cfg_bool("allow_private", False)
        self.private_requires_group = self._cfg_bool("private_requires_group", True)
        self.private_whitelist = set(self._cfg_list("private_whitelist"))
        self.admin_only = self._cfg_bool("admin_only", False)
        self.allow_self_poke = self._cfg_bool("allow_self_poke", False)
        self.allow_poke_bot = self._cfg_bool("allow_poke_bot", False)
        self.silent_mode = self._cfg_bool("silent_mode", False)
        self.fallback_to_at = self._cfg_bool("fallback_to_at", True)

        # ---------------- 频率与次数 ----------------
        self.max_times = self._cfg_int("max_times", 10, 1, 50)
        self.default_times = self._cfg_int("default_times", 1, 1, 10)
        self.poke_interval = self._cfg_float("poke_interval", 1.5, 0.0, 10.0)
        self.poke_jitter = self._cfg_float("poke_jitter", 0.25, 0.0, 0.8)
        self.retry_times = self._cfg_int("retry_times", 1, 0, 3)
        self.retry_delay = self._cfg_float("retry_delay", 2.0, 0.0, 15.0)
        self.cooldown_seconds = self._cfg_int("cooldown_seconds", 3, 0, 3600)
        self.target_cooldown_seconds = self._cfg_int("target_cooldown_seconds", 0, 0, 3600)
        self.group_rate_limit = self._cfg_int("group_rate_limit", 10, 0, 1000)
        self.member_cache_ttl = self._cfg_int("member_cache_ttl", 300, 30, 86400)

        # ---------------- 黑白名单 ----------------
        self.group_whitelist = set(self._cfg_list("group_whitelist"))
        self.group_blacklist = set(self._cfg_list("group_blacklist"))
        self.user_whitelist = set(self._cfg_list("user_whitelist"))
        self.user_blacklist = set(self._cfg_list("user_blacklist"))

        # ---------------- 文案 ----------------
        self.success_templates = self._cfg_list("success_templates") or list(DEFAULT_TEMPLATES)
        self.empty_target_action = str(
            self._cfg("empty_target_action", "usage") or "usage"
        ).strip().lower()
        if self.empty_target_action not in ("usage", "self"):
            self.empty_target_action = "usage"

        # ---------------- 运行时缓存 ----------------
        self._member_cache: Dict[str, Tuple[float, List[dict]]] = {}
        self._group_cache: Tuple[float, List[dict]] = (0.0, [])
        self._sender_cd: Dict[str, float] = {}
        self._target_cd: Dict[Tuple[str, str], float] = {}
        self._group_hits: Dict[str, List[float]] = {}

        logger.info(
            "[GroupPoke] 已加载：指令=%s，LLM工具=%s，默认连戳=%s 下，单次上限=%s 下，间隔=%s 秒，私聊指定群=%s"
            % ("开" if self.enable_command else "关",
               "开" if self.enable_llm_tool else "关",
               self.default_times,
               self.max_times,
               self.poke_interval,
               "开" if self.private_requires_group else "关")
        )

    # ------------------------------------------------------------------
    # 配置读取
    # ------------------------------------------------------------------
    def _cfg(self, key: str, default: Any) -> Any:
        try:
            value = self.config.get(key, default)
        except Exception:  # noqa: BLE001
            return default
        return default if value is None else value

    def _cfg_bool(self, key: str, default: bool) -> bool:
        value = self._cfg(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on", "开", "是")
        return bool(value)

    def _cfg_int(self, key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(float(self._cfg(key, default)))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    def _cfg_float(self, key: str, default: float, low: float, high: float) -> float:
        try:
            value = float(self._cfg(key, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    def _cfg_list(self, key: str) -> List[str]:
        value = self._cfg(key, [])
        if value is None:
            return []
        if isinstance(value, str):
            items = re.split(r"[\s,，、;；]+", value)
        elif isinstance(value, (list, tuple, set)):
            items = list(value)
        else:
            items = [value]
        result: List[str] = []
        for item in items:
            text = str(item).strip()
            if text and text not in result:
                result.append(text)
        return result

    # ------------------------------------------------------------------
    # 平台 / 事件小工具
    # ------------------------------------------------------------------
    def _platform_name(self, event: AstrMessageEvent) -> str:
        try:
            return str(event.get_platform_name() or "")
        except Exception:  # noqa: BLE001
            return ""

    def _get_bot(self, event: AstrMessageEvent) -> Any:
        bot = getattr(event, "bot", None)
        if bot is None:
            return None
        if hasattr(bot, "call_action"):
            return bot
        api = getattr(bot, "api", None)
        if api is not None and hasattr(api, "call_action"):
            return bot
        return None

    async def _call_action(self, bot: Any, action: str, **params: Any) -> Any:
        caller = getattr(bot, "call_action", None)
        if caller is None:
            caller = getattr(getattr(bot, "api", None), "call_action")
        return await caller(action, **params)

    def _group_id(self, event: AstrMessageEvent) -> str:
        try:
            return str(event.get_group_id() or "")
        except Exception:  # noqa: BLE001
            return ""

    def _sender_id(self, event: AstrMessageEvent) -> str:
        try:
            return str(event.get_sender_id() or "")
        except Exception:  # noqa: BLE001
            return ""

    def _sender_name(self, event: AstrMessageEvent) -> str:
        try:
            name = str(event.get_sender_name() or "").strip()
        except Exception:  # noqa: BLE001
            name = ""
        return name or self._sender_id(event) or "有人"

    def _self_id(self, event: AstrMessageEvent) -> str:
        try:
            return str(event.get_self_id() or "")
        except Exception:  # noqa: BLE001
            return ""

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        try:
            if event.is_admin():
                return True
        except Exception:  # noqa: BLE001
            pass
        # 私聊里没有群角色，private_whitelist 里的 QQ 当作管理员
        try:
            if not self._group_id(event) and self._sender_id(event) in self.private_whitelist:
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            raw = getattr(event.message_obj, "raw_message", None) or {}
            sender = raw.get("sender") if isinstance(raw, dict) else None
            role = str((sender or {}).get("role") or "").lower()
            return role in ("owner", "admin")
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------
    # 解析：@ / 引用 / QQ 号 / 昵称 / 次数
    # ------------------------------------------------------------------
    def _plain_text(self, event: AstrMessageEvent) -> str:
        parts: List[str] = []
        try:
            for comp in getattr(event.message_obj, "message", []) or []:
                if isinstance(comp, Plain):
                    parts.append(str(getattr(comp, "text", "") or ""))
        except Exception:  # noqa: BLE001
            parts = []
        text = "".join(parts)
        if not text.strip():
            try:
                text = str(getattr(event, "message_str", "") or "")
            except Exception:  # noqa: BLE001
                text = ""
        return text

    def _split_text(self, text: str) -> Dict[str, Any]:
        """把「戳 张三 3」这类文本拆成 QQ 号、昵称候选和次数（times=0 表示没写次数）。"""
        text = _LEAD_PUNCT_RE.sub("", str(text or ""))
        text = _CMD_STRIP_RE.sub("", text, count=1)
        tokens = [tok for tok in _SPLIT_RE.split(text.strip()) if tok]

        times = 0
        qq_tokens: List[str] = []
        name_tokens: List[str] = []
        ordered: List[str] = []
        for tok in tokens:
            # 有些适配器会把 @ 渲染成文本，这里统一去掉前缀再判断
            tok = tok.lstrip("@＠")
            if not tok or tok in _FILLER_TOKENS:
                continue
            value = _parse_times(tok)
            if value is not None:
                times = value
                continue
            embedded = _EMBED_TIMES_RE.match(tok)
            if embedded:
                value = _parse_times(embedded.group("num"))
                if value is not None:
                    times = value
                    tok = embedded.group("name")
            ordered.append(tok)
            if _QQ_RE.match(tok):
                qq_tokens.append(tok)
                continue
            if tok in ("我", "自己", "me", "myself"):
                name_tokens.append("__self__")
                continue
            name_tokens.append(tok)
        return {
            "qq_tokens": qq_tokens,
            "name_tokens": name_tokens,
            "ordered": ordered,
            "times": times,
            "rest": text.strip(),
        }

    def _parse_request(self, event: AstrMessageEvent) -> Dict[str, Any]:
        at_ids: List[str] = []
        reply_id: Optional[str] = None
        try:
            components = list(getattr(event.message_obj, "message", []) or [])
        except Exception:  # noqa: BLE001
            components = []

        for comp in components:
            cls_name = type(comp).__name__
            if cls_name == "At" or isinstance(comp, At):
                qq = str(getattr(comp, "qq", "") or "").strip()
                if qq and qq != "all" and qq not in at_ids:
                    at_ids.append(qq)
            elif cls_name == "Reply" or isinstance(comp, Reply):
                rid = getattr(comp, "id", None) or getattr(comp, "message_id", None)
                if rid:
                    reply_id = str(rid)

        parsed = self._split_text(self._plain_text(event))
        parsed.update({"at_ids": at_ids, "reply_id": reply_id})
        return parsed

    def _req_from_text(self, event: AstrMessageEvent, member: str, times: Any) -> Dict[str, Any]:
        """LLM 工具走这里：只看模型给的 member 文本，不再吃原消息里的 @。"""
        parsed = self._split_text(str(member or ""))
        try:
            times_value = int(float(times))
        except (TypeError, ValueError):
            times_value = 0
        # times 没给（0）就沿用 member 文本里写的次数，再没有就用 default_times
        if times_value > 0:
            parsed["times"] = times_value
        parsed.update({"at_ids": [], "reply_id": None})
        return parsed

    def _looks_like_non_command(self, req: Dict[str, Any]) -> bool:
        """「戳中笑点」这类别误判成指令。"""
        if req["at_ids"] or req["reply_id"] or req["qq_tokens"]:
            return False
        names = [tok for tok in req["name_tokens"] if tok != "__self__"]
        if not names:
            return False
        return names[0].startswith(_NON_COMMAND_PREFIX)

    # ------------------------------------------------------------------
    # 群成员解析
    # ------------------------------------------------------------------
    @staticmethod
    def _member_name(member: Any) -> str:
        if not isinstance(member, dict):
            return ""
        return str(
            member.get("card") or member.get("nickname") or member.get("user_id") or ""
        ).strip()

    @staticmethod
    def _unwrap_list(data: Any) -> List[dict]:
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            for key in ("data", "members", "list"):
                value = data.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
        return []

    async def _get_members(self, event: AstrMessageEvent, group_id: str) -> List[dict]:
        if not group_id:
            return []
        now = time.time()
        cached = self._member_cache.get(group_id)
        if cached and now - cached[0] < self.member_cache_ttl:
            return cached[1]

        bot = self._get_bot(event)
        if bot is None:
            return []
        try:
            data = await self._call_action(
                bot, "get_group_member_list", group_id=_to_int(group_id)
            )
            members = self._unwrap_list(data)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[GroupPoke] 获取群成员列表失败: {exc}")
            return []
        if members:
            self._member_cache[group_id] = (now, members)
        return members

    def _match_members(self, members: List[dict], keyword: str) -> List[dict]:
        key = keyword.casefold().strip()
        if not key:
            return []
        exact: List[dict] = []
        partial: List[dict] = []
        for member in members:
            card = str(member.get("card") or "").casefold()
            nick = str(member.get("nickname") or "").casefold()
            if key == card or key == nick:
                exact.append(member)
            elif key in card or key in nick:
                partial.append(member)
        result = exact or partial
        # 按 user_id 去重，避免同名重复
        unique: List[dict] = []
        seen = set()
        for member in result:
            uid = str(member.get("user_id"))
            if uid in seen:
                continue
            seen.add(uid)
            unique.append(member)
        return unique

    def _display_name(self, uid: str, group_id: str) -> str:
        cached = self._member_cache.get(group_id)
        if cached:
            for member in cached[1]:
                if str(member.get("user_id")) == uid:
                    name = self._member_name(member)
                    if name:
                        return name
        return uid

    # ------------------------------------------------------------------
    # 群列表 / 私聊指定群
    # ------------------------------------------------------------------
    async def _get_groups(self, event: AstrMessageEvent) -> List[dict]:
        """机器人所在的群列表，带缓存。"""
        now = time.time()
        cached_at, cached = self._group_cache
        if cached and now - cached_at < self.member_cache_ttl:
            return cached

        bot = self._get_bot(event)
        if bot is None:
            return []
        try:
            data = await self._call_action(bot, "get_group_list")
        except Exception as exc:  # noqa: BLE001
            logger.warning("[GroupPoke] get_group_list 失败：%s", exc)
            return []

        groups: List[dict] = []
        for item in self._unwrap_list(data):
            gid = str(item.get("group_id") or item.get("id") or "").strip()
            if not gid:
                continue
            groups.append({
                "group_id": gid,
                "group_name": str(item.get("group_name") or item.get("name") or "").strip(),
            })
        self._group_cache = (now, groups)
        return groups

    @staticmethod
    def _match_group(token: str, groups: List[dict]) -> Tuple[str, str, List[dict]]:
        """把一个 token 当成群来认：群号、「群123456」、「g123456」或群名。

        返回 (group_id, group_name, 多个同名候选)。
        """
        raw = str(token or "").strip()
        if not raw:
            return "", "", []
        cand = raw
        for prefix in ("群号", "群", "g", "G", "#"):
            if cand.startswith(prefix) and len(cand) > len(prefix):
                cand = cand[len(prefix):].strip()
                break
        if not cand:
            return "", "", []

        by_id = {str(g.get("group_id")): g for g in groups}
        if cand in by_id:
            group = by_id[cand]
            return str(group.get("group_id")), str(group.get("group_name") or cand), []

        exact = [g for g in groups if str(g.get("group_name") or "").strip() == cand]
        if exact:
            if len(exact) == 1:
                group = exact[0]
                return str(group.get("group_id")), str(group.get("group_name") or ""), []
            return "", "", exact

        partial = [g for g in groups if cand in str(g.get("group_name") or "")]
        if len(partial) == 1:
            group = partial[0]
            return str(group.get("group_id")), str(group.get("group_name") or ""), []
        if len(partial) > 1:
            return "", "", partial
        return "", "", []

    def _render_group_list(self, groups: List[dict], limit: int = 30) -> str:
        if not groups:
            return "机器人还没加入任何群，或者拿不到群列表（只有 OneBot/QQ 协议端支持）"
        lines = [f"机器人在这些群（共 {len(groups)} 个）："]
        for group in groups[:limit]:
            name = str(group.get("group_name") or "").strip() or "(没有群名)"
            lines.append(f"· {name}（{group.get('group_id')}）")
        if len(groups) > limit:
            lines.append(f"……还有 {len(groups) - limit} 个没列出来")
        return "\n".join(lines)

    @staticmethod
    def _is_group_list_request(req: Dict[str, Any]) -> bool:
        tokens = list(req.get("ordered") or [])
        if len(tokens) != 1:
            return False
        return tokens[0].strip().lower() in (
            "群列表", "群", "列表", "群号", "groups", "grouplist", "list",
        )

    async def _resolve_group(
        self, event: AstrMessageEvent, req: Dict[str, Any]
    ) -> Tuple[str, str, Dict[str, Any], str]:
        """私聊模式：从文本里找出「在哪个群」。返回 (群号, 群名, 去掉群 token 的 req, 错误提示)。"""
        groups = await self._get_groups(event)
        if not groups:
            return "", "", req, "拿不到群列表，私聊指定群戳人需要 OneBot/QQ 协议端支持"

        by_id = {str(g.get("group_id")): g for g in groups}
        tokens = list(req.get("ordered") or [])
        for token in tokens:
            gid, gname, ambiguous = self._match_group(token, groups)
            if gid:
                new_req = dict(req)
                new_req["qq_tokens"] = [t for t in req["qq_tokens"] if t != token]
                new_req["name_tokens"] = [t for t in req["name_tokens"] if t != token]
                return gid, gname, new_req, ""
            if ambiguous:
                preview = "、".join(
                    f"{g.get('group_name')}({g.get('group_id')})" for g in ambiguous[:5]
                )
                return "", "", req, f"「{token}」匹配到多个群：{preview}，请改用群号"

        # 有 token 但一个群都没认出来
        if tokens:
            token = tokens[0]
            if len(tokens) == 1 and _QQ_RE.match(token):
                return "", "", req, (
                    f"「{token}」像是 QQ 号，但私聊得先说清在哪个群："
                    f"「/戳 群号 {token}」。\n" + PRIVATE_USAGE_TEXT
                )
            return "", "", req, (
                f"没认出群「{token}」（群号/群名写错了，或者机器人不在那个群）。\n"
                "发「/戳 群列表」看机器人在哪些群。\n" + PRIVATE_USAGE_TEXT
            )
        return "", "", req, PRIVATE_USAGE_TEXT

    async def _reply_sender(self, event: AstrMessageEvent, reply_id: str) -> Optional[str]:
        bot = self._get_bot(event)
        if bot is None:
            return None
        message_id: Any = _to_int(reply_id) or reply_id
        try:
            data = await self._call_action(bot, "get_msg", message_id=message_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[GroupPoke] 读取被引用消息失败: {exc}")
            return None
        if isinstance(data, dict):
            sender = data.get("sender")
            if isinstance(sender, dict) and sender.get("user_id"):
                return str(sender.get("user_id"))
            if data.get("user_id"):
                return str(data.get("user_id"))
            inner = data.get("data")
            if isinstance(inner, dict):
                sender = inner.get("sender")
                if isinstance(sender, dict) and sender.get("user_id"):
                    return str(sender.get("user_id"))
        return None

    async def _resolve_targets(
        self, event: AstrMessageEvent, group_id: str, req: Dict[str, Any]
    ) -> Tuple[List[str], List[str]]:
        """返回 (目标 QQ 列表, 错误提示列表)。"""
        targets: List[str] = []
        errors: List[str] = []
        seen = set()

        def add(uid: Any) -> None:
            uid_text = str(uid or "").strip()
            if uid_text and uid_text not in seen:
                seen.add(uid_text)
                targets.append(uid_text)

        for qq in req["at_ids"]:
            add(qq)

        if req["reply_id"]:
            replied = await self._reply_sender(event, req["reply_id"])
            if replied:
                add(replied)
            else:
                errors.append("没能读到被引用消息的发送者，可以直接 @ 或发 QQ 号")

        for qq in req["qq_tokens"]:
            add(qq)

        for token in req["name_tokens"]:
            if token == "__self__":
                add(self._sender_id(event))
                continue
            members = await self._get_members(event, group_id)
            if not members:
                errors.append(
                    f"拿不到群成员列表，没法按昵称找「{token}」，请改用 @ 或 QQ 号"
                )
                continue
            matched = self._match_members(members, token)
            if not matched:
                errors.append(f"没找到群友「{token}」")
            elif len(matched) > 1:
                preview = "、".join(
                    f"{self._member_name(m)}({m.get('user_id')})" for m in matched[:5]
                )
                errors.append(f"「{token}」匹配到多个人：{preview}，请改用 @ 或 QQ 号")
            else:
                add(matched[0].get("user_id"))

        return targets, errors

    # ------------------------------------------------------------------
    # 权限 / 冷却 / 限流
    # ------------------------------------------------------------------
    def _check_access(self, event: AstrMessageEvent, group_id: str, sender_id: str) -> Optional[str]:
        """None=放行，""=静默忽略，其他=回一句提示。"""
        if self.admin_only and not self._is_admin(event):
            return "这个指令只有管理员能用哦"
        if group_id:
            if group_id in self.group_blacklist:
                return ""
            if self.group_whitelist and group_id not in self.group_whitelist:
                return ""
        if sender_id in self.user_blacklist:
            return ""
        if self.user_whitelist and sender_id not in self.user_whitelist:
            return "你不在戳一戳白名单里"
        return None

    def _filter_targets(self, event: AstrMessageEvent, targets: List[str]) -> Tuple[List[str], List[str]]:
        self_id = self._self_id(event)
        sender_id = self._sender_id(event)
        kept: List[str] = []
        blocked: List[str] = []
        for uid in targets:
            if uid == self_id and not self.allow_poke_bot:
                blocked.append("不能戳机器人自己")
                continue
            if uid == sender_id and not self.allow_self_poke:
                blocked.append("不能戳自己（需要的话在配置里打开 allow_self_poke）")
                continue
            kept.append(uid)
        return kept, blocked

    def _check_cooldown(self, group_id: str, sender_id: str, targets: List[str]) -> Optional[str]:
        now = time.time()
        if self.cooldown_seconds > 0:
            left = self.cooldown_seconds - (now - self._sender_cd.get(sender_id, 0.0))
            if left > 0:
                return f"慢一点，{left:.1f} 秒后再戳"
        if self.target_cooldown_seconds > 0:
            for uid in targets:
                left = self.target_cooldown_seconds - (
                    now - self._target_cd.get((group_id, uid), 0.0)
                )
                if left > 0:
                    return f"{self._display_name(uid, group_id)} 刚被戳过，{left:.1f} 秒后再来"
        if self.group_rate_limit > 0:
            hits = [ts for ts in self._group_hits.get(group_id, []) if now - ts < 60]
            self._group_hits[group_id] = hits
            if len(hits) >= self.group_rate_limit:
                return "本群戳得太频繁啦，歇一分钟再来"
        return None

    def _record_hit(self, group_id: str, sender_id: str, targets: List[str]) -> None:
        now = time.time()
        self._sender_cd[sender_id] = now
        for uid in targets:
            self._target_cd[(group_id, uid)] = now
        self._group_hits.setdefault(group_id, []).append(now)
        # 顺手清理一下，防止长期运行内存膨胀
        if len(self._sender_cd) > 800:
            cutoff = now - 3600
            self._sender_cd = {k: v for k, v in self._sender_cd.items() if v > cutoff}
        if len(self._target_cd) > 800:
            cutoff = now - 3600
            self._target_cd = {k: v for k, v in self._target_cd.items() if v > cutoff}

    # ------------------------------------------------------------------
    # 戳一戳
    # ------------------------------------------------------------------
    @staticmethod
    def _action_ok(result: Any) -> bool:
        if result is None:
            return True
        if isinstance(result, dict):
            status = str(result.get("status") or "").lower()
            if status and status not in ("ok", "async", "success"):
                return False
            retcode = result.get("retcode", 0)
            try:
                return int(retcode or 0) == 0
            except (TypeError, ValueError):
                return True
        return True

    async def _poke_once(self, bot: Any, group_id: str, uid: str) -> Tuple[bool, str]:
        gid = _to_int(group_id)
        user_id = _to_int(uid)
        if user_id is None:
            return False, f"目标 QQ 号不合法：{uid}"

        attempts: List[Tuple[str, Dict[str, Any]]] = []
        if gid is not None:
            attempts.append(("send_poke", {"user_id": user_id, "group_id": gid}))
            attempts.append(("group_poke", {"group_id": gid, "user_id": user_id}))
        else:
            attempts.append(("send_poke", {"user_id": user_id}))
            attempts.append(("friend_poke", {"user_id": user_id}))

        last_error = "接口没有返回结果"
        for action, params in attempts:
            try:
                result = await self._call_action(bot, action, **params)
            except Exception as exc:  # noqa: BLE001
                last_error = f"{action} 失败：{exc}"
                continue
            if self._action_ok(result):
                return True, action
            last_error = f"{action} 返回异常：{result}"
        logger.debug(f"[GroupPoke] 戳 {uid} 失败：{last_error}")
        return False, last_error

    async def _sleep_between_pokes(self) -> None:
        """连戳间隔 + 随机抖动，避免被 QQ 判定成机器刷屏。"""
        if self.poke_interval <= 0:
            return
        delay = self.poke_interval
        if self.poke_jitter > 0:
            delay *= random.uniform(1.0 - self.poke_jitter, 1.0 + self.poke_jitter)
        await asyncio.sleep(max(0.0, delay))

    def _friendly_error(self, info: str) -> str:
        """把「操作太频繁」这类报错翻译成人话。"""
        text = str(info or "")
        low = text.lower()
        for hint in _THROTTLE_HINTS:
            if hint in text or hint in low:
                return (
                    f"QQ 说戳得太频繁了（{text}）。已经放慢节奏，还不行就把 "
                    "poke_interval 调大（比如 2~3 秒）、max_times 调小"
                )
        return text

    async def _poke_target(
        self, event: AstrMessageEvent, group_id: str, uid: str, times: int
    ) -> Tuple[bool, str]:
        bot = self._get_bot(event)
        if bot is None:
            return False, "当前平台没有 OneBot 连接"
        for index in range(times):
            ok, info = await self._poke_once(bot, group_id, uid)
            attempt = 0
            while not ok and attempt < self.retry_times:
                attempt += 1
                if self.retry_delay > 0:
                    await asyncio.sleep(self.retry_delay)
                ok, info = await self._poke_once(bot, group_id, uid)
            if not ok:
                return False, self._friendly_error(info)
            if index + 1 < times:
                await self._sleep_between_pokes()
        return True, ""

    async def _fallback_at(self, event: AstrMessageEvent, uid: str, name: str) -> bool:
        """接口不支持戳一戳时，发一条 @ 对方的消息。"""
        if not self.fallback_to_at:
            return False
        qq = _to_int(uid)
        if qq is None:
            return False
        text = f"（戳一戳接口不可用，先用 @ 提醒一下 {name}）"
        try:
            await event.send(MessageChain([At(qq=str(qq)), Plain(" " + text)]))
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[GroupPoke] 降级 @ 失败: {exc}")
            return False

    def _render_success(self, event: AstrMessageEvent, target_name: str, times: int) -> str:
        sender = self._sender_name(event)
        template = random.choice(self.success_templates) if self.success_templates else "{sender} 戳了戳 {target}"
        try:
            text = str(template).format(sender=sender, target=target_name, times=times)
        except (KeyError, IndexError, ValueError):
            text = f"{sender} 戳了戳 {target_name}"
        if times > 1 and "{times}" not in str(template):
            text += f"（{times} 下）"
        return text

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    async def _process(
        self, event: AstrMessageEvent, req: Dict[str, Any]
    ) -> AsyncGenerator[str, None]:
        group_id = self._group_id(event)
        sender_id = self._sender_id(event)
        private_mode = not group_id
        group_name = ""

        if private_mode:
            # 私聊：必须说清在哪个群戳谁
            if self.private_whitelist and sender_id not in self.private_whitelist:
                yield "私聊戳人要在 private_whitelist 里，先把自己的 QQ 填进去"
                return
            if self.private_requires_group:
                if self._is_group_list_request(req):
                    groups = await self._get_groups(event)
                    yield self._render_group_list(groups)
                    return
                group_id, group_name, req, group_error = await self._resolve_group(event, req)
                if not group_id:
                    yield group_error or PRIVATE_USAGE_TEXT
                    return
                # 私聊里 @ 和引用都读不到群成员，清掉免得误伤
                req = dict(req)
                req["at_ids"] = []
                req["reply_id"] = None
            elif not self.allow_private:
                yield "这个要在群里用哦（需要私聊戳的话，把 allow_private 打开）"
                return

        access = self._check_access(event, group_id, sender_id)
        if access == "":
            return
        if access:
            yield access
            return

        requested = int(req.get("times") or 0)
        if requested <= 0:
            requested = self.default_times
        times = max(1, min(requested, self.max_times))
        clamp_note = ""
        if requested > self.max_times:
            clamp_note = f"（一次最多戳 {self.max_times} 下，已按 {self.max_times} 下处理）"

        targets, errors = await self._resolve_targets(event, group_id, req)

        if not targets and not errors:
            if self.empty_target_action == "self":
                targets = [sender_id]
            else:
                yield PRIVATE_USAGE_TEXT if private_mode else USAGE_TEXT
                return

        targets, blocked = self._filter_targets(event, targets)

        if not targets:
            messages = list(errors) + list(blocked)
            yield "\n".join(messages) if messages else (
                PRIVATE_USAGE_TEXT if private_mode else USAGE_TEXT
            )
            return

        cooldown = self._check_cooldown(group_id, sender_id, targets)
        if cooldown:
            yield cooldown
            return

        if self._get_bot(event) is None:
            yield "当前平台不支持戳一戳（没有拿到 OneBot 连接，只有 QQ/OneBot 协议端能用）"
            return

        lines: List[str] = []
        any_ok = False
        # 私聊模式下 @ 落不到群里，降级方案改成明说，不再 @
        use_fallback = self.fallback_to_at and not private_mode
        prefix = f"【{group_name}】" if private_mode and group_name else ""
        for uid in targets:
            name = self._display_name(uid, group_id)
            ok, info = await self._poke_target(event, group_id, uid, times)
            if ok:
                any_ok = True
                lines.append(prefix + self._render_success(event, name, times))
            elif use_fallback and await self._fallback_at(event, uid, name):
                any_ok = True
                lines.append(f"{prefix}{name}（戳一戳接口不可用，已改成 @ 提醒）")
            else:
                lines.append(f"{name} 戳失败了：{info}")

        if any_ok:
            self._record_hit(group_id, sender_id, targets)
        lines.extend(errors)
        lines.extend(blocked)
        if any_ok and clamp_note:
            lines.append(clamp_note)

        if self.silent_mode and any_ok and not errors and not blocked:
            return
        yield "\n".join(line for line in lines if line)

    async def _command_flow(self, event: AstrMessageEvent) -> AsyncGenerator[str, None]:
        if not self.enable_command:
            return
        try:
            if event.get_extra(HANDLED_FLAG):
                return
        except Exception:  # noqa: BLE001
            pass

        req = self._parse_request(event)
        if self._looks_like_non_command(req):
            return

        try:
            event.set_extra(HANDLED_FLAG, True)
        except Exception:  # noqa: BLE001
            pass
        try:
            event.stop_event()
        except Exception:  # noqa: BLE001
            pass

        async for message in self._process(event, req):
            yield message

    # ------------------------------------------------------------------
    # 指令入口
    # ------------------------------------------------------------------
    @filter.command("戳")
    async def cmd_poke(self, event: AstrMessageEvent):
        async for message in self._command_flow(event):
            yield event.plain_result(message)

    @filter.command("poke")
    async def cmd_poke_en(self, event: AstrMessageEvent):
        async for message in self._command_flow(event):
            yield event.plain_result(message)

    @filter.command("Poke")
    async def cmd_poke_en_upper(self, event: AstrMessageEvent):
        async for message in self._command_flow(event):
            yield event.plain_result(message)

    # ------------------------------------------------------------------
    # LLM 工具
    # ------------------------------------------------------------------
    @_safe_llm_tool("poke_group_member")
    async def poke_group_member(
        self, event: AstrMessageEvent, member: str = "", times: int = 0
    ):
        """在群聊里戳一戳（QQ 的戳一戳 / 拍一拍）指定的群友。

        Args:
            member(string): 要戳的群友，可以是 QQ 号、群名片或昵称；填「我」表示发消息的人
            times(number): 连戳几下；不填则按插件配置的默认次数，超过上限会被截断
        """
        if not self.enable_llm_tool:
            yield event.plain_result("戳一戳工具已被管理员关闭")
            return
        req = self._req_from_text(event, member, times)
        async for message in self._process(event, req):
            yield event.plain_result(message)

    async def terminate(self):
        self._member_cache.clear()
        self._sender_cd.clear()
        self._target_cd.clear()
        self._group_hits.clear()
