# 台股板塊資金流向

台股盤後板塊輪動與法人資金流向工具：今日總覽、板塊泡泡圖（20 日回放）、
排行榜（1/5/10/20 日）、大板塊／子板塊／題材切換、個股詳情、搜尋、
自選股（存在瀏覽器 localStorage，不需帳號）。給少數朋友使用，免費部署於 GitHub Pages。

## 部署步驟

1. 在 GitHub 建立 **Public** repo（例如 `tw-sector-flow`）。
   GitHub Pages 免費版需要公開 repo；網站本身任何人有連結都能看，
   請只把連結分享給預定使用者，並已在頁面加 `noindex`。
2. 把本目錄全部檔案推到 repo 的 `main` 分支（含 `.github/workflows/update.yml`）。
3. 到 repo **Settings → Pages → Build and deployment → Source** 選 **GitHub Actions**。
4. 到 **Actions** 分頁，手動執行一次「Daily data update and deploy」
   （Run workflow），它會抓近 30 個交易日資料、commit 回 repo 並部署網站。
5. 部署完成後網址為 `https://<你的帳號>.github.io/tw-sector-flow/`，
   把連結傳給朋友即可；手機可用「加入主畫面」當 App 用。
6. 之後平日台北時間約 17:20 自動更新資料並重新部署（GitHub 排程可能延遲數分鐘）。

## 資料與方法

- 來源：臺灣證券交易所（T86 三大法人、每日收盤行情、融資餘額、公司基本資料）、
  證券櫃檯買賣中心（上櫃法人與行情）、臺灣期貨交易所（外資台指期未平倉、選擇權 P/C 比）。
- 法人買賣超「金額」= 買賣超股數 × 當日收盤價，為**估算值**。
- 外資含外資自營商；自營商用官方合計欄，避免與自行買賣／避險子項重複計算。
- 分類為自建：15 大板塊、約 106 子板塊、20 個題材標籤（題材可重疊，
  加總不可與板塊合計比較）。`classification.json` 為已知對應，
  其餘個股由 `scripts/fetch_data.py` 以官方產業別＋主要業務關鍵字判定，
  分不準者歸入「其他」並在介面標示檔數。
- 抓取逐日存檔於 `data/daily/`，可續跑；來源失敗標示待補，不填 0。

## 免責

本站僅就公開市場資訊進行彙整與統計呈現，非證券投資顧問事業，
不對特定有價證券提供分析意見或推介建議，亦不構成任何投資建議；
投資人應自行判斷並自負盈虧。資料可能因官方端點限流或格式變更而延遲或缺漏。

## 本機預覽

```bash
python3 -m http.server 8000
# 開 http://localhost:8000
python3 -m unittest discover tests   # 離線測試
```

網站：https://liunick0149.github.io/tw-sector-flow/
