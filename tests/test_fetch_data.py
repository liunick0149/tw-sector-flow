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


class TestQuotesTurnover(unittest.TestCase):
    def test_twse_turnover(self):
        payload = {"tables": [{"fields": ["證券代號", "證券名稱", "成交股數", "成交金額",
                                          "收盤價", "漲跌(+/-)", "漲跌價差"],
                               "data": [["2330", "台積電", "10,000,000", "15,000,000,000",
                                         "1,500", "+", "15"]]}]}
        q = fd.parse_twse_quotes(payload)["2330"]
        self.assertEqual(q["turnoverAmt"], 15000000000)
        self.assertEqual(q["volume"], 10000000)

    def test_tpex_turnover_variants(self):
        for field in ("成交金額", "成交金額(元)", "TransactionAmount"):
            payload = {"tables": [{"fields": ["代號", "名稱", "收盤", "漲跌", "成交股數", field],
                                   "data": [["6488", "環球晶", "500", "5", "1,000,000",
                                             "500,000,000"]]}]}
            q = fd.parse_tpex_quotes(payload)["6488"]
            self.assertEqual(q["turnoverAmt"], 500000000, field)
        payload = {"tables": [{"fields": ["代號", "收盤", "漲跌"],
                               "data": [["6488", "500", "5"]]}]}
        self.assertIsNone(fd.parse_tpex_quotes(payload)["6488"]["turnoverAmt"])


class TestMiQfiis(unittest.TestCase):
    def test_parse_ratio_issued_and_date(self):
        payload = {"date": "20261216", "title": "115年12月16日 外資及陸資投資持股統計",
                   "fields": ["證券代號", "證券名稱", "國際證券編碼", "發行股數",
                              "外資及陸資尚可投資股數", "全體外資及陸資持有股數",
                              "外資及陸資尚可投資比率", "全體外資及陸資持股比率",
                              "外資及陸資共用法令投資上限比率", "陸資法令投資上限比率"],
                   "data": [["2330", "台積電", "TW0002330008", "25,932,370,805",
                             "7,000,000,000", "18,932,370,805", "27.00", "73.00",
                             "100.00", "100.00"]]}
        out = fd.parse_mi_qfiis(payload)["2330"]
        self.assertEqual(out["foreignHoldingRatio"], 73.0)
        self.assertEqual(out["foreignHoldingDate"], "2026-12-16")
        self.assertEqual(out["sharesOutstanding"], 25932370805)

    def test_roc_title_date_and_missing(self):
        payload = {"title": "115年12月16日 外資及陸資投資持股統計",
                   "fields": ["證券代號", "全體外資及陸資持股比率"],
                   "data": [["1101", "13.40"]]}
        out = fd.parse_mi_qfiis(payload)["1101"]
        self.assertEqual(out["foreignHoldingDate"], "2026-12-16")
        self.assertIsNone(out["sharesOutstanding"])
        self.assertEqual(fd.parse_mi_qfiis({"fields": [], "data": []}), {})


class TestSharesOutstanding(unittest.TestCase):
    def test_company_row_variants(self):
        self.assertEqual(fd.shares_from_company_row(
            {"已發行普通股數或TDR原股發行股數": "25,932,370,805"}), 25932370805)
        self.assertEqual(fd.shares_from_company_row(
            {"已發行普通股數或TDR原發行股數": "1000"}), 1000)
        self.assertEqual(fd.shares_from_company_row({"IssuedShares": "2000"}), 2000)
        self.assertIsNone(fd.shares_from_company_row({"實收資本額": "999"}))


class TestAssembleMissingInstitutional(unittest.TestCase):
    def test_market_amounts_are_none_not_zero(self):
        stock = {"code": "2330", "name": "台積電", "market": "TWSE",
                 "sector": "半導體", "subSector": "晶圓代工", "themes": [],
                 "close": 100, "pct": 1.0, "volume": 1000,
                 "foreignShares": None, "trustShares": None,
                 "dealerShares": None, "totalShares": None,
                 "foreignAmt": None, "trustAmt": None,
                 "dealerAmt": None, "totalAmt": None}
        out = fd.assemble([{"date": "2026-12-18", "stocks": [stock],
                            "incomplete": [], "market": {"date": "2026-12-18"}}])
        self.assertIsNone(out["market"]["foreignAmount"])
        self.assertIsNone(out["market"]["trustAmount"])
        self.assertIsNone(out["market"]["dealerAmount"])


class TestAggregateTurnover(unittest.TestCase):
    def test_turnover_sum_and_none(self):
        base = {"sector": "半導體", "subSector": "晶圓代工", "themes": [],
                "pct": 1.0, "foreignAmt": 1, "trustAmt": 0, "dealerAmt": 0,
                "totalAmt": 1}
        stocks = [dict(base, code="1", turnoverAmt=100),
                  dict(base, code="2", turnoverAmt=250)]
        self.assertEqual(fd.aggregate(stocks, "sector")[0]["turnoverAmt"], 350)
        stocks = [dict(base, code="1"), dict(base, code="2", turnoverAmt=None)]
        self.assertIsNone(fd.aggregate(stocks, "sector")[0]["turnoverAmt"])


class TestMarketHistory(unittest.TestCase):
    def test_history_fields_and_changes(self):
        def stock(pct, foreign):
            return {"code": "2330", "name": "台積電", "market": "TWSE",
                    "sector": "半導體", "subSector": "晶圓代工", "themes": [],
                    "close": 100, "pct": pct, "volume": 1000, "turnoverAmt": 100000,
                    "foreignShares": 1, "trustShares": 0, "dealerShares": 0,
                    "totalShares": 1, "foreignAmt": foreign, "trustAmt": 0,
                    "dealerAmt": 0, "totalAmt": foreign}
        out = fd.assemble([
            {"date": "2026-12-17", "stocks": [stock(1.0, 100)],
             "incomplete": [], "market": {"date": "2026-12-17",
             "taiexClose": 38000, "taiexPct": 1.0, "marginBalance": 1000,
             "futForeignNet": -100}},
            {"date": "2026-12-18", "stocks": [stock(-1.0, -50)],
             "incomplete": [], "market": {"date": "2026-12-18",
             "taiexClose": 37500, "taiexPct": -1.3, "marginBalance": 900,
             "futForeignNet": -120}},
        ])
        hist = out["marketHistory"]
        self.assertEqual(len(hist), 2)
        self.assertEqual(hist[1]["taiexClose"], 37500)
        self.assertEqual(hist[1]["marginChange"], -100)
        self.assertEqual(hist[1]["futForeignChange"], -20)
        self.assertEqual(hist[1]["foreignAmount"], -50)
        self.assertEqual(hist[1]["downCount"], 1)
        self.assertNotIn("errors", hist[1])


if __name__ == "__main__":
    unittest.main()
