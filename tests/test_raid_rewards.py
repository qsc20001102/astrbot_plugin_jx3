"""副本掉落接口与渲染模板回归测试。"""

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
    from core.jx3api_data import JX3APIService
    from core.template import load_template


DETAIL = {
    "map_id": 835,
    "name": "洛阳之战",
    "mode": "25人普通",
    "version": "苍生铸世",
    "class_name": "团队秘境",
    "modes": [
        {"map_id": 836, "mode": "25人英雄"},
        {"map_id": 835, "mode": "25人普通"},
        {"map_id": 828, "mode": "10人普通"},
    ],
    "boss_count": 2,
    "total_drops": 3,
    "bosses": [
        {
            "boss_index": 1,
            "name": "突利和顺",
            "drop_count": 2,
            "drops": [
                {"name": "肆级五彩石", "icon": 2359, "quality": 3},
                {"name": "苍黎护腕·少林", "icon": 15120, "quality": 4},
            ],
        },
        {
            "boss_index": 2,
            "name": "田承嗣",
            "drop_count": 1,
            "drops": [
                {"name": "天骸", "icon": 28254, "quality": 4},
            ],
        },
    ],
}


class RaidRewardsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = JX3APIService(
            {
                "jx3api_token_lv1": "lv1-token",
                "jx3api_token_lv2": "lv2-token",
            },
            None,
        )
        self.api_get = AsyncMock(return_value=DETAIL)
        self.service._api.get = self.api_get

    async def asyncTearDown(self):
        await self.service.close()

    def assert_request(self):
        self.assertEqual(
            self.api_get.await_args.args,
            ("https://www.jx3api.com/raid/rewards",),
        )

    async def test_all_bosses_are_normalized(self):
        result = await self.service.raid_rewards("洛阳之战")

        self.assert_request()
        request = self.api_get.await_args.kwargs
        self.assertEqual(request["params"]["name"], "洛阳之战")
        self.assertNotIn("boss", request["params"])
        self.assertEqual(request["headers"]["token"], "lv1-token")

        self.assertEqual(result["code"], 200)
        data = result["data"]
        self.assertEqual(data["dungeon_name"], "洛阳之战")
        self.assertEqual(data["mode"], "25人普通")
        self.assertEqual(data["version"], "苍生铸世")
        self.assertEqual(data["boss_count"], 2)
        self.assertEqual(data["total_drops"], 3)
        self.assertEqual(len(data["modes"]), 3)
        self.assertEqual(len(data["bosses"]), 2)

        first = data["bosses"][0]
        self.assertEqual(first["index"], 1)
        self.assertEqual(first["name"], "突利和顺")
        self.assertEqual(first["drop_count"], 2)
        self.assertEqual(first["drops"][0]["name"], "肆级五彩石")
        self.assertEqual(
            first["drops"][0]["icon"],
            "https://icon.jx3box.com/icon/2359.png",
        )
        self.assertEqual(first["drops"][0]["quality"], 3)

    async def test_boss_argument_filters_or_keeps_matching_drops(self):
        result = await self.service.raid_rewards("洛阳之战", "田承嗣")

        self.assertEqual(self.api_get.await_args.kwargs["params"]["boss"], "田承嗣")
        data = result["data"]
        self.assertEqual(data["filtered_boss"], "田承嗣")
        self.assertEqual(data["displayed_boss_count"], 1)
        self.assertEqual(data["displayed_drop_count"], 1)
        self.assertEqual(len(data["bosses"]), 1)
        self.assertEqual(data["bosses"][0]["index"], 2)
        self.assertEqual(data["bosses"][0]["name"], "田承嗣")

    async def test_single_boss_response_is_supported(self):
        self.api_get.return_value = {
            "boss_index": 3,
            "name": "田承嗣",
            "drop_count": 1,
            "drops": [{"name": "天骸", "icon": 28254, "quality": 4}],
        }

        result = await self.service.raid_rewards("洛阳之战", "田承嗣")

        self.assertEqual(result["code"], 200)
        data = result["data"]
        self.assertEqual(data["dungeon_name"], "洛阳之战")
        self.assertEqual(data["boss_count"], 1)
        self.assertEqual(data["bosses"][0]["index"], 3)
        self.assertEqual(data["bosses"][0]["name"], "田承嗣")

    async def test_unknown_boss_reports_message(self):
        result = await self.service.raid_rewards("洛阳之战", "不存在")

        self.assertEqual(result["code"], 0)
        self.assertIn("不存在", result["msg"])

    async def test_empty_payload_reports_message(self):
        self.api_get.return_value = {"bosses": []}

        result = await self.service.raid_rewards("洛阳之战")

        self.assertEqual(result["code"], 0)
        self.assertTrue(result["msg"])

    async def test_template_uses_boss_sections_and_item_names(self):
        template = await load_template("raid_rewards.html")

        self.assertIn("副本掉落", template)
        self.assertIn('class="raid-boss"', template)
        self.assertIn("第 {{ boss.index }} 个首领", template)
        self.assertIn('class="raid-drop__name"', template)
        self.assertIn("item.icon", template)
        self.assertIn("data-jx3-data-time", template)


class RaidSimulateTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = JX3APIService(
            {
                "jx3api_token_lv1": "lv1-token",
                "jx3api_token_lv2": "lv2-token",
            },
            None,
        )
        self.api_get = AsyncMock(return_value=DETAIL)
        self.service._api.get = self.api_get

    async def asyncTearDown(self):
        await self.service.close()

    async def test_simulate_uses_new_endpoint_and_layout_metadata(self):
        result = await self.service.raid_simulate("洛阳之战")

        self.assertEqual(
            self.api_get.await_args.args,
            ("https://www.jx3api.com/raid/simulate",),
        )
        self.assertEqual(self.api_get.await_args.kwargs["params"]["name"], "洛阳之战")
        self.assertEqual(self.api_get.await_args.kwargs["headers"]["token"], "lv1-token")

        self.assertEqual(result["code"], 200)
        data = result["data"]
        self.assertEqual(data["column_count"], 2)
        self.assertEqual(data["page_width"], 720)
        self.assertEqual(data["board_width"], 540)
        self.assertEqual(len(data["bosses"]), 2)

    async def test_simulate_preserves_repeated_item_rows(self):
        self.api_get.return_value = {
            "map_id": 836,
            "name": "洛阳之战",
            "mode": "25人英雄",
            "version": "苍生铸世",
            "class_name": "团队秘境",
            "modes": [],
            "boss_count": 1,
            "total_drops": 3,
            "bosses": [
                {
                    "boss_index": 1,
                    "name": "突利和顺",
                    "drop_count": 3,
                    "drops": [
                        {"name": "河清砂·附魔", "icon": 28130, "quality": 4},
                        {"name": "河清砂·附魔", "icon": 28130, "quality": 4},
                        {"name": "泽天陨铁", "icon": 2588, "quality": 4},
                    ],
                }
            ],
        }

        result = await self.service.raid_simulate("洛阳之战", "突利和顺")

        data = result["data"]
        self.assertEqual(data["column_count"], 1)
        self.assertEqual(data["page_width"], 720)
        self.assertEqual(data["board_width"], 520)
        drops = data["bosses"][0]["drops"]
        self.assertEqual(len(drops), 3)
        self.assertEqual(
            [item["name"] for item in drops].count("河清砂·附魔"),
            2,
        )

    async def test_simulate_uses_header_token_without_forcing_refresh(self):
        """缓存与否交给默认 TTL 决定，调用点不再强制刷新。"""
        self.service._cached_request = AsyncMock(return_value=(DETAIL, {}))

        await self.service.raid_simulate("洛阳之战", "田承嗣")

        request = self.service._cached_request.await_args
        self.assertEqual(request.args[0], "/raid/simulate")
        self.assertIs(request.kwargs["force_refresh"], False)
        self.assertIs(request.kwargs["token_in_header"], True)

    async def test_simulate_template_uses_one_column_per_boss(self):
        template = await load_template("raid_simulate.html")

        self.assertIn("模拟黑本", template)
        self.assertIn("--boss-columns", template)
        self.assertIn('class="sim-boss__index"', template)
        self.assertIn("第 {{ boss.index }} 个首领", template)
        self.assertIn('class="sim-item__name"', template)
        self.assertIn("data-jx3-data-time", template)

    async def test_simulate_reports_business_error_message(self):
        self.api_get.return_value = {"code": 500, "msg": "模拟次数不足"}

        result = await self.service.raid_simulate("洛阳之战")

        self.assertEqual(result["code"], 0)
        self.assertEqual(result["msg"], "模拟次数不足")


if __name__ == "__main__":
    unittest.main()
