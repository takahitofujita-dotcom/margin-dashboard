# 信用需給ダッシュボード（自動更新）

東証・名証二市場の信用評価損益率・信用買い残・信用倍率と、日経平均の週間騰落を1枚にまとめたダッシュボード。
GitHub Actions が毎週データを取りに行き、GitHub Pages のページが自動で書き換わる。

## 構成
```
index.html                 ダッシュボード本体（data/dashboard.json を読んで描画）
assets/chart.umd.min.js    Chart.js（同梱。CDN不要）
scripts/update.py          取得 → data/margin.csv に蓄積 → data/dashboard.json 生成
.github/workflows/update.yml  水・木・金 19:30 JST に自動実行
```

## データの出どころ
| 項目 | 取得元 | 公表タイミング |
|---|---|---|
| 買い残・売り残・信用倍率・評価損益率 | トレーダーズ・ウェブ「信用残の推移」（二市場・一般＋制度） | 残高は第2営業日、損益率は第3営業日まで |
| 日経平均（週足終値） | Yahoo Finance（yfinance）※失敗時は stooq | 毎営業日 |

評価損益率はJPXの公表値ではなく、トレーダーズ・ウェブ（DZH）の掲載値。同サイトは掲載情報の転用・複製を禁じているので、**個人の閲覧用**にとどめ、URLを広く公開・共有しないこと（`noindex` は設定済み）。

## セットアップ（初回だけ）
1. GitHub で新しいリポジトリ（例：`margin-dashboard`）を作り、このフォルダの中身を全部 push
2. **Settings → Actions → General → Workflow permissions** を「Read and write permissions」に
3. **Actions → update-dashboard → Run workflow**、`pages` に **13** を入れて実行（全履歴 約1,300週をバックフィル）
4. **Settings → Pages** で Source を「Deploy from a branch」、Branch を `main` / `(root)` に
5. 数分後、`https://<ユーザー名>.github.io/margin-dashboard/` で表示

以降は毎週 水・木・金の夜に自動実行。新しい週のデータがあればコミット → Pages が自動で再公開される。

## 自動コメントのルール（scripts/update.py の build_json）
- 「-20%割れ」：今週 -20%以下、前週 -20%超。過去にも割れていれば「再び」
- 「収録期間で最悪の水準」「過去2年で最悪／最良の水準」：蓄積データ内の最小・最大と比較
- 「N週連続で買い残減少／増加」：買い残金額の連続変化
- 総括：評価損益率の悪化／改善 × 買い残の増加／減少 の4パターン
- 水準：-20%以下＝底入れ目安圏、-3%以上＝天井警戒圏、その間＝中立圏（定数 `BOTTOM_LINE` / `TOP_LINE` で変更可）

## 止まったときは
Actions のログに理由が出る。
- 「列ずれ？」「行が1件も取れません」→ 取得元のページ構造が変わった。`parse_traders()` の列順を直す
- 日経平均だけ失敗 → 信用部分は更新される（日経パネルは前回のまま）
- ローカル確認：`pip install -r requirements.txt && python scripts/update.py && python -m http.server` → http://localhost:8000
