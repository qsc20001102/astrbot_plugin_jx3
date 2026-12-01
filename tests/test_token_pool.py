"""LV1 / LV2 令牌选择、失效回退与请求注入的回归测试。"""

import ast
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

host = types.ModuleType("astrbot")
host.logger = Mock()
api = types.ModuleType("astrbot.api")
api.logger = host.logger
api.AstrBotConfig = dict
with patch.dict(
    "sys.modules",
    {
        "astrbot": host,
        "astrbot.api": api,
        "astrbot.api.message_components": types.ModuleType(
            "astrbot.api.message_components"
        ),
    },
):
    from core.api_catalog import API_CATALOG, API_LEVELS
    from core.jx3api_data import JX3APIService
    from core.request import APIErrorResponse
    from core.token_pool import TokenPool, is_invalid_token_error


class ApiLevelCatalogTest(unittest.TestCase):
    def test_levels_cover_every_cached_endpoint(self):
        self.assertEqual(set(API_LEVELS), set(API_CATALOG))
        self.assertTrue(set(API_LEVELS.values()) <= {0, 1, 2})

    def test_known_levels_match_official_documentation(self):
        self.assertEqual(API_LEVELS["/active/calendar"], 0)
        self.assertEqual(API_LEVELS["/arena/recent"], 1)
        self.assertEqual(API_LEVELS["/role/online/status"], 1)
        self.assertEqual(API_LEVELS["/chitu/records"], 2)
        self.assertEqual(API_LEVELS["/calcd/attribute"], 2)
        self.assertEqual(API_LEVELS["/monster/forward"], 2)

    def test_service_paths_all_have_a_registered_level(self):
        """业务代码中出现的接口路径都必须登记等级，避免新增接口漏配令牌。"""
        source = Path(__file__).parents[1] / "core" / "jx3api_data.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        paths = {
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.startswith("/")
            and " " not in node.value
        }
        # 令牌统计是鉴权接口，不属于按等级选择令牌的业务接口。
        paths -= {"/", "/token/stats"}
        self.assertEqual(paths - set(API_LEVELS), set())


class TokenPoolTest(unittest.TestCase):
    @staticmethod
    def make_pool(**config):
        warnings: list[str] = []
        infos: list[str] = []
        pool = TokenPool(config, warn=warnings.append, info=infos.append)
        return pool, warnings, infos

    def test_lv1_prefers_lv1_and_lv2_only_uses_lv2(self):
        pool, _, _ = self.make_pool(
            jx3api_token_lv1="lv1-token",
            jx3api_token_lv2="lv2-token",
        )
        self.assertEqual(pool.token_for(1), "lv1-token")
        self.assertEqual(pool.token_for(2), "lv2-token")
        self.assertEqual(pool.token_for(0), "")

    def test_lv1_uses_lv2_when_lv1_is_missing(self):
        pool, _, infos = self.make_pool(jx3api_token_lv2="lv2-token")
        self.assertEqual(pool.token_for(1), "lv2-token")
        self.assertTrue(any("未配置 LV1" in message for message in infos))

    def test_lv1_invalid_falls_back_to_lv2_and_warns_once(self):
        pool, warnings, _ = self.make_pool(
            jx3api_token_lv1="lv1-token",
            jx3api_token_lv2="lv2-token",
        )
        pool.mark_invalid("lv1", "token 无效")
        self.assertEqual(pool.token_for(1), "lv2-token")
        self.assertEqual(pool.fallback_token(1, "lv1-token"), "lv2-token")
        pool.mark_invalid("lv1", "token 无效")
        self.assertEqual(
            sum("LV1 令牌无效" in message for message in warnings), 1
        )

    def test_lv2_never_falls_back_to_lv1(self):
        pool, _, _ = self.make_pool(jx3api_token_lv1="lv1-token")
        self.assertEqual(pool.token_for(2), "")
        self.assertEqual(pool.fallback_token(2, "lv1-token"), "")

    def test_legacy_token_fills_empty_slots(self):
        pool, warnings, _ = self.make_pool(jx3api_token="legacy-token")
        self.assertEqual(pool.token_for(1), "legacy-token")
        self.assertEqual(pool.token_for(2), "legacy-token")
        self.assertTrue(any("旧版 jx3api_token" in message for message in warnings))

    def test_stats_level_and_remaining_affect_usability(self):
        pool, _, _ = self.make_pool(
            jx3api_token_lv1="lv1-token",
            jx3api_token_lv2="lv2-token",
        )
        pool.apply_stats(
            "lv1", {"valid": True, "level": 1, "remaining": 10}
        )
        self.assertIs(pool.slot("lv1").usable, True)

        pool.apply_stats(
            "lv2", {"valid": True, "level": 1, "remaining": 10}
        )
        self.assertIs(pool.slot("lv2").usable, False)
        self.assertIn("等级", pool.slot("lv2").reason)

        pool.apply_stats(
            "lv2", {"valid": True, "level": 2, "remaining": 0}
        )
        self.assertIs(pool.slot("lv2").usable, False)

    def test_invalid_token_error_detection(self):
        self.assertTrue(is_invalid_token_error(APIErrorResponse(401, "token 无效")))
        self.assertTrue(is_invalid_token_error(APIErrorResponse(403, "令牌不存在")))
        self.assertFalse(
            is_invalid_token_error(APIErrorResponse(403, "令牌权限不足"))
        )
        self.assertFalse(is_invalid_token_error(APIErrorResponse(400, "参数不正确")))


class TokenRequestTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.service = JX3APIService(
            {
                "jx3api_token_lv1": "lv1-token",
                "jx3api_token_lv2": "lv2-token",
            },
            None,
        )
        self.api_get = AsyncMock()
        self.service._api.get = self.api_get
        host.logger.reset_mock()

    async def asyncTearDown(self):
        await self.service.close()

    async def test_lv1_request_injects_lv1_token(self):
        self.api_get.return_value = {"ok": True}
        await self.service._cached_request("/school/matrix", {"kungfu": "唐门"})
        self.assertEqual(
            self.api_get.await_args.kwargs["params"],
            {"kungfu": "唐门", "token": "lv1-token"},
        )

    async def test_lv1_request_retries_with_lv2_after_invalid_token(self):
        self.api_get.side_effect = [
            APIErrorResponse(401, "token 无效"),
            {"ok": True},
        ]
        data, _ = await self.service._cached_request(
            "/school/matrix", {"kungfu": "唐门"}
        )
        self.assertEqual(data, {"ok": True})
        self.assertEqual(self.api_get.await_count, 2)
        first, second = self.api_get.await_args_list
        self.assertEqual(first.kwargs["params"]["token"], "lv1-token")
        self.assertEqual(second.kwargs["params"]["token"], "lv2-token")
        warning_text = " ".join(
            str(call) for call in host.logger.warning.mock_calls
        )
        self.assertIn("LV1 令牌无效", warning_text)

    async def test_lv1_request_uses_lv2_when_lv1_is_not_configured(self):
        service = JX3APIService({"jx3api_token_lv2": "lv2-token"}, None)
        service._api.get = AsyncMock(return_value={"ok": True})
        try:
            await service._cached_request("/school/matrix", {"kungfu": "唐门"})
        finally:
            await service.close()
        self.assertEqual(
            service._api.get.await_args.kwargs["params"],
            {"kungfu": "唐门", "token": "lv2-token"},
        )

    async def test_lv2_request_uses_lv2_and_does_not_retry_with_lv1(self):
        self.api_get.side_effect = [
            APIErrorResponse(401, "token 无效"),
            {"ok": True},
        ]
        data, _ = await self.service._cached_request("/chitu/records", {})
        self.assertIsInstance(data, APIErrorResponse)
        self.assertEqual(self.api_get.await_count, 1)
        self.assertEqual(
            self.api_get.await_args.kwargs["params"]["token"], "lv2-token"
        )
        warning_text = " ".join(
            str(call) for call in host.logger.warning.mock_calls
        )
        self.assertIn("LV2 令牌无效", warning_text)

    async def test_lv0_request_sends_no_token(self):
        self.api_get.return_value = {"ok": True}
        await self.service._cached_request("/active/calendar", {"mode": "day"})
        self.assertNotIn("token", self.api_get.await_args.kwargs["params"])

    async def test_role_online_puts_token_in_header(self):
        self.api_get.return_value = []
        self.service._api.post = AsyncMock(return_value=[])
        await self.service._cached_request(
            "/role/online/status",
            {"query": [{"server": "梦江南", "name": "测试角色"}]},
            method="POST",
            token_in_header=True,
        )
        self.assertEqual(
            self.service._api.post.await_args.kwargs["headers"],
            {"token": "lv1-token"},
        )
        self.assertNotIn(
            "token", self.service._api.post.await_args.kwargs["data"]
        )


if __name__ == "__main__":
    unittest.main()
