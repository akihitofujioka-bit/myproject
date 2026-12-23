"""「紙面を見る」でダブルクリックした所から、直す項目を決める（画面から切り離してテストできるように）。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, List, Optional

import ingest
import items
import layout

# 紙面の上の窓で直せる区分（当初予算・決算は入力手順へ移る。審議・賛否表は別の窓）
EDITABLE = (layout.GYOSEI, layout.IINKAI, layout.IPPAN, layout.TOKUSHU, layout.COVER, layout.LAST)

# 表紙・最終ページの窓の欄（キー, 見出し, 複数行か）
FORM_FIELDS = {
    layout.COVER: [("photo_caption", "写真の説明", False), ("feature_titles", "特集の題名", True)],
    layout.LAST: [("editorial", "編集後記", True), ("free", "自由欄", True), ("next_meeting", "次回定例会", True)],
}
FORM_KEYS = {layout.COVER: "cover", layout.LAST: "last"}

_SPACE = re.compile(r"[\s　｜]+")


def _plain(text: str) -> str:
    return _SPACE.sub("", str(text or ""))


def caption_from_filename(name: str) -> str:
    """写真のファイル名から、写真の説明にする字を作る（拡張子と、前後の番号・記号を外す）。

    例「01_見本地区の防災訓練.jpg」→「見本地区の防災訓練」。
    """
    original = Path(str(name or "")).stem
    stem = original
    stem = re.sub(r"^[0-9０-９]+[\s_\-－・.．]+", "", stem)          # 前の並び番号
    stem = re.sub(r"[\s_\-－]*[(（]?[0-9０-９]+[)）]?$", "", stem) or stem   # 後ろの「_2」「(1)」
    stem = stem.replace("_", "　").strip()
    # 「IMG_0027」のように日本語の無い名前は、番号を外すと意味が無くなるので元のまま
    if not re.search(r"[^\x00-\x7f]", stem):
        return original
    return stem


def section_parts_until(work, page_no: int, part_index: Optional[int]) -> List[ingest.Part]:
    """同じ区分の先頭ページから、押したページの押した部品まで（その部品を含む）の部品を順に返す。

    part_index が None なら、押したページの部品はすべて含める。
    """
    section = work.pages[page_no - 1]["section"]
    result: List[ingest.Part] = []
    for page in work.pages[:page_no]:
        if page["section"] != section:
            continue
        placements = sorted(work.compose(page["no"]).placements, key=lambda p: p.index)
        seen = set()
        for placement in placements:
            if placement.index in seen:
                continue
            seen.add(placement.index)
            if page["no"] == page_no and part_index is not None and placement.index > part_index:
                break
            result.append(placement.part)
    return result


def section_items(section: str, data: dict) -> List[dict]:
    """区分の項目の一覧（行政報告の報告事項・委員会・特集）。"""
    if section == layout.GYOSEI:
        return list((data.get("gyosei") or {}).get("reports", []) or [])
    if section == layout.IINKAI:
        return [report for report in data.get("committees", []) or []
                if any(str(report.get(key, "")).strip() for key in ("committee", "heading", "chair"))
                or items.committee_reports(report)]
    if section == layout.TOKUSHU:
        return list(items.features(data))
    return []


def item_label(section: str, value: dict) -> str:
    """一覧から選ぶときに出す名前。"""
    if section == layout.GYOSEI:
        return str(value.get("heading", "")).strip() or str(value.get("body", "")).strip()[:20] or "（見出しなし）"
    if section == layout.IINKAI:
        return "　".join(v for v in (str(value.get("committee", "")).strip(),
                                       str(value.get("heading", "")).strip()) if v) or "（委員会名なし）"
    return str(value.get("title", "")).strip() or "（題なし）"


def _names(section: str, value: dict) -> List[str]:
    if section == layout.GYOSEI:
        return [_plain(value.get("heading"))]
    if section == layout.IINKAI:
        return [_plain(value.get("committee")), _plain(value.get("heading"))]
    return [_plain(value.get("title"))]


def find_item(section: str, parts: Iterable[ingest.Part], data: dict) -> Optional[int]:
    """押した所が何件目の項目か（0 から）。押した所からさかのぼって一番近い見出しで決める。見つからなければ None。"""
    values = section_items(section, data)
    if not values:
        return None
    parts = list(parts)
    for back in range(len(parts) - 1, -1, -1):
        part = parts[back]
        if part.kind not in ("大見出し", "中見出し"):
            continue
        text = _plain(part.text)
        matches = [number for number, value in enumerate(values) if text and text in _names(section, value)]
        if not matches:
            continue   # 本文の中の小見出しなど。さらに前へ
        if len(matches) == 1:
            return matches[0]
        # 同じ見出しの項目が複数あるときは、その見出しが何回目に出たかで決める
        count = sum(1 for earlier in parts[:back + 1]
                    if earlier.kind in ("大見出し", "中見出し") and _plain(earlier.text) == text)
        return matches[min(count, len(matches)) - 1]
    return None


def ippan_index(pages: List[dict], page_no: int) -> Optional[int]:
    """一般質問のページが、一般質問の何枚目か（0 から）。一般質問のページでなければ None。"""
    if not 1 <= page_no <= len(pages) or pages[page_no - 1]["section"] != layout.IPPAN:
        return None
    return sum(1 for page in pages[:page_no - 1] if page["section"] == layout.IPPAN)


def focus_line(text: str, clicked: str) -> Optional[int]:
    """入力欄の文の中で、押した部品の字が始まる行（1 から）。見つからなければ None。"""
    target = _plain(clicked)[:12]
    if not target:
        return None
    for number, line in enumerate(str(text or "").splitlines(), 1):
        plain = _plain(line)
        if plain and (target in plain or plain in target and len(plain) >= 4):
            return number
    return None


# ---------------------------------------------------------------- 紙面の上で 1 段落を直す

# 1 行だけの欄（改行を入れない）
SINGLE_LINE_KEYS = {"heading", "heading_answer", "title", "committee", "chair", "reporter", "member",
                    "answerer", "photo_caption", "hearing_title", "invitation"}
# 字を探さない欄（写真のファイル名・数など）
SKIP_KEYS = {"photo", "file", "free_images", "counts", "counts_manual", "kind", "result", "votes",
             "completed", "tables"}


class Spot:
    """項目の中で、紙面で押した段落にあたる所（container[key] の文字の line 行目）。"""

    def __init__(self, container, key, line: int, text: str, score: int):
        self.container, self.key, self.line, self.text, self.score = container, key, line, text, score

    @property
    def single_line(self) -> bool:
        return self.key in SINGLE_LINE_KEYS


def edit_roots(section: str, data: dict, pages: List[dict], page_no: int) -> list:
    """紙面で押したページの区分で、字を探す項目の範囲。"""
    if section == layout.IPPAN:
        number = ippan_index(pages, page_no)
        people = data.get("questions", []) or []
        return [people[number]] if number is not None and number < len(people) else []
    if section in FORM_KEYS:
        return [data.setdefault(FORM_KEYS[section], {})]
    return section_items(section, data)


def _walk(node, found: list) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in SKIP_KEYS:
                continue
            if isinstance(value, str):
                found.append((node, key, value))
            else:
                _walk(value, found)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            if isinstance(value, str):
                found.append((node, index, value))
            else:
                _walk(value, found)


def find_spot(roots: list, clicked: str) -> Optional[Spot]:
    """押した段落の字（clicked）が、項目のどの欄の何行目かを探す。見つからなければ None。

    紙面の字には「問　」「答　役職」「▲…委員長」などが付くので、欄の行が押した字に含まれる場合も合うとする。
    前のページから続く段落は、押した字が欄の行に含まれる場合も合うとする。
    """
    target = _plain(clicked)
    if not target:
        return None
    strings: list = []
    for root in roots:
        _walk(root, strings)
    best: Optional[Spot] = None
    for container, key, value in strings:
        for number, line in enumerate(str(value).splitlines()):
            plain = _plain(line)
            if not plain:
                continue
            if plain == target:
                score = 3
            elif plain in target and len(plain) >= 2 and len(plain) * 2 >= len(target):
                score = 2
            elif target in plain and len(target) >= 4:
                score = 1
            else:
                continue
            if best is None or (score, len(plain)) > (best.score, len(_plain(best.text))):
                best = Spot(container, key, number, line, score)
    return best


def replace_line(spot: Spot, new_text: str) -> None:
    """見つけた行を、直した字に置きかえる。1 行だけの欄では改行を外す。空にするとその行を消す。"""
    value = str(spot.container[spot.key])
    lines = value.splitlines() or [""]
    text = str(new_text).rstrip("\n")
    if spot.single_line:
        text = text.replace("\r", "").replace("\n", "")
    replaced = text.splitlines() if text else []
    lines[spot.line:spot.line + 1] = replaced
    spot.container[spot.key] = "\n".join(lines)
