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
    from core.jx3api_data import JX3APIService

# 未被竞拍的记录：接口不返回拍卖相关字段
PENDING = {
    "captureCampName": "恶人谷",
    "captureRoleName": "柳琅",
    "captureTime": 1796650710,
    "mapName": "龙泉府",
    "refreshTime": 1796649301,
    "server": "梦江南",
    "zone": "电信区",
}
AUCTIONED = {
    "auctionAmount": "604万3300金",
    "auctionCampName": "浩气盟",
    "auctionRoleName": "粥喵",
    "auctionTime": 1796047622,
    "captureCampName": "恶人谷",
    "captureRoleName": "伐檀",
    "captureTime": 1796045822,
    "mapName": "龙泉府",
    "refreshTime": 1796044500,
    "server": "梦江南",
    "zone": "电信区",
}


class SteedRecordsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = JX3APIService({"jx3api_token_lv2": "test-token"}, None)
        self.api_get = AsyncMock()
        self.service._api.get = self.api_get

    async def asyncTearDown(self):
        await self.service.close()

    async def test_missing_auction_fields_leave_blank_instead_of_failing(self):
        self.api_get.return_value = [copy.deepcopy(PENDING), copy.deepcopy(AUCTIONED)]
        result = await self.service.dilujilu("梦江南")

        self.assertEqual(result["code"], 200)
        self.assertNotEqual(result["msg"], "处理接口返回信息时出错")

        pending, auctioned = result["data"]["list"]
        self.assertEqual(pending["refreshTime"], "2026-12-07 21:15:01")
        self.assertEqual(pending["captureTime"], "2026-12-07 21:38:30")
        self.assertEqual(pending["captureRoleName"], "柳琅")
        self.assertEqual(pending["captureCampName"], "恶人谷")
        self.assertEqual(pending["auctionTime"], "")
        self.assertEqual(pending["auctionAmount"], "")
        self.assertEqual(pending["auctionRoleName"], "")
        self.assertEqual(pending["auctionCampName"], "")

        self.assertEqual(auctioned["auctionTime"], "2026-11-30 22:07:02")
        self.assertEqual(auctioned["auctionAmount"], "604万3300金")
        self.assertEqual(auctioned["auctionRoleName"], "粥喵")
        self.assertEqual(auctioned["auctionCampName"], "浩气盟")
        self.assertEqual(auctioned["refreshTime"], "2026-11-30 21:15:00")

        self.assertEqual(
            self.api_get.await_args.args, ("https://www.jx3api.com/steed/records",)
        )
        self.assertEqual(
            self.api_get.await_args.kwargs["params"],
            {"server": "梦江南", "token": "test-token"},
        )

    async def test_blank_and_non_dict_records_are_tolerated(self):
        self.api_get.return_value = [{}, "invalid", copy.deepcopy(AUCTIONED)]
        result = await self.service.dilujilu("梦江南")

        self.assertEqual(result["code"], 200)
        self.assertEqual(len(result["data"]["list"]), 2)
        blank = result["data"]["list"][0]
        self.assertEqual(blank["server"], "")
        self.assertEqual(blank["refreshTime"], "")
        self.assertEqual(blank["auctionAmount"], "")


if __name__ == "__main__":
    unittest.main()
