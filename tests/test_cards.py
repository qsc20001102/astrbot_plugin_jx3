"""角色名片接口、指令别名与合并转发的回归测试。"""

import ast
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from core.sqlite import AsyncSQLiteDB

ROOT = Path(__file__).resolve().parents[1]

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
    import core.jx3api_data as jx3api_module
    from core.cache import CacheService
    from core.request import APIErrorResponse


class FakePlain:
    def __init__(self, text):
        self.text = text

    def __eq__(self, other):
        return isinstance(other, FakePlain) and self.text == other.text

    def __repr__(self):
        return f"FakePlain({self.text!r})"


class FakeImage:
    def __init__(self, url):
        self.url = url

    @classmethod
    def fromURL(cls, url):
        return cls(url)

    def __eq__(self, other):
        return isinstance(other, FakeImage) and self.url == other.url

    def __repr__(self):
        return f"FakeImage({self.url!r})"


class FakeNode:
    def __init__(self, content, name="", uin="0", **_kwargs):
        self.content = list(content)
        self.name = name
        self.uin = uin


class FakeNodes:
    def __init__(self, nodes, **_kwargs):
        self.nodes = list(nodes)


# jx3api_data 可能在更早的测试里以空的消息组件替身导入，这里统一替换。
jx3api_module.Comp = types.SimpleNamespace(
    Plain=FakePlain,
    Image=FakeImage,
    Node=FakeNode,
    Nodes=FakeNodes,
)
JX3APIService = jx3api_module.JX3APIService

RECORD_DATA = {
    "serverName": "梦江南",
    "roleName": "测试角色",
    "showAvatar": "https://example.com/record.png",
    "showLike": 6,
}
DETAIL_DATA = {
    "serverName": "梦江南",
    "roleName": "测试角色",
    "showAvatar": "https://example.com/latest.png",
    "showLike": 12,
}


class CardServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = AsyncSQLiteDB(":memory:")
        await self.db.connect()
        self.cache = CacheService(self.db, Path(self.temp_dir.name) / "images")
        await self.cache.initialize()
        await self.cache.stop()
        self.service = JX3APIService(
            {"jx3api_token_lv2": "test-token"}, self.db, self.cache
        )
        self.api_get = AsyncMock()
        self.service._api.get = self.api_get

    async def asyncTearDown(self):
        await self.service.close()
        await self.cache.stop()
        await self.db.close()
        self.temp_dir.cleanup()

    def assert_card_call(self, call, path, **params):
        self.assertEqual(call.args, (f"https://www.jx3api.com{path}",))
        self.assertEqual(
            call.kwargs["params"],
            {**params, "token": "test-token"},
        )

    async def test_detail_command_prefers_fresh_card_and_like_count(self):
        self.api_get.return_value = dict(DETAIL_DATA)

        first = await self.service.jueshemingpian("梦江南", "测试角色")
        second = await self.service.jueshemingpian("梦江南", "测试角色")

        self.assertEqual(first["code"], 200)
        self.assertEqual(second["code"], 200)
        self.assertEqual(self.api_get.await_count, 2)
        for call in self.api_get.await_args_list:
            self.assert_card_call(
                call, "/card/detail", server="梦江南", name="测试角色"
            )
        self.assertEqual(
            first["data"],
            [
                FakePlain("梦江南-测试角色"),
                FakeImage("https://example.com/latest.png"),
                FakePlain("点赞：12"),
            ],
        )
        self.assertEqual(first["_cache"]["endpoint"], "/card/detail")
        self.assertEqual(first["_cache"]["ttl_seconds"], 0)
        self.assertFalse(first["_cache"]["hit"])

        dashboard = await self.cache.dashboard()
        item = next(
            entry for entry in dashboard["api"] if entry["name"] == "/card/detail"
        )
        self.assertEqual(item["title"], "名片详情")
        self.assertEqual(item["category"], "角色查询")
        self.assertEqual(item["ttl_seconds"], 0)
        self.assertTrue(item["safe_default"])
        self.assertEqual(self.cache.get_ttl("api", "/card/record"), 300)

    async def test_detail_failure_falls_back_to_record(self):
        for detail_response in (
            APIErrorResponse(404, "暂无名片"),
            None,
            {"serverName": "梦江南", "roleName": "测试角色", "showLike": 3},
        ):
            with self.subTest(detail=repr(detail_response)):
                await self.cache.clear_item("api", "/card/record")
                self.api_get.reset_mock()
                self.api_get.side_effect = [detail_response, dict(RECORD_DATA)]

                result = await self.service.jueshemingpian("梦江南", "测试角色")

                self.assertEqual(result["code"], 200)
                self.assertEqual(
                    result["data"],
                    [
                        FakePlain("梦江南-测试角色"),
                        FakeImage("https://example.com/record.png"),
                        FakePlain("点赞：6"),
                    ],
                )
                calls = self.api_get.await_args_list
                self.assertEqual(len(calls), 2)
                self.assert_card_call(
                    calls[0], "/card/detail", server="梦江南", name="测试角色"
                )
                self.assert_card_call(
                    calls[1], "/card/record", server="梦江南", name="测试角色"
                )
                self.assertEqual(result["_cache"]["endpoint"], "/card/record")

    async def test_repeated_detail_failure_reuses_record_cache(self):
        self.api_get.side_effect = [
            APIErrorResponse(404, "暂无名片"),
            dict(RECORD_DATA),
            APIErrorResponse(404, "暂无名片"),
        ]

        first = await self.service.jueshemingpian("梦江南", "测试角色")
        second = await self.service.jueshemingpian("梦江南", "测试角色")

        self.assertEqual(first["code"], 200)
        self.assertEqual(second["code"], 200)
        self.assertEqual(self.api_get.await_count, 3)
        self.assertFalse(first["_cache"]["hit"])
        self.assertEqual(second["_cache"]["endpoint"], "/card/record")
        self.assertTrue(second["_cache"]["hit"])
        self.assertEqual(
            second["data"],
            [
                FakePlain("梦江南-测试角色"),
                FakeImage("https://example.com/record.png"),
                FakePlain("点赞：6"),
            ],
        )

    async def test_detail_and_record_failure_returns_clear_message(self):
        cases = (
            (
                APIErrorResponse(404, "暂无名片"),
                APIErrorResponse(404, "暂无名片"),
                "暂无名片",
            ),
            (None, None, "未获取到名片图片"),
            ({"showLike": 1}, {"showAvatar": ""}, "未获取到名片图片"),
            (APIErrorResponse(404, "详情不可用"), None, "详情不可用"),
        )
        for detail_response, record_response, expected_message in cases:
            with self.subTest(detail=repr(detail_response), record=repr(record_response)):
                await self.cache.clear_item("api", "/card/record")
                self.api_get.reset_mock()
                self.api_get.side_effect = [detail_response, record_response]

                result = await self.service.jueshemingpian("梦江南", "测试角色")

                self.assertNotEqual(result["code"], 200)
                self.assertEqual(result["data"], {})
                self.assertEqual(result["msg"], expected_message)

    async def test_card_record_command_uses_record_endpoint_and_cache(self):
        self.api_get.return_value = dict(RECORD_DATA)

        first = await self.service.mingpianjilu("梦江南", "测试角色")
        second = await self.service.mingpianjilu("梦江南", "测试角色")

        self.assertEqual(first["code"], 200)
        self.assertEqual(second["code"], 200)
        self.assertEqual(self.api_get.await_count, 1)
        self.assert_card_call(
            self.api_get.await_args, "/card/record", server="梦江南", name="测试角色"
        )
        self.assertEqual(first["data"], second["data"])
        self.assertEqual(first["data"][2], FakePlain("点赞：6"))
        self.assertFalse(first["_cache"]["hit"])
        self.assertTrue(second["_cache"]["hit"])
        self.assertEqual(first["_cache"]["ttl_seconds"], 300)

        await self.cache.clear_item("api", "/card/record")
        self.api_get.return_value = {"showLike": 1}
        missing = await self.service.mingpianjilu("梦江南", "测试角色")
        self.assertNotEqual(missing["code"], 200)
        self.assertEqual(missing["msg"], "未获取到名片图片")

    async def test_random_card_supports_server_school_and_body_filters(self):
        self.api_get.return_value = {
            "serverName": "梦江南",
            "roleName": "随机角色",
            "showAvatar": "https://example.com/random.png",
        }

        result = await self.service.shuijimingpian("梦江南", "万花", "成女")

        self.assertEqual(result["code"], 200)
        self.assert_card_call(
            self.api_get.await_args,
            "/card/random",
            server="梦江南",
            force="万花",
            body="成女",
        )
        self.assertEqual(
            result["data"],
            [
                FakePlain("梦江南-随机角色"),
                FakeImage("https://example.com/random.png"),
            ],
        )
        self.assertEqual(result["_cache"]["ttl_seconds"], 0)

        await self.service.shuijimingpian("梦江南", "万花", "成女")
        self.assertEqual(self.api_get.await_count, 2)

        await self.service.shuijimingpian()
        self.assertEqual(
            self.api_get.await_args.kwargs["params"],
            {"server": "", "body": "", "force": "", "token": "test-token"},
        )

    async def test_history_single_card_stays_plain_image_chain(self):
        self.api_get.return_value = [
            {
                "showIndex": 1,
                "showActive": True,
                "showAvatar": "https://example.com/card-1.png",
                "serverName": "梦江南",
                "roleName": "测试角色",
            }
        ]

        result = await self.service.shuoyoumingpian("梦江南", "测试角色")

        self.assertEqual(result["code"], 200)
        self.assert_card_call(
            self.api_get.await_args, "/card/records", server="梦江南", name="测试角色"
        )
        self.assertEqual(
            result["data"],
            [
                FakePlain("第1张 当前展示"),
                FakeImage("https://example.com/card-1.png"),
            ],
        )

    async def test_history_multiple_cards_uses_merged_forward_and_flat_fallback(self):
        self.api_get.return_value = [
            {
                "showIndex": 1,
                "showActive": True,
                "showAvatar": "https://example.com/card-1.png",
                "serverName": "梦江南",
                "roleName": "测试角色",
            },
            {
                "showIndex": 2,
                "showActive": False,
                "showAvatar": "",
                "serverName": "梦江南",
                "roleName": "测试角色",
            },
            {
                "showIndex": 3,
                "showActive": False,
                "showAvatar": "https://example.com/card-3.png",
                "serverName": "梦江南",
                "roleName": "测试角色",
            },
        ]

        result = await self.service.shuoyoumingpian("梦江南", "测试角色")

        self.assertEqual(result["code"], 200)
        self.assertEqual(len(result["data"]), 1)
        merged = result["data"][0]
        self.assertIsInstance(merged, FakeNodes)
        self.assertEqual(len(merged.nodes), 2)
        self.assertEqual(merged.nodes[0].content[0], FakePlain("第1张 当前展示"))
        self.assertEqual(
            merged.nodes[0].content[1],
            FakeImage("https://example.com/card-1.png"),
        )
        self.assertEqual(merged.nodes[0].name, "梦江南-测试角色")
        self.assertEqual(merged.nodes[1].content[0], FakePlain("第3张 未展示"))
        self.assertEqual(
            merged.nodes[1].content[1],
            FakeImage("https://example.com/card-3.png"),
        )
        self.assertEqual(
            result["_card_fallback"],
            [
                FakePlain("第1张 当前展示"),
                FakeImage("https://example.com/card-1.png"),
                FakePlain("第3张 未展示"),
                FakeImage("https://example.com/card-3.png"),
            ],
        )

    async def test_history_without_valid_cards_returns_message(self):
        for response in ([], [{"showIndex": 1, "showAvatar": ""}]):
            with self.subTest(response=response):
                self.api_get.return_value = response
                result = await self.service.shuoyoumingpian("梦江南", "测试角色")
                self.assertNotEqual(result["code"], 200)
                self.assertEqual(result["msg"], "未获取到有效的名片数据")


