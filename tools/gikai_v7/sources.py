"""Word・メール・手書き原稿の受付と、確認用 Word の作成。"""

from __future__ import annotations

import datetime
import re
import shutil
import unicodedata
import zipfile
from pathlib import Path
from typing import Iterable, List, Tuple
from xml.sax.saxutils import escape

import ingest
import items


HEADER = re.compile(r"^\s*(From|Sent|Subject|To|Cc|件名|差出人|送信日時|宛先)\s*[:：]", re.I)
QUOTE = re.compile(r"^\s*>")
SIGNATURE = re.compile(r"^\s*--\s*$")


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    number = 2
    while True:
        candidate = path.with_name(f"{path.stem}_{number}{path.suffix}")
        if not candidate.exists():
            return candidate
        number += 1


def _safe_name(value: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", str(value or "不明").strip()) or "不明"


def archive_file(source, issue_folder, prefix: str = "") -> Path:
    """受け取ったファイルを元のまま、時刻付きの別名で複製する。"""
    source = Path(source)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    folder = Path(issue_folder) / "受け取った原稿"
    folder.mkdir(parents=True, exist_ok=True)
    stem = (_safe_name(prefix) + "_" if prefix else "") + source.stem
    target = _unique(folder / f"{stem}_{stamp}{source.suffix.lower()}")
    shutil.copy2(str(source), str(target))
    return target.resolve()


def read_word(path) -> dict:
    """Word から文字だけを読み、「まとめて貼る」と同じ規則で分ける。"""
    source = Path(path)
    suffix = source.suffix.lower()
    if suffix == ".docx":
        data = ingest.read_docx(source)
    elif suffix == ".doc":
        data = ingest.read_doc(source)
    else:
        raise ValueError("Word ファイル(.docx または .doc)を選んでください。")
    text = "\n".join(paragraph.text for paragraph in data.paragraphs if paragraph.text)
    parsed = items.parse_bulk(text)
    parsed["text"] = text
    parsed["warnings"] = list(data.warnings)
    return parsed


def read_word_articles(path) -> dict:
    """行政報告・委員会報告・特集の Word を、見出しと本文の組に分ける。

    中見出しごとに 1 件にする。大見出しは欄で決めるので本文には入れず、題の候補として返す。
    Word に貼られた写真は images に入れて返す（紙面には自動で置かない）。文字は削らない。
    """
    source = Path(path)
    if source.suffix.lower() not in (".docx", ".doc"):
        raise ValueError("Word ファイル(.docx または .doc)を選んでください。")
    result = ingest.ingest(source)
    articles: List[dict] = []
    titles: List[str] = []
    photos: List[Tuple[str, bytes, str]] = []
    lines: List[Tuple[str, str]] = []   # (部品の種類, 文) 委員会報告で行ごとに割り振るため
    for index, part in enumerate(result.parts):
        if part.text and part.kind not in ("写真", "写真説明", "空き行", "次段"):
            lines.append((part.kind, part.text))
        if part.kind == "大見出し":
            titles.append(part.text)
        elif part.kind == "中見出し":
            articles.append({"heading": part.text, "body": ""})
        elif part.kind == "写真":
            caption = ""
            if index + 1 < len(result.parts) and result.parts[index + 1].kind == "写真説明":
                caption = result.parts[index + 1].text
            data = result.images.get(part.image or "")
            if data:
                photos.append((part.image, data, caption))
        elif part.kind in ("写真説明", "空き行", "次段"):
            continue
        elif part.text:
            if not articles:
                articles.append({"heading": "", "body": ""})
            body = articles[-1]["body"]
            articles[-1]["body"] = (body + "\n" + part.text) if body else part.text
    return {"articles": articles, "titles": titles, "photos": photos, "lines": lines,
            "warnings": list(result.warnings)}


# ---------------------------------------------------------------- 委員会報告の Word

COMMITTEE_ROLES = ("委員会名", "委員長名", "記事の見出し", "報告者", "小見出し", "本文", "入れない")
_SPACES = re.compile(r"[\s\u3000]+")
_CHAIR = re.compile(r"^(?:委員長[\s\u3000]*[:：]?[\s\u3000]*(?P<after>.+)|(?P<before>.+?)[\s\u3000]*委員長)$")
_REPORTER_LABEL = re.compile(r"^(?:報告者|説明者|報告)[\s\u3000]*[:：][\s\u3000]*(?P<rest>.+)$")
# 報告する職員の役職（「総務課長　山田太郎」「建設課長」「教育次長」など）
_REPORTER_ROLE = re.compile(r"^[^\s\u3000。、]{1,12}?(?:課長|室長|局長|次長|所長|参事|主幹|課長補佐|係長|園長|館長|教育長|副村長|村長|会計管理者)"
                            r"(?:[\s\u3000]+[^\s\u3000。、]{1,6}(?:[\s\u3000][^\s\u3000。、]{1,6})?)?$")


def _strip_brackets(text: str) -> str:
    return text.strip().strip("（）()【】〔〕[]「」").strip()


def committee_chair_name(text: str) -> str:
    """「委員長　山田太郎」「山田太郎委員長」などから名前だけを取り出す。名前が無ければ空。"""
    value = _strip_brackets(text)
    match = _CHAIR.match(value)
    if not match:
        return value
    name = (match.group("after") or match.group("before") or "").strip()
    return name.rstrip("：:").strip()


def committee_reporter_text(text: str) -> str:
    """「報告者：総務課長　山田」の「報告者：」を外す。"""
    value = _strip_brackets(text)
    match = _REPORTER_LABEL.match(value)
    return match.group("rest").strip() if match else value


def guess_committee_role(kind: str, text: str) -> str:
    """委員会報告の Word の 1 行が、委員会名・委員長名・報告者・小見出し・本文のどれかを推し量る。

    人が確認の窓で直せるので、迷うものは本文にする（字を捨てない）。
    """
    value = _strip_brackets(text)
    short = len(value) <= 25 and not value.endswith(("。", "、"))
    if not value:
        return "入れない"
    if short and value.endswith("委員会") and "委員長" not in value:
        return "委員会名"
    if value.replace("　", "").startswith("閉会中の委員会"):
        return "入れない"   # ページの大見出しは決まっている
    if short and _CHAIR.match(value) and "委員会" not in value and "副委員長" not in value:
        return "委員長名"
    if short and (_REPORTER_LABEL.match(value) or _REPORTER_ROLE.match(value)):
        return "報告者"
    if items.is_reporter_line(value):
        return "報告者"   # 「課長」が付いた行は報告者（文の途中で「。」で終わるものは除く）
    if kind in ("大見出し", "中見出し"):
        return "小見出し"
    return "本文"


def committee_lines(parsed: dict) -> List[dict]:
    """読み込んだ Word の行に、割り振りの候補を付けた一覧 [{text, role}]。"""
    result = [{"text": text, "role": guess_committee_role(kind, text)}
              for kind, text in parsed.get("lines", [])]
    # 委員会名のあと、報告者や本文より前にある最初の見出しは、記事の見出し（委員会名の次に入る）
    waiting = False
    for line in result:
        if line["role"] == "委員会名":
            waiting = True
        elif line["role"] == "小見出し" and waiting:
            line["role"] = "記事の見出し"
            waiting = False
        elif line["role"] in ("報告者", "本文"):
            waiting = False
    return result


def build_committees(lines: Iterable[dict], default_name: str = "") -> List[dict]:
    """割り振った行から、委員会報告の項目（委員会名・委員長名・報告者ごとのまとまり）を作る。

    「委員会名」の行から新しい委員会が始まる。「報告者」の行から新しいまとまりが始まり、
    「小見出し」は、そのまとまりにまだ本文が無ければ同じまとまりの小見出し、あれば新しいまとまりにする。
    """
    committees: List[dict] = []

    def current() -> dict:
        if not committees:
            committees.append({"committee": default_name, "chair": "", "heading": "", "reports": []})
        return committees[-1]

    def section(committee: dict, new: bool = False) -> dict:
        if new or not committee["reports"]:
            committee["reports"].append({"reporter": "", "heading": "", "body": ""})
        return committee["reports"][-1]

    for line in lines:
        role, text = line.get("role", "本文"), str(line.get("text", "")).strip()
        if not text or role == "入れない":
            continue
        if role == "委員会名":
            committees.append({"committee": _strip_brackets(text), "chair": "", "heading": "", "reports": []})
        elif role == "委員長名":
            current()["chair"] = committee_chair_name(text)
        elif role == "記事の見出し":
            committee = current()
            committee["heading"] = (committee["heading"] + "　" + _strip_brackets(text)).strip("　")
        elif role == "報告者":
            committee = current()
            last = committee["reports"][-1] if committee["reports"] else None
            if last is not None and not last["reporter"] and not last["body"]:
                last["reporter"] = committee_reporter_text(text)   # 小見出しのすぐ後の報告者は同じまとまり
            else:
                section(committee, new=True)["reporter"] = committee_reporter_text(text)
        elif role == "小見出し":
            committee = current()
            last = committee["reports"][-1] if committee["reports"] else None
            if last is not None and not last["heading"] and not last["body"]:
                last["heading"] = _strip_brackets(text)
            else:
                section(committee, new=True)["heading"] = _strip_brackets(text)
        else:
            target = section(current())
            target["body"] = (target["body"] + "\n" + text) if target["body"] else text
    return committees


def email_candidates(text: str) -> List[dict]:
    """外す候補を行番号・理由付きで返す。本文は変更しない。"""
    result = []
    signature = False
    for number, line in enumerate(str(text or "").splitlines(), 1):
        reason = ""
        if signature:
            reason = "署名（-- より下）"
        elif SIGNATURE.match(line):
            signature = True
            reason = "署名の区切り"
        elif QUOTE.match(line):
            reason = "引用行（> で開始）"
        elif HEADER.match(line):
            reason = "メールのヘッダ行"
        if reason:
            result.append({"line": number, "text": line, "reason": reason})
    return result


def _normalize_line(line: str) -> str:
    # 半角カナの並びだけを全角へ直し、元からある全角空白や英字は保つ。
    value = re.sub(r"[\uFF61-\uFF9F]+",
                   lambda match: unicodedata.normalize("NFKC", match.group(0)), line)
    value = re.sub(r"^ +", lambda m: "　" * len(m.group(0)), value)
    return ingest.normalize_numbers(value)


def prepare_email(text: str, excluded_lines: Iterable[int] = ()) -> dict:
    """選ばれた候補だけを外し、文中改行をつないで取込前の結果を返す。"""
    excluded = {int(value) for value in excluded_lines}
    lines = [_normalize_line(line.rstrip()) for number, line in enumerate(str(text or "").splitlines(), 1)
             if number not in excluded]
    joined: List[str] = []
    for line in lines:
        if not joined:
            joined.append(line)
            continue
        previous = joined[-1]
        current_qa = bool(ingest.QA_LINE.match(line.strip()))
        previous_qa = bool(ingest.QA_LINE.match(previous.strip()))
        if line and previous and not current_qa and not previous_qa:
            joined[-1] = previous + line.lstrip("　 ")
        else:
            joined.append(line)
    cleaned = "\n".join(joined).strip()
    parsed = items.parse_bulk(cleaned)
    return {"original": str(text or ""), "cleaned": cleaned,
            "candidates": email_candidates(text), **parsed}


def save_email_original(text: str, issue_folder, member: str) -> Path:
    """貼られた元メール本文を新規保存する。"""
    folder = Path(issue_folder) / "受け取った原稿"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    target = _unique(folder / f"メール_{_safe_name(member)}_{stamp}.txt")
    target.write_text(str(text or ""), encoding="utf-8")
    return target.resolve()


def reception_status(members: Iterable[str], questions: Iterable[dict]) -> List[dict]:
    """名簿の全員について受付状況を返す。"""
    by_member = {str(value.get("member", "")).strip(): value for value in questions or []}
    output = []
    for member in members:
        value = by_member.get(str(member).strip())
        if not value:
            status = "未着"
        elif str(value.get("confirmed", "未")) == "済":
            status = "確認済み"
        elif value.get("questions") or value.get("qa_bulk"):
            status = "議員確認待ち"
        else:
            status = "入力中"
        output.append({"member": str(member), "status": status})
    return output


def _paragraph(text: str, bold: bool = False, size: int = 22) -> str:
    value = escape(str(text or ""))
    bold_xml = "<w:b/>" if bold else ""
    return (f'<w:p><w:pPr><w:spacing w:after="160" w:line="420" w:lineRule="atLeast"/></w:pPr>'
            f'<w:r><w:rPr>{bold_xml}<w:sz w:val="{size}"/><w:szCs w:val="{size}"/>'
            '<w:rFonts w:eastAsia="ＭＳ 明朝"/></w:rPr>'
            f'<w:t xml:space="preserve">{value}</w:t></w:r></w:p>')


def write_confirmation(path, people: Iterable[dict]) -> Path:
    """赤ペン確認用の横書き普通 Word を新規作成する。"""
    target = Path(path)
    if target.suffix.lower() != ".docx":
        target = target.with_suffix(".docx")
    target = _unique(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    body = []
    for person_no, person in enumerate(people or []):
        if person_no:
            body.append('<w:p><w:r><w:br w:type="page"/></w:r></w:p>')
        body.append(_paragraph("一般質問 確認用", True, 28))
        body.append(_paragraph(str(person.get("member") or "（議員名）") + " 議員", True, 24))
        questions = person.get("questions") or items.parse_bulk(person.get("qa_bulk", ""))["questions"]
        for number, qa in enumerate(questions, 1):
            body.append(_paragraph(f"{number}. {qa.get('heading', '')}", True, 24))
            if qa.get("heading_answer"):
                body.append(_paragraph("（見出しの答）" + str(qa.get("heading_answer")), True, 22))
            # 紙面と同じく「質問　本文」、「答弁　答弁者」のあと行を変えて答弁の本文
            body.append(_paragraph("質問　" + str(qa.get("question", ""))))
            body.append(_paragraph("答弁　" + str(qa.get("answerer", "")), True))
            body.append(_paragraph(str(qa.get("answer", ""))))
    return _write_simple_docx(target, body)



def _write_simple_docx(target: Path, body: list) -> Path:
    """段落の XML を並べた、横書きの普通の Word を新しく作る（同じ名前のファイルは上書きしない）。"""
    document = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
                + "".join(body) + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
                '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134"/></w:sectPr>'
                '</w:body></w:document>')
    content_types = ('<?xml version="1.0" encoding="UTF-8"?>'
                     '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                     '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                     '<Default Extension="xml" ContentType="application/xml"/>'
                     '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                     '</Types>')
    rels = ('<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            '</Relationships>')
    with zipfile.ZipFile(str(target), "x", zipfile.ZIP_DEFLATED) as package:
        package.writestr("[Content_Types].xml", content_types)
        package.writestr("_rels/.rels", rels)
        package.writestr("word/document.xml", document)
    return target.resolve()


MANUSCRIPT_GUIDE = (
    "この用紙に一般質問の原稿を書いて、議会事務局へ出してください。",
    "・質問ごとに、（見出し）（見出しの答）質問・答弁 の順で書きます。質問は4つまでです。",
    "・（見出し）には、大まかな質問を短く書きます（紙面では青い字の見出しになります）。",
    "・（見出しの答）には、それに対する答を短く書きます（見出しの2行目になります）。",
    "・「質問」のあとに全角の空きを入れて、質問の本文を書きます。",
    "・「答弁」のあとに全角の空きを入れて答弁した人（村長・教育長など）を書き、次の行から答弁の本文を書きます。",
    "・同じ質問の中で再質問・再答弁をしたときは、「質問」「答弁」をくり返して書きます（（見出し）は書きません）。",
    "・「（見出し）」などの印の言葉は消さずに残してください。印の後ろの見本の文は書きかえてください。",
)


def write_manuscript_template(path) -> Path:
    """議員に配る一般質問の原稿のひな形（書き方の説明と、書き込む見本）を新しく作る。"""
    target = Path(path)
    if target.suffix.lower() != ".docx":
        target = target.with_suffix(".docx")
    target = _unique(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    body = [_paragraph("一般質問　原稿", True, 32), _paragraph("議員名　", True, 24)]
    body.extend(_paragraph(line, False, 20) for line in MANUSCRIPT_GUIDE)
    for number in range(1, 5):
        body.append(_paragraph(""))
        body.append(_paragraph(f"―――― {number}番目の質問 ――――", True, 22))
        body.append(_paragraph("（見出し）ここに大まかな質問を書きます"))
        body.append(_paragraph("（見出しの答）ここにその答を書きます"))
        body.append(_paragraph("質問　ここに質問の本文を書きます。"))
        body.append(_paragraph("答弁　村長"))
        body.append(_paragraph("　ここに答弁の本文を書きます。"))
    return _write_simple_docx(target, body)
