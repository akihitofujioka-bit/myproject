import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dropfiles  # noqa: E402
import edition  # noqa: E402
import layout  # noqa: E402
import samples  # noqa: E402
import sources  # noqa: E402


class WordArticlesTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.docx = samples.make_gyosei_two_photos_docx(self.root / "架空の行政報告.docx")

    def tearDown(self):
        self.temp.cleanup()

    def test_headings_split_articles(self):
        parsed = sources.read_word_articles(self.docx)
        self.assertEqual([a["heading"] for a in parsed["articles"]], ["交流施設の整備", "防災訓練を実施"])
        self.assertIn("交流施設の工事", parsed["articles"][0]["body"])
        # 写真の後ろの本文も、文字を落とさず同じ記事に入る
        self.assertIn("参加者から寄せられた意見", parsed["articles"][1]["body"])
        self.assertEqual(parsed["titles"], ["町の取り組みを報告します"])
        self.assertEqual(len(parsed["photos"]), 2)

    def test_not_word_is_rejected(self):
        text = self.root / "原稿.txt"
        text.write_text("本文", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Word"):
            sources.read_word_articles(text)

    def test_import_copies_original_and_photos_without_changing_source(self):
        before = hashlib.sha256(self.docx.read_bytes()).hexdigest()
        work = edition.Edition.create(self.root / "第999号", layout.Issue(999, 4))
        first = work.import_word_articles(self.docx, "行政報告")
        second = work.import_word_articles(self.docx, "行政報告")
        self.assertEqual(hashlib.sha256(self.docx.read_bytes()).hexdigest(), before)
        self.assertTrue(Path(first["copy_path"]).is_file())
        names = [p["file"] for p in first["photos"] + second["photos"]]
        self.assertEqual(len(set(names)), 4)          # 2 回読んでも上書きしない
        self.assertTrue(all((work.folder / "写真" / n).is_file() for n in names))
        self.assertTrue(all(n.startswith("行政報告_Word_") for n in names))


class CommitteeWordTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.docx = samples.make_committee_docx(Path(self.temp.name) / "架空の委員会報告.docx")

    def tearDown(self):
        self.temp.cleanup()

    def test_lines_are_assigned_to_chair_and_reporters(self):
        """委員長名・報告者名の書いてある Word を、委員会ごと・報告者ごとに割り振る。"""
        lines = sources.committee_lines(sources.read_word_articles(self.docx))
        roles = {line["text"]: line["role"] for line in lines}
        self.assertEqual(roles["閉会中の委員会活動報告"], "入れない")
        self.assertEqual(roles["架空総務常任委員会"], "委員会名")
        self.assertEqual(roles["委員長　見本太郎"], "委員長名")
        self.assertEqual(roles["見本施設を国・県にも要望"], "記事の見出し")
        self.assertEqual(roles["架空総務課長　見本一郎"], "報告者")
        self.assertEqual(roles["国会議員など"], "本文")
        self.assertEqual(roles["所感"], "小見出し")
        self.assertEqual(roles["報告者：架空建設課長"], "報告者")
        committees = sources.build_committees(lines)
        self.assertEqual(committees, [
            {"committee": "架空総務常任委員会", "chair": "見本太郎", "heading": "見本施設を国・県にも要望",
             "reports": [{"reporter": "架空総務課長　見本一郎", "heading": "",
                          "body": "見本施設の整備の進み具合を説明しました。\n国会議員など"},
                         {"reporter": "", "heading": "所感", "body": "今後も見守っていきます。"}]},
            {"committee": "架空産業厚生常任委員会", "chair": "見本花子", "heading": "",
             "reports": [{"reporter": "架空建設課長", "heading": "",
                          "body": "見本農園の取り組みを説明しました。"}]}])

    def test_person_can_change_assignment(self):
        """確認の窓で割り振りを直すと、そのとおりに入る（字は捨てない）。"""
        lines = sources.committee_lines(sources.read_word_articles(self.docx))
        for line in lines:
            if line["text"] == "国会議員など":
                line["role"] = "報告者"
        committees = sources.build_committees(lines)
        self.assertEqual([r["reporter"] for r in committees[0]["reports"]][:2],
                         ["架空総務課長　見本一郎", "国会議員など"])

    def test_kacho_line_is_reporter(self):
        self.assertEqual(sources.guess_committee_role("本文", "架空建設課長より報告"), "報告者")
        # 名前が前の書き方（「山田建設課長」）も報告者
        for text in ("見本建設課長", "見本　建設課長", "（見本建設課長）"):
            self.assertEqual(sources.guess_committee_role("本文", text), "報告者", text)
        self.assertEqual(sources.guess_committee_role("本文", "架空総務課長から説明がありました。"), "本文")

    def test_secondary_chair_is_not_chair(self):
        self.assertEqual(sources.guess_committee_role("本文", "副委員長　見本"), "本文")
        self.assertEqual(sources.committee_chair_name("見本 太郎委員長"), "見本 太郎")


class DropFilesTest(unittest.TestCase):
    @unittest.skipIf(sys.platform == "win32", "Windows では実際の画面で確かめる")
    def test_other_platforms_do_nothing(self):
        self.assertFalse(dropfiles.enable(object(), lambda paths: None))


if __name__ == "__main__":
    unittest.main()


class CoverCaptionTest(unittest.TestCase):
    def test_cover_caption_survives_placing_photo(self):
        # 表紙の手順で入れた写真の説明が、写真を置いても消えない。
        import items
        import samples as s
        from grid import Rect
        with tempfile.TemporaryDirectory() as folder:
            work = edition.Edition.create(Path(folder) / "第999号", layout.Issue(999, 4, "令和8年4月30日"))
            data = items.default_data(work.issue)
            data["cover"]["photo_caption"] = "架空の春まつり"
            work.save_items(data)
            (work.folder / "写真" / "表紙.png").write_bytes(s._png(1200, 800))
            data = work.item_data()
            data["cover"]["photo"] = work.set_cover_photo(work.folder / "写真" / "表紙.png",
                                                          data["cover"]["photo_caption"])
            work.save_items(data)
            texts = [line for item in work.compose(1).page.items
                     for line in getattr(item, "lines", []) or []]
            self.assertIn("架空の春まつり", texts)