class CardRoutingTest(unittest.TestCase):
    @staticmethod
    def command_targets():
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        plugin = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "Jx3ApiPlugin"
        )
        ini = next(
            node
            for node in plugin.body
            if getattr(node, "name", "") == "ini_command_map"
        )
        targets = {}
        for node in ast.walk(ini):
            if not isinstance(node, ast.Dict) or not any(
                isinstance(key, ast.Constant) and key.value == "名片"
                for key in node.keys
            ):
                continue
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and isinstance(value, ast.Attribute)
                ):
                    targets[key.value] = value.attr
        return targets

    def test_card_commands_and_compatible_aliases_are_registered(self):
        expected = {
            "名片": "jueshemingpian",
            "名片记录": "mingpianjilu",
            "随机名片": "shuijimingpian",
            "随机秀": "shuijimingpian",
            "全部名片": "shuoyoumingpian",
            "全名片": "shuoyoumingpian",
        }
        targets = self.command_targets()
        for command, handler in expected.items():
            with self.subTest(command=command):
                self.assertEqual(targets.get(command), handler)

        tree = ast.parse((ROOT / "core" / "message.py").read_text(encoding="utf-8"))
        builder = next(
            node for node in tree.body if isinstance(node, ast.ClassDef)
        )
        methods = {
            node.name for node in builder.body if isinstance(node, ast.AsyncFunctionDef)
        }
        self.assertTrue(set(expected.values()) <= methods)


