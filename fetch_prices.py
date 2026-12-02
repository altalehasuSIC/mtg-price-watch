#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
晴れる屋から「全印刷のうち日本語版・NM・在庫ありの最安値」を取得し、
prices.json を更新するスクリプト（Python標準ライブラリのみ）。

使い方:
    python3 fetch_prices.py [decklist.txt] [prices.json]

- decklist.txt: 1行1カード名（日本語名・英語名どちらでも可、空行と # 始まりの行は無視）
- prices.json : 読み込んで当日分（JST日付）の価格ポイントを追記し、書き戻す（冪等）
- 取得できなかったカードは status に記録し、スクリプト全体は失敗させない
- あわせて、types（タイプの日本語カテゴリ配列）と colors（カラーアイデンティティー
  W/U/B/R/G の配列）が無いカードにだけ、Scryfall からタイプ・色情報を付与する。
  Scryfall の取得に失敗しても価格取得全体は失敗させない。

取得経路（晴れる屋の検索画面が使っているものと同じ Solr 系 API）:
    GET https://www.hareruyamtg.com/ja/products/search/unisearch_api
        ?kw=<カード名>&fq.price=1~*&rows=200&page=<n>
  返却 docs の各行が「商品×言語×状態」の出品で、language=1 が日本語版、
  card_condition=1 が NM。stock>0 のものから最安を選ぶ（同額なら API の並び順で先のもの）。
  カードの同一性は product_name 内の 《日本語名/English Name》 表記と card_name で厳密照合する。
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
BASE = "https://www.hareruyamtg.com"
API = BASE + "/ja/products/search/unisearch_api"
CARD_NAME_LIST = BASE + "/user_data/list/cardNameList.json"
DETAIL_URL = BASE + "/ja/products/detail/{pid}?lang=JP"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
SLEEP_SEC = 0.6       # リクエスト間隔（0.5秒以上空ける）
TIMEOUT = 30
ROWS = 200
MAX_PAGES = 10

SCRYFALL_API = "https://api.scryfall.com/cards/named"
SCRYFALL_SLEEP_SEC = 0.12   # Scryfall の推奨間隔（100ms以上）
# type_line の主要タイプ → 日本語カテゴリ（この並び順で types 配列を作る）
TYPE_MAP = [
    ("Creature", "クリーチャー"),
    ("Land", "土地"),
    ("Artifact", "アーティファクト"),
    ("Enchantment", "エンチャント"),
    ("Instant", "インスタント"),
    ("Sorcery", "ソーサリー"),
    ("Planeswalker", "プレインズウォーカー"),
    ("Battle", "バトル"),
]


