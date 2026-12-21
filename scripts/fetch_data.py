#!/usr/bin/env python3
"""台股板塊資金流向 — 每日盤後資料產生器（GitHub Actions 執行）。

資料來源（公開盤後資料）：
  - 臺灣證券交易所 TWSE：T86 三大法人買賣超日報、MI_INDEX 每日收盤行情、
    MI_MARGN 融資融券餘額、MI_QFIIS 外資持股統計、OpenAPI 上市公司基本資料
  - 證券櫃檯買賣中心 TPEx：上櫃三大法人買賣超、上櫃每日收盤行情、
    OpenAPI 上櫃公司基本資料
  - 臺灣期貨交易所 TAIFEX：外資台指期未平倉、選擇權 Put/Call 比
  - 主動式 ETF（國內成分證券主動式股票型）：名單/發行單位數取證交所
    OpenAPI t187ap47_L，成交價/淨值/折溢價取證交所 MIS all_etf，
    每日持股取各投信每日揭露投資組合之公開彙整頁（ETF資訊網成分股頁，
    與本地版同一來源；頁面標示 issuer-official/fugle）。歷史快照存入
    data.json 的 etf.snapshots（讀回上一版 append，保留最近 35 日），
    抓取失敗降級標待補/沿用舊快照，不影響整體 data.json 產出。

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
    # 逐日市場歷史（資金總結情緒走勢/大盤折線用）：每日期貨/融資變化與前日比較
    market_history = []
    for i, d in enumerate(days_data[-30:]):
        m = dict(d["market"])
        day_stocks = d["stocks"]
        def day_total(field, _stocks=day_stocks):
            vals = [x[field] for x in _stocks if x.get(field) is not None]
            return sum(vals) if vals else None
        m.update({
            "date": d["date"],
            "upCount": sum(1 for x in day_stocks if (x["pct"] or 0) > 0),
            "downCount": sum(1 for x in day_stocks if (x["pct"] or 0) < 0),
            "flatCount": sum(1 for x in day_stocks if x["pct"] == 0),
            "foreignAmount": day_total("foreignAmt"),
            "trustAmount": day_total("trustAmt"),
            "dealerAmount": day_total("dealerAmt"),
            "turnoverAmount": day_total("turnoverAmt"),
        })
        global_i = len(days_data) - min(30, len(days_data)) + i
        if global_i >= 1:
            prev = days_data[global_i - 1]["market"]
            for cur_key, chg_key in (("marginBalance", "marginChange"),
                                     ("futForeignNet", "futForeignChange")):
                if m.get(cur_key) is not None and prev.get(cur_key) is not None:
                    m[chg_key] = m[cur_key] - prev[cur_key]
        m.pop("errors", None)
        market_history.append(m)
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
        "marketHistory": market_history,
    }


# ---------------------------------------------------------------- 主動式 ETF
# 端點清單（唯讀 GET；持股彙整頁 robots.txt Allow: /、Disallow: /api/，
# 只抓公開頁面不抓其 API）。逐家投信官網 PCF 格式各異且常改版，本地版
# 已採彙整頁為單一穩定入口，分享版沿用同一來源與口徑；授權未確認，
# 介面須註明來源，抓不到/落後的 ETF 明示 lagging/missing，不捏造數字。
ETF_SOURCES = [
    {"name": "證交所 OpenAPI t187ap47_L（ETF 基本資料/發行單位數）",
     "url": "https://openapi.twse.com.tw/v1/opendata/t187ap47_L"},
    {"name": "證交所 MIS ETF 發行單位變動及淨值揭露（all_etf）",
     "url": "https://mis.twse.com.tw/stock/data/all_etf.txt"},
    {"name": "ETF資訊網成分股頁（各投信每日揭露投資組合之彙整）",
     "url": "https://www.etfinfo.tw/etf/{code}/holdings"},
]
ETF_UNIVERSE_URL = ETF_SOURCES[0]["url"]
ETF_MIS_URL = ETF_SOURCES[1]["url"]
ETF_HOLDINGS_URL = ETF_SOURCES[2]["url"]
ETF_SNAPSHOT_KEEP = 35          # 約 35 個交易日，足供 30 日累積（需 31 份）
ETF_CHANGE_THRESHOLD = 1_000_000  # 共識/異動門檻 NT$100 萬（與本地版一致）
ETF_ISSUERS = ["第一金", "中國信託", "施羅德", "貝萊德", "國泰", "摩根",
               "統一", "聯博", "富邦", "中信", "凱基", "永豐", "玉山",
               "群益", "台新", "復華", "野村", "安聯", "兆豐", "元大"]


def roc_to_iso(v) -> str | None:
    """民國 yyyMMdd（1151218）或西元 yyyyMMdd -> YYYY-MM-DD。"""
    s = re.sub(r"[^0-9]", "", str(v or ""))
    if len(s) == 7:
        return f"{int(s[:3]) + 1911:04d}-{s[3:5]}-{s[5:7]}"
    if len(s) == 8:
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return None


def etf_issuer_of(name: str) -> str:
    rest = re.sub(r"^主動", "", str(name or ""))
    for issuer in ETF_ISSUERS:
        if rest.startswith(issuer):
            return issuer
    return ""


def parse_etf_universe(payload) -> list[dict]:
    """t187ap47_L -> 國內成分證券主動式股票 ETF 名單（排除國外成分/債券型）。

    回傳 [{code, name, issuer, units, unitsDate, listedDate}]，依代號排序。
    """
    if not isinstance(payload, list):
        raise ValueError("TWSE ETF list: unexpected shape")
    out = []
    for r in payload:
        if not isinstance(r, dict):
            continue
        ftype = str(r.get("基金類型") or "")
        if "國內成分證券主動式" not in ftype or "(股票)" not in ftype:
            continue
        code = str(r.get("基金代號") or "").strip()
        name = str(r.get("基金簡稱") or "").strip()
        if not code or not name:
            continue
        units = num(r.get("發行單位數/轉換數"))
        out.append({"code": code, "name": name, "issuer": etf_issuer_of(name),
                    "units": int(units) if units is not None else None,
                    "unitsDate": roc_to_iso(r.get("出表日期")),
                    "listedDate": roc_to_iso(r.get("上市日期"))})
    if not out:
        raise ValueError("TWSE ETF list: no active ETFs")
    return sorted(out, key=lambda f: f["code"])


def parse_etf_mis(payload) -> dict[str, dict]:
    """MIS all_etf -> {code: {units, unitsDiff, close, nav, premiumPct, date}}。

    欄位：a 代號、b 名稱、c 已發行單位數、d 與前日差異、e 成交價、
    f 投信預估淨值（盤後多已更新為當日淨值）、g 預估折溢價%、h 前一
    營業日淨值、i 資料日期。premiumPct 以 (close/nav-1)*100 重算，
    缺 close/nav 時退回官方 g，皆缺為 None。
    """
    rows = []
    if isinstance(payload, dict):
        for value in payload.values():
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        rows.extend(item.get("msgArray") or [])
    out = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        code = str(r.get("a") or "").strip()
        if not code:
            continue
        close, nav = num(r.get("e")), num(r.get("f"))
        premium = (close / nav - 1) * 100 if close and nav else num(r.get("g"))
        units = num(r.get("c"))
        out[code] = {"units": int(units) if units is not None else None,
                     "unitsDiff": num(r.get("d")), "close": close, "nav": nav,
                     "premiumPct": premium, "date": roc_to_iso(r.get("i"))}
    return out


def _unflatten_nuxt(html: str):
    """Nuxt SSR payload（devalue 格式）還原：陣列元素以索引互相參照。"""
    m = re.search(r"data-nuxt-data[^>]*>([\s\S]*?)</script>", html)
    if not m:
        return None
    try:
        arr = json.loads(m.group(1))
    except ValueError:
        return None
    if not isinstance(arr, list):
        return None
    cache: dict[int, object] = {}

    def hydrate(i):
        if not isinstance(i, int) or isinstance(i, bool):
            return i
        if i < 0:  # devalue 特殊值（undefined/NaN 等）
            return None
        if i in cache:
            return cache[i]
        v = arr[i] if i < len(arr) else None
        if isinstance(v, list):
            if v and isinstance(v[0], str):
                tag = v[0]
                if tag in ("ShallowReactive", "Reactive", "Ref", "ShallowRef"):
                    r = hydrate(v[1]) if len(v) > 1 else None
                elif tag == "Set":
                    r = [hydrate(x) for x in v[1:]]
                else:  # Date 等型別標籤
                    r = v[1] if len(v) > 1 else None
                cache[i] = r
                return r
            r = []
            cache[i] = r
            r.extend(hydrate(x) for x in v)
            return r
        if isinstance(v, dict):
            r = {}
            cache[i] = r
            for k, val in v.items():
                r[k] = hydrate(val)
            return r
        cache[i] = v
        return v

    return hydrate(0)


def _etf_holding_rows(raw_rows) -> list[list]:
    """彙整頁持股列 -> [[code, shares, weightPct], ...]（僅股票/ETF 列）。

    期貨/現金等非股票列（代號如 TX:2027-01:B）不計入；股數缺漏/<=0 跳過，
    不填 0。weightPct 可為 None。
    """
    rows = []
    for r in raw_rows or []:
        if not isinstance(r, dict):
            continue
        code = str(r.get("code") or "").strip()
        shares = num(r.get("shares"))
        if not is_stock_code(code) or shares is None or shares <= 0:
            continue
        rows.append([code, int(round(shares)), num(r.get("weight"))])
    return rows


def parse_etf_holdings_page(html: str, code: str) -> dict:
    """ETF資訊網成分股頁 -> {date, source, holdings, statedCount, market}。

    優先解析頁面內嵌的完整持股（SSR 表格只渲染前 50 列），失敗退回表格；
    兩者皆失敗 raise ValueError，由呼叫端標 missing/沿用舊快照。
    market 為彙整站最新市場資料 {date, nav, aum, premiumPct, price}，
    日期可能與持股快照日不同，僅作 MIS 缺漏時的備援。
    """
    root = _unflatten_nuxt(html)
    data = root.get("data") if isinstance(root, dict) else None
    base = data.get(f"etf-detail-base-{code}") if isinstance(data, dict) else None
    if isinstance(base, dict):
        hobj = base.get("holdings") if isinstance(base.get("holdings"), dict) else {}
        snap_date = str(hobj.get("snapshotDate") or "")
        raw = hobj.get("holdings")
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", snap_date) and isinstance(raw, list):
            rows = _etf_holding_rows(raw)
            if rows:
                lm = base.get("latestMarket") if isinstance(
                    base.get("latestMarket"), dict) else {}
                lm_date = str(lm.get("date") or "")
                return {"date": snap_date,
                        "source": str(hobj["source"]) if hobj.get("source") else None,
                        "holdings": rows, "statedCount": len(raw),
                        "market": {
                            "date": lm_date if re.fullmatch(
                                r"\d{4}-\d{2}-\d{2}", lm_date) else None,
                            "nav": num(lm.get("nav")), "aum": num(lm.get("aum")),
                            "premiumPct": num(lm.get("premium")),
                            "price": num(lm.get("price"))}}
    # 備援：SSR 表格（僅前 50 列，尾端持股可能截斷）
    date_m = re.search(r"快照\s*(\d{4}-\d{2}-\d{2})", html)
    if not date_m:
        raise ValueError(f"{code}: snapshot date not found")
    count_m = re.search(r"共\s*(\d+)\s*檔持股", html)
    raw_rows = []
    for row_m in re.finditer(r'<tr class="holding-row"[^>]*>([\s\S]*?)</tr>', html):
        row = row_m.group(1)
        code_m = re.search(r'href="/stock/([^"]+)"', row)
        weight_m = re.search(r"([\d.]+)%", row)
        after = row[weight_m.end():] if weight_m else row
        shares_m = re.search(r">([\d,]{2,})<", after)
        raw_rows.append({"code": code_m.group(1) if code_m else "",
                         "weight": weight_m.group(1) if weight_m else None,
                         "shares": shares_m.group(1) if shares_m else None})
    rows = _etf_holding_rows(raw_rows)
    if not rows:
        raise ValueError(f"{code}: no holding rows parsed")
    return {"date": date_m.group(1), "source": None, "holdings": rows,
            "statedCount": int(count_m.group(1)) if count_m else None,
            "market": None}


# ------------------------------------------------ ETF 計算（可離線測試）
def _holdings_map(holdings) -> dict[str, float]:
    """[[code, shares, ...], ...] 或 {code: shares} -> {code: shares}。"""
    if isinstance(holdings, dict):
        return {str(c): float(s) for c, s in holdings.items() if s is not None}
    out = {}
    for row in holdings or []:
        if isinstance(row, (list, tuple)) and len(row) >= 2 and row[1] is not None:
            out[str(row[0])] = float(row[1])
    return out


def etf_excess_changes(prev_holdings, cur_holdings, prev_units, cur_units,
                       closes: dict) -> list[dict]:
    """申贖校正後的持股異動。

    超額股數 = 今日股數 − 昨日股數 × 今日單位數/昨日單位數（扣除申購/
    贖回造成的被動增減）；金額 = 超額股數 × 收盤價（缺價為 None，
    不填 0）。單位數缺漏時 ratio 以 1 估算。event: new/exit/add/trim。
    """
    prev, cur = _holdings_map(prev_holdings), _holdings_map(cur_holdings)
    ratio = (cur_units / prev_units
             if prev_units and cur_units and prev_units > 0 else 1.0)
    out = []
    for code in sorted(set(prev) | set(cur)):
        prev_shares, cur_shares = prev.get(code, 0.0), cur.get(code, 0.0)
        excess = cur_shares - prev_shares * ratio
        if excess == 0:
            continue
        close = (closes or {}).get(code)
        amount = excess * close if close else None
        event = ("new" if prev_shares == 0 else "exit" if cur_shares == 0
                 else "add" if excess > 0 else "trim")
        out.append({"code": code, "prevShares": prev_shares,
                    "shares": cur_shares, "excessShares": excess,
                    "amount": amount, "event": event})
    return out


def etf_consensus(changes_by_etf: dict, min_count: int = 3,
                  threshold: float = ETF_CHANGE_THRESHOLD) -> dict:
    """共識加/減碼：>=min_count 檔 ETF 同向且單檔 |超額金額|>=threshold。"""
    agg: dict[str, dict] = {}
    for etf_code, changes in (changes_by_etf or {}).items():
        for c in changes or []:
            amount = c.get("amount")
            if amount is None or abs(amount) < threshold:
                continue
            a = agg.setdefault(c["code"], {"code": c["code"], "amount": 0.0,
                                           "buyCount": 0, "sellCount": 0,
                                           "buyEtfs": [], "sellEtfs": []})
            a["amount"] += amount
            if amount > 0:
                a["buyCount"] += 1
                a["buyEtfs"].append(etf_code)
            else:
                a["sellCount"] += 1
                a["sellEtfs"].append(etf_code)
    buy = sorted((a for a in agg.values() if a["buyCount"] >= min_count),
                 key=lambda a: -a["amount"])
    sell = sorted((a for a in agg.values() if a["sellCount"] >= min_count),
                  key=lambda a: a["amount"])
    return {"buy": buy, "sell": sell}


def etf_new_entries_exits(changes_by_etf: dict) -> dict:
    """新進（昨日未持有）與出清（今日未持有）清單，依 |金額| 排序。"""
    new_entries, exits = [], []
    for etf_code, changes in (changes_by_etf or {}).items():
        for c in changes or []:
            if c.get("event") in ("new", "exit"):
                item = {"etfCode": etf_code, "code": c["code"],
                        "amount": c.get("amount"),
                        "excessShares": c.get("excessShares")}
                (new_entries if c["event"] == "new" else exits).append(item)
    key = lambda x: -abs(x["amount"] or 0)  # noqa: E731
    return {"newEntries": sorted(new_entries, key=key),
            "exits": sorted(exits, key=key)}


def etf_transitions(snapshots: list, closes_by_date: dict) -> list[dict]:
    """逐檔 ETF 逐日異動（相鄰快照間，申贖校正後）。

    snapshots 為 etf.snapshots 形狀；closes_by_date 為
    {date: {code: close}}，缺該日收盤時退回最近一個有收盤的快照日。
    快照中缺席的 ETF（missing）不產生異動，避免誤判出清。
    """
    snaps = [s for s in snapshots or []
             if isinstance(s, dict) and s.get("date")
             and isinstance(s.get("funds"), dict)]
    snaps.sort(key=lambda s: s["date"])
    out = []
    last_closes: dict = {}
    closes_at = {}
    for s in snaps:
        day_closes = (closes_by_date or {}).get(s["date"])
        if day_closes:
            last_closes = day_closes
        closes_at[s["date"]] = last_closes
    for prev, cur in zip(snaps, snaps[1:]):
        for etf_code in sorted(set(prev["funds"]) & set(cur["funds"])):
            p, c = prev["funds"][etf_code], cur["funds"][etf_code]
            if not isinstance(p, dict) or not isinstance(c, dict):
                continue
            changes = etf_excess_changes(p.get("holdings"), c.get("holdings"),
                                         p.get("units"), c.get("units"),
                                         closes_at.get(cur["date"], {}))
            amounts = [x["amount"] for x in changes if x["amount"] is not None]
            out.append({"etfCode": etf_code, "prevDate": prev["date"],
                        "date": cur["date"], "changes": changes,
                        "netAmt": sum(amounts) if amounts else None,
                        "grossAmt": sum(abs(a) for a in amounts)
                        if amounts else None})
    return out


def etf_accumulated(snapshots: list, closes_by_date: dict, days: int) -> dict:
    """最近 days 個交易日的累積超額金額（5/30 日）；快照不足回傳空清單。"""
    snaps = sorted((s for s in snapshots or []
                    if isinstance(s, dict) and s.get("date")),
                   key=lambda s: s["date"])
    window = snaps[-(days + 1):] if days > 0 else []
    agg: dict[str, dict] = {}
    for t in etf_transitions(window, closes_by_date):
        for c in t["changes"]:
            if c["amount"] is None:
                continue
            a = agg.setdefault(c["code"], {"code": c["code"], "amount": 0.0,
                                           "buyCount": 0, "sellCount": 0})
            a["amount"] += c["amount"]
            if c["amount"] >= ETF_CHANGE_THRESHOLD:
                a["buyCount"] += 1
            elif c["amount"] <= -ETF_CHANGE_THRESHOLD:
                a["sellCount"] += 1
    rows = sorted(agg.values(), key=lambda a: -a["amount"])
    return {"days": days, "snapshots": len(window),
            "buyTop": [r for r in rows if r["amount"] > 0],
            "sellTop": [r for r in reversed(rows) if r["amount"] < 0]}


def etf_sector_flow(changes_by_etf: dict, classification: dict) -> dict:
    """依自建分類彙總超額金額資金流向（sector/subSector/themes）。

    classification: {code: {sector, subSector, themes}}；未分類歸「未分類」。
    題材可重疊，加總不可與板塊合計比較。
    """
    levels = {"sector": {}, "sub": {}, "theme": {}}
    for changes in (changes_by_etf or {}).values():
        for c in changes or []:
            if c.get("amount") is None:
                continue
            cls = (classification or {}).get(c["code"]) or {}
            names = {"sector": [cls.get("sector") or "未分類"],
                     "sub": [cls.get("subSector") or "未分類"],
                     "theme": list(cls.get("themes") or [])}
            for level, group_names in names.items():
                for name in group_names:
                    row = levels[level].setdefault(
                        name, {"name": name, "amount": 0.0, "stocks": set()})
                    row["amount"] += c["amount"]
                    row["stocks"].add(c["code"])
    return {level: sorted(
        ({"name": r["name"], "amount": r["amount"], "stocks": len(r["stocks"])}
         for r in groups.values()), key=lambda r: -r["amount"])
        for level, groups in levels.items()}


def etf_subscription_amt(prev_units, cur_units, nav) -> float | None:
    """申贖金額 = (今日單位數 − 昨日單位數) × 淨值；缺值 None。"""
    if prev_units is None or cur_units is None or not nav:
        return None
    return (cur_units - prev_units) * nav


def etf_turnover_pct(changes: list, aum) -> float | None:
    """換手率% ≈ Σ|超額金額| / 2 / 規模 × 100；缺規模/金額 None。"""
    if not aum or aum <= 0:
        return None
    amounts = [abs(c["amount"]) for c in changes or []
               if c.get("amount") is not None]
    if not amounts:
        return 0.0 if changes is not None and len(changes) == 0 else None
    return sum(amounts) / 2 / aum * 100


def merge_etf_snapshots(old_snapshots, new_snapshot,
                        keep: int = ETF_SNAPSHOT_KEEP) -> list[dict]:
    """舊快照 append 今日（同日重跑覆蓋當日），由舊到新保留最近 keep 日。"""
    by_date = {}
    for s in old_snapshots or []:
        if isinstance(s, dict) and s.get("date") and isinstance(s.get("funds"), dict):
            by_date[str(s["date"])] = s
    if isinstance(new_snapshot, dict) and new_snapshot.get("date") \
            and new_snapshot.get("funds"):
        by_date[str(new_snapshot["date"])] = new_snapshot
    return [by_date[d] for d in sorted(by_date)][-keep:]


ETF_SOURCE_TEXT = ("名單/發行單位數：證交所 OpenAPI t187ap47_L；"
                   "成交價/淨值/折溢價：證交所 MIS 淨值揭露（投信預估淨值，盤後更新）；"
                   "每日持股：各投信每日揭露投資組合之公開彙整（ETF資訊網）")
ETF_NOTE_TEXT = ("規模以發行單位數×淨值推算；申贖金額=(今日單位數−昨日單位數)×淨值；"
                 "持股異動經申贖校正（超額=今日股數−昨日股數×今日單位數/昨日單位數），"
                 "金額=超額×收盤價，為估算；持股彙整來源授權未確認，僅供個人參考，"
                 "落後/缺漏明示 lagging/missing，不以舊資料冒充當日。")


def build_etf_section(latest_date: str, universe: list, mis: dict,
                      holdings_by_code: dict, old_etf: dict | None,
                      closes: dict) -> dict:
    """組裝 D.etf（純函式，可離線測試）。

    holdings_by_code: {code: parse_etf_holdings_page 結果或 None（抓取失敗）}；
    失敗且有舊持股時沿用並標 lagging，否則 missing。今日快照以
    latest_date 為日期、僅含持有持股的 ETF（missing 不入快照，避免
    下一日誤判出清）；lagging 持股日期落後但仍入快照，異動於下一份
    更新時一併反映（單位數校正以快照日單位數為準，屬估算）。
    subscriptionAmt/turnoverPct 與前一份快照比較，第一份為 None。
    """
    old_etf = old_etf if isinstance(old_etf, dict) else {}
    old_snapshots = old_etf.get("snapshots") if isinstance(
        old_etf.get("snapshots"), list) else []
    old_funds = {f["code"]: f for f in old_etf.get("funds") or []
                 if isinstance(f, dict) and f.get("code")}
    funds, snapshot_funds = [], {}
    for u in universe or []:
        code = u["code"]
        m = (mis or {}).get(code) or {}
        fetched = (holdings_by_code or {}).get(code)
        market = fetched.get("market") if isinstance(fetched, dict) else None
        units = u.get("units") if u.get("units") is not None else m.get("units")
        nav = m.get("nav")
        if nav is None and market:
            nav = market.get("nav")
        close = m.get("close")
        if close is None:
            close = (closes or {}).get(code)
        if close is None and market:
            close = market.get("price")
        premium = (close / nav - 1) * 100 if close and nav else m.get("premiumPct")
        if premium is None and market:
            premium = market.get("premiumPct")
        aum = units * nav if units and nav else (
            market.get("aum") if market else None)
        if isinstance(fetched, dict) and fetched.get("holdings"):
            holdings = fetched["holdings"]
            holdings_date = fetched.get("date")
            status = "reported" if holdings_date and holdings_date >= latest_date \
                else "lagging"
        elif old_funds.get(code, {}).get("holdings"):
            holdings = old_funds[code]["holdings"]
            holdings_date = old_funds[code].get("holdingsDate")
            status = "lagging"
        else:
            holdings, holdings_date, status = [], None, "missing"
        funds.append({"code": code, "name": u.get("name", ""),
                      "issuer": u.get("issuer", ""), "units": units,
                      "nav": nav, "close": close,
                      "premiumPct": round(premium, 4) if premium is not None else None,
                      "aum": round(aum) if aum else None,
                      "subscriptionAmt": None, "turnoverPct": None,
                      "status": status, "holdingsDate": holdings_date,
                      "holdingsCount": len(holdings), "holdings": holdings})
        if holdings:
            snapshot_funds[code] = {
                "units": units,
                "holdings": [[h[0], h[1]] for h in holdings]}
    new_snapshot = {"date": latest_date, "funds": snapshot_funds} \
        if snapshot_funds else None
    snapshots = merge_etf_snapshots(old_snapshots, new_snapshot)
    # 與前一份快照比較申贖/換手（今日快照已入列時前一份為 snapshots[-2]）
    prev = None
    if new_snapshot and len(snapshots) >= 2:
        prev = snapshots[-2]
    if prev:
        for fund in funds:
            p = prev["funds"].get(fund["code"])
            if not isinstance(p, dict):
                continue
            sub = etf_subscription_amt(p.get("units"), fund["units"], fund["nav"])
            fund["subscriptionAmt"] = round(sub) if sub is not None else None
            cur_entry = snapshot_funds.get(fund["code"])
            if cur_entry:
                changes = etf_excess_changes(p.get("holdings"),
                                             cur_entry["holdings"],
                                             p.get("units"), fund["units"],
                                             closes or {})
                turnover = etf_turnover_pct(changes, fund["aum"])
                fund["turnoverPct"] = round(turnover, 4) \
                    if turnover is not None else None
    return {"date": snapshots[-1]["date"] if snapshots else latest_date,
            "source": ETF_SOURCE_TEXT, "note": ETF_NOTE_TEXT,
            "accumulating": len(snapshots) < 2,
            "funds": funds, "snapshots": snapshots}


def _degraded_etf_section(latest_date: str, old_etf: dict | None,
                          reason: str) -> dict:
    """抓取失敗降級：沿用舊 funds/snapshots（或空），note 說明待補。"""
    old_etf = old_etf if isinstance(old_etf, dict) else {}
    snapshots = merge_etf_snapshots(old_etf.get("snapshots"), None)
    funds = old_etf.get("funds") if isinstance(old_etf.get("funds"), list) else []
    return {"date": snapshots[-1]["date"] if snapshots else latest_date,
            "source": ETF_SOURCE_TEXT,
            "note": ETF_NOTE_TEXT + f" 本次 ETF 抓取失敗待補（{reason}），"
                    + ("沿用上一份快照。" if funds else "尚無快照。"),
            "accumulating": len(snapshots) < 2,
            "funds": funds, "snapshots": snapshots}


def fetch_etf_section(latest_date: str, old_etf: dict | None,
                      closes: dict) -> dict:
    """抓取並組裝 D.etf；任何失敗都降級回傳，絕不 raise。"""
    try:
        universe = parse_etf_universe(http_json(ETF_UNIVERSE_URL, retries=2,
                                                timeout=20))
    except Exception as e:
        print(f"warn: ETF universe {e}", file=sys.stderr)
        return _degraded_etf_section(latest_date, old_etf, f"名單: {e}")
    try:
        mis = parse_etf_mis(http_json(ETF_MIS_URL, retries=2, timeout=20))
    except Exception as e:
        print(f"warn: ETF MIS {e}", file=sys.stderr)
        mis = {}

    def fetch_one(code):
        try:
            html = http_get(ETF_HOLDINGS_URL.format(code=code),
                            retries=2, timeout=20).decode("utf-8", "replace")
            return code, parse_etf_holdings_page(html, code), None
        except Exception as e:  # 單檔失敗標 missing/沿用舊快照
            return code, None, str(e)

    holdings_by_code, failed = {}, []
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as pool:
            for code, parsed, err in pool.map(fetch_one,
                                              [u["code"] for u in universe]):
                holdings_by_code[code] = parsed
                if err:
                    failed.append(f"{code}: {err}")
    except Exception as e:
        print(f"warn: ETF holdings {e}", file=sys.stderr)
        return _degraded_etf_section(latest_date, old_etf, f"持股: {e}")
    if failed:
        print(f"warn: ETF holdings failed {failed}", file=sys.stderr)
    try:
        return build_etf_section(latest_date, universe, mis, holdings_by_code,
                                 old_etf, closes)
    except Exception as e:
        print(f"warn: ETF build {e}", file=sys.stderr)
        return _degraded_etf_section(latest_date, old_etf, f"組裝: {e}")


def load_old_etf(path: Path | None = None) -> dict:
    """讀回上一版 data.json 的 etf（快照歷史）；不存在/損壞回傳 {}。"""
    path = path or (ROOT / "data.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        etf = data.get("etf") if isinstance(data, dict) else None
        return etf if isinstance(etf, dict) else {}
    except Exception:
        return {}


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
    # 主動式 ETF：讀回上一版 data.json 的 etf 快照歷史 append 今日；
    # 抓取失敗降級標待補，不可讓整體 data.json 產出失敗。
    try:
        closes = {s["code"]: s["close"] for s in out["stocks"] if s.get("close")}
        out["etf"] = fetch_etf_section(out["meta"]["latestDate"],
                                       load_old_etf(), closes)
    except Exception as e:  # fetch_etf_section 本身不 raise，此為最後防線
        print(f"warn: ETF section {e}", file=sys.stderr)
        out["etf"] = _degraded_etf_section(out["meta"]["latestDate"],
                                           load_old_etf(), str(e))
    print(f"etf: date={out['etf']['date']} funds={len(out['etf']['funds'])} "
          f"snapshots={len(out['etf']['snapshots'])} "
          f"accumulating={out['etf']['accumulating']}", flush=True)
    (ROOT / "data.json").write_text(
        json.dumps(out, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8")
    print(f"data.json written: latest={out['meta']['latestDate']} "
          f"days={out['meta']['tradingDays']} stocks={len(out['stocks'])} "
          f"other={out['coverage']['otherCount']} unclassified={out['coverage']['unclassifiedCount']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
