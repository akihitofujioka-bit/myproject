"""審議したことの手順の画面のテスト（窓は画面に出さない）。名前と内容はすべて架空。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

try:
    import tkinter as tk
except ImportError:   # pragma: no cover
    tk = None

import edition  # noqa: E402
import layout  # noqa: E402
import samples  # noqa: E402
from test_app_start import _load_app  # noqa: E402


def _find(widget, cls):
    found = [widget] if widget.winfo_class() == cls else []
    for child in widget.winfo_children():
        found += _find(child, cls)
    return found


class ShingiStepTest(unittest.TestCase):
    def setUp(self):
        if tk is None:
            self.skipTest("tkinter がありません")
        try:
            self.root = tk.Tk()
        except tk.TclError:
            self.skipTest("画面を出せない環境です")
        self.root.withdraw()
        self.temp = tempfile.TemporaryDirectory()
        folder = Path(self.temp.name)
        self.app_module = _load_app()
        self.saved_argv = sys.argv
        sys.argv = ["app.pyw"]
        self.app_module.RESUME_PATH = folder / "前回の続き.json"
        self.app = self.app_module.App(self.root)
        self.app._big_window = lambda dialog: dialog.withdraw()
        self.app.work = edition.Edition.create(folder / "号", layout.Issue(998, 1, "令和9年1月31日"))
        self.app.work.save_settings(samples.SAMPLE_MEMBERS, samples.SAMPLE_MEMBERS[-1])
        self.app.data = self.app.work.item_data()
        self.step = self.app_module.guide.STEPS.index("審議したこと")

    def tearDown(self):
        sys.argv = self.saved_argv
        self.root.destroy()
        self.temp.cleanup()

    def fit_text(self):
        return [str(w.cget("text")) for w in _find(self.app.inner, "TLabel")
                if "入って" in str(w.cget("text")) or "入りません" in str(w.cget("text"))]

    def dialog(self):
        return next(w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel))

    def test_fit_message_updates_after_adding_bill(self):
        self.app.show(self.step)
        self.assertIn("入っています", self.fit_text()[0])
        add = next(b for b in _find(self.app.inner, "TButton") if b.cget("text") == "＋追加")
        add.invoke()
        top = self.dialog()
        texts = _find(top, "Text")
        # 説明の欄は隠れていて、ボタンだけがある
        self.assertTrue(any(b.cget("text") == "＋説明を入れる" for b in _find(top, "TButton")))
        self.assertEqual(sum(1 for t in texts if not t.master.winfo_manager()), 1)   # 隠れている欄は 1 つ
        qa = [t for t in texts if t.master.winfo_manager()][-1]
        qa.insert("1.0", "\n".join(f"問　{'架空の質問' * 8}\n答　{'架空の答弁' * 8}" for _ in range(40)))
        next(b for b in _find(top, "TButton") if b.cget("text") == "この内容にする").invoke()
        bill = self.app.data["shingi"]["bills"][0]
        self.assertEqual(bill["description"], "")
        self.assertTrue(any("入りません" in text for text in self.fit_text()), self.fit_text())

    def test_description_shown_when_it_has_text(self):
        self.app.data["shingi"]["bills"] = [{"title": "架空", "description": "架空の説明。", "qa_bulk": ""}]
        self.app.show(self.step)
        listing = _find(self.app.inner, "Listbox")[0]
        listing.selection_set(0)
        next(b for b in _find(self.app.inner, "TButton") if b.cget("text") == "編集").invoke()
        top = self.dialog()
        self.assertFalse(any(b.cget("text") == "＋説明を入れる" for b in _find(top, "TButton")))
        self.assertTrue(any(t.get("1.0", "end-1c") == "架空の説明。" for t in _find(top, "Text")))

    def test_reveal_description(self):
        self.app.show(self.step)
        next(b for b in _find(self.app.inner, "TButton") if b.cget("text") == "＋追加").invoke()
        top = self.dialog()
        next(b for b in _find(top, "TButton") if b.cget("text") == "＋説明を入れる").invoke()
        self.assertFalse(any(b.cget("text") == "＋説明を入れる" for b in _find(top, "TButton")))
        texts = _find(top, "Text")
        self.assertTrue(all(t.master.winfo_manager() for t in texts))   # 説明の欄も出た
        texts[0].insert("1.0", "架空の説明。")
        next(b for b in _find(top, "TButton") if b.cget("text") == "この内容にする").invoke()
        self.assertEqual(self.app.data["shingi"]["bills"][0]["description"], "架空の説明。")


if __name__ == "__main__":
    unittest.main()