def http_get_json(url):
    """JSON を GET する。失敗時は例外。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": BASE + "/ja/products/search",
    })
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_json_with_retry(url, tries=2):
    last = None
    for i in range(tries):
        try:
            return http_get_json(url)
        except Exception as e:  # noqa: BLE001
            last = e
            if i + 1 < tries:
                time.sleep(2.0)
    raise last


def search_docs(keyword):
    """キーワードで unisearch_api を叩き、全ページ分の docs を返す。"""
    docs = []
    page = 1
    while page <= MAX_PAGES:
        q = urllib.parse.urlencode({
            "kw": keyword,
            "fq.price": "1~*",
            "rows": ROWS,
            "page": page,
        })
        data = get_json_with_retry(API + "?" + q)
        resp = data.get("response") or {}
        batch = resp.get("docs") or []
        docs.extend(batch)
        num_found = resp.get("numFound") or 0
        if len(docs) >= num_found or not batch:
            break
        page += 1
        time.sleep(SLEEP_SEC)
    return docs


_SEGMENT_RE = re.compile(r"《([^》]+)》")


def jp_names_of(product_name):
    """product_name の 《日本語名/EN名》 から日本語名部分の集合を返す。"""
    names = set()
    for seg in _SEGMENT_RE.findall(product_name or ""):
        jp = seg.split("/")[0].strip()
        if jp:
            names.add(jp)
    return names


def en_names_of(doc):
    """doc から英語名の候補（card_name と 《》 内EN部分）を返す。"""
    names = set()
    cn = (doc.get("card_name") or "").strip()
    if cn:
        names.add(cn)
        if "//" in cn:  # 両面カードは前面名でも照合
            names.add(cn.split("//")[0].strip())
    for field in ("product_name", "product_name_en"):
        for seg in _SEGMENT_RE.findall(doc.get(field) or ""):
            parts = seg.split("/")
            if len(parts) >= 2:
                names.add(parts[-1].strip())
            elif field == "product_name_en" and parts[0].strip():
                names.add(parts[0].strip())
    return names


def is_japanese(text):
    return any(ord(ch) > 0x2E7F for ch in text)


def match_docs(docs, name):
    """docs の中から、そのカード名に厳密一致する doc だけを返す。"""
    target = name.strip()
    if is_japanese(target):
        return [d for d in docs if target in jp_names_of(d.get("product_name"))]
    low = target.lower()
    front = low.split("//")[0].strip()
    out = []
    for d in docs:
        cands = {c.lower() for c in en_names_of(d)}
        if low in cands or front in cands:
            out.append(d)
    return out


class NameTranslator:
    """cardNameList.json（EN, JP の交互配列）による日英名寄せ。遅延読み込み。"""

    def __init__(self):
        self._loaded = False
        self.jp_to_en = {}
        self.en_to_jp = {}

    def _load(self):
        if self._loaded:
            return
        self._loaded = True
        try:
            arr = get_json_with_retry(CARD_NAME_LIST)
            for i in range(0, len(arr) - 1, 2):
                en, jp = arr[i], arr[i + 1]
                if isinstance(en, str) and isinstance(jp, str):
                    self.jp_to_en[jp.strip()] = en.strip()
                    self.en_to_jp[en.strip().lower()] = jp.strip()
        except Exception as e:  # noqa: BLE001
            print(f"  [warn] cardNameList.json の取得に失敗: {e}")

    def translate(self, name):
        self._load()
        t = name.strip()
        if is_japanese(t):
            return self.jp_to_en.get(t)
        return self.en_to_jp.get(t.lower())


def http_get_scryfall(url):
    """Scryfall API を GET して JSON を返す。失敗時は例外。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": "mtg-price-watch/1.0",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def extract_types(type_lines):
    """type_line 群（両面カードは全ての面）から主要タイプの日本語カテゴリ配列を作る。"""
    parts = []
    for tl in type_lines:
        if tl:
            parts.append(tl.split("—")[0])  # サブタイプ側は見ない
    found = []
    for en, jp in TYPE_MAP:
        if any(en in p for p in parts):
            found.append(jp)
    return found or ["その他"]


def scryfall_lookup(name_en):
    """
    Scryfall で英語名を引き、(types, colors) を返す。引けなければ None。
    exact で見つからなければ fuzzy を試す。HTTP 404 以外の失敗はその場で諦める。
    """
    if not name_en:
        return None
    for mode in ("exact", "fuzzy"):
        q = urllib.parse.urlencode({mode: name_en})
        try:
            time.sleep(SCRYFALL_SLEEP_SEC)
            card = http_get_scryfall(SCRYFALL_API + "?" + q)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            return None
        except Exception:  # noqa: BLE001
            return None
        type_lines = []
        if card.get("type_line"):
            type_lines.append(card["type_line"])
        for face in card.get("card_faces") or []:
            if face.get("type_line"):
                type_lines.append(face["type_line"])
        types = extract_types(type_lines)
        colors = [c for c in (card.get("color_identity") or []) if c in "WUBRG"]
        return types, colors
    return None


def enrich_record(rec):
    """
    types/colors が無いレコードにだけ Scryfall からタイプ・色を付与する。
    引けなかった場合はフィールドを無いままにし（次回実行時に再試行）、
    例外は外へ投げない（価格取得全体を失敗させないため）。
    """
    if "types" in rec:
        return
    try:
        result = scryfall_lookup(rec.get("name_en"))
    except Exception:  # noqa: BLE001
        result = None
    if result is not None:
        rec["types"], rec["colors"] = result


def fetch_cheapest(name, translator):
    """
    1カード分の最安（日本語版・NM・在庫あり）を取得する。
    戻り値: (status, best_doc_or_None, matched_docs)
      status: 'priced' | 'no_stock' | 'not_found'
    HTTPエラーは例外として投げる。
    """
    docs = search_docs(name)
    matched = match_docs(docs, name)
    if not matched:
        alt = translator.translate(name)
        if alt and alt.strip().lower() != name.strip().lower():
            time.sleep(SLEEP_SEC)
            docs2 = search_docs(alt)
            matched = match_docs(docs2, name) or match_docs(docs2, alt)
            docs = docs2
    if not matched:
        return "not_found", None, []
    in_stock = [d for d in matched
                if str(d.get("language")) == "1"
                and str(d.get("card_condition")) == "1"
                and int(d.get("stock") or 0) > 0]
    if not in_stock:
        return "no_stock", None, matched
    # 最安。同額の場合は API の並び順（=サイト側の表示順）で先に来たものを採用
    best = in_stock[0]
    for d in in_stock[1:]:
        if int(d["price"]) < int(best["price"]):
            best = d
    return "priced", best, matched


