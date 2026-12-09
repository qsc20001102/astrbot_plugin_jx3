"""掉落统计（/reward/statistics）指令回归测试。"""

import re
import types
import unittest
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
    from core.api_catalog import API_CATALOG, api_level
    from core.jx3api_data import JX3APIService
    from core.template import load_template


RECORDS = [
    {
        "itemName": "七级五行石",
        "server": "梦江南",
        "mapName": "英雄风雨稻香村",
        "roleName": "小沙弥",
        "time": 1765280000,
    },
    {
        "itemName": "玄晶",
        "server": "梦江南",
        "mapName": "25人英雄冷龙峰",
        "roleName": "无名侠士",
        "time": 1765280100,
    },
]

TIME_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


class DiaoluoStatisticsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = JX3APIService(
            {
                "jx3api_token_lv1": "lv1-token",
                "jx3api_token_lv2": "lv2-token",
            },
            None,
        )
        self.api_get = AsyncMock(return_value=[dict(item) for item in RECORDS])
        self.service._api.get = self.api_get

    async def asyncTearDown(self):
        await self.service.close()

    async def test_request_targets_reward_statistics_endpoint(self):
        result = await self.service.diaoluo("七级五行石", "梦江南", 20)

        self.assertEqual(
            self.api_get.await_args.args,
            ("https://www.jx3api.com/reward/statistics",),
        )
        params = self.api_get.await_args.kwargs["params"]
        self.assertEqual(params["name"], "七级五行石")
        self.assertEqual(params["server"], "梦江南")
        self.assertEqual(params["limit"], 20)
        # LV.1 接口默认把令牌放在查询参数里，而不是请求头。
        self.assertEqual(params["token"], "lv1-token")
        self.assertNotIn("headers", self.api_get.await_args.kwargs)

        self.assertEqual(result["code"], 200)
        data = result["data"]
        self.assertEqual(data["name"], "七级五行石")
        self.assertEqual(data["server"], "梦江南")
        self.assertEqual(data["limit"], 20)
        self.assertTrue(TIME_PATTERN.match(data["update_time"]))
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual(data["items"][0]["itemName"], "七级五行石")
        self.assertEqual(data["items"][0]["server"], "梦江南")
        self.assertEqual(data["items"][0]["mapName"], "英雄风雨稻香村")
        self.assertEqual(data["items"][0]["roleName"], "小沙弥")
        self.assertTrue(TIME_PATTERN.match(data["items"][0]["time"]))
        self.assertTrue(TIME_PATTERN.match(data["items"][1]["time"]))

    async def test_invalid_time_falls_back_to_empty_string(self):
        self.api_get.return_value = [{"itemName": "玄晶", "time": None}]

        result = await self.service.diaoluo("玄晶", "梦江南", 5)

        self.assertEqual(result["data"]["items"][0]["time"], "")

    async def test_template_lists_drop_record_columns(self):
        template = await load_template("diaoluo.html")

        for text in ("掉落记录", "物品名称", "服务器", "地点", "角色名称", "时间"):
            self.assertIn(text, template)
        self.assertIn("{{ name }}", template)
        self.assertIn("item.itemName", template)
        self.assertIn("item.mapName", template)
        self.assertIn("item.roleName", template)
        self.assertIn("item.time", template)


class DropStatisticsCatalogTest(unittest.TestCase):
    def test_reward_statistics_is_dungeon_level_one(self):
        self.assertEqual(API_CATALOG["/reward/statistics"], ("掉落统计", "dungeon"))
        self.assertEqual(api_level("/reward/statistics"), 1)


if __name__ == "__main__":
    unittest.main()
