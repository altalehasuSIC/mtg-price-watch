#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
晴れる屋から「全印刷のうち日本語版・NM・在庫ありの最安値」を取得し、
prices.json を更新するスクリプト（Python標準ライブラリのみ）。

使い方:
    python3 fetch_prices.py [リストファイル] [prices.json]

- リストファイル省略時: スクリプトと同じ場所にある list-*.txt を全て監視リストとして
  読み込む（無ければ decklist.txt を単一リストとして扱う）。
  引数で1ファイルを指定した場合は、そのファイルだけを単一リストとして扱う。
- リストファイル: 1行1カード名（日本語名・英語名どちらでも可、空行と # 始まりの行は無視）。
  先頭の # コメント行はリストの表示名として使う（例: `# コマンダー新録/定番系`）。
  ファイル名 list-<id>.txt の <id> がリストIDになる。
- 同一カードが複数リストにあっても価格取得は1回だけ行い、各カードの所属リストは
  prices.json の `lists` フィールド（リストIDの配列）に記録する。
  prices.json のトップレベルにも `lists`（id・表示名・件数）を持たせる。
- prices.json : 読み込んで当日分（JST日付）の価格ポイントを追記し、書き戻す（冪等）
- 取得できなかったカードは status に記録し、スクリプト全体は失敗させない
- あわせて、types（タイプの日本語カテゴリ配列）と colors（カラーアイデンティティー
  W/U/B/R/G の配列）が無いカードにだけ、Scryfall からタイプ・色情報を付与する。
  Scryfall の取得に失敗しても価格取得全体は失敗させない。
- Wisdom Guild（WG）の最安値も取得する: wonder.wisdom-guild.net の価格ページ
  （/price/<英語名>/）に出品フィルタ stock_gt=1（在庫1枚以上）を適用した
  価格テーブルから最安の出品を選び、wg {price, shop, set, lang, condition, date}
  と wg_history（日次価格）に記録する。WGにページが無い・在庫あり出品が無い
  カードは wg を null とする。通信エラーの場合は既存の wg を保持する。

取得経路（晴れる屋の検索画面が使っているものと同じ Solr 系 API）:
    GET https://www.hareruyamtg.com/ja/products/search/unisearch_api
        ?kw=<カード名>&fq.price=1~*&rows=200&page=<n>
  返却 docs の各行が「商品×言語×状態」の出品で、language=1 が日本語版、
  card_condition=1 が NM。stock>0 のものから最安を選ぶ（同額なら API の並び順で先のもの）。
  カードの同一性は product_name 内の 《日本語名/English Name》 表記と card_name で厳密照合する。