def doc_jp_name(doc, fallback):
    for n in jp_names_of(doc.get("product_name")):
        return n
    return fallback


def update_record(rec, input_name, status, best, matched, today):
    """1カード分のレコードを当日の取得結果で更新する。"""
    rec["status"] = status
    rec["last_checked"] = today
    if best is not None:
        price = int(best["price"])
        pid = str(best["product"])
        history = rec.setdefault("history", [])
        cur = rec.get("current")
        if history and history[-1].get("date") == today:
            history[-1]["price"] = price  # 同日再実行は上書き（冪等）
        else:
            if cur and cur.get("date") != today and cur.get("price") is not None:
                rec["prev_price"] = cur["price"]
            history.append({"date": today, "price": price})
        if rec.get("first_price") is None:
            rec["first_price"] = price
        rec["current"] = {
            "price": price,
            "product_id": pid,
            "printing": best.get("product_name") or "",
            "stock": int(best.get("stock") or 0),
            "date": today,
            "product_url": DETAIL_URL.format(pid=pid),
        }
        # 名称・画像は実データで補完する
        rec["name_jp"] = doc_jp_name(best, rec.get("name_jp") or input_name)
        rec["name_en"] = (best.get("card_name") or rec.get("name_en") or input_name)
        if best.get("image_url"):
            rec["image_url"] = best["image_url"]
    elif matched:
        # 在庫なし等: 画像だけでも実データで補完（無ければ触らない）
        if not rec.get("image_url"):
            for d in matched:
                if d.get("image_url"):
                    rec["image_url"] = d["image_url"]
                    break
    return rec


def main(argv):
    here = os.path.dirname(os.path.abspath(__file__))
    decklist_path = argv[1] if len(argv) > 1 else os.path.join(here, "decklist.txt")
    prices_path = argv[2] if len(argv) > 2 else os.path.join(here, "prices.json")

    with open(decklist_path, encoding="utf-8") as f:
        names = []
        seen = set()
        for line in f:
            t = line.strip()
            if t and not t.startswith("#") and t not in seen:
                seen.add(t)
                names.append(t)
    if not names:
        print("decklist が空です", file=sys.stderr)
        return 1

    data = {"list_name": "", "updated_at": None, "cards": []}
    if os.path.exists(prices_path):
        with open(prices_path, encoding="utf-8") as f:
            data = json.load(f)
    cards = data.setdefault("cards", [])

    def norm(s):
        return (s or "").strip().lower()

    index = {}
    for rec in cards:
        for key in (rec.get("name_jp"), rec.get("name_en")):
            if key:
                index.setdefault(norm(key), rec)

    translator = NameTranslator()
    today = datetime.now(JST).strftime("%Y-%m-%d")
    counts = {"priced": 0, "no_stock": 0, "not_found": 0, "error": 0}

    for i, name in enumerate(names, 1):
        rec = index.get(norm(name))
        if rec is None:
            rec = {
                "name_jp": name if is_japanese(name) else None,
                "name_en": None if is_japanese(name) else name,
                "image_url": None,
                "status": None,
                "current": None,
                "prev_price": None,
                "first_price": None,
                "history": [],
            }
            cards.append(rec)
            index[norm(name)] = rec
        try:
            time.sleep(SLEEP_SEC)
            status, best, matched = fetch_cheapest(name, translator)
        except Exception as e:  # noqa: BLE001
            status, best, matched = "error", None, []
            print(f"[{i}/{len(names)}] {name}: ERROR {e}")
        update_record(rec, name, status, best, matched, today)
        enrich_record(rec)  # types/colors が無いカードだけ Scryfall で付与
        counts[status] = counts.get(status, 0) + 1
        if status == "priced":
            cur = rec["current"]
            print(f"[{i}/{len(names)}] {name}: ¥{cur['price']:,} "
                  f"(在庫 {cur['stock']}) {cur['printing'][:50]}")
        elif status != "error":
            print(f"[{i}/{len(names)}] {name}: {status}")

    data["updated_at"] = datetime.now(JST).isoformat(timespec="seconds")
    tmp_path = prices_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp_path, prices_path)

    print("----")
    print(f"対象 {len(names)} 種: 価格取得 {counts.get('priced', 0)} / "
          f"在庫なし {counts.get('no_stock', 0)} / "
          f"未解決 {counts.get('not_found', 0)} / "
          f"エラー {counts.get('error', 0)}")
    no_types = sum(1 for c in cards if "types" not in c)
    if no_types:
        print(f"タイプ・色情報を付与できなかったカード: {no_types} 件"
              "（次回実行時に再試行します）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
