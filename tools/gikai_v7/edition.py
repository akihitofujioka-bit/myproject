"""1 号ぶんの原稿・紙面・操作履歴を管理する。

画面に依存する判断をここへまとめ、tkinter を使わずにテストできるようにする。
"""

from __future__ import annotations

import copy
import common_sheet
import json
import re
import shutil
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Dict, List, Optional

import compose as C
import docx_out as dx
import ingest as I
import items as item_templates
import layout
import photo_list
import sources
import templates
import votes_xlsx
import writer
from settings import Settings
from grid import Geometry, Rect, to_box


FLOW_SECTIONS = frozenset((layout.GYOSEI,
                           layout.IINKAI, layout.TOKUSHU))


def _rect_data(rect: Rect) -> dict:
    return {"dan": rect.dan, "line": rect.line,
            "dan_span": rect.dan_span, "line_span": rect.line_span}


def _rect(value) -> Optional[Rect]:
    if value is None or isinstance(value, Rect):
        return value
    return Rect(value["dan"], value["line"], value.get("dan_span", 1),
                value.get("line_span", 1))


def next_hint(current: Optional["Edition"]) -> str:
    """号の状態から、利用者が次にすることを短い一文で返す。"""
    if current is None:
        return "「新しい号」を押して、号数と月を入れてください。"
    unfilled = next((page for page in current.pages if page["state"] == "未入力"), None)
    if unfilled:
        if "form" in unfilled:
            return "左の一覧で ○ のページを選び、右の「ページ」タブの「入力欄を開く」を押してください。"
        return "左の一覧で ○ のページを選び、右の「ページ」タブの「原稿を入れる」か「書いて直す」を押してください。"
    if any(page["state"] == "あふれ" for page in current.pages):
        return ("赤いページを選び、写真を小さくする・種類を直す、または"
                "「ページ」タブで次のページへ送ってください。")
    return "必要な写真は右の「写真」タブから置き、「確かめる」のあと「Word に書き出す」を押してください。"


def vote_counts(votes) -> list:
    """定例会の議案の区分ごとの件数を、出てきた順に数える（臨時会の議案は数えない）。"""
    counts: Dict[str, int] = {}
    for vote in votes:
        if vote.get("meeting"):
            continue
        counts[vote.get("kind", "")] = (counts.get(vote.get("kind", ""), 0)
                                        + votes_xlsx.bill_count(vote.get("title", "")))
    return [{"kind": kind, "count": count} for kind, count in counts.items()]


