import copy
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
    from jinja2 import Environment

    from core.jx3api_data import JX3APIService
    from core.request import APIErrorResponse
    from core.template import load_template, secure_render_template

# 2026-12-05 调整后的 /trade/manufacture 返回结构（节选两种材料）
SAMPLE = {
    "status": 200,
    "detail": {
        "server": "梦江南",
        "craft": "烹饪",
        "craft_id": 4,
        "recipe_id": 418,
        "recipe_name": "路菜",
        "group": "特殊食品",
        "level": 1,
        "exp": 200,
        "vigor": 100,
        "need_expertise": False,
        "tip": '<text>text="等级提升至1级后在制造界面解锁或找主城训练师学习" font=18</text>',
        "product": {
            "item_id": "5_76622",
            "name": "路菜",
            "icon": 6650,
            "quality": 3,
            "min_count": 10,
            "max_count": 13,
            "price": {
                "lowest": 172500,
                "avg": 172500,
                "highest": 172500,
                "sample": 63812,
                "updated_at": 1796652588,
                "source": "market",
            },
        },
        "materials": [
            {
                "item_id": "5_89298",
                "name": "青魄玉",
                "icon": 28135,
                "quality": 3,
                "quantity": 2,
                "price_type": "trading",
                "price": {
                    "lowest": 240800,
                    "avg": 240800,
                    "highest": 240800,
                    "sample": 50115,
                    "updated_at": 1796652728,
                    "source": "market",
                },
                "sources": [
                    {"type": "trade", "name": "交易行"},
                    {"type": "boss", "name": "秘境掉落"},
                    {"type": "trade", "name": "交易行"},
                ],
            },
            {
                "item_id": "5_1831",
                "name": "西市腔",
                "icon": 1396,
                "quality": 3,
                "quantity": 5,
                "price_type": "store",
                "price": {
                    "lowest": 120000,
                    "avg": 120000,
                    "highest": 120000,
                    "sample": 0,
                    "updated_at": None,
                    "source": "store",
                },
                "sources": [
                    {"type": "trade", "name": "交易行"},
                    {"type": "shop", "name": "商店"},
                ],
            },
        ],
        "summary": {
            "material_count": 2,
            "complete": True,
            "subtotal": {"lowest": 360800, "avg": 360800, "highest": 360800},
            "total": {
                "lowest": 1081600,
                "avg": 1081600,
                "highest": 1081600,
            },
        },
    },
}


DETAIL = SAMPLE["detail"]


class ChengbengTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = JX3APIService(
            {"jx3api_token_lv1": "", "jx3api_token_lv2": "test-token"}, None
        )
        self.api_get = AsyncMock()
        self.service._api.get = self.api_get

    async def asyncTearDown(self):
        await self.service.close()

    async def _query(self):
        self.api_get.return_value = copy.deepcopy(DETAIL)
        return await self.service.chengbeng("梦江南", "5_76622")

    async def test_new_recipe_response_is_normalized(self):
        result = await self._query()

        self.assertEqual(result["code"], 200)
        data = result["data"]
        self.assertEqual(data["name"], "路菜")
        self.assertEqual(data["iconId"], 6650)
        self.assertEqual(data["quality"], 3)
        self.assertEqual(data["createItemMin"], 10)
        self.assertEqual(data["createItemMax"], 13)
        self.assertEqual(data["createItemIndex"], "5_76622")
        self.assertEqual(data["craft"], "烹饪")
        self.assertEqual(data["recipeName"], "路菜")
        self.assertEqual(data["recipeId"], 418)
        self.assertEqual(data["group"], "特殊食品")
        self.assertEqual(data["level"], 1)
        self.assertEqual(data["exp"], 200)
        self.assertEqual(data["costVigor"], 100)
        self.assertFalse(data["needExpertise"])
        self.assertEqual(
            data["tipInfo"],
            [{"text": "等级提升至1级后在制造界面解锁或找主城训练师学习"}],
        )

        self.assertEqual(
            data["price"],
            {
                "lowestPrice": 172500,
                "avgPrice": 172500,
                "highestPrice": 172500,
                "sampleSize": 63812,
                "updatedAt": 1796652588,
                "source": "market",
            },
        )

        trading, store = data["items"]
        self.assertEqual(trading["type"], "trading")
        self.assertEqual(trading["quantity"], 2)
        self.assertEqual(trading["price"]["lowestPrice"], 240800)
        self.assertEqual(trading["sources"], ["交易行", "秘境掉落"])
        self.assertEqual(store["type"], "store")
        self.assertEqual(store["quantity"], 5)
        self.assertEqual(store["price"], 120000)
        self.assertEqual(store["sources"], ["交易行", "商店"])

        self.assertEqual(data["materialCount"], 2)
        self.assertTrue(data["complete"])
        self.assertEqual(data["total"]["lowestTotal"], 1081600)
        self.assertEqual(data["total"]["subtotalLowest"], 360800)

        self.assertEqual(
            self.api_get.await_args.args,
            ("https://www.jx3api.com/trade/manufacture",),
        )
        self.assertEqual(
            self.api_get.await_args.kwargs["params"],
            {"name": "5_76622", "server": "梦江南", "token": "test-token"},
        )

    async def test_template_renders_normalized_data(self):
        result = await self._query()
        template = await load_template("chengbeng.html")
        html = Environment().from_string(secure_render_template(template)).render(
            **result["data"], icons={"img": {}}
        )

        self.assertIn("配方成本", html)
        self.assertIn("路菜", html)
        self.assertIn("烹饪", html)
        self.assertIn("青魄玉", html)
        self.assertIn("西市腔", html)
        self.assertIn("来源：交易行、秘境掉落", html)
        self.assertNotIn("Undefined", html)

    async def test_missing_optional_fields_do_not_break_rendering(self):
        record = copy.deepcopy(DETAIL)
        detail = record
        detail.pop("tip")
        detail.pop("summary")
        detail["product"].pop("price")
        detail["materials"] = [
            {
                "name": "青魄玉",
                "quantity": 2,
                "price_type": "trading",
            }
        ]

        self.api_get.return_value = record
        result = await self.service.chengbeng("梦江南", "路菜")

        self.assertEqual(result["code"], 200)
        data = result["data"]
        self.assertEqual(data["tipInfo"], [])
        self.assertEqual(data["price"]["lowestPrice"], 0)
        self.assertEqual(data["materialCount"], 1)
        self.assertTrue(data["complete"])
        self.assertEqual(data["items"][0]["price"]["lowestPrice"], 0)
        self.assertEqual(data["items"][0]["sources"], [])

        template = await load_template("chengbeng.html")
        html = Environment().from_string(secure_render_template(template)).render(
            **data, icons={"img": {}}
        )
        self.assertIn("青魄玉", html)

    async def test_missing_product_reports_friendly_message(self):
        record = copy.deepcopy(DETAIL)
        record.pop("product")

        self.api_get.return_value = record
        result = await self.service.chengbeng("梦江南", "不存在的配方")

        self.assertNotEqual(result["code"], 200)
        self.assertEqual(result["msg"], "未找到该配方")
        self.assertEqual(result["temp"], "")

    async def test_api_error_keeps_business_message(self):
        self.api_get.return_value = APIErrorResponse(403, "令牌权限不足")
        result = await self.service.chengbeng("梦江南", "路菜")

        self.assertNotEqual(result["code"], 200)
        self.assertEqual(result["msg"], "令牌权限不足")


if __name__ == "__main__":
    unittest.main()
