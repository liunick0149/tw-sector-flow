#!/usr/bin/env python3
"""台股板塊資金流向 — 每日盤後資料產生器（GitHub Actions 執行）。

資料來源（公開盤後資料）：
  - 臺灣證券交易所 TWSE：T86 三大法人買賣超日報、MI_INDEX 每日收盤行情、
    MI_MARGN 融資融券餘額、MI_QFIIS 外資持股統計、OpenAPI 上市公司基本資料
  - 證券櫃檯買賣中心 TPEx：上櫃三大法人買賣超、上櫃每日收盤行情、
    OpenAPI 上櫃公司基本資料
  - 臺灣期貨交易所 TAIFEX：外資台指期未平倉、選擇權 Put/Call 比

原則：
  - 法人買賣超「金額」= 買賣超股數 × 當日收盤價，為估算值，介面須標明。
  - 外資 = 外陸資買賣超（不含外資自營商）+ 外資自營商買賣超；
    自營商用官方「自營商買賣超股數」合計欄，不再加自行買賣/避險子項，
    避免重複計算；合計用官方三大法人買賣超欄。
  - 逐日存檔於 data/daily/YYYY-MM-DD.json，可續跑；抓取失敗/限流退避重試，
    仍失敗的來源標示 incomplete（待補），缺漏值用 null，不填 0。
  - 分類：優先用 classification.json 的已知對應（自建），其餘用官方產業別
    + 主要業務關鍵字規則判定；每檔一個主要子板塊，題材標籤可多個（重疊）。
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
# v2: 舊 daily 快取含權證與錯誤漲跌符號，換目錄強制重抓（workflow 之後改 commit 此目錄）
DAILY_DIR = DATA_DIR / "daily-v2"
CLASSIFICATION_PATH = ROOT / "classification.json"
TAIPEI = timezone(timedelta(hours=8))
UA = {"User-Agent": "tw-sector-flow/1.0 (personal, <10 users; daily post-market)"}

# ---------------------------------------------------------------- 分類規則
# 大板塊 -> 子板塊清單（自建分類；與現有 App 的 106 子板塊 + ETF/存託/未分類一致）
TAXONOMY: dict[str, list[str]] = {
    "半導體": ["晶圓代工", "化合物半導體", "驅動IC", "電源管理IC", "高速傳輸與介面IC",
              "微控制器與感測IC", "網通與SoC IC", "ASIC與IP", "其他IC設計", "封裝",
              "測試與封測介面", "前段製程設備", "後段設備與測試介面", "廠務與半導體零組件",
              "矽晶圓", "半導體材料與光罩", "記憶體製造與設計", "記憶體模組與儲存",
              "功率元件", "其他半導體"],
    "電子零組件": ["PCB硬板", "軟板與軟硬結合板", "IC載板與高階PCB", "銅箔基板與PCB材料",
                "電容與電阻元件", "電感磁性與保護元件", "連接器", "線材與線束", "散熱模組",
                "電源供應器", "電池與儲能元件", "機構件與週邊零組件", "樞紐滑軌與精密機構",
                "製程檢測設備與通路"],
    "電腦及週邊": ["AI伺服器組裝", "伺服器機殼與機構", "PC與NB品牌", "主機板顯示卡與電競週邊",
                "工業電腦", "散熱模組與風扇", "電池模組", "儲存與週邊設備"],
    "光電": ["面板製造", "顯示材料與觸控", "光學鏡頭", "LED", "太陽能", "光電設備與檢測", "其他光電"],
    "通信網路": ["企業網通與交換器", "寬頻與無線設備", "電信服務", "光通訊", "衛星與天線", "聲學與消費電子"],
    "電子通路與資訊": ["電子通路", "系統整合與IT服務", "軟體與雲端服務", "電商與數位平台",
                   "電子代工與機構件", "廠務工程", "檢測與量測設備", "電源與儲能設備", "自動化與電子材料"],
    "金融保險": ["金控", "銀行", "證券期貨", "保險"],
    "航運": ["貨櫃航運", "散裝航運", "航空", "物流倉儲", "造船與陸運"],
    "生技醫療": ["原料藥與學名藥", "保健美容與健康食品", "醫療器材", "隱形眼鏡與眼科",
              "醫療服務與通路", "生技新藥"],
    "綠能環保": ["綠電開發與售電", "環保與水處理"],
    "原物料": ["鋼鐵金屬", "石化與塑膠", "化學材料", "橡膠與能源", "水泥玻璃造紙"],
    "傳產製造": ["整車與汽車通路", "汽車零組件", "重電與電力設備", "工具機與自動化",
              "機械零組件", "紡織成衣", "食品飲料", "電線電纜與家電"],
    "營建與生活": ["營建開發", "營造工程", "飯店與旅行社", "餐飲", "百貨零售與家居",
                "遊戲與文創", "運動休閒與自行車", "租賃與生活服務", "媒體與工程服務", "其他生活消費"],
    "ETF": ["ETF"],
    "存託憑證": ["存託憑證"],
    "未分類": ["未分類"],
}
SUB_TO_MAJOR = {sub: major for major, subs in TAXONOMY.items() for sub in subs}

THEMES = ["CPO/矽光子", "AI伺服器", "散熱", "重電", "軍工", "機器人", "無人機", "低軌衛星",
          "電動車", "儲能", "綠電", "半導體設備", "CoWoS/先進封裝", "HBM/記憶體", "面板",
          "航運", "資產營建", "生技新藥", "資安", "邊緣AI"]

# 官方產業別代碼/名稱 -> 大板塊（TWSE/TPEx 產業別）
INDUSTRY_TO_MAJOR = {
    "半導體業": "半導體", "電子零組件業": "電子零組件", "電腦及週邊設備業": "電腦及週邊",
    "光電業": "光電", "通信網路業": "通信網路", "電子通路業": "電子通路與資訊",
    "資訊服務業": "電子通路與資訊", "其他電子業": "電子通路與資訊",
    "金融保險業": "金融保險", "航運業": "航運", "生技醫療業": "生技醫療",
    "綠能環保": "綠能環保", "鋼鐵工業": "原物料", "塑膠工業": "原物料",
    "化學工業": "原物料", "橡膠工業": "原物料", "水泥工業": "原物料",
    "玻璃陶瓷": "原物料", "造紙工業": "原物料", "油電燃氣業": "原物料",
    "汽車工業": "傳產製造", "電機機械": "傳產製造", "電器電纜": "傳產製造",
    "紡織纖維": "傳產製造", "食品工業": "傳產製造", "建材營造": "營建與生活",
    "觀光餐旅": "營建與生活", "貿易百貨": "營建與生活", "文化創意業": "營建與生活",
    "運動休閒": "營建與生活", "居家生活": "營建與生活", "數位雲端": "電子通路與資訊",
    "農業科技": "營建與生活", "其他業": "營建與生活", "存託憑證": "存託憑證",
    "金融保險": "金融保險", "觀光餐旅業": "營建與生活", "貿易百貨業": "營建與生活",
    "建材營造業": "營建與生活", "航運": "航運", "生技醫療": "生技醫療",
    # 官方產業別代碼（TWSE/TPEx 公司基本資料的「產業別」為代碼而非名稱）
    "01": "原物料", "02": "傳產製造", "03": "原物料", "04": "傳產製造",
    "05": "傳產製造", "06": "傳產製造", "07": "原物料", "08": "原物料",
    "09": "原物料", "10": "原物料", "11": "原物料", "12": "傳產製造",
    "14": "營建與生活", "15": "航運", "16": "營建與生活", "17": "金融保險",
    "18": "營建與生活", "19": "營建與生活", "20": "營建與生活",
    "21": "原物料", "22": "生技醫療", "23": "原物料", "24": "半導體",
    "25": "電腦及週邊", "26": "光電", "27": "通信網路", "28": "電子零組件",
    "29": "電子通路與資訊", "30": "電子通路與資訊", "31": "電子通路與資訊",
    "32": "營建與生活", "33": "營建與生活", "34": "電子通路與資訊",
    "35": "綠能環保", "36": "電子通路與資訊", "37": "營建與生活",
    "38": "營建與生活",
}

# 子板塊關鍵字規則（依序比對公司名稱+主要業務；先比對者優先）
SUB_RULES: list[tuple[str, list[str]]] = [
    ("晶圓代工", ["晶圓代工", "晶圓製造"]),
    ("化合物半導體", ["砷化鎵", "化合物半導體", "碳化矽", "氮化鎵"]),
    ("矽晶圓", ["矽晶圓"]),
    ("記憶體製造與設計", ["DRAM", "記憶體製造", "快閃記憶體"]),
    ("記憶體模組與儲存", ["記憶體模組", "固態硬碟", "SSD", "儲存裝置"]),
    ("封裝", ["封裝", "封測"]),
    ("測試與封測介面", ["測試", "探針卡", "測試座", "IC測試"]),
    ("前段製程設備", ["半導體設備", "蝕刻", "沉積", "微影", "清洗設備", "濕製程"]),
    ("後段設備與測試介面", ["切割", "研磨", "分選機", "測試設備", "自動化設備"]),
    ("廠務與半導體零組件", ["廠務", "無塵室", "真空", "石英", "陶瓷零組件"]),
    ("半導體材料與光罩", ["光罩", "光阻", "靶材", "特用化學", "電子化學品", "導線架"]),
    ("驅動IC", ["驅動IC", "顯示驅動"]),
    ("電源管理IC", ["電源管理", "類比IC", "電源IC"]),
    ("高速傳輸與介面IC", ["高速傳輸", "介面IC", "USB", "PCIe", "訊號"]),
    ("微控制器與感測IC", ["微控制器", "MCU", "感測", "觸控IC"]),
    ("網通與SoC IC", ["網通IC", "SoC", "系統單晶片", "通訊IC", "射頻"]),
    ("ASIC與IP", ["ASIC", "矽智財", "IP授權", "設計服務"]),
    ("功率元件", ["功率", "二極體", "電晶體", "MOSFET", "整流"]),
    ("IC載板與高階PCB", ["IC載板", "ABF", "BT載板"]),
    ("軟板與軟硬結合板", ["軟板", "軟硬結合", "FPC"]),
    ("銅箔基板與PCB材料", ["銅箔", "銅箔基板", "CCL", "玻纖", "樹脂"]),
    ("PCB硬板", ["印刷電路板", "PCB"]),
    ("電容與電阻元件", ["電容", "電阻", "被動元件", "MLCC"]),
    ("電感磁性與保護元件", ["電感", "磁性", "保護元件", "保險絲"]),
    ("連接器", ["連接器", "連接線", "端子"]),
    ("線材與線束", ["線材", "線束", "電線", "線纜"]),
    ("散熱模組", ["散熱", "熱管", "均熱板", "風扇"]),
    ("電源供應器", ["電源供應器", "交換式電源", "電源轉換"]),
    ("電池與儲能元件", ["電池", "儲能", "鋰電池"]),
    ("樞紐滑軌與精密機構", ["樞紐", "滑軌", "精密機構"]),
    ("製程檢測設備與通路", ["檢測設備", "量測", "AOI", "自動光學"]),
    ("機構件與週邊零組件", ["機構件", "機殼", "沖壓", "塑膠射出"]),
    ("AI伺服器組裝", ["伺服器", "雲端運算", "資料中心"]),
    ("伺服器機殼與機構", ["伺服器機殼", "機櫃"]),
    ("工業電腦", ["工業電腦", "嵌入式", "工業控制", "自動化控制"]),
    ("主機板顯示卡與電競週邊", ["主機板", "顯示卡", "電競", "鍵盤", "滑鼠"]),
    ("電池模組", ["電池模組", "電池組"]),
    ("散熱模組與風扇", ["散熱模組", "散熱風扇"]),
    ("儲存與週邊設備", ["儲存", "週邊", "掃描器", "印表機"]),
    ("PC與NB品牌", ["筆記型電腦", "個人電腦", "桌上型電腦", "電腦品牌"]),
    ("面板製造", ["面板", "液晶", "TFT", "顯示器製造"]),
    ("顯示材料與觸控", ["偏光", "觸控", "顯示材料", "背光", "導光"]),
    ("光學鏡頭", ["鏡頭", "光學", "相機模組"]),
    ("LED", ["LED", "發光二極體", "照明"]),
    ("太陽能", ["太陽能", "太陽電池", "光伏"]),
    ("光電設備與檢測", ["光電設備", "檢測", "雷射", "影像"]),
    ("電信服務", ["電信", "行動通訊服務", "固網"]),
    ("光通訊", ["光通訊", "光纖", "光收發", "光模組"]),
    ("衛星與天線", ["衛星", "天線", "微波"]),
    ("企業網通與交換器", ["交換器", "路由器", "企業網通", "網路設備"]),
    ("寬頻與無線設備", ["寬頻", "無線", "Wi-Fi", "網通設備", "通訊設備"]),
    ("聲學與消費電子", ["耳機", "音響", "聲學", "穿戴"]),
    ("電子通路", ["電子通路", "半導體通路", "代理經銷"]),
    ("軟體與雲端服務", ["軟體", "雲端", "SaaS", "資訊安全", "資安"]),
    ("電商與數位平台", ["電子商務", "電商", "數位平台", "網路平台"]),
    ("系統整合與IT服務", ["系統整合", "資訊服務", "IT服務"]),
    ("電子代工與機構件", ["電子代工", "EMS", "組裝製造"]),
    ("廠務工程", ["廠務工程", "機電工程", "無塵室工程"]),
    ("檢測與量測設備", ["檢測", "量測", "測試設備"]),
    ("電源與儲能設備", ["儲能系統", "不斷電", "UPS", "電源設備"]),
    ("自動化與電子材料", ["自動化", "電子材料", "機器人"]),
    ("金控", ["金融控股", "金控"]),
    ("銀行", ["銀行"]),
    ("證券期貨", ["證券", "期貨", "投信", "投顧"]),
    ("保險", ["保險", "產險", "壽險"]),
    ("貨櫃航運", ["貨櫃", "海運", "航運"]),
    ("散裝航運", ["散裝", "散貨"]),
    ("航空", ["航空", "空運"]),
    ("物流倉儲", ["物流", "倉儲", "貨運承攬", "快遞"]),
    ("造船與陸運", ["造船", "陸運", "客運", "鐵路"]),
    ("原料藥與學名藥", ["原料藥", "學名藥", "製藥", "藥品製造"]),
    ("生技新藥", ["新藥", "生技", "生物科技", "基因", "細胞治療"]),
    ("隱形眼鏡與眼科", ["隱形眼鏡", "眼科"]),
    ("醫療器材", ["醫療器材", "醫材", "醫療設備"]),
    ("保健美容與健康食品", ["保健", "美容", "健康食品", "化妝品"]),
    ("醫療服務與通路", ["醫療服務", "醫院", "藥局", "醫療通路"]),
    ("綠電開發與售電", ["綠電", "再生能源", "售電", "風力發電", "太陽能發電"]),
    ("環保與水處理", ["環保", "廢棄物", "水處理", "回收", "污染防治"]),
    ("鋼鐵金屬", ["鋼鐵", "鋼品", "金屬", "不鏽鋼", "鋁", "銅"]),
    ("石化與塑膠", ["石化", "塑膠", "樹脂", "PVC", "化纖原料"]),
    ("化學材料", ["化學", "化工", "肥料", "塗料", "染料"]),
    ("橡膠與能源", ["橡膠", "輪胎", "石油", "燃氣", "能源"]),
    ("水泥玻璃造紙", ["水泥", "玻璃", "造紙", "紙品", "陶瓷"]),
    ("整車與汽車通路", ["汽車製造", "整車", "汽車銷售", "機車"]),
    ("汽車零組件", ["汽車零組件", "車用", "汽機車零件"]),
    ("重電與電力設備", ["重電", "變壓器", "電力設備", "配電", "發電機"]),
    ("工具機與自動化", ["工具機", "CNC", "自動化設備", "機器人"]),
    ("機械零組件", ["機械", "軸承", "齒輪", "傳動", "油壓"]),
    ("紡織成衣", ["紡織", "成衣", "布料", "纖維"]),
    ("食品飲料", ["食品", "飲料", "飼料", "乳品", "烘焙"]),
    ("電線電纜與家電", ["電線電纜", "家電", "電器"]),
    ("營建開發", ["建設", "營建", "不動產開發", "房屋"]),
    ("營造工程", ["營造", "工程", "土木", "建築工程"]),
    ("飯店與旅行社", ["飯店", "旅館", "旅行社", "觀光"]),
    ("餐飲", ["餐飲", "餐廳", "速食"]),
    ("百貨零售與家居", ["百貨", "零售", "超市", "家居", "家具"]),
    ("遊戲與文創", ["遊戲", "文創", "影視", "出版", "動畫"]),
    ("運動休閒與自行車", ["自行車", "運動", "健身", "高爾夫", "戶外"]),
    ("租賃與生活服務", ["租賃", "生活服務", "保全", "清潔"]),
    ("媒體與工程服務", ["媒體", "廣告", "工程服務", "顧問"]),
]

THEME_RULES: list[tuple[str, list[str]]] = [
    ("CPO/矽光子", ["矽光子", "光收發", "光模組", "CPO", "光通訊"]),
    ("AI伺服器", ["AI伺服器", "伺服器", "資料中心"]),
    ("散熱", ["散熱", "熱管", "均熱板", "液冷"]),
    ("重電", ["重電", "變壓器", "電力設備", "配電盤"]),
    ("軍工", ["軍工", "國防", "軍用", "武器", "造船"]),
    ("機器人", ["機器人", "自動化", "機械手臂"]),
    ("無人機", ["無人機", "無人飛行"]),
    ("低軌衛星", ["低軌衛星", "衛星通訊", "衛星"]),
    ("電動車", ["電動車", "車用電子", "充電樁", "電池模組"]),
    ("儲能", ["儲能", "電池", "不斷電"]),
    ("綠電", ["綠電", "再生能源", "風力發電", "太陽能"]),
    ("半導體設備", ["半導體設備", "製程設備", "檢測設備"]),
    ("CoWoS/先進封裝", ["先進封裝", "CoWoS", "封裝", "封測"]),
    ("HBM/記憶體", ["HBM", "記憶體", "DRAM"]),
    ("面板", ["面板", "液晶顯示"]),
    ("航運", ["航運", "海運", "貨櫃", "散裝"]),
    ("資產營建", ["建設", "營建", "不動產"]),
    ("生技新藥", ["新藥", "生技", "生物科技"]),
    ("資安", ["資安", "資訊安全", "網路安全"]),
    ("邊緣AI", ["邊緣運算", "邊緣AI", "AIoT", "人工智慧"]),
]

ETF_RE = re.compile(r"^(00\d{2,4}[A-Z]?|009\d{2,3}[A-Z]?)$")
STOCK_RE = re.compile(r"^\d{4}$")


def is_stock_code(code: str) -> bool:
    """只保留普通股（4 碼）與 ETF（00 開頭）；排除權證等 5/6 碼商品。"""
    return bool(STOCK_RE.match(code) or ETF_RE.match(code))


def classify(code: str, name: str, industry: str, business: str,
             known: dict[str, dict]) -> dict:
    """回傳 {sector, subSector, themes}；已知對應優先，其次規則。"""
    if code in known:
        k = known[code]
        return {"sector": k["sector"], "subSector": k.get("subSector") or "未分類",
                "themes": list(k.get("themes", []))}
    text = f"{name} {business}"
    if ETF_RE.match(code) or "ETF" in name or "指數股票型" in business:
        return {"sector": "ETF", "subSector": "ETF", "themes": []}
    if industry == "存託憑證" or name.endswith("-DR"):
        return {"sector": "存託憑證", "subSector": "存託憑證", "themes": []}
    industry = str(industry or "").strip()
    if industry.isdigit():
        industry = industry.zfill(2)
    major = INDUSTRY_TO_MAJOR.get(industry, "未分類")
    sub = None
    for cand, kws in SUB_RULES:
        if SUB_TO_MAJOR.get(cand) != major and major != "未分類":
            continue
        if any(kw in text for kw in kws):
            sub = cand
            break
    if sub is None:
        # 落入該大板塊的「其他」類（若有），否則第一個子板塊
        subs = TAXONOMY.get(major, ["未分類"])
        sub = next((s for s in subs if s.startswith("其他")), subs[0])
    if major == "未分類":
        major = SUB_TO_MAJOR.get(sub, "未分類")
    themes = [t for t, kws in THEME_RULES if any(kw in text for kw in kws)]
    return {"sector": major, "subSector": sub, "themes": themes}


# ---------------------------------------------------------------- 網路
def http_get(url: str, retries: int = 4, timeout: int = 30) -> bytes:
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except (urllib.error.URLError, TimeoutError) as e:  # 限流/逾時退避
            last = e
            time.sleep(min(60, 5 * (2 ** i)))
    raise RuntimeError(f"GET failed {url}: {last}")


def http_json(url: str, retries: int = 4, timeout: int = 30):
    return json.loads(http_get(url, retries=retries, timeout=timeout).decode("utf-8-sig"))


def num(v) -> float | None:
    if v is None:
        return None
    s = str(v).replace(",", "").replace("+", "").strip()
    if s in ("", "--", "---", "X", "除權息"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


# ---------------------------------------------------------------- 解析（可離線測試）
def parse_t86(payload: dict) -> dict[str, dict]:
    """TWSE T86 -> {code: {foreignShares, trustShares, dealerShares, totalShares}}（股）"""
    fields = payload.get("fields") or []
    idx = {f: i for i, f in enumerate(fields)}
    def col(row, *names):
        for n in names:
            if n in idx:
                return num(row[idx[n]])
        return None
    out = {}
    for row in payload.get("data") or []:
        code = str(row[idx.get("證券代號", 0)]).strip()
        if not code:
            continue
        f_ex = col(row, "外陸資買賣超股數(不含外資自營商)", "外資及陸資買賣超股數(不含外資自營商)")
        f_dealer = col(row, "外資自營商買賣超股數") or 0
        trust = col(row, "投信買賣超股數")
        dealer = col(row, "自營商買賣超股數")  # 官方合計欄，勿再加自行/避險
        total = col(row, "三大法人買賣超股數")
        foreign = None if f_ex is None else f_ex + f_dealer
        if total is None and None not in (foreign, trust, dealer):
            total = foreign + trust + dealer
        out[code] = {"foreignShares": foreign, "trustShares": trust,
                     "dealerShares": dealer, "totalShares": total}
    return out


def parse_tpex_insti(payload) -> dict[str, dict]:
    """TPEx 上櫃三大法人 -> 同上格式（股）。欄位名稱以中文關鍵字比對。"""
    rows = []
    if isinstance(payload, dict):
        for key in ("aaData", "data", "result"):
            if isinstance(payload.get(key), list):
                rows = payload[key]
                break
        tables = payload.get("tables") or []
        if not rows and tables:
            rows = tables[0].get("data") or []
            fields = tables[0].get("fields") or []
            rows = [dict(zip(fields, r)) for r in rows]
    elif isinstance(payload, list):
        rows = payload
    out = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        code = str(r.get("代號") or r.get("證券代號") or r.get("SecuritiesCompanyCode") or "").strip()
        if not code:
            continue
        def find(*kws):
            for k, v in r.items():
                if all(kw in str(k) for kw in kws):
                    return num(v)
            return None
        foreign = find("外資", "買賣超")
        if foreign is None:
            foreign = find("外資及陸資", "買賣超")
        trust = find("投信", "買賣超")
        dealer = find("自營商", "買賣超")
        total = find("三大法人", "買賣超")
        if total is None and None not in (foreign, trust, dealer):
            total = foreign + trust + dealer
        out[code] = {"foreignShares": foreign, "trustShares": trust,
                     "dealerShares": dealer, "totalShares": total}
    return out


def parse_twse_quotes(payload: dict) -> dict[str, dict]:
    """MI_INDEX 每日收盤行情 -> {code: {close, pct, volume, turnoverAmt}}。"""
    quotes = {}
    for table in payload.get("tables") or []:
        fields = table.get("fields") or []
        if "證券代號" not in fields:
            continue
        idx = {f: i for i, f in enumerate(fields)}
        for row in table.get("data") or []:
            code = str(row[idx["證券代號"]]).strip()
            close = num(row[idx["收盤價"]]) if "收盤價" in idx else None
            sign_raw = str(row[idx["漲跌(+/-)"]]) if "漲跌(+/-)" in idx else ""
            sign = -1 if ("跌" in sign_raw or "-" in sign_raw or "－" in sign_raw) else 1
            diff = num(row[idx["漲跌價差"]]) if "漲跌價差" in idx else None
            pct = (sign * diff / (close - sign * diff) * 100) if close and diff is not None and close != sign * diff else None
            quotes[code] = {
                "close": close, "pct": pct,
                "volume": num(row[idx["成交股數"]]) if "成交股數" in idx else None,
                "turnoverAmt": num(row[idx["成交金額"]]) if "成交金額" in idx else None}
    return quotes


def parse_tpex_quotes(payload: dict) -> dict[str, dict]:
    """TPEx 上櫃每日收盤行情 -> 同上。成交金額欄位名稱容錯比對。"""
    quotes = {}
    for table in payload.get("tables") or []:
        fields = table.get("fields") or []
        if not any("代號" in f for f in fields):
            continue
        idx = {f: i for i, f in enumerate(fields)}
        code_i = next(i for f, i in idx.items() if "代號" in f)
        for row in table.get("data") or []:
            code = str(row[code_i]).strip()
            def get(*names):
                for n in names:
                    if n in idx:
                        return num(row[idx[n]])
                return None
            close, diff = get("收盤"), get("漲跌")
            pct = (diff / (close - diff) * 100) if close and diff is not None and close != diff else None
            quotes[code] = {
                "close": close, "pct": pct,
                "volume": get("成交股數", "TradingShares"),
                "turnoverAmt": get("成交金額", "成交金額(元)", "成交值",
                                   "TransactionAmount", "TradingAmount")}
    return quotes


def _qfiis_date(payload: dict, fallback: str | None) -> str | None:
    raw = str(payload.get("date") or "").strip()
    if re.fullmatch(r"\d{8}", raw):
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
    m = re.search(r"(\d{2,3})年(\d{1,2})月(\d{1,2})日", str(payload.get("title") or ""))
    if m:  # 民國年
        return f"{int(m.group(1)) + 1911:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return fallback


def parse_mi_qfiis(payload: dict, fallback_date: str | None = None) -> dict[str, dict]:
    """TWSE MI_QFIIS 外資及陸資投資持股統計 ->
    {code: {foreignHoldingRatio, foreignHoldingDate, sharesOutstanding}}。

    官方欄位：證券代號、發行股數、全體外資及陸資持股比率。
    統計落後約一日，日期以 payload 的 date/title 為準，缺漏用 fallback。
    """
    fields = payload.get("fields") or []
    rows = payload.get("data") or []
    if not fields and payload.get("tables"):
        table = payload["tables"][0]
        fields = table.get("fields") or []
        rows = table.get("data") or []
    idx = {f: i for i, f in enumerate(fields)}
    if "證券代號" not in idx:
        return {}
    ratio_i = next((i for f, i in idx.items()
                    if "持股比率" in f and "尚可" not in f and "上限" not in f), None)
    issued_i = next((i for f, i in idx.items() if f == "發行股數"), None)
    stat_date = _qfiis_date(payload, fallback_date)
    out = {}
    for row in rows:
        code = str(row[idx["證券代號"]]).strip()
        if not code:
            continue
        out[code] = {
            "foreignHoldingRatio": num(row[ratio_i]) if ratio_i is not None else None,
            "foreignHoldingDate": stat_date,
            "sharesOutstanding": num(row[issued_i]) if issued_i is not None else None}
    return out


def shares_from_company_row(row: dict) -> float | None:
    """公司基本資料已發行股數（上市中文欄位／上櫃英文欄位容錯）。"""
    for k, v in row.items():
        key = str(k)
        if ("已發行" in key and "股數" in key) or key in (
                "IssuedShares", "IssueShares", "SharesIssued", "IssuedShare"):
            val = num(v)
            if val:
                return val
    return None


def aggregate(stocks: list[dict], key: str) -> list[dict]:
    """依 sector/subSector/themes 彙總；回傳 agg 列表（金額為估算）。"""
    groups: dict[str, list[dict]] = {}
    for s in stocks:
        names = s.get("themes", []) if key == "themes" else [s.get(key)]
        for n in names:
            if n:
                groups.setdefault(n, []).append(s)
    out = []
    for name, members in groups.items():
        def total(field):
            vals = [m[field] for m in members if m.get(field) is not None]
            return sum(vals) if vals else None
        pcts = [m["pct"] for m in members if m.get("pct") is not None]
        out.append({
            "sector": name,
            "parent": "題材" if key == "themes" else (
                name if key == "sector" else SUB_TO_MAJOR.get(name, "未分類")),
            "members": len(members),
            "pct": sum(pcts) / len(pcts) if pcts else None,
            "foreignAmt": total("foreignAmt"), "trustAmt": total("trustAmt"),
            "dealerAmt": total("dealerAmt"), "totalAmt": total("totalAmt"),
            "grossAmt": sum(abs(m["totalAmt"]) for m in members if m.get("totalAmt") is not None),
            "turnoverAmt": total("turnoverAmt"),
            "buying": sum(1 for m in members if (m.get("totalAmt") or 0) > 0),
            "selling": sum(1 for m in members if (m.get("totalAmt") or 0) < 0),
            "up": sum(1 for m in members if (m.get("pct") or 0) > 0),
            "down": sum(1 for m in members if (m.get("pct") or 0) < 0),
        })
    return sorted(out, key=lambda a: -(a["totalAmt"] or 0))


def check_reconciliation(stocks: list[dict], tol: float = 1.0) -> list[str]:
    """子板塊加總應等於大板塊；回傳不一致清單（空=通過）。"""
    majors = {a["sector"]: a for a in aggregate(stocks, "sector")}
    subs = aggregate(stocks, "subSector")
    problems = []
    for major, agg in majors.items():
        children = [s for s in subs if s["parent"] == major]
        for field in ("members", "buying", "selling", "up", "down",
                      "foreignAmt", "trustAmt", "dealerAmt", "totalAmt"):
            child_sum = sum((c[field] or 0) for c in children)
            if abs(child_sum - (agg[field] or 0)) > tol:
                problems.append(f"{major}.{field}: 子板塊加總 {child_sum} != 大板塊 {agg[field]}")
    return problems


# ---------------------------------------------------------------- 抓取
def fetch_twse_day(d: date) -> dict:
    ymd = d.strftime("%Y%m%d")
    insti = parse_t86(http_json(
        f"https://www.twse.com.tw/rwd/zh/fund/T86?date={ymd}&selectType=ALL&response=json"))
    payload = http_json(
        f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={ymd}&type=ALLBUT0999&response=json")
    return {"insti": insti, "quotes": parse_twse_quotes(payload)}


def fetch_tpex_day(d: date) -> dict:
    ds = d.strftime("%Y/%m/%d")
    insti = parse_tpex_insti(http_json(
        "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?"
        + urllib.parse.urlencode({"date": ds, "type": "Daily", "sect": "AL", "response": "json"})))
    payload = http_json(
        "https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?"
        + urllib.parse.urlencode({"date": ds, "type": "EW", "response": "json"}))
    return {"insti": insti, "quotes": parse_tpex_quotes(payload)}


def fetch_market(d: date) -> dict:
    """大盤/期貨/選擇權/融資；單一來源失敗回傳 None 欄位並記錄。"""
    market: dict = {"date": d.isoformat()}
    errors = []
    ymd = d.strftime("%Y%m%d")
    try:  # 加權指數 + 漲跌家數（MI_INDEX）
        payload = http_json(
            f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={ymd}&type=IND&response=json")
        for table in payload.get("tables") or []:
            fields = table.get("fields") or []
            idx = {f: i for i, f in enumerate(fields)}
            pct_i = next((i for f, i in idx.items() if "百分比" in f), None)
            sign_i = next((i for f, i in idx.items() if "漲跌" in f and "百分比" not in f
                           and "點數" not in f), None)
            for row in table.get("data") or []:
                if row and "發行量加權股價指數" in str(row[0]):
                    market["taiexClose"] = num(row[1])
                    if pct_i is not None and pct_i < len(row):
                        pct = num(str(row[pct_i]).replace("%", ""))
                        if pct is not None and sign_i is not None and sign_i < len(row):
                            s = str(row[sign_i])
                            if ("-" in s or "－" in s or "跌" in s) and pct > 0:
                                pct = -pct
                        market["taiexPct"] = pct
    except Exception as e:
        errors.append(f"taiex: {e}")
    try:  # 融資餘額（上市）
        payload = http_json(
            f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={ymd}&selectType=MS&response=json",
            retries=2, timeout=15)
        for table in payload.get("tables") or []:
            fields = table.get("fields") or []
            idx = {f: i for i, f in enumerate(fields)}
            bal_i = next((i for f, i in idx.items() if "今日餘額" in f or "餘額" in f), None)
            if bal_i is None:
                continue
            for row in table.get("data") or []:
                if row and "融資" in str(row[0]) and "金額" in str(row[0]):
                    val = num(row[bal_i])
                    if val is not None:
                        market["marginBalance"] = val * 1000  # 千元->元
                        market["marginDate"] = d.isoformat()
        if "marginBalance" not in market:
            errors.append("margin: 融資金額列未找到")
    except Exception as e:
        errors.append(f"margin: {e}")
    try:  # 外資台指期未平倉（TAIFEX CSV）
        q = urllib.parse.urlencode({"queryStartDate": d.strftime("%Y/%m/%d"),
                                     "queryEndDate": d.strftime("%Y/%m/%d"),
                                     "commodityId": "TXF"})
        text = http_get(f"https://www.taifex.com.tw/cht/3/futContractsDateDown?{q}",
                        retries=2, timeout=15).decode("big5", "replace")
        for raw in csv.DictReader(io.StringIO(text)):
            row = {(k or "").strip().lstrip("﻿"): (v or "").strip()
                   for k, v in raw.items() if k}
            identity = next((v for k, v in row.items() if "身份" in k), "")
            product = next((v for k, v in row.items() if "商品" in k), "")
            if "外資" in identity and ("臺股期貨" in product or "台股期貨" in product):
                net = next((v for k, v in row.items()
                            if "未平倉" in k and "淨額" in k), None)
                market["futForeignNet"] = num(net)
        if market.get("futForeignNet") is None:
            errors.append("futures: 外資台指期列未找到")
    except Exception as e:
        errors.append(f"futures: {e}")
    try:  # 選擇權 P/C 比
        q = urllib.parse.urlencode({"queryStartDate": d.strftime("%Y/%m/%d"),
                                     "queryEndDate": d.strftime("%Y/%m/%d")})
        text = http_get(f"https://www.taifex.com.tw/cht/3/pcRatioDown?{q}",
                        retries=2, timeout=15).decode("big5", "replace")
        for raw in csv.DictReader(io.StringIO(text)):
            row = {(k or "").strip().lstrip("﻿"): (v or "").strip()
                   for k, v in raw.items() if k}
            vol = next((v for k, v in row.items() if "成交量比率" in k), None)
            oi = next((v for k, v in row.items() if "未平倉量比率" in k), None)
            if vol is not None:
                market["pcVolRatio"] = num(vol)
            if oi is not None:
                market["pcOiRatio"] = num(oi)
        if market.get("pcVolRatio") is None:
            errors.append("pcratio: P/C 比列未找到")
    except Exception as e:
        errors.append(f"pcratio: {e}")
    market["errors"] = errors
    return market


def fetch_company_info() -> dict[str, dict]:
    """{code: {name, market, industry, business}}；失敗回傳空 dict。"""
    info = {}
    try:
        for r in http_json("https://openapi.twse.com.tw/v1/opendata/t187ap03_L"):
            info[str(r.get("公司代號", "")).strip()] = {
                "name": r.get("公司簡稱", ""), "market": "TWSE",
                "industry": r.get("產業別", ""), "business": r.get("主要業務", ""),
                "sharesOutstanding": shares_from_company_row(r)}
    except Exception as e:
        print(f"warn: TWSE company info {e}", file=sys.stderr)
    try:
        for r in http_json("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"):
            code = str(r.get("SecuritiesCompanyCode") or r.get("公司代號") or "").strip()
            if code:
                info[code] = {"name": r.get("CompanyAbbreviation") or r.get("公司簡稱", ""),
                              "market": "TPEx",
                              "industry": r.get("SecuritiesIndustryCode") or r.get("產業別", ""),
                              "business": r.get("主要業務", ""),
                              "sharesOutstanding": shares_from_company_row(r)}
    except Exception as e:
        print(f"warn: TPEx company info {e}", file=sys.stderr)
    return info


def fetch_foreign_holding(end: date) -> tuple[dict, str | None]:
    """MI_QFIIS 最新外資持股（統計落後約一日，往回找最近有資料的日期）。

    回傳 ({code: {...}}, error)；失敗回傳空 dict 與錯誤訊息，前端顯示待補。
    上櫃來源未接，TPEx 個股不填。
    """
    errors = []
    for back in range(0, 6):
        d = end - timedelta(days=back)
        if d.weekday() >= 5:
            continue
        try:
            payload = http_json(
                "https://www.twse.com.tw/rwd/zh/fund/MI_QFIIS?"
                + urllib.parse.urlencode({"date": d.strftime("%Y%m%d"),
                                          "selectType": "ALLBUT0999",
                                          "response": "json"}),
                retries=2, timeout=20)
            out = parse_mi_qfiis(payload, fallback_date=d.isoformat())
            if out:
                return out, None
            errors.append(f"{d}: MI_QFIIS 無資料")
        except Exception as e:
            errors.append(f"{d}: {e}")
    return {}, "MI_QFIIS: " + "; ".join(errors)


def build_day(d: date, known: dict, company: dict) -> dict:
    """抓單日並組裝個股清單；來源失敗標 incomplete，不填 0。"""
    incomplete, twse, tpex = [], {"insti": {}, "quotes": {}}, {"insti": {}, "quotes": {}}
    try:
        twse = fetch_twse_day(d)
    except Exception as e:
        incomplete.append(f"TWSE: {e}")
    try:
        tpex = fetch_tpex_day(d)
    except Exception as e:
        incomplete.append(f"TPEx: {e}")
    if twse["quotes"] and not twse["insti"]:
        incomplete.append("TWSE institutional: no rows")
    if tpex["quotes"] and not tpex["insti"]:
        incomplete.append("TPEx institutional: no rows")
    stocks = []
    codes = {c for c in set(twse["quotes"]) | set(tpex["quotes"])
             | set(twse["insti"]) | set(tpex["insti"]) if is_stock_code(c)}
    for code in sorted(codes):
        market = "TPEx" if code in tpex["quotes"] or code in tpex["insti"] else "TWSE"
        q = (tpex if market == "TPEx" else twse)["quotes"].get(code, {})
        inst = (tpex if market == "TPEx" else twse)["insti"].get(code, {})
        meta = company.get(code, {})
        cls = classify(code, meta.get("name", ""), meta.get("industry", ""),
                       meta.get("business", ""), known)
        close = q.get("close")
        def amt(shares):
            return shares * close if shares is not None and close else None
        stocks.append({
            "code": code, "name": meta.get("name", ""), "market": market,
            "industry": meta.get("industry", ""), "business": meta.get("business", ""),
            "sector": cls["sector"], "subSector": cls["subSector"], "themes": cls["themes"],
            "close": close, "pct": q.get("pct"), "volume": q.get("volume"),
            "turnoverAmt": q.get("turnoverAmt"),
            "sharesOutstanding": meta.get("sharesOutstanding"),
            "foreignHoldingRatio": None, "foreignHoldingDate": None,
            "foreignShares": inst.get("foreignShares"), "trustShares": inst.get("trustShares"),
            "dealerShares": inst.get("dealerShares"), "totalShares": inst.get("totalShares"),
            "foreignAmt": amt(inst.get("foreignShares")), "trustAmt": amt(inst.get("trustShares")),
            "dealerAmt": amt(inst.get("dealerShares")), "totalAmt": amt(inst.get("totalShares")),
        })
    return {"date": d.isoformat(), "stocks": stocks, "incomplete": incomplete,
            "market": fetch_market(d)}


def load_known() -> dict:
    """讀 classification.json；支援完整版精簡編碼（sectors/subs/themes 索引表
    + stocks 為 [code, sectorIdx, subIdx, [themeIdx...]]）與舊版物件清單。"""
    if not CLASSIFICATION_PATH.exists():
        return {}
    data = json.loads(CLASSIFICATION_PATH.read_text(encoding="utf-8"))
    stocks = data.get("stocks", [])
    if stocks and isinstance(stocks[0], list):
        sectors, subs, themes = data["sectors"], data["subs"], data["themes"]
        return {code: {"code": code, "sector": sectors[si], "subSector": subs[bi],
                       "themes": [themes[ti] for ti in tis]}
                for code, si, bi, tis in stocks}
    return {s["code"]: s for s in stocks}


def trading_days(end: date, count: int) -> list[date]:
    days, d = [], end
    while len(days) < count:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return sorted(days)


def assemble(days_data: list[dict]) -> dict:
    """把逐日資料組裝成前端 data.json。"""
    days_data = [d for d in days_data if d["stocks"]]
    latest = days_data[-1]
    frames = {}
    for level, key in (("sector", "sector"), ("sub", "subSector"), ("theme", "themes")):
        frames[level] = [{"date": d["date"], "items": aggregate(d["stocks"], key)}
                         for d in days_data[-20:]]
    series: dict[str, list] = {}
    for d in days_data[-30:]:
        for s in d["stocks"]:
            series.setdefault(s["code"], []).append({
                "date": d["date"], "close": s["close"], "pct": s["pct"],
                "foreignShares": s["foreignShares"], "trustShares": s["trustShares"],
                "dealerShares": s["dealerShares"], "totalShares": s["totalShares"],
                "totalAmt": s["totalAmt"], "volume": s.get("volume"),
                "turnoverAmt": s.get("turnoverAmt")})
    stocks = [{k: v for k, v in s.items() if k not in ("industry", "business")}
              for s in latest["stocks"]]
    other = [s for s in stocks if s["subSector"].startswith("其他")]
    unclassified = [s for s in stocks if s["sector"] == "未分類"]
    market = dict(latest["market"])
    if len(days_data) >= 2:  # 與前一交易日比較（融資/外資期貨變化）
        prev = days_data[-2]["market"]
        for cur_key, chg_key in (("marginBalance", "marginChange"),
                                 ("futForeignNet", "futForeignChange")):
            if market.get(cur_key) is not None and prev.get(cur_key) is not None:
                market[chg_key] = market[cur_key] - prev[cur_key]
    def amount_total(field):
        vals = [s[field] for s in stocks if s.get(field) is not None]
        return sum(vals) if vals else None

    market.update({
        "upCount": sum(1 for s in stocks if (s["pct"] or 0) > 0),
        "downCount": sum(1 for s in stocks if (s["pct"] or 0) < 0),
        "flatCount": sum(1 for s in stocks if s["pct"] == 0),
        "foreignAmount": amount_total("foreignAmt"),
        "trustAmount": amount_total("trustAmt"),
        "dealerAmount": amount_total("dealerAmt"),
    })
    _turnover = sum(s["turnoverAmt"] for s in stocks if s.get("turnoverAmt"))
    if _turnover:
        market["turnoverAmount"] = _turnover
    return {
        "meta": {
            "latestDate": latest["date"],
            "generatedAt": datetime.now(TAIPEI).isoformat(timespec="seconds"),
            "tradingDays": len(days_data),
            "incomplete": [f"{d['date']}: {x}" for d in days_data for x in d["incomplete"]],
            "source": "臺灣證券交易所、證券櫃檯買賣中心、臺灣期貨交易所公開盤後資料",
            "note": "法人買賣超金額為買賣超股數×收盤價之估算；題材標籤可重疊，加總不可與板塊合計比較。",
        },
        "market": market,
        "coverage": {"total": len(stocks), "classified": len(stocks) - len(unclassified),
                     "otherCount": len(other), "unclassifiedCount": len(unclassified),
                     "subSectorCount": len({s["subSector"] for s in stocks}),
                     "themeCount": len(THEMES)},
        "taxonomy": TAXONOMY, "themes": THEMES,
        "stocks": stocks, "frames": frames, "stockSeries": series,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30, help="回補交易日數")
    ap.add_argument("--end", default=None, help="結束日期 YYYY-MM-DD（預設今天台北）")
    ap.add_argument("--force", action="store_true", help="重抓已存在的逐日檔")
    args = ap.parse_args()
    end = date.fromisoformat(args.end) if args.end else datetime.now(TAIPEI).date()
    DAILY_DIR.mkdir(parents=True, exist_ok=True)
    known, company = load_known(), fetch_company_info()
    print(f"known classification: {len(known)}; company info: {len(company)}", flush=True)
    days_data = []
    for d in trading_days(end, args.days):
        path = DAILY_DIR / f"{d.isoformat()}.json"
        if path.exists() and not args.force:
            day = json.loads(path.read_text(encoding="utf-8"))
            for s in day["stocks"]:  # 用最新分類規則重算快取（不需重抓）
                if s.get("industry") or s.get("business"):
                    cls = classify(s["code"], s.get("name", ""), s.get("industry", ""),
                                   s.get("business", ""), known)
                    s.update(sector=cls["sector"], subSector=cls["subSector"],
                             themes=cls["themes"])
                if not s.get("sharesOutstanding"):
                    s["sharesOutstanding"] = company.get(
                        s["code"], {}).get("sharesOutstanding")
            days_data.append(day)
            continue
        print(f"fetch {d} ...", flush=True)
        day = build_day(d, known, company)
        if day["market"].get("errors"):
            print(f"  market errors: {day['market']['errors']}", flush=True)
        if not day["stocks"]:  # 非交易日/全失敗：不存空檔，標示後跳過
            print(f"  no data (holiday?) incomplete={day['incomplete']}")
            continue
        path.write_text(json.dumps(day, ensure_ascii=False), encoding="utf-8")  # 逐日存檔可續跑
        days_data.append(day)
        time.sleep(2)  # 對官方端點友善，避免限流
    if not days_data:
        print("no trading-day data collected", file=sys.stderr)
        return 1
    # 外資持股比率（MI_QFIIS，落後約一日）只注入最新一日個股；失敗標待補
    holding, holding_err = fetch_foreign_holding(end)
    if holding:
        for s in days_data[-1]["stocks"]:
            h = holding.get(s["code"])
            if h:
                s["foreignHoldingRatio"] = h["foreignHoldingRatio"]
                s["foreignHoldingDate"] = h["foreignHoldingDate"]
                if not s.get("sharesOutstanding"):
                    s["sharesOutstanding"] = h["sharesOutstanding"]
    elif holding_err:
        days_data[-1]["incomplete"].append(holding_err)
        print(f"warn: {holding_err}", file=sys.stderr)
    problems = check_reconciliation(days_data[-1]["stocks"])
    if problems:
        print("reconciliation problems:\n" + "\n".join(problems), file=sys.stderr)
        return 2
    out = assemble(days_data)
    (ROOT / "data.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    print(f"data.json written: latest={out['meta']['latestDate']} "
          f"days={out['meta']['tradingDays']} stocks={len(out['stocks'])} "
          f"other={out['coverage']['otherCount']} unclassified={out['coverage']['unclassifiedCount']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
