#!/usr/bin/env python3
"""離線單元測試（fixture，不連網）：python3 -m unittest discover tests"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import fetch_data as fd  # noqa: E402


class TestParseT86(unittest.TestCase):
    def test_no_double_counting(self):
        payload = {
            "fields": ["證券代號", "證券名稱",
                       "外陸資買進股數(不含外資自營商)", "外陸資賣出股數(不含外資自營商)",
                       "外陸資買賣超股數(不含外資自營商)",
                       "外資自營商買進股數", "外資自營商賣出股數", "外資自營商買賣超股數",
                       "投信買進股數", "投信賣出股數", "投信買賣超股數",
                       "自營商買賣超股數", "自營商買進股數(自行買賣)", "自營商賣出股數(自行買賣)",
                       "自營商買賣超股數(自行買賣)", "自營商買進股數(避險)",
                       "自營商賣出股數(避險)", "自營商買賣超股數(避險)", "三大法人買賣超股數"],
            "data": [["2330", "台積電", "0", "0", "-1,000", "0", "0", "200",
                      "0", "0", "300", "500", "0", "0", "100", "0", "0", "400", "0"]],
        }
        out = fd.parse_t86(payload)["2330"]
        self.assertEqual(out["foreignShares"], -800)   # -1000 + 200（外資自營商）
        self.assertEqual(out["dealerShares"], 500)     # 官方合計，不加 100+400
        self.assertEqual(out["totalShares"], 0)        # 官方三大法人欄


class TestClassify(unittest.TestCase):
    def test_known_first_and_tsmc(self):
        known = {"2330": {"sector": "半導體", "subSector": "晶圓代工", "themes": ["CoWoS/先進封裝"]}}
        c = fd.classify("2330", "台積電", "半導體業", "晶圓代工", known)
        self.assertEqual(c["subSector"], "晶圓代工")

    def test_rule_and_etf(self):
        c = fd.classify("9999", "測試封測", "半導體業", "IC封裝測試", {})
        self.assertEqual(c["sector"], "半導體")
        self.assertIn(c["subSector"], ("封裝", "測試與封測介面"))
        self.assertEqual(fd.classify("0050", "元大台灣50", "", "", {})["sector"], "ETF")

    def test_industry_code(self):
        self.assertEqual(fd.classify("2881", "富邦金", "17", "金融控股", {})["sector"], "金融保險")
        self.assertEqual(fd.classify("2603", "長榮", "15", "貨櫃運輸", {})["sector"], "航運")
        self.assertEqual(fd.classify("2330", "台積電", 24, "晶圓代工", {})["subSector"], "晶圓代工")


class TestAggregate(unittest.TestCase):
    def _stock(self, code, sector, sub, total, pct):
        return {"code": code, "sector": sector, "subSector": sub, "themes": [],
                "pct": pct, "foreignAmt": total, "trustAmt": 0, "dealerAmt": 0,
                "totalAmt": total}

    def test_reconciliation(self):
        stocks = [self._stock("1", "半導體", "晶圓代工", 100, 1.0),
                  self._stock("2", "半導體", "驅動IC", -40, -2.0),
                  self._stock("3", "航運", "貨櫃航運", 10, 0.5)]
        self.assertEqual(fd.check_reconciliation(stocks), [])
        majors = {a["sector"]: a for a in fd.aggregate(stocks, "sector")}
        self.assertEqual(majors["半導體"]["totalAmt"], 60)


class TestStockCode(unittest.TestCase):
    def test_filter_warrants(self):
        self.assertTrue(fd.is_stock_code("2330"))
        self.assertTrue(fd.is_stock_code("0050"))
        self.assertTrue(fd.is_stock_code("006208"))
        self.assertFalse(fd.is_stock_code("030001"))   # 權證
        self.assertFalse(fd.is_stock_code("700001"))   # 權證
        self.assertFalse(fd.is_stock_code("020001"))   # ETN


class TestSeedData(unittest.TestCase):
    def test_seed_reconciles_and_tsmc(self):
        root = Path(__file__).resolve().parent.parent
        data = json.loads((root / "data.json").read_text(encoding="utf-8"))
        self.assertEqual(fd.check_reconciliation(data["stocks"]), [])
        tsmc = next(s for s in data["stocks"] if s["code"] == "2330")
        self.assertEqual(tsmc["subSector"], "晶圓代工")
        self.assertEqual(len(data["frames"]["sector"]), 20)
        self.assertEqual(len(data["frames"]["theme"]), 20)


if __name__ == "__main__":
    unittest.main()