"""

import glob
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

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

WG_BASE = "https://wonder.wisdom-guild.net/price/"
WG_SLEEP_SEC = 0.6          # リクエスト間隔（0.5秒以上空ける）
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


def http_get_text(url):
    """HTML を GET する。失敗時は例外。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html, */*",
    })
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read().decode("utf-8", errors="replace")


def get_text_with_retry(url, tries=2):
    last = None
    for i in range(tries):
        try:
            return http_get_text(url)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            last = e
            if i + 1 < tries:
                time.sleep(2.0)
        except Exception as e:  # noqa: BLE001
            last = e
            if i + 1 < tries:
                time.sleep(2.0)
    raise last


class _WGRowParser(HTMLParser):
    """価格テーブル（table-main）の行をセルテキストのリストとして集める。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self._row = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            text = re.sub(r"\s+", " ", "".join(self._cell)).strip()
            self._row.append(text)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def parse_wg_rows(html):
    """
    WG価格ページの HTML から出品行を抽出する。
    列の対応（実測で確定）: [0]ショップ [1]価格 [2]セット [3]言語 [4]在庫
    [5]状態サブ（通常は空） [6]状態 [7]売り場 [8]最終更新 [9]最終チェック
    在庫は「なし」（在庫なし）または「N 枚」（在庫数）。
    """
    idx = html.find('name="ptable"')
    if idx < 0:
        return []
    sub = html[idx:]
    tstart = sub.find('<table class="table-main"')
    if tstart < 0:
        return []
    tend = sub.find("</table>", tstart)
    if tend < 0:
        return []
    parser = _WGRowParser()
    parser.feed(sub[tstart:tend])
    out = []
    for cells in parser.rows:
        if len(cells) < 7:
            continue
        m = re.search(r"[\d,]+", cells[1])
        if not m:
            continue  # ヘッダー行など価格が無い行は読み飛ばす
        price = int(m.group(0).replace(",", ""))
        stock_text = cells[4]
        in_stock = stock_text != "なし" and "枚" in stock_text
        out.append({
            "shop": cells[0],
            "price": price,
            "set": cells[2],
            "lang": cells[3],
            "in_stock": in_stock,
            "condition": cells[6] or (cells[5] if len(cells) > 5 else ""),
        })
    return out


def fetch_wg_cheapest(name_en):
    """
    Wisdom Guild で「在庫がある出品の中で最安」の出品を返す。
    価格ページに stock_gt=1（在庫1枚以上）フィルタを適用して取得する
    （結果は価格昇順ソート。念のためページ内の全行から最小を取る）。
    ページが無い・在庫あり出品が無い場合は None。通信エラーは例外。
    """
    if not name_en:
        return None
    url = WG_BASE + urllib.parse.quote_plus(name_en.strip()) + "/?stock_gt=1"
    try:
        html = get_text_with_retry(url)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    best = None
    for row in parse_wg_rows(html):
        if not row["in_stock"]:
            continue
        if best is None or row["price"] < best["price"]:
            best = row
    return best


def update_wg(rec, today):
    """
    WG最安を取得して rec['wg'] と rec['wg_history'] を更新する。
    戻り値: 'ok'（取得できた）| 'none'（ページなし/在庫あり出品なし）| 'error'
    通信エラー時は既存の wg / wg_history を保持する（上書きしない）。
    """
    try:
        time.sleep(WG_SLEEP_SEC)
        best = fetch_wg_cheapest(rec.get("name_en"))
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] WG取得に失敗 ({rec.get('name_en')}): {e}")
        return "error"
    if best is None:
        rec["wg"] = None
        return "none"
    rec["wg"] = {
        "price": best["price"],
        "shop": best["shop"],
        "set": best["set"],
        "lang": best["lang"],
        "condition": best["condition"],
        "date": today,
    }
    hist = rec.setdefault("wg_history", [])
    if hist and hist[-1].get("date") == today:
        hist[-1]["price"] = best["price"]  # 同日再実行は上書き（冪等）
    else:
        hist.append({"date": today, "price": best["price"]})
    return "ok"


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


def parse_list_file(path, list_id):
    """
    リストファイルを読み、(表示名, [カード名...]) を返す。
    先頭の # コメント行を表示名とし、それ以外の # 行と空行は無視する。
    同一リスト内の重複は1件にまとめる。
    """
    display = None
    names = []
    seen = set()
    with open(path, encoding="utf-8") as f:
        for line in f:
            t = line.strip()
            if not t:
                continue
            if t.startswith("#"):
                if display is None:
                    display = t.lstrip("#").strip() or None
                continue
            if t not in seen:
                seen.add(t)
                names.append(t)
    return display or list_id, names


def list_id_of(path):
    """ファイル名 list-<id>.txt からリストIDを取り出す。それ以外は 'decklist'。"""
    base = os.path.basename(path)
    if base.startswith("list-") and base.endswith(".txt"):
        return base[len("list-"):-len(".txt")]
    return "decklist"


def discover_lists(here):
    """
    here にある list-*.txt を全て監視リストとして読み込む。
    無ければ decklist.txt を単一リスト（id='decklist'）として扱う（後方互換）。
    戻り値: [{"id":..., "name":..., "names":[...]}]
    """
    lists = []
    for path in sorted(glob.glob(os.path.join(here, "list-*.txt"))):
        lid = list_id_of(path)
        name, names = parse_list_file(path, lid)
        lists.append({"id": lid, "name": name, "names": names})
    if not lists:
        fallback = os.path.join(here, "decklist.txt")
        if os.path.exists(fallback):
            name, names = parse_list_file(fallback, "decklist")
            lists.append({"id": "decklist", "name": name, "names": names})
    return lists


def _norm_name(s):
    return (s or "").strip().lower()


def _merge_history(dst, src):
    """history / wg_history を日付キーでマージする（同日は dst を優先）。"""
    by_date = {}
    for h in src or []:
        if h.get("date"):
            by_date[h["date"]] = h
    for h in dst or []:
        if h.get("date"):
            by_date[h["date"]] = h
    return [by_date[d] for d in sorted(by_date)]


def merge_records(dst, src):
    """
    同一カードの重複レコード src を dst に統合する。
    現在価格・ステータス等は last_checked が新しい方を採用し、
    history / wg_history は日付でマージして失わない。
    """
    if (src.get("last_checked") or "") > (dst.get("last_checked") or ""):
        dst, src = src, dst
    dst["history"] = _merge_history(dst.get("history"), src.get("history"))
    dst["wg_history"] = _merge_history(dst.get("wg_history"),
                                       src.get("wg_history"))
    if not dst.get("wg") and src.get("wg"):
        dst["wg"] = src["wg"]
    if not dst.get("image_url") and src.get("image_url"):
        dst["image_url"] = src["image_url"]
    for key in ("types", "colors"):
        if key not in dst and key in src:
            dst[key] = src[key]
    if not dst.get("list_name") and src.get("list_name"):
        dst["list_name"] = src["list_name"]
    lists = list(dst.get("lists") or [])
    for lid in src.get("lists") or []:
        if lid not in lists:
            lists.append(lid)
    if lists:
        dst["lists"] = lists
    hist = dst["history"]
    if hist:
        dst["first_price"] = hist[0]["price"]
        if len(hist) >= 2:
            dst["prev_price"] = hist[-2]["price"]
    return dst


def dedupe_cards(cards):
    """
    同一カード（name_en、無ければ name_jp が一致）の重複エントリを統合する。
    UBリスキン版が最安になると name_jp がリスキン名に上書きされ、
    リスト名と照合できずに別エントリが増える問題への対策。
    戻り値: (統合後のリスト, 統合した件数)
    """
    result = []
    by_key = {}
    merged = 0
    for rec in cards:
        key = _norm_name(rec.get("name_en")) or _norm_name(rec.get("name_jp"))
        if key and key in by_key:
            kept = merge_records(by_key[key], rec)
            if kept is not by_key[key]:
                result[result.index(by_key[key])] = kept
                by_key[key] = kept
            merged += 1
        else:
            if key:
                by_key[key] = rec
            result.append(rec)
    return result, merged


def assign_lists(data, lists_def):
    """
    prices.json の各カードに所属リストIDの配列 `lists` を付け、
    トップレベルに `lists`（id・表示名・件数）を記録する。
    価格などの既存フィールドには一切触れない。
    """
    def norm(s):
        return (s or "").strip().lower()

    membership = {}
    for ld in lists_def:
        for n in ld["names"]:
            membership.setdefault(norm(n), set()).add(ld["id"])
    order = [ld["id"] for ld in lists_def]
    for rec in data.get("cards", []):
        ids = set()
        for key in (rec.get("list_name"), rec.get("name_jp"),
                    rec.get("name_en")):
            if key and norm(key) in membership:
                ids |= membership[norm(key)]
        rec["lists"] = [lid for lid in order if lid in ids]
    data["lists"] = [
        {"id": ld["id"], "name": ld["name"], "count": len(ld["names"])}
        for ld in lists_def
    ]
    if lists_def:
        data["list_name"] = lists_def[0]["name"]


def main(argv):
    here = os.path.dirname(os.path.abspath(__file__))
    prices_path = argv[2] if len(argv) > 2 else os.path.join(here, "prices.json")

    if len(argv) > 1:
        # 引数で1ファイル指定された場合は、そのファイルだけを単一リストとして扱う
        lid = list_id_of(argv[1])
        disp, fnames = parse_list_file(argv[1], lid)
        lists_def = [{"id": lid, "name": disp, "names": fnames}]
    else:
        lists_def = discover_lists(here)

    names = []
    seen = set()
    for ld in lists_def:
        for n in ld["names"]:
            if n not in seen:
                seen.add(n)
                names.append(n)
    if not names:
        print("監視リストが空です", file=sys.stderr)
        return 1
    for ld in lists_def:
        print(f"リスト「{ld['name']}」(id={ld['id']}): {len(ld['names'])} 種")
    if len(lists_def) > 1:
        print(f"全リスト合計（重複を除く）: {len(names)} 種")

    data = {"list_name": "", "updated_at": None, "cards": []}
    if os.path.exists(prices_path):
        with open(prices_path, encoding="utf-8") as f:
            data = json.load(f)
    cards = data.setdefault("cards", [])
    # 既存データに重複エントリがあれば先に統合する（再発防止）
    cards, merged = dedupe_cards(cards)
    data["cards"] = cards
    if merged:
        print(f"重複エントリを {merged} 件統合しました")

    def norm(s):
        return (s or "").strip().lower()

    index = {}
    for rec in cards:
        for key in (rec.get("list_name"), rec.get("name_jp"),
                    rec.get("name_en")):
            if key:
                index.setdefault(norm(key), rec)

    translator = NameTranslator()
    today = datetime.now(JST).strftime("%Y-%m-%d")
    counts = {"priced": 0, "no_stock": 0, "not_found": 0, "error": 0}
    wg_counts = {"ok": 0, "none": 0, "error": 0}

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
        # リスト側の表記を保持する。最安版がUBリスキンだと name_jp が
        # リスキン名に上書きされ、次回リスト名と照合できなくなるため。
        rec["list_name"] = name
        try:
            time.sleep(SLEEP_SEC)
            status, best, matched = fetch_cheapest(name, translator)
        except Exception as e:  # noqa: BLE001
            status, best, matched = "error", None, []
            print(f"[{i}/{len(names)}] {name}: ERROR {e}")
        update_record(rec, name, status, best, matched, today)
        # 取得結果の英語名が既存の別エントリと一致したら統合し、
        # 同一カードのエントリを増やさない
        en_key = norm(rec.get("name_en"))
        other = index.get(en_key) if en_key else None
        if other is not None and other is not rec:
            kept = merge_records(other, rec)
            # 統合で残らなかった方をリストから除く
            cards.remove(other if kept is rec else rec)
            rec = kept
            print(f"  [dedupe] {name}: 既存エントリに統合しました")
        for key in (rec.get("list_name"), rec.get("name_jp"),
                    rec.get("name_en")):
            if key:
                index[norm(key)] = rec
        enrich_record(rec)  # types/colors が無いカードだけ Scryfall で付与
        wg_status = update_wg(rec, today)  # WG最安も取得（エラー時は既存保持）
        wg_counts[wg_status] = wg_counts.get(wg_status, 0) + 1
        counts[status] = counts.get(status, 0) + 1
        if status == "priced":
            cur = rec["current"]
            print(f"[{i}/{len(names)}] {name}: ¥{cur['price']:,} "
                  f"(在庫 {cur['stock']}) {cur['printing'][:50]}")
        elif status != "error":
            print(f"[{i}/{len(names)}] {name}: {status}")

    assign_lists(data, lists_def)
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
    print(f"WG最安: 取得 {wg_counts.get('ok', 0)} / "
          f"なし {wg_counts.get('none', 0)} / "
          f"エラー（既存保持） {wg_counts.get('error', 0)}")
    no_types = sum(1 for c in cards if "types" not in c)
    if no_types:
        print(f"タイプ・色情報を付与できなかったカード: {no_types} 件"
              "（次回実行時に再試行します）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