class Edition:
    """号フォルダと、そこに保存する紙面の状態。"""

    def __init__(self, folder: Path, issue: layout.Issue, data: dict) -> None:
        self.folder = Path(folder).resolve()
        self.issue = issue
        self.plan = layout.make_plan(issue)
        self.pages = data.get("pages", [])
        self.history = data.get("history", [])
        self.history_index = data.get("history_index", len(self.history))
        self.geometry = Geometry()
        self.settings = Settings.load()
        self._ingest_cache = {}
        for page in self.pages:
            page.setdefault("placed_photos", [])
            page.setdefault("flow_to_next", False)

    @classmethod
    def create(cls, folder: Path, issue: layout.Issue) -> "Edition":
        """空の号フォルダを作り、ページ割りを保存する。"""
        folder = Path(folder).resolve()
        folder.mkdir(parents=True, exist_ok=True)
        for name in ("原稿", "写真", "事務局原稿", "受け取った原稿", "賛否", "出力"):
            (folder / name).mkdir(exist_ok=True)
        plan = layout.make_plan(issue)
        data = {"pages": [cls._new_page(p) for p in plan.pages],
                "history": [], "history_index": 0}
        edition = cls(folder, issue, data)
        edition.save()
        return edition

    @classmethod
    def open(cls, folder: Path) -> "Edition":
        """保存済みの号フォルダを開く。"""
        folder = Path(folder).resolve()
        issue = layout.Issue.load(folder)
        data = json.loads((folder / "紙面.json").read_text(encoding="utf-8"))
        return cls(folder, issue, data)

    @staticmethod
    def _new_page(slot: layout.PageSlot) -> dict:
        page = {"no": slot.no, "section": slot.section, "index": slot.index,
                "label": slot.label, "source": None, "overrides": {},
                "placed_photos": [], "flow_to_next": False, "state": "未入力"}
        if slot.section in templates.FORM_SECTIONS:
            page["form"] = templates.default_form(slot.section)
        return page

    def save(self) -> None:
        """号情報と紙面を JSON に保存する。履歴も紙面.json に含める。"""
        self.issue.save(self.folder)
        data = {"version": 1, "pages": self.pages, "history": self.history,
                "history_index": self.history_index}
        (self.folder / "紙面.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def item_data(self) -> dict:
        """V7 の項目入力を読む。未保存なら現在の号に合う空欄を返す。"""
        return item_templates.load(self.folder, self.issue)

    def save_items(self, data: dict, apply: bool = True) -> Path:
        """V7 の項目を世代保存し、必要ならページ割りと紙面へ反映する。"""
        target = item_templates.save(self.folder, data)
        if apply:
            self.apply_items(data)
        return target

    def apply_items(self, data: dict) -> None:
        """項目入力からページ割り・印付き原稿・既存フォームをまとめて作る。"""
        new_issue = item_templates.issue_from_data(data, self.issue)
        new_issue.feature_title = "\n".join(   # 表紙の特集の題名（1行に1件）
            str(value.get("title", "")) for value in item_templates.features(data) if value.get("title"))
        new_plan = layout.make_plan(new_issue)
        if new_plan.errors:
            raise ValueError("\n".join(new_plan.errors))

        before = self._state()
        old = {(page["section"], page["index"]): page for page in self.pages}
        kept_moves = {}   # 紙面を見るで動かした写真（顔写真枠）・大見出しの位置。原稿を入れ直したあとで当て直す
        pages = []
        for slot in new_plan.pages:
            page = self._new_page(slot)
            previous = old.get((slot.section, slot.index))
            if previous:
                # 写真はページ位置が同じなら残す。V7 の原稿・フォームは後で入れ直す。
                page["placed_photos"] = copy.deepcopy(previous.get("placed_photos", []))
                kept_moves[slot.no] = copy.deepcopy(previous.get("overrides", {}))
            pages.append(page)
        self.issue, self.plan, self.pages = new_issue, new_plan, pages
        self._ingest_cache.clear()

        # 名簿を基準に賛否欄を揃える。項目.json 側も次回表示用に更新する。
        data["votes"] = item_templates.build_votes(
            data.get("votes", []), self.settings.vote_members, self.settings.chair)
        cover = copy.deepcopy(data.get("cover", {}))
        if cover.get("photo") and not Path(str(cover["photo"])).is_absolute():
            # 「表紙」の手順で選んだ写真は、号の「写真」フォルダの保存名で持つ
            cover["photo"] = str(self.folder / "写真" / Path(str(cover["photo"])).name)
        forms = {
            layout.COVER: cover,
            layout.SHINGI: item_templates.shingi_form(data, self.issue),
            layout.LAST: self._last_form(data),
            layout.KESSAN: item_templates.kessan_form(data, self.issue, self.folder / "写真"),
            layout.YOSAN: item_templates.yosan_form(data, self.issue),
        }
        for page in self.pages:
            if page["section"] in forms:
                values = templates.default_form(page["section"])
                values.update(forms[page["section"]])
                page["form"] = values
                if page["section"] == layout.COVER and values.get("photo_caption"):
                    # 表紙の手順で入れた写真の説明を正とし、置いた写真の説明もそろえる。
                    for photo in page.get("placed_photos", []):
                        if not photo.get("removed"):
                            photo["caption"] = str(values["photo_caption"])
                self._sync_placed_from_form(page)

        marked = item_templates.marked_pages(data, self.issue)
        import uuid
        batch = uuid.uuid4().hex[:12]
        for section, texts in marked.items():
            section_pages = [page for page in self.pages if page["section"] == section]
            if not section_pages:
                continue
            safe = re.sub(r"[\\/:*?\"<>|]", "_", section)
            for index, page in enumerate(section_pages):
                text = texts[index] if section == layout.IPPAN and index < len(texts) else (
                    texts[0] if index == 0 and texts else "")
                if text:
                    name = f"V7_{batch}_{safe}_{index + 1:02d}.txt"
                    target = self.folder / "事務局原稿" / name
                    target.write_text(text, encoding="utf-8")
                    page["source"] = str(Path("事務局原稿") / name)
                    page["writer_text"] = text
                page["flow_to_next"] = (section in FLOW_SECTIONS
                                          and index < len(section_pages) - 1)

        # 動かした位置は、入れ直した原稿の同じ番号の部品が同じ種類（写真・大見出し）のときだけ当て直す
        for page in self.pages:
            moves = kept_moves.get(page["no"]) or {}
            if not moves or "form" in page:
                continue
            try:
                parts = self.parts(page["no"])
            except Exception:
                continue
            for key, change in moves.items():
                index = int(key)
                if (0 <= index < len(parts) and parts[index].kind in ("写真", "大見出し")
                        and isinstance(change, dict)
                        and (change.get("rect") or change.get("size") or change.get("removed"))):
                    page["overrides"][str(index)] = {k: change[k] for k in ("rect", "size", "removed") if k in change}

        for page in self.pages:
            self._update_page_state(page["no"])
        self._record("項目テンプレートを紙面へ反映する", before)

    def _last_form(self, data: dict) -> dict:
        """最終ページの入力。自由欄の画像は、号の「写真」フォルダの中の場所にする。"""
        form = copy.deepcopy(data.get("last", {}))
        form["free_images"] = [str(self.folder / "写真" / Path(name).name)
                               for name in form.get("free_images", []) or [] if name]
        return form

    def save_settings(self, members: List[str], chair: str,
                      committee: Optional[str] = None) -> Path:
        """画面から名簿を保存する唯一の入口。"""
        self.settings = Settings(list(members), str(chair),
                                 committee or self.settings.committee)
        return self.settings.save()

    def make_votes_template(self, path: Path) -> Path:
        """現在の名簿で、賛否 Excel のひな形を新規作成する。"""
        return votes_xlsx.make_template(path, self.settings.vote_members, self.settings.chair)

    def import_votes(self, path: Path, data: Optional[dict] = None) -> tuple:
        """賛否 Excel を読み、元を残して号フォルダへ複製し、項目へ記録する。"""
        source = Path(path)
        votes, counts, warnings = votes_xlsx.read_votes(
            source, self.settings.vote_members, self.settings.chair)
        copied, imported_at = votes_xlsx.archive_import(source, self.folder)
        values = data if data is not None else self.item_data()
        # 画面で手直しした区分・件名・議決結果は、エクセルの元の件名ごとに覚えておき、取り込み直しても当て直す
        edits = values.get("vote_edits", {}) or {}
        for vote in votes:
            vote["source_title"] = vote["title"]
            vote.update(edits.get(vote["title"], {}))
        if edits:
            counts = vote_counts(votes)
        values["votes"] = votes
        shingi = values.setdefault("shingi", {})
        if not shingi.get("counts_manual"):   # 画面で手直しした件数は取り込み直しても残す
            shingi["counts"] = counts
        values["votes_warnings"] = warnings
        values["votes_import"] = {
            "source_name": source.name, "copy_name": copied.name,
            "imported_at": imported_at,
        }
        self.save_items(values)
        return votes, counts, warnings, copied

    def edit_vote(self, data: dict, index: int, kind: str, title: str, result: str) -> None:
        """確認の表で、1 件の区分・件名・議決結果を手直しする（○・● はエクセルのまま）。"""
        vote = data["votes"][index]
        key = vote.get("source_title") or vote["title"]   # 書き換える前の、エクセルの元の件名
        vote["source_title"] = key
        change = {"kind": kind.strip(), "title": title.strip("\n"), "result": result.strip()}
        vote.update(change)
        data.setdefault("vote_edits", {})[key] = change
        shingi = data.setdefault("shingi", {})
        if not shingi.get("counts_manual"):
            shingi["counts"] = vote_counts(data["votes"])
        self.save_items(data)

    def import_word_source(self, path: Path, member: str = "") -> dict:
        """Word 原稿を分割し、元ファイルを受け取った原稿へ複製する。"""
        source = Path(path)
        parsed = sources.read_word(source)
        parsed["copy_path"] = sources.archive_file(source, self.folder, member)
        return parsed

    def import_word_articles(self, path: Path, label: str) -> dict:
        """記事の Word を見出しと本文に分け、元ファイルと中の写真を号フォルダへ写す。"""
        source = Path(path)
        parsed = sources.read_word_articles(source)
        parsed["copy_path"] = sources.archive_file(source, self.folder, label)
        folder = self.folder / "写真"
        folder.mkdir(exist_ok=True)
        saved = []
        for number, (name, data, caption) in enumerate(parsed.pop("photos"), 1):
            suffix = Path(name).suffix.lower() or ".jpg"
            target = folder / f"{sources._safe_name(label)}_Word_{number}{suffix}"
            count = 2
            while target.exists():
                target = folder / f"{sources._safe_name(label)}_Word_{number}_{count}{suffix}"
                count += 1
            with target.open("xb") as output:
                output.write(data)
            saved.append({"file": target.name, "caption": caption})
        parsed["photos"] = saved
        return parsed

    def save_email_source(self, original: str, member: str) -> Path:
        return sources.save_email_original(original, self.folder, member)

    def write_question_confirmation(self, people, member: str = "全員") -> Path:
        """一般質問の確認用 Word を、過去分を残して新規作成する。"""
        import datetime
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        safe = re.sub(r'[\\/:*?"<>|]', "_", member or "全員")
        folder = self.folder / "出力" / f"確認用_{stamp}"
        number = 2
        candidate = folder
        while candidate.exists():
            candidate = folder.with_name(f"{folder.name}_{number}")
            number += 1
        folder = candidate
        folder.mkdir(parents=True, exist_ok=False)
        return sources.write_confirmation(folder / f"確認用_{safe}.docx", people)

    def _state(self) -> dict:
        return {"issue": asdict(self.issue), "pages": copy.deepcopy(self.pages)}

    def _restore_state(self, state: dict) -> None:
        self.issue = layout.Issue(**state["issue"])
        self.plan = layout.make_plan(self.issue)
        self.pages = copy.deepcopy(state["pages"])
        self._ingest_cache.clear()
        for page in self.pages:
            if page.get("writer_text") is not None and page.get("source"):
                path = self._source_path(page["source"])
                path.parent.mkdir(exist_ok=True)
                path.write_text(page["writer_text"], encoding="utf-8")

    def _record(self, action: str, before: dict) -> None:
        self.history = self.history[:self.history_index]
        self.history.append({"action": action, "before": before,
                             "after": self._state()})
        self.history_index = len(self.history)
        self.save()

    def _page(self, page_no: int) -> dict:
        if not 1 <= page_no <= len(self.pages):
            raise ValueError(f"ページ番号が正しくありません: {page_no}")
        return self.pages[page_no - 1]

    def assign(self, page_no: int, source: Path) -> str:
        """原稿を号フォルダへ写し、ページへ割り当てる。"""
        source = Path(source)
        if not source.is_file():
            raise ValueError(f"原稿が見つかりません: {source}")
        before = self._state()
        target = self.folder / "原稿" / source.name
        if source.resolve() != target.resolve():
            if target.exists() and target.read_bytes() != source.read_bytes():
                stem, suffix = source.stem, source.suffix
                n = 2
                while target.exists():
                    target = self.folder / "原稿" / f"{stem}_{n}{suffix}"
                    n += 1
            if not target.exists():
                shutil.copy2(str(source), str(target))
        result = I.ingest(target)
        self._keep_photos(source.parent, result)
        self._ingest_cache[target.name] = (target.stat().st_mtime_ns,
                                           target.stat().st_size, result)
        page = self._page(page_no)
        page["source"] = target.name
        page["overrides"] = {}
        self._update_page_state(page_no)
        self._record(f"{page_no}ページに原稿を入れる", before)
        return target.name

    # 画面側で意味が読みやすい別名も用意する。
    assign_source = assign

    def _keep_photos(self, source_folder: Path, result: I.IngestResult) -> None:
        for name, data in result.images.items():
            target = self.folder / "写真" / Path(name).name
            if not target.exists():
                target.write_bytes(data)
        for part in result.parts:
            if part.kind != "写真" or not part.image or part.image in result.images:
                continue
            candidate = source_folder / part.image
            target = self.folder / "写真" / Path(part.image).name
            if candidate.is_file() and not target.exists():
                shutil.copy2(str(candidate), str(target))

    def _source_path(self, filename: str) -> Path:
        """従来の原稿名と、事務局原稿の相対名を実ファイルへ直す。"""
        relative = Path(filename)
        if relative.parts and relative.parts[0] == "事務局原稿":
            return self.folder / relative
        return self.folder / "原稿" / filename

    def _ingest(self, filename: str) -> I.IngestResult:
        path = self._source_path(filename)
        stat = path.stat()
        cached = self._ingest_cache.get(filename)
        if cached and cached[:2] == (stat.st_mtime_ns, stat.st_size):
            return cached[2]
        result = I.ingest(path)
        for part in result.parts:
            if part.kind == "写真" and part.image and part.image not in result.images:
                photo = self.folder / "写真" / Path(part.image).name
                if photo.is_file():
                    result.images[part.image] = photo.read_bytes()
        self._ingest_cache[filename] = (stat.st_mtime_ns, stat.st_size, result)
        return result

    def writer_text(self, page_no: int) -> str:
        """書く窓へ出す、現在の原稿を印付き文章で返す。"""
        page = self._page(page_no)
        if "form" in page:
            raise ValueError("書き込み式ページでは、この書く窓は使いません")
        if page.get("writer_text") is not None:
            return str(page["writer_text"])
        if not page.get("source"):
            return ""
        result = self._ingest(page["source"])
        return writer.marked_text(result.parts, page["section"], self._overrides(page))

    def _writer_result(self, page_no: int, text: str) -> tuple:
        page = self._page(page_no)
        result = I.ingest_text(text, f"{page_no:02d}_{page['section']}.txt")
        for part in result.parts:
            if part.kind == "写真" and part.image:
                path = self.folder / "写真" / Path(part.image).name
                if path.is_file():
                    result.images[part.image] = path.read_bytes()
        composed = C.compose_page(page["section"], result.parts, result.images,
                                  self.geometry)
        return composed, result.parts

    def preview_writer(self, page_no: int, text: str) -> tuple:
        """保存せずに事務局原稿を組み、書く窓の見本へ返す。"""
        page = self._page(page_no)
        if "form" in page:
            raise ValueError("書き込み式ページでは、この書く窓は使いません")
        return self._writer_result(page_no, text)

    def common_sheet_preview(self, text: str) -> tuple:
        """共通シートをページごとに仮組みし、保存前に結果を返す。"""
        blocks = common_sheet.parse(text, self.pages)
        summary = []
        for number, page_text in blocks.items():
            composed, parts = self._writer_result(number, page_text)
            page = self._page(number)
            if page.get("placed_photos"):
                result = I.ingest_text(page_text)
                extra = self._placed_parts(page)
                images = {}
                for part in result.parts + extra:
                    if part.kind == "写真" and part.image:
                        photo = self.folder / "写真" / Path(part.image).name
                        if photo.is_file():
                            images[part.image] = photo.read_bytes()
                overrides = {}
                for index, photo in enumerate(page["placed_photos"]):
                    overrides[len(result.parts) + index * 2] = {
                        "rect": _rect(photo.get("rect")),
                        "size": photo.get("size"),
                        "removed": bool(photo.get("removed", False))}
                composed = C.compose_page(page["section"], result.parts + extra,
                                          images, self.geometry, overrides)
                parts = result.parts + extra
            summary.append((number, len(parts), composed.overflow_lines,
                            composed.free_lines, composed.warnings))
        return blocks, summary

    def latest_common_sheet(self) -> str:
        """最後に保存した共通シートを、編集窓の初期値として返す。"""
        folder = self.folder / "事務局原稿"
        sources = sorted(folder.glob("共通シート_*.txt"), key=lambda path: path.stat().st_mtime_ns)
        return sources[-1].read_text(encoding="utf-8") if sources else ""

    def import_common_sheet(self, text: str) -> list[int]:
        """原本を残し、ページ別の新しい原稿ファイルを作って割り当てる。"""
        blocks, _summary = self.common_sheet_preview(text)
        before = self._state()
        folder = self.folder / "事務局原稿"
        folder.mkdir(exist_ok=True)
        import uuid
        batch = uuid.uuid4().hex[:12]
        master = folder / f"共通シート_{batch}.txt"
        with master.open("x", encoding="utf-8") as output:
            output.write(text)
        for number, page_text in blocks.items():
            target = folder / f"共通_{batch}_{number:02d}.txt"
            with target.open("x", encoding="utf-8") as output:
                output.write(page_text)
            page = self._page(number)
            page["source"] = str(Path("事務局原稿") / target.name)
            page.pop("writer_text", None)
            page["overrides"] = {}
        for number in blocks:
            self._update_page_state(number)
        self._record("共通シートから原稿を取り込む", before)
        return list(blocks)

    def save_writer(self, page_no: int, text: str) -> str:
        """事務局原稿を UTF-8 で保存し、そのページへ割り当てる。"""
        page = self._page(page_no)
        if "form" in page:
            raise ValueError("書き込み式ページでは、この書く窓は使いません")
        before = self._state()
        safe_section = re.sub(r"[\\/:*?\"<>|]", "_", page["section"])
        name = f"{page_no:02d}_{safe_section}.txt"
        relative = str(Path("事務局原稿") / name)
        target = self.folder / relative
        target.parent.mkdir(exist_ok=True)
        target.write_text(text, encoding="utf-8")
        page["source"] = relative
        page["writer_text"] = text
        page["overrides"] = {}
        self._ingest_cache.pop(relative, None)
        self._update_page_state(page_no)
        self._record(f"{page_no}ページの事務局原稿を保存する", before)
        return relative

    def keep_writer_photo(self, source: Path) -> str:
        """書く窓で選んだ写真を号フォルダへ写し、保存名を返す。"""
        source = Path(source)
        if not source.is_file():
            raise OSError(f"写真が見つかりません: {source}")
        target = self.folder / "写真" / source.name
        if target.exists() and target.read_bytes() != source.read_bytes():
            number = 2
            while target.exists():
                target = self.folder / "写真" / f"{source.stem}_{number}{source.suffix}"
                number += 1
        if not target.exists():
            shutil.copy2(str(source), str(target))
        return target.name

    def add_photos(self, sources) -> List[str]:
        """選んだ写真を号の「写真」へ写し、保存名を返す。"""
        return [self.keep_writer_photo(Path(source)) for source in sources]

    def add_received_photo(self, source: Path, member: str, article: str) -> dict:
        """誰の何の記事か分かる名前で写真を複製し、画素数と注意を返す。"""
        source = Path(source)
        suffix = source.suffix.lower()
        if suffix not in (".jpg", ".jpeg", ".png"):
            raise ValueError("この画像形式は読めません。写真アプリで JPEG に書き出してから追加してください。")
        kind = "jpeg" if suffix in (".jpg", ".jpeg") else "png"
        data = source.read_bytes()
        try:
            pixels = dx.image_size(data, kind)
        except ValueError as error:
            raise ValueError("画像を読み取れません。写真アプリで JPEG に書き出してください。") from error
        safe = lambda value: re.sub(r'[\\/:*?"<>|\s]+', "_", str(value or "不明").strip())
        stem = f"写真_{safe(member)}_{safe(article)}"
        folder = self.folder / "写真"
        folder.mkdir(exist_ok=True)
        number = 1
        while True:
            target = folder / f"{stem}_{number}{suffix}"
            if not target.exists():
                break
            number += 1
        shutil.copy2(str(source), str(target))
        dpi = int(min(pixels[0] / (60 / 25.4), pixels[1] / (40 / 25.4)) + 0.5)
        return {"name": target.name, "path": target.resolve(), "pixels": pixels,
                "dpi": dpi, "warning": photo_list.dpi_warning(dpi),
                "member": member, "article": article}

    def photo_files(self) -> List[dict]:
        """「写真」内のファイルを、一覧表示に必要な情報とともに返す。"""
        folder = self.folder / "写真"
        folder.mkdir(exist_ok=True)
        items = []
        for path in sorted((p for p in folder.iterdir()
                            if p.is_file() and not p.name.startswith(".")),
                           key=lambda p: p.name.casefold()):
            ext = path.suffix.lower().lstrip(".")
            kind = "jpeg" if ext in ("jpg", "jpeg") else ext
            pixels = None
            message = ""
            if kind in ("png", "jpeg"):
                try:
                    pixels = dx.image_size(path.read_bytes(), kind)
                except (OSError, ValueError):
                    message = "画像を読み取れません。JPEG か PNG に変えてください"
            elif kind == "heic" and sys.platform == "darwin":
                # Mac の画面見本は sips で PNG に変換できる。画素数は変換後に表示する。
                message = ""
            else:
                message = "JPEG か PNG に変えてください"
            items.append({"name": path.name, "path": path, "kind": kind,
                          "pixels": pixels, "message": message})
        return items

    def _source_parts(self, page: dict) -> List[I.Part]:
        if not page.get("source"):
            return []
        result = self._ingest(page["source"])
        return C.apply_kind_overrides(result.parts, self._overrides(page))

    def _placed_start(self, page: dict) -> int:
        return len(self._source_parts(page))

    def _placed_part(self, page: dict, part_no: int):
        """部品番号が置いた写真なら (一覧番号, 写真データ) を返す。"""
        offset = part_no - self._placed_start(page)
        if offset >= 0 and offset % 2 == 0:
            index = offset // 2
            photos = page.get("placed_photos", [])
            if index < len(photos):
                return index, photos[index]
        return None

    def _placed_parts(self, page: dict) -> List[I.Part]:
        parts = []
        for photo in page.get("placed_photos", []):
            parts.append(I.Part("写真", sure=True, reason="写真フォルダから配置",
                                image=photo.get("file"), photo_size=photo.get("size")))
            parts.append(I.Part("写真説明", str(photo.get("caption", "")), True,
                                "写真フォルダから配置"))
        return parts

    def _all_overrides(self, page: dict) -> Dict[int, dict]:
        overrides = self._overrides(page)
        start = self._placed_start(page)
        for index, photo in enumerate(page.get("placed_photos", [])):
            existing = overrides.get(start + index * 2, {})
            overrides[start + index * 2] = {
                "rect": _rect(photo.get("rect")), "size": photo.get("size"),
                "removed": bool(photo.get("removed", False)), "kind": None,
                "space_before": existing.get("space_before", 0)}
        return overrides

    def _all_images(self, page: dict) -> Dict[str, bytes]:
        images = dict(self._ingest(page["source"]).images) if page.get("source") else {}
        for photo in page.get("placed_photos", []):
            name = photo.get("file", "")
            path = self.folder / "写真" / Path(name).name
            if name and path.is_file():
                images[name] = path.read_bytes()
        return images

    COVER_ONLY = "表紙の写真は、「表紙」の手順の「表紙写真を選ぶ」で選びます（消す・変えるのも同じ所です）。"

    def cover_photo(self) -> str:
        """表紙に今置いている写真の保存名を返す（無ければ空）。"""
        for page in self.pages:
            if page["section"] == layout.COVER:
                active = [p for p in page.get("placed_photos", []) if not p.get("removed")]
                return active[-1]["file"] if active else ""
        return ""

    def set_cover_photo(self, source: Optional[Path], caption: str = "") -> str:
        """「表紙」の手順で選んだ写真を表紙に置く。source が None なら表紙の写真を外す。

        写真は号の「写真」フォルダへ写し、保存名を返す。表紙の写真は紙面の決まった枠に入る。"""
        page = next((p for p in self.pages if p["section"] == layout.COVER), None)
        if page is None:
            raise ValueError("表紙のページがありません")
        name = ""
        if source is not None:
            source = Path(source)
            if source.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                raise ValueError("表紙写真は JPEG か PNG を選んでください。")
            (self.folder / "写真").mkdir(exist_ok=True)
            name = self.keep_writer_photo(source)
        before = self._state()
        page["placed_photos"] = ([{"file": name, "rect": _rect_data(Rect(0, 4, 3, 22)),
                                   "size": "中", "caption": str(caption), "removed": False}]
                                 if name else [])
        if "form" in page:
            page["form"]["photo"] = ""
            if name:
                page["form"]["photo_caption"] = str(caption)
        self._sync_form_from_placed(page)
        self._update_page_state(page["no"])
        self._record("表紙の写真を" + ("選ぶ" if name else "外す"), before)
        return name

    def place_photo(self, page_no: int, filename: str, rect: Rect,
                    size: Optional[str] = None, caption: str = "") -> bool:
        """写真フォルダの写真を格子位置へ置く。重なる場合は何も変えない。"""
        page = self._page(page_no)
        name = Path(filename).name
        if page["section"] == layout.COVER:
            raise ValueError(self.COVER_ONLY)
        if not (self.folder / "写真" / name).is_file():
            raise ValueError("写真フォルダに写真が見つかりません: " + name)
        if page["section"] == layout.KESSAN:
            raise ValueError("決算のページの写真は、「予算・決算」の手順で選びます（置く場所は決まっています）。")
        size = size or ("顔" if page["section"] == layout.IPPAN else "中")
        if size not in C.PHOTO_WIDTH_MM:
            raise ValueError("写真の大きさは 特大・大・中・小・顔 のいずれかです")
        target = C.photo_rect(self.geometry, size, rect.dan, rect.line)
        if page["section"] == layout.LAST:
            photos = [p for p in page["placed_photos"] if not p.get("removed")]
            if len(photos) >= 2:
                raise ValueError("編集後記の写真は2枚までです")
            target = Rect(0, 5 + len(photos) * 8, 1, 7)
            size = "小"
        if page["section"] != layout.LAST:
            if not self._can_place(page_no, -1, target):
                return False
        before = self._state()
        page["placed_photos"].append({"file": name, "rect": _rect_data(target),
                                      "size": size, "caption": str(caption), "removed": False})
        self._sync_form_from_placed(page)
        self._update_page_state(page_no)
        self._record(f"{page_no}ページに{name}を置く", before)
        return True

    def place_photo_near(self, page_no: int, filename: str, rect: Rect,
                         size: str = "中", caption: str = "") -> tuple:
        """希望位置から近い順に探して置き、実際の位置と移動有無を返す。"""
        section = self._page(page_no)["section"]
        if section == layout.COVER:
            raise ValueError(self.COVER_ONLY)
        if section == layout.LAST:
            self.place_photo(page_no, filename, rect, size, caption)
            photo = self._page(page_no)["placed_photos"][-1]
            actual = _rect(photo["rect"])
            return actual, actual.dan != rect.dan or actual.line != rect.line
        desired = C.photo_rect(self.geometry, size, rect.dan, rect.line)
        candidates = []
        for dan in range(self.geometry.dans):
            for line in range(self.geometry.lines_per_dan):
                candidate = C.photo_rect(self.geometry, size, dan, line)
                distance = abs(dan - rect.dan) * self.geometry.lines_per_dan + abs(line - rect.line)
                candidates.append((distance, dan, line, candidate))
        for _distance, _dan, _line, candidate in sorted(candidates):
            if self._can_place(page_no, -1, candidate):
                if self.place_photo(page_no, filename,
                                    Rect(candidate.dan, candidate.line, 1, 1), size, caption):
                    return candidate, candidate != desired
        raise ValueError("写真を置ける場所がありません。写真を小さくするか、次のページへ送ってください。")

    def move_part_near(self, page_no: int, part_no: int, rect: Rect) -> tuple:
        """希望位置が使えないときは近い置ける位置へ寄せる。"""
        parts = self.parts(page_no)
        if not 0 <= part_no < len(parts) or parts[part_no].kind not in ("写真", "大見出し"):
            raise ValueError("動かせるのは写真と大見出しだけです")
        current = next((p.rect for p in self.compose(page_no).placements
                        if p.index == part_no and p.part.kind in ("写真", "大見出し")), None)
        if current is None:
            raise ValueError("写真・大見出しの今の位置を確かめられません")
        desired = Rect(rect.dan, rect.line, current.dan_span, current.line_span)
        candidates = []
        for dan in range(self.geometry.dans - current.dan_span + 1):
            for line in range(self.geometry.lines_per_dan - current.line_span + 1):
                candidate = Rect(dan, line, current.dan_span, current.line_span)
                distance = abs(dan - rect.dan) * self.geometry.lines_per_dan + abs(line - rect.line)
                candidates.append((distance, dan, line, candidate))
        for _distance, _dan, _line, candidate in sorted(candidates):
            if self.move_part(page_no, part_no, candidate):
                return candidate, candidate != desired
        return current, True

    def placed_photo(self, page_no: int, part_no: int) -> Optional[dict]:
        """紙面を見るで置いた写真なら、その写真の記録（file・caption など）を返す。ほかは None。"""
        found = self._placed_part(self._page(page_no), part_no)
        return dict(found[1]) if found is not None else None

    def set_photo_caption(self, page_no: int, part_no: int, caption: str) -> None:
        """置いた写真の説明を保存する。"""
        page = self._page(page_no)
        if self._is_cover_photo(page_no, part_no):
            raise ValueError("表紙の写真の説明は、「表紙」の手順の「写真の説明」で直します。")
        found = self._placed_part(page, part_no)
        if found is None:
            raise ValueError("写真フォルダから置いた写真を選んでください")
        before = self._state()
        found[1]["caption"] = str(caption)
        self._sync_form_from_placed(page)
        self._update_page_state(page_no)
        self._record(f"{page_no}ページの写真説明を直す", before)

    def _sync_form_from_placed(self, page: dict) -> None:
        """表紙・編集後記の従来入力欄を、置いた写真と同じ内容にする。"""
        if "form" not in page:
            return
        active = [p for p in page.get("placed_photos", []) if not p.get("removed")]
        if page["section"] == layout.COVER:
            photo = active[-1] if active else None
            page["form"]["photo"] = (str(self.folder / "写真" / photo["file"])
                                      if photo else "")
            # 置いた写真に説明が無いときは、表紙の手順で入れた説明を消さずに残す。
            if photo and photo.get("caption"):
                page["form"]["photo_caption"] = photo["caption"]
        elif page["section"] == layout.LAST:
            page["form"]["editorial_photos"] = [
                {"path": str(self.folder / "写真" / p["file"]),
                 "caption": p.get("caption", "")} for p in active[:2]]

    def _overrides(self, page: dict) -> Dict[int, dict]:
        out = {}
        for key, value in page.get("overrides", {}).items():
            out[int(key)] = {"rect": _rect(value.get("rect")),
                             "size": value.get("size"),
                             "removed": bool(value.get("removed", False)),
                             "kind": value.get("kind"),
                             "vertical": value.get("vertical"),
                             "space_before": max(0, int(value.get("space_before", 0) or 0))}
        return out

    def parts(self, page_no: int) -> List[I.Part]:
        """画面表示用に、人が直した種類を反映した部品を返す。"""
        page = self._page(page_no)
        return self._source_parts(page) + self._placed_parts(page)

    def _compose_page(self, page_no: int) -> C.PageResult:
        page = self._page(page_no)
        if "form" in page:
            self._sync_form_from_placed(page)
            # 2 ページある型（当初予算）は、何ページ目かを渡す。
            form = dict(page["form"], page_index=page.get("index", 1))
            result = templates.build(page["section"], form, self.issue,
                                     self.plan, self.settings, self.geometry)
            # 表紙と編集後記は従来の専用枠に入る。選択・写真一覧のため、
            # 同じ写真を格子上の配置としても返す。
            start = self._placed_start(page)
            if page["section"] in (layout.COVER, layout.LAST):
                for index, photo in enumerate(page.get("placed_photos", [])):
                    if not photo.get("removed"):
                        result.placements.append(C.Placement(
                            self._placed_parts(page)[index * 2], _rect(photo["rect"]),
                            start + index * 2))
                return result
            # 審議ページなどの書き込み式ページでも、選んだ格子へ写真を重ねる。
            placed = self._placed_parts(page)
            if placed:
                overlay = C.compose_page(page["section"], placed,
                                         self._all_images(page), self.geometry,
                                         {index: change for index, change in
                                          ((i - start, v) for i, v in self._all_overrides(page).items())
                                          if index >= 0})
                result.page.items.extend(item for item in overlay.page.items
                                         if isinstance(item, (dx.Picture, dx.Placeholder)))
                result.placements.extend(C.Placement(p.part, p.rect, p.index + start)
                                         for p in overlay.placements if p.part.kind == "写真")
                result.warnings.extend(overlay.warnings)
            return result
        incoming = self._incoming_parts(page_no)
        parts = incoming + self.parts(page_no)
        shift = len(incoming)
        overrides = {index + shift: value
                     for index, value in self._all_overrides(page).items()}
        images = self._all_images(page)
        for part in incoming:
            if part.image and part.image not in images:
                path = self.folder / "写真" / Path(part.image).name
                if path.is_file():
                    images[part.image] = path.read_bytes()
        result = C.compose_page(page["section"], parts, images,
                                self.geometry, overrides)
        # 前ページから来た部品は選択対象にせず、このページ自身の番号は従来どおりに保つ。
        for placement in result.placements:
            placement.index = placement.index - shift if placement.index >= shift else -1
        return result

    def _incoming_parts(self, page_no: int) -> List[I.Part]:
        """直前ページから送られた、まだ紙面に入っていない部品・行を返す。"""
        if page_no <= 1:
            return []
        previous = self._page(page_no - 1)
        current = self._page(page_no)
        if (not previous.get("flow_to_next")
                or previous["section"] != current["section"]):
            return []
        return self._compose_page(page_no - 1).overflow_parts

    def can_flow_to_next(self, page_no: int) -> tuple:
        """次ページ送りを選べるかを、理由とともに返す。"""
        page = self._page(page_no)
        if page["section"] not in FLOW_SECTIONS:
            return False, f"{page['section']}は次のページへ送れません。"
        if page_no >= len(self.pages):
            return False, "次のページがありません。"
        following = self._page(page_no + 1)
        if following["section"] != page["section"]:
            return False, (f"次のページは「{following['section']}」です。"
                           "同じ区分のページにだけ送れます。")
        return True, ""

    def set_flow_to_next(self, page_no: int, enabled: bool) -> None:
        """このページのあふれを、同じ区分の次ページへ送るか保存する。"""
        page = self._page(page_no)
        if enabled:
            allowed, reason = self.can_flow_to_next(page_no)
            if not allowed:
                raise ValueError(reason)
        before = self._state()
        page["flow_to_next"] = bool(enabled)
        self._update_page_state(page_no)
        self._record(f"{page_no}ページの次ページ送りを{'入' if enabled else '切'}にする", before)

    def change_space_before(self, page_no: int, part_no: int, delta: int) -> int:
        """部品前の空き行を増減し、現在値を返す。"""
        parts = self.parts(page_no)
        if not 0 <= part_no < len(parts):
            raise ValueError(f"部品番号が正しくありません: {part_no + 1}")
        page = self._page(page_no)
        before = self._state()
        change = page["overrides"].setdefault(str(part_no), {})
        old = max(0, int(change.get("space_before", 0) or 0))
        new = max(0, old + int(delta))
        if new == old:
            return old
        change["space_before"] = new
        self._update_page_state(page_no)
        self._record(f"{page_no}ページの部品{part_no + 1}前の空きを{new}行にする", before)
        return new

    def compose(self, page_no: int) -> C.PageResult:
        """指定ページを組み、現在の状態を更新する。"""
        page = self._page(page_no)
        if "form" in page:
            result = self._compose_page(page_no)
            page["state"] = "あふれ" if result.overflow_lines else (
                "できた" if self._form_has_input(page) else "未入力")
            self.save()
            return result
        if (not page["source"] and not page.get("placed_photos")
                and not self._incoming_parts(page_no)):
            return C.compose_page(page["section"], [], {}, self.geometry)
        result = self._compose_page(page_no)
        page["state"] = ("できた" if page.get("flow_to_next") and result.overflow_lines
                         else "あふれ" if result.overflow_lines else "できた")
        self.save()
        return result

    @staticmethod
    def _form_has_input(page: dict) -> bool:
        """既定の決まり文句以外に、利用者が入力した欄があるか。"""
        current = page.get("form", {})
        default = templates.default_form(page["section"])
        return any(value not in ("", [], None) and value != default.get(key)
                   for key, value in current.items())

    def set_form(self, page_no: int, form: dict) -> None:
        """書き込み式ページの入力を保存し、元に戻す履歴へ記録する。"""
        page = self._page(page_no)
        if "form" not in page:
            raise ValueError("このページは書き込み式ではありません")
        before = self._state()
        values = templates.default_form(page["section"])
        values.update(copy.deepcopy(form))
        page["form"] = values
        self._sync_placed_from_form(page)
        result = self._compose_page(page_no)
        page["state"] = "あふれ" if result.overflow_lines else (
            "できた" if self._form_has_input(page) else "未入力")
        self._record(f"{page_no}ページの入力欄を直す", before)

    def _sync_placed_from_form(self, page: dict) -> None:
        """従来の写真入力欄で選んだ写真も、置いた写真へ取り込む。"""
        values = []
        if page["section"] == layout.COVER and page["form"].get("photo"):
            values = [(page["form"]["photo"], page["form"].get("photo_caption", ""),
                       "中", Rect(0, 4, 3, 22))]
        elif page["section"] == layout.LAST:
            values = [(p.get("path", ""), p.get("caption", ""), "小",
                       Rect(0, 5 + index * 8, 1, 7))
                      for index, p in enumerate(page["form"].get("editorial_photos", [])[:2])]
        if not values:
            return
        current = [(p.get("file"), p.get("caption", ""))
                   for p in page.get("placed_photos", []) if not p.get("removed")]
        wanted = [(Path(str(path)).name, str(caption)) for path, caption, _s, _r in values]
        if current == wanted:
            self._sync_form_from_placed(page)
            return
        photos = []
        for path_value, caption, size, rect in values:
            path = Path(str(path_value))
            if path.is_file():
                name = self.keep_writer_photo(path)
            else:
                name = path.name
            photos.append({"file": name, "rect": _rect_data(rect), "size": size,
                           "caption": str(caption), "removed": False})
        page["placed_photos"] = photos
        self._sync_form_from_placed(page)

    def copy_forms_from(self, other_folder: Path) -> None:
        """前号の書き込み欄を写し、号ごとの内容だけ空に戻す。"""
        other = Edition.open(other_folder)
        before = self._state()
        old = {(page["section"], page["index"]): page for page in other.pages}
        for page in self.pages:
            if "form" not in page:
                continue
            previous = old.get((page["section"], page["index"]))
            if previous and "form" in previous:
                page["form"] = templates.copied_form(page["section"], previous["form"])
                page["state"] = "未入力"
        self._record("前の号から書き込み欄を写す", before)

    def set_kind(self, page_no: int, part_no: int, kind: str) -> None:
        """部品の種類を人の判断で直し、操作履歴へ記録する。"""
        if kind not in I.KINDS:
            raise ValueError("部品の種類が正しくありません: " + kind)
        page = self._page(page_no)
        if self._placed_part(page, part_no) is not None:
            raise ValueError("写真フォルダから置いた写真の種類は変更できません")
        if not page["source"]:
            raise ValueError("原稿が未入力です")
        result = self._ingest(page["source"])
        if not 0 <= part_no < len(result.parts):
            raise ValueError(f"部品番号が正しくありません: {part_no + 1}")
        before = self._state()
        change = page["overrides"].setdefault(str(part_no), {})
        change["kind"] = kind
        self._update_page_state(page_no)
        self._record(f"{page_no}ページの部品{part_no + 1}を{kind}にする", before)

    def set_heading_direction(self, page_no: int, part_no: int, vertical: bool) -> None:
        """見出しの縦書き・横書きを紙面と Word の両方へ反映する。"""
        parts = self.parts(page_no)
        if not 0 <= part_no < len(parts) or parts[part_no].kind not in ("大見出し", "中見出し"):
            raise ValueError("大見出しまたは中見出しを選んでください")
        page = self._page(page_no)
        if not page.get("source") or self._placed_part(page, part_no) is not None:
            raise ValueError("原稿の見出しを選んでください")
        before = self._state()
        change = page["overrides"].setdefault(str(part_no), {})
        change["vertical"] = bool(vertical)
        change.pop("rect", None)
        self._update_page_state(page_no)
        direction = "縦書き" if vertical else "横書き"
        self._record(f"{page_no}ページの部品{part_no + 1}を{direction}にする", before)

    def _can_place(self, page_no: int, part_no: int, rect: Rect) -> bool:
        if (rect.dan < 0 or rect.line < 0
                or rect.dan + rect.dan_span > self.geometry.dans
                or rect.line + rect.line_span > self.geometry.lines_per_dan):
            return False
        page = self._page(page_no)
        occupied = list(layout.fixed_areas(page["section"], self.geometry).values())
        # 本文は置いた後に流し直せるが、ほかの写真・大見出しとは重ねない。
        if page["source"] or page.get("placed_photos"):
            current = self._compose_page(page_no)
            occupied.extend(p.rect for p in current.placements
                            if p.index != part_no and p.part.kind in ("写真", "大見出し"))
        for key, change in self._overrides(page).items():
            if key != part_no and not change["removed"] and change["rect"] is not None:
                occupied.append(change["rect"])
        return not any(rect.overlaps(other) for other in occupied)

    def move_part(self, page_no: int, part_no: int, rect: Rect) -> bool:
        """写真・大見出しを動かす。置けない場所なら変更しない。"""
        parts = self.parts(page_no)
        if not 0 <= part_no < len(parts) or parts[part_no].kind not in ("写真", "大見出し"):
            raise ValueError("動かせるのは写真と大見出しだけです")
        if self._is_cover_photo(page_no, part_no):
            raise ValueError(self.COVER_ONLY)
        if not self._can_place(page_no, part_no, rect):
            return False
        before = self._state()
        placed = self._placed_part(self._page(page_no), part_no)
        if placed is not None:
            placed[1]["rect"] = _rect_data(rect)
            placed[1]["removed"] = False
            self._sync_form_from_placed(self._page(page_no))
            self._update_page_state(page_no)
            self._record(f"{page_no}ページの写真を動かす", before)
            return True
        change = self._page(page_no)["overrides"].setdefault(str(part_no), {})
        change["rect"] = _rect_data(rect)
        change.setdefault("size", None)
        change["removed"] = False
        self._update_page_state(page_no)
        self._record(f"{page_no}ページの部品{part_no + 1}を動かす", before)
        return True

    def reset_part(self, page_no: int, part_no: int) -> None:
        """紙面を見るで動かした・大きさを変えた大見出しや写真を、元の位置と大きさに戻す。"""
        page = self._page(page_no)
        if str(part_no) in page.get("overrides", {}):
            before = self._state()
            change = page["overrides"][str(part_no)]
            for key in ("rect", "size"):
                change.pop(key, None)
            if not change or change == {"removed": False}:
                page["overrides"].pop(str(part_no))
            self._update_page_state(page_no)
            self._record(f"{page_no}ページの部品{part_no + 1}を元に戻す", before)

    def can_move_part(self, page_no: int, part_no: int, rect: Rect) -> bool:
        """画面で、離す前の場所へ部品を置けるか確かめる。"""
        return self._can_place(page_no, part_no, rect)

    def resize_photo(self, page_no: int, part_no: int, size: str) -> bool:
        """写真の大きさを変える。現在位置で重なる場合は変更しない。"""
        if size not in C.PHOTO_WIDTH_MM:
            raise ValueError("写真の大きさは 特大・大・中・小・顔 のいずれかです")
        parts = self.parts(page_no)
        if not 0 <= part_no < len(parts) or parts[part_no].kind != "写真":
            raise ValueError("写真の部品を選んでください")
        page = self._page(page_no)
        if page["section"] == layout.COVER:
            raise ValueError("表紙の写真は、紙面いっぱいの決まった大きさです。大きさは変えられません。")
        if page["section"] == layout.LAST:
            raise ValueError("編集後記の写真は、決まった大きさ（小）です。大きさは変えられません。")
        placed = self._placed_part(page, part_no)
        if placed is not None:
            old_rect = _rect(placed[1].get("rect"))
            new_rect = C.photo_rect(self.geometry, size, old_rect.dan, old_rect.line)
            if not self._can_place(page_no, part_no, new_rect):
                return False
            before = self._state()
            placed[1]["size"] = size
            placed[1]["rect"] = _rect_data(new_rect)
            placed[1]["removed"] = False
            self._sync_form_from_placed(page)
            self._update_page_state(page_no)
            self._record(f"{page_no}ページの写真を{size}にする", before)
            return True
        old = self._overrides(page).get(part_no, {})
        rect = old.get("rect")
        new_rect = C.photo_rect(self.geometry, size, rect.dan, rect.line) if rect else None
        if new_rect is not None and not self._can_place(page_no, part_no, new_rect):
            return False
        before = self._state()
        change = page["overrides"].setdefault(str(part_no), {})
        change["size"] = size
        change["rect"] = _rect_data(new_rect) if new_rect else change.get("rect")
        change["removed"] = False
        self._update_page_state(page_no)
        self._record(f"{page_no}ページの写真{part_no + 1}を{size}にする", before)
        return True

    change_photo_size = resize_photo

    def _is_cover_photo(self, page_no: int, part_no: int) -> bool:
        page = self._page(page_no)
        return (page["section"] == layout.COVER
                and self._placed_part(page, part_no) is not None)

    def remove_photo(self, page_no: int, part_no: int) -> None:
        """写真を紙面から外す。元画像は削除しない。"""
        parts = self.parts(page_no)
        if not 0 <= part_no < len(parts) or parts[part_no].kind != "写真":
            raise ValueError("写真の部品を選んでください")
        if self._is_cover_photo(page_no, part_no):
            raise ValueError(self.COVER_ONLY)
        before = self._state()
        placed = self._placed_part(self._page(page_no), part_no)
        if placed is not None:
            placed[1]["removed"] = True
            self._sync_form_from_placed(self._page(page_no))
            self._update_page_state(page_no)
            self._record(f"{page_no}ページの写真を外す", before)
            return
        change = self._page(page_no)["overrides"].setdefault(str(part_no), {})
        change["removed"] = True
        self._update_page_state(page_no)
        self._record(f"{page_no}ページの写真{part_no + 1}を外す", before)

    def restore_photo(self, page_no: int, part_no: int) -> None:
        """外した写真を紙面へ戻す。"""
        parts = self.parts(page_no)
        if not 0 <= part_no < len(parts) or parts[part_no].kind != "写真":
            raise ValueError("写真の部品を選んでください")
        if self._is_cover_photo(page_no, part_no):
            raise ValueError(self.COVER_ONLY)
        before = self._state()
        placed = self._placed_part(self._page(page_no), part_no)
        if placed is not None:
            placed[1]["removed"] = False
            self._sync_form_from_placed(self._page(page_no))
            self._update_page_state(page_no)
            self._record(f"{page_no}ページの写真を戻す", before)
            return
        change = self._page(page_no)["overrides"].setdefault(str(part_no), {})
        change["removed"] = False
        self._update_page_state(page_no)
        self._record(f"{page_no}ページの写真{part_no + 1}を戻す", before)

    def _update_page_state(self, page_no: int) -> None:
        section = self._page(page_no)["section"]
        for current_no in range(page_no, len(self.pages) + 1):
            page = self._page(current_no)
            if page["section"] != section:
                break
            incoming = self._incoming_parts(current_no)
            if "form" in page:
                result = self._compose_page(current_no)
                page["state"] = "あふれ" if result.overflow_lines else (
                    "できた" if self._form_has_input(page) else "未入力")
            elif page["source"] or page.get("placed_photos") or incoming:
                result = self._compose_page(current_no)
                page["state"] = ("できた" if page.get("flow_to_next") and result.overflow_lines
                                 else "あふれ" if result.overflow_lines else "できた")
            else:
                page["state"] = "未入力"

    def change_issue(self, **changes) -> None:
        """号情報を変え、同じ区分・順番の原稿を新しいページへ引き継ぐ。"""
        before = self._state()
        values = asdict(self.issue)
        unknown = set(changes) - set(values)
        if unknown:
            raise ValueError("号情報にない項目です: " + "、".join(sorted(unknown)))
        values.update(changes)
        self.issue = layout.Issue(**values)
        self.plan = layout.make_plan(self.issue)
        old = {(p["section"], p["index"]): p for p in self.pages}
        self.pages = []
        for slot in self.plan.pages:
            page = self._new_page(slot)
            previous = old.get((slot.section, slot.index))
            if previous:
                page["source"] = previous["source"]
                page["overrides"] = previous["overrides"]
                page["placed_photos"] = previous.get("placed_photos", [])
                page["flow_to_next"] = previous.get("flow_to_next", False)
                page["state"] = previous["state"]
                if "writer_text" in previous:
                    page["writer_text"] = previous["writer_text"]
                if "form" in previous and "form" in page:
                    page["form"] = previous["form"]
            self.pages.append(page)
        self._record("号情報を変える", before)

    def undo(self) -> bool:
        """直前の操作を元に戻す。"""
        if self.history_index == 0:
            return False
        self.history_index -= 1
        self._restore_state(self.history[self.history_index]["before"])
        self.save()
        return True

    def redo(self) -> bool:
        """元に戻した操作をやり直す。"""
        if self.history_index >= len(self.history):
            return False
        self._restore_state(self.history[self.history_index]["after"])
        self.history_index += 1
        self.save()
        return True

    def _photo_position(self, box) -> str:
        """任意の写真枠を、最も近い段と右端からの行で表す。"""
        g = self.geometry
        top = g.margin_top_mm * 72 / 25.4
        right = (g.page_w_mm - g.margin_right_mm) * 72 / 25.4
        dan = round((box.y - top) / (g.dan_h_pt + g.gap_pt)) + 1
        line = round((right - (box.x + box.w)) / g.line_pitch_pt) + 1
        return f"{max(1, dan)}段目・右から{max(1, line)}行目"

    @staticmethod
    def _photo_dimensions(item, fallback_box) -> tuple:
        box = item.box if item is not None else fallback_box
        try:
            width, height = dx.picture_size(item) if isinstance(item, dx.Picture) else (box.w, box.h)
        except ValueError:
            width, height = box.w, box.h
        return width * 25.4 / 72, height * 25.4 / 72

    def _photo_records(self, write_files: bool = False,
                       output_folder: Optional[Path] = None) -> tuple:
        """全ページの配置済み写真を集め、必要なら元画像も出力する。"""
        records = []
        metadata = {value.get("file", ""): value
                    for value in self.item_data().get("photos", [])}
        written = []
        photo_output = (output_folder or self.folder / "出力") / "写真"
        if write_files:
            photo_output.mkdir(parents=True, exist_ok=True)
        for page in self.pages:
            result = self.compose(page["no"])
            entries = []
            if "form" in page:
                if page["section"] == layout.COVER and page["form"].get("photo"):
                    entries.append((page["form"]["photo"], "表紙",
                                    str(page["form"].get("photo_caption", "")), "表紙写真"))
                elif page["section"] == layout.KESSAN and page["form"].get("photo"):
                    entries.append((page["form"]["photo"], "決算", "", "決算写真"))
                elif page["section"] == layout.LAST:
                    for number, value in enumerate(page["form"].get("editorial_photos", []) or [], 1):
                        entries.append((value, "小", str(value.get("caption", "")),
                                        f"編集後記写真{number}"))
                form_entries = []
                for value, size, caption, label in entries:
                    path_value = value.get("path", "") if isinstance(value, dict) else value
                    item = next((part for part in result.page.items
                                 if isinstance(part, (dx.Picture, dx.Placeholder))
                                 and part.name == label), None)
                    if path_value and item is not None:
                        form_entries.append((Path(path_value).name, Path(path_value), size,
                                             caption, item.box, item,
                                             self._photo_position(item.box)))
                entries = form_entries
            elif page.get("source") or page.get("placed_photos"):
                parts = self.parts(page["no"])
                placed = {place.index: place for place in result.placements
                          if place.part.kind == "写真"}
                photo_no = 0
                normal_entries = []
                for index, part in enumerate(parts):
                    if part.kind != "写真":
                        continue
                    photo_no += 1
                    if index not in placed or not part.image:
                        continue
                    change = self._overrides(page).get(index, {})
                    size = change.get("size") or part.photo_size or (
                        "顔" if page["section"] == layout.IPPAN and photo_no == 1 else "中")
                    box = to_box(self.geometry, placed[index].rect)
                    object_name = (Path(part.image).stem
                                   if Path(part.image).stem.startswith("写真_") else f"写真{photo_no}")
                    item = next((value for value in result.page.items
                                 if isinstance(value, (dx.Picture, dx.Placeholder))
                                 and value.name == object_name), None)
                    source_path = self.folder / "写真" / Path(part.image).name
                    caption = C._caption(parts, index)
                    position = (f"{placed[index].rect.dan + 1}段目・"
                                f"右から{placed[index].rect.line + 1}行目")
                    normal_entries.append((Path(part.image).name, source_path, size,
                                           caption, box, item, position))
                entries = normal_entries
            for number, (original, source_path, size, caption, box, item, position) in enumerate(entries, 1):
                data = None
                ext = None
                try:
                    data = item.data if isinstance(item, dx.Picture) else source_path.read_bytes()
                    ext = C._image_ext(original, data)
                except (OSError, ValueError):
                    pass
                suffix = ".jpg" if ext == "jpeg" else ".png" if ext == "png" else Path(original).suffix
                output_name = f"p{page['no']:02d}_写真{number}{suffix}"
                pixels = None
                if data is not None and ext is not None:
                    try:
                        pixels = dx.image_size(data, ext)
                    except ValueError:
                        pass
                    if write_files:
                        target = photo_output / output_name
                        with target.open("xb") as photo_file:
                            photo_file.write(data)
                        written.append(target.resolve())
                width, height = self._photo_dimensions(item, box)
                meta = metadata.get(original, {})
                records.append(photo_list.PhotoRecord(
                    page["no"], page["section"], output_name, original, size,
                    width, height, position, caption, pixels,
                    str(meta.get("member", "")), str(meta.get("article", ""))))
        return records, written

    def check(self) -> List[str]:
        """号全体で直す点・知らせる点を一覧にする。"""
        messages = ["× " + e for e in self.plan.errors]
        messages.extend("・" + n for n in self.plan.notes)
        for page in self.pages:
            prefix = f"{page['no']}ページ（{page['label']}）"
            if "form" in page:
                result = self.compose(page["no"])
                if page["state"] == "未入力":
                    messages.append(prefix + ": 入力欄が未入力です")
                if result.overflow_lines:
                    messages.append(prefix + f": {result.overflow_lines}行あふれています")
                messages.extend(prefix + ": " + w for w in result.warnings)
                continue
            incoming = self._incoming_parts(page["no"])
            if not page["source"] and not page.get("placed_photos") and not incoming:
                messages.append(prefix + ": 原稿が未入力です")
                continue
            ingested = self._ingest(page["source"]) if page.get("source") else None
            result = self.compose(page["no"])
            if result.overflow_lines and not page.get("flow_to_next"):
                messages.append(prefix + f": {result.overflow_lines}行あふれています")
            messages.extend(prefix + ": " + w for w in result.warnings)
            if ingested is not None:
                messages.extend(prefix + ": " + w for w in ingested.warnings)
            if page["section"] == layout.IPPAN and ingested is not None:
                messages.extend(prefix + ": " + w for w in I.check_ippan(ingested.parts))
        records, _written = self._photo_records()
        messages.extend(f"{item.page_no}ページ（{item.section}）: {item.output_name} {item.warning}"
                        for item in records if item.warning)
        return messages

    def export(self) -> List[Path]:
        """全ページの Word・確認リスト・使用写真を書き出し、絶対パスを返す。"""
        # 過去の出力を残す。毎回独立したフォルダを作り、既存の Word を上書きしない。
        import uuid
        output = self.folder / "出力" / ("出力_" + uuid.uuid4().hex[:12])
        photo_output = output / "写真"
        photo_output.mkdir(parents=True, exist_ok=False)
        pages = []
        written_photos = []
        for page_data in self.pages:
            if "form" in page_data:
                pages.append(self.compose(page_data["no"]).page)
                continue
            if not page_data["source"] and not page_data.get("placed_photos"):
                box = to_box(self.geometry, Rect(0, 0, 1, 10))
                pages.append(dx.Page([dx.TextBox(box, [page_data["label"]],
                                                  dx.GOTHIC, 18.0, 25.2,
                                                  True, True, "区分名")]))
                continue
            result = self.compose(page_data["no"])
            pages.append(result.page)
        docx = (output / f"第{self.issue.number}号.docx").resolve()
        dx.write_docx(docx, self.geometry, pages)
        records, written_photos = self._photo_records(write_files=True,
                                                       output_folder=output)
        photo_docx = (output / "写真配置一覧.docx").resolve()
        photo_list.write_photo_list(photo_docx, records, self.geometry)
        checklist = (output / "確認リスト.txt").resolve()
        messages = self.check()
        checklist.write_text("\n".join(messages) + ("\n" if messages else "問題はありません。\n"),
                             encoding="utf-8")
        return [docx, checklist, photo_docx] + written_photos
