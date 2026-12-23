"""紙面を見るで直す（preview_edit.py と、画面の直す窓）のテスト。見本は架空の名前だけ。"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import edition  # noqa: E402
import ingest as I  # noqa: E402
import items  # noqa: E402
import layout  # noqa: E402
import preview_edit as P  # noqa: E402
import samples  # noqa: E402
from settings import Settings  # noqa: E402

try:
    import tkinter as tk
except ImportError:  # pragma: no cover
    tk = None


def _demo(folder: Path):
    issue = layout.Issue(999, 4, "令和8年4月30日")
    work = edition.Edition.create(folder, issue)
    work.settings = Settings(["見本 太郎", "見本 花子"], "見本 太郎", "見本広報委員会")
    data = items.default_data(issue)
    data["gyosei"] = {"title": "行政報告", "reports": [
        {"heading": "架空の防災事業", "body": "見本地区で架空の訓練を実施しました。"},
        {"heading": "架空の交流事業", "body": "見本会館で交流会を開きました。\n二つ目の段落です。"}]}
    data["committees"] = [
        {"committee": "架空総務委員会", "chair": "見本太郎",
         "reports": [{"reporter": "", "heading": "調査日", "body": "見本施設を調査しました。"}]}]
    data["questions"] = [
        {"member": "見本 太郎", "title": "架空の防災", "questions": [
            {"heading": "避難所の備え", "question": "備蓄の状況は。", "answer": "備えています。", "answerer": "見本課長"}]},
        {"member": "見本 花子", "title": "架空の子育て", "questions": [
            {"heading": "相談窓口", "question": "窓口は。", "answer": "設けます。", "answerer": "見本室長"}]}]
    data["last"].update({"editorial": "架空の編集後記です。"})
    work.save_items(data)
    return work, data


class FindItemTest(unittest.TestCase):
    def test_gyosei_finds_report_by_heading(self):
        parts = [I.Part("大見出し", "行政報告"), I.Part("中見出し", "架空の道路整備"), I.Part("本文", "a"),
                 I.Part("中見出し", "架空の防災"), I.Part("本文", "b")]
        data = {"gyosei": {"reports": [{"heading": "架空の道路整備"}, {"heading": "架空の防災"}]}}
        self.assertEqual(P.find_item(layout.GYOSEI, parts, data), 1)
        self.assertEqual(P.find_item(layout.GYOSEI, parts[:3], data), 0)

    def test_committee_skips_sub_heading(self):
        parts = [I.Part("大見出し", "閉会中の委員会活動報告"), I.Part("中見出し", "架空総務委員会"),
                 I.Part("中見出し", "調査日"), I.Part("本文", "a")]
        data = {"committees": [{"committee": "架空総務委員会", "body": "【見出し】調査日\na"}]}
        self.assertEqual(P.find_item(layout.IINKAI, parts, data), 0)

    def test_feature_by_title(self):
        parts = [I.Part("大見出し", "架空の特集A"), I.Part("本文", "a"), I.Part("大見出し", "架空の特集B")]
        data = {"features": [{"title": "架空の特集A"}, {"title": "架空の特集B"}]}
        self.assertEqual(P.find_item(layout.TOKUSHU, parts, data), 1)

    def test_same_heading_twice(self):
        parts = [I.Part("中見出し", "同じ題"), I.Part("本文", "a"), I.Part("中見出し", "同じ題"), I.Part("本文", "b")]
        data = {"gyosei": {"reports": [{"heading": "同じ題"}, {"heading": "同じ題"}]}}
        self.assertEqual(P.find_item(layout.GYOSEI, parts, data), 1)
        self.assertEqual(P.find_item(layout.GYOSEI, parts[:2], data), 0)

    def test_not_found_returns_none(self):
        data = {"gyosei": {"reports": [{"heading": "", "body": "本文だけ"}]}}
        self.assertIsNone(P.find_item(layout.GYOSEI, [I.Part("本文", "本文だけ")], data))

    def test_ippan_index(self):
        pages = [{"section": s} for s in (layout.COVER, layout.IPPAN, layout.IPPAN, layout.LAST)]
        self.assertEqual(P.ippan_index(pages, 3), 1)
        self.assertIsNone(P.ippan_index(pages, 1))

    def test_focus_line(self):
        self.assertEqual(P.focus_line("一行目。\n二つ目の段落です。", "　二つ目の段落です。"), 2)
        self.assertIsNone(P.focus_line("一行目。", "ない字"))

    def test_caption_from_filename(self):
        self.assertEqual(P.caption_from_filename("01_見本地区の防災訓練.jpg"), "見本地区の防災訓練")
        self.assertEqual(P.caption_from_filename("見本施設_2.JPG"), "見本施設")
        self.assertEqual(P.caption_from_filename("IMG_0027.PNG"), "IMG_0027")   # 日本語の無い名前は元のまま

    def test_section_parts_until_spans_pages(self):
        with tempfile.TemporaryDirectory() as temp:
            work, data = _demo(Path(temp) / "号")
            page = next(p["no"] for p in work.pages if p["section"] == layout.GYOSEI)
            parts = P.section_parts_until(work, page, None)
            self.assertIn("架空の交流事業", [part.text for part in parts])
            self.assertEqual(P.find_item(layout.GYOSEI, parts, data), 1)


def _load_app():
    loader = importlib.machinery.SourceFileLoader("app_for_preview_edit", str(ROOT / "app.pyw"))
    spec = importlib.util.spec_from_loader("app_for_preview_edit", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class PreviewEditWindowTest(unittest.TestCase):
    """画面を隠して App を動かし、直す窓から項目.json と紙面まで入ることを確かめる。"""

    def setUp(self):
        if tk is None:
            self.skipTest("tkinter がありません")
        try:
            self.root = tk.Tk()
        except tk.TclError:
            self.skipTest("画面を出せない環境です")
        self.root.withdraw()
        self.temp = tempfile.TemporaryDirectory()
        self.module = _load_app()
        self.module.RESUME_PATH = Path(self.temp.name) / "前回の続き.json"
        saved, sys.argv = sys.argv, ["app.pyw"]
        try:
            self.app = self.module.App(self.root)
        finally:
            sys.argv = saved
        self.app._big_window = lambda dialog: dialog.geometry("900x700")
        self.app.work, self.app.data = _demo(Path(self.temp.name) / "号")
        self.app.data = self.app.work.item_data()
        self.app.show(1)
        self.drawn = []

    def tearDown(self):
        self.root.destroy()
        self.temp.cleanup()

    def _dialog(self):
        self.root.update()
        return [w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel)][-1]

    def _find(self, widget, cls):
        found = []
        for child in widget.winfo_children():
            if child.winfo_class() == cls:
                found.append(child)
            found.extend(self._find(child, cls))
        return found

    def _press(self, dialog, text):
        next(b for b in self._find(dialog, "TButton") if b.cget("text") == text).invoke()

    def _page(self, section):
        return next(p["no"] for p in self.app.work.pages if p["section"] == section)

    def test_gyosei_text_edit_with_new_line(self):
        page = self._page(layout.GYOSEI)
        parts = self.app.work.parts(page)
        index = max(n for n, part in enumerate(parts) if "二つ目の段落" in part.text)
        opened = self.app._edit_on_preview(page, index, parts[index].text, self.root, lambda: self.drawn.append(1))
        self.assertTrue(opened)
        dialog = self._dialog()
        entry = self._find(dialog, "TEntry")[0]
        self.assertEqual(entry.get(), "架空の交流事業")   # 押した所の報告事項が開く
        body = self._find(dialog, "Text")[0]
        self.assertEqual(body.index("insert").split(".")[0], "2")   # 押した段落の行に合わせる
        body.delete("1.0", "end")
        body.insert("1.0", "直した一行目。\n改行した二行目。")
        self._press(dialog, "この内容にする")
        saved = self.app.work.item_data()["gyosei"]["reports"][1]
        self.assertEqual(saved["body"], "直した一行目。\n改行した二行目。")
        texts = [part.text for part in self.app.work.parts(page)]
        self.assertIn("改行した二行目。", texts)   # 紙面にも入る（改行は段落になる）
        self.assertEqual(self.drawn, [1])

    def test_last_page_form(self):
        page = self._page(layout.LAST)
        self.assertTrue(self.app._edit_on_preview(page, None, "", self.root, lambda: None))
        dialog = self._dialog()
        text = self._find(dialog, "Text")[0]
        text.delete("1.0", "end")
        text.insert("1.0", "直した編集後記。")
        self._press(dialog, "この内容にする")
        self.assertEqual(self.app.work.item_data()["last"]["editorial"], "直した編集後記。")

    def test_committee_opens_committee_window(self):
        page = self._page(layout.IINKAI)
        parts = self.app.work.parts(page)
        index = next(n for n, part in enumerate(parts) if part.text == "見本施設を調査しました。")
        self.assertTrue(self.app._edit_on_preview(page, index, parts[index].text, self.root, lambda: None))
        self.assertEqual(self._dialog().title(), "委員会報告を入力")

    def test_budget_is_not_handled_here(self):
        page = self.app.work.pages[0]["no"]   # 表紙は直せるので、決まった型でない区分を探す
        sections = [p for p in self.app.work.pages if p["section"] == layout.SHINGI]
        self.assertFalse(self.app._edit_on_preview(sections[0]["no"], None, "", self.root, lambda: None))
        self.assertTrue(page)


class InlineEditTest(PreviewEditWindowTest):
    """紙面の上に重ねた欄で、1 段落を直す。"""

    def setUp(self):
        super().setUp()
        self.app.root.winfo_screenheight = lambda: 900
        self.app.root.winfo_screenwidth = lambda: 1200

    def _open(self, section):
        self.app.step = self.app.SECTION_STEPS[section]
        page = self._page(section)
        self.app.preview_pages[self.app.step] = page
        self.app.list_selection = {}
        self.app.preview()
        dialog = self._dialog()
        dialog.geometry("1000x850")
        self.root.update()
        return dialog, page

    def _double_click(self, dialog, page, match):
        from grid import to_box
        paper = self._find(dialog, "Canvas")[0]
        corner = next(paper.coords(item) for item in paper.find_all()
                      if paper.type(item) == "rectangle" and paper.itemcget(item, "fill") == "white")
        ox, oy, right, _ = corner
        scale = (right - ox) / 595
        placements = self.app.work.compose(page).placements
        placement = next(p for p in placements if match(p.part))
        box = to_box(self.app.work.geometry, placement.rect)
        # ほかの部品と重ならない点を選ぶ（紙面を見るは、後ろに置いた部品から当たりを見る）
        point = None
        for fx in (0.5, 0.25, 0.75, 0.1, 0.9):
            for fy in (0.1, 0.3, 0.5, 0.7, 0.9):
                x, y = box.x + box.w * fx, box.y + box.h * fy
                first = next(p for p in reversed(placements)
                             if self.module._inside(to_box(self.app.work.geometry, p.rect), x, y))
                if first is placement:
                    point = (x, y)
                    break
            if point:
                break

        class Event:
            x = int(ox + point[0] * scale - paper.canvasx(0))
            y = int(oy + point[1] * scale - paper.canvasy(0))
        paper._double_click(Event())
        self.root.update()
        return self._find(dialog, "Text")

    def test_body_paragraph_with_new_line(self):
        dialog, page = self._open(layout.GYOSEI)
        boxes = self._double_click(dialog, page, lambda part: part.text == "二つ目の段落です。")
        self.assertEqual(len(boxes), 1)
        self.assertEqual(boxes[0].get("1.0", "end-1c"), "二つ目の段落です。")
        boxes[0].delete("1.0", "end")
        boxes[0].insert("1.0", "紙面で直した段落。")
        self._press(dialog, "改行")
        boxes[0].insert("end", "改行した段落。")
        self._press(dialog, "決定")
        self.assertEqual(self.app.work.item_data()["gyosei"]["reports"][1]["body"],
                         "見本会館で交流会を開きました。\n紙面で直した段落。\n改行した段落。")
        self.assertIn("改行した段落。", [part.text for part in self.app.work.parts(page)])
        self.assertEqual(self._find(dialog, "Text"), [])   # 欄は閉じる

    def test_answer_and_chair(self):
        dialog, page = self._open(layout.IPPAN)
        boxes = self._double_click(dialog, page, lambda part: part.kind == "答弁")
        self.assertEqual(boxes[0].get("1.0", "end-1c"), "備えています。")   # 「答　見本課長」は付けずに出す
        boxes[0].delete("1.0", "end")
        boxes[0].insert("1.0", "架空倉庫に備えています。")
        self._press(dialog, "決定")
        self.assertEqual(self.app.work.item_data()["questions"][0]["questions"][0]["answer"], "架空倉庫に備えています。")

    def test_chair_name_is_single_line(self):
        dialog, page = self._open(layout.IINKAI)
        boxes = self._double_click(dialog, page, lambda part: part.kind == "写真")   # 顔写真の枠をダブルクリック
        self.assertEqual(boxes[0].get("1.0", "end-1c"), "見本太郎")
        self.assertFalse(any(b.cget("text") == "改行" for b in self._find(dialog, "TButton")))
        boxes[0].delete("1.0", "end")
        boxes[0].insert("1.0", "見本\n次郎")
        self._press(dialog, "決定")
        self.assertEqual(self.app.work.item_data()["committees"][0]["chair"], "見本次郎")

    def test_fixed_heading_opens_window(self):
        """入力欄に無い字（決まった大見出し）は、紙面の欄ではなく直す窓を開く。"""
        dialog, page = self._open(layout.IPPAN)
        self._double_click(dialog, page, lambda part: part.text.startswith("一般質問に"))
        opened = [w for w in dialog.winfo_children() if isinstance(w, tk.Toplevel)]   # 紙面を見るの手前に開く
        self.assertEqual([w.title() for w in opened], ["一般質問を入力"])


class RemovePhotoKeepsTest(unittest.TestCase):
    def test_removed_face_frame_stays_removed_after_saving_again(self):
        """紙面で消した顔写真の枠は、保存し直しても消えたまま。"""
        with tempfile.TemporaryDirectory() as temp:
            work, data = _demo(Path(temp) / "号")
            page = next(p["no"] for p in work.pages if p["section"] == layout.IINKAI)
            frame = next(n for n, part in enumerate(work.parts(page)) if part.kind == "写真")
            work.remove_photo(page, frame)
            work.save_items(work.item_data())
            self.assertTrue(work._overrides(work._page(page))[frame]["removed"])
            self.assertFalse(any(p.part.kind == "写真" for p in work.compose(page).placements))


if __name__ == "__main__":
    unittest.main()