def load_plain_chain_builder():
    tree = ast.parse((ROOT / "core" / "message.py").read_text(encoding="utf-8"))
    builder = next(node for node in tree.body if isinstance(node, ast.ClassDef))
    wanted = {"_supports_merged_forward", "plain_chain"}
    builder.body = [
        node for node in builder.body if getattr(node, "name", "") in wanted
    ]
    builder.bases = []
    builder.keywords = []
    builder.decorator_list = []
    namespace = {"AstrMessageEvent": object, "logger": Mock()}
    exec(
        compile(ast.Module(body=[builder], type_ignores=[]), "message.py", "exec"),
        namespace,
    )
    return namespace["MessageBuilder"]()


class FakeChainEvent:
    def __init__(self, platform_name):
        self.platform_name = platform_name
        self.sent = []

    def get_platform_name(self):
        return self.platform_name

    def chain_result(self, chain):
        return ("chain", chain)

    def plain_result(self, message):
        return ("plain", message)

    async def send(self, payload):
        self.sent.append(payload)


class CardChainTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.builder = load_plain_chain_builder()
        self.flat = [
            FakePlain("第1张 当前展示"),
            FakeImage("https://example.com/card-1.png"),
            FakePlain("第2张 未展示"),
            FakeImage("https://example.com/card-2.png"),
        ]
        self.merged = FakeNodes(
            [
                FakeNode(self.flat[:2], name="梦江南-测试角色"),
                FakeNode(self.flat[2:], name="梦江南-测试角色"),
            ]
        )

    async def test_aiocqhttp_receives_merged_forward(self):
        event = FakeChainEvent("aiocqhttp")

        async def action():
            return {
                "code": 200,
                "data": [self.merged],
                "_card_fallback": self.flat,
                "msg": "获取名片成功",
            }

        await self.builder.plain_chain(event, action)

        self.assertEqual(len(event.sent), 1)
        kind, chain = event.sent[0]
        self.assertEqual(kind, "chain")
        self.assertIs(chain[0], self.merged)

    async def test_platform_without_forward_uses_flat_fallback(self):
        event = FakeChainEvent("weixin_oc")

        async def action():
            return {
                "code": 200,
                "data": [self.merged],
                "_card_fallback": self.flat,
                "msg": "获取名片成功",
            }

        await self.builder.plain_chain(event, action)

        self.assertEqual(event.sent, [("chain", self.flat)])

    async def test_error_message_is_sent_as_plain_text(self):
        event = FakeChainEvent("aiocqhttp")

        async def action():
            return {"code": 0, "msg": "未获取到有效的名片数据"}

        await self.builder.plain_chain(event, action)

        self.assertEqual(event.sent, [("plain", "未获取到有效的名片数据")])


if __name__ == "__main__":
    unittest.main()
