# コマンダー新録・再録価格監視（GitHub版）

統率者デッキに新録・再録されたカードについて、晴れる屋での価格を毎朝自動取得し、
GitHub Pages で表示する仕組みです。

公開ページ: https://altalehasuSIC.github.io/mtg-price-watch/

## 価格の定義

そのカードの**全印刷のうち、日本語版・NM（ニアミント）・在庫ありの中で最安値**。
最安だった商品ID・価格・在庫数・取得日を記録します。

## 仕組み

- `decklist.txt` … 監視対象のカード名リスト（1行1カード名）
- `fetch_prices.py` … 晴れる屋の検索APIから各カードの最安（日・NM・在庫あり）を取得し、
  `prices.json` に当日の価格ポイントを追記するスクリプト（Python標準ライブラリのみ）
- `prices.json` … 価格データ（現在値・前回値・初回値・日次履歴）
- `index.html` … `prices.json` を読み込んで表示するページ（GitHub Pages で公開）
- `.github/workflows/price-fetch.yml` … 毎朝 7:50（JST）に取得スクリプトを自動実行し、
  `prices.json` に変更があれば自動でコミット＆プッシュするワークフロー

## 監視カードの追加・削除

`decklist.txt` を編集するだけです（GitHub の画面から直接編集できます）。

- 追加したいカード名を1行に1つずつ足す（日本語名・英語名どちらでも可）
- 監視をやめたいカードの行を消す
- 変更は翌朝の自動取得から反映されます
  （`prices.json` に残っている過去データは消えません）

## 手動で今すぐ取得したいとき

1. GitHub リポジトリの **Actions** タブを開く
2. 左の **Price Fetch** を選び、**Run workflow** を押す
3. 数分〜十数分で取得が終わり、`prices.json` が更新されてページに反映されます

## ローカルで動かす場合

```bash
python3 fetch_prices.py            # decklist.txt 全件を取得して prices.json を更新
python3 fetch_prices.py list.txt out.json   # ファイルを指定する場合
```

同日の再実行では履歴は重複せず、当日分が上書きされます（冪等）。
在庫がないカードや見つからないカードは、その状態（`no_stock` / `not_found`）が
`prices.json` に記録され、ページでは「在庫なし」「取得不可」と表示されます。
