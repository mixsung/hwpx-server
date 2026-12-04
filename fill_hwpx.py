"""HWPX 템플릿의 {{자리표시자}}를 값으로 채워 새 .hwpx 파일을 만든다. (1단계)

    pip install lxml
    python fill_hwpx.py template.hwpx values.json -o out/

values.json 예시:
    {"제목": "업무일지", "날짜": "2026-12-04", "작성자": "홍길동",
     "소제목": "오늘 한 일", "본문": "첫째 줄\n둘째 줄"}

핵심 아이디어
- HWPX = ZIP 컨테이너 + XML(OWPML, KS X 6101). 본문은 Contents/section*.xml에 있다.
- 문자열 치환이 아니라 XML 트리(tree)를 고친다. 그래야 &, < 같은 문자가
  자동으로 이스케이프(escape)되고, 여러 줄 값을 문단 복제로 처리할 수 있다.
- 2단계(LLM)와 3단계(디스코드 봇)에서 그대로 가져다 쓸 수 있도록
  fill_template()와 make_filename()은 파일 I/O 없이 bytes/str만 다룬다.
"""
from __future__ import annotations

import argparse
import copy
import io
import json
import random
import re
import sys
import unicodedata
import zipfile
from datetime import date
from pathlib import Path

from lxml import etree

HP = "http://www.hancom.co.kr/hwpml/2011/paragraph"
OPF = "http://www.idpf.org/2007/opf/"
NS = {"hp": HP}

PLACEHOLDER = re.compile(r"\{\{\s*([^{}\s]+)\s*\}\}")
SECTION_RE = re.compile(r"^Contents/section\d+\.xml$")
# XML 1.0이 허용하지 않는 제어 문자 (탭 \t, 줄바꿈 \n, \r 은 제외)
INVALID_XML_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
# 윈도우 파일명 금지 문자 + 제어 문자
FORBIDDEN_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


class TemplateError(Exception):
    """템플릿이나 입력값이 잘못됐을 때. 메시지는 사용자에게 그대로 보여줄 수 있게 쓴다."""


# ---------------------------------------------------------------------------
# 값 정리
# ---------------------------------------------------------------------------
def clean_value(text: str) -> str:
    """NFC 정규화 + XML에 넣을 수 없는 문자 제거."""
    text = unicodedata.normalize("NFC", str(text))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = INVALID_XML_CHARS.sub("", text)
    return text.replace("\t", " ")


# ---------------------------------------------------------------------------
# 문단(paragraph) 다루기
# ---------------------------------------------------------------------------
def _own_text_nodes(p):
    """문단 '자신'의 글자 조각들을 (요소, 'text'|'tail') 쌍으로 돌려준다.

    - p.itertext()를 쓰지 않는 이유: 문단 안에 표(hp:tbl)가 있으면 셀 속 문단의
      글자까지 섞여 나온다. 셀 속 문단은 root.iter()가 따로 방문한다.
    - hp:t 안에 <hp:tab/> 같은 자식이 있으면 글자가 t.text와 child.tail로 나뉜다.
    """
    for t in p.findall("hp:run/hp:t", NS):
        yield t, "text"
        for child in t:
            yield child, "tail"


def _paragraph_text(p) -> str:
    return "".join(getattr(node, attr) or "" for node, attr in _own_text_nodes(p))


def _keys_in_paragraph(p) -> list[str]:
    """문단에서 찾은 자리표시자 키 목록. run이 쪼개진 자리표시자는 오류로 알린다."""
    whole = _paragraph_text(p)
    keys_whole = PLACEHOLDER.findall(whole)

    keys_pieces: list[str] = []
    for node, attr in _own_text_nodes(p):
        keys_pieces += PLACEHOLDER.findall(getattr(node, attr) or "")

    if sorted(keys_whole) != sorted(keys_pieces):
        raise TemplateError(
            "자리표시자가 여러 조각(run)으로 쪼개져 있습니다: "
            f"{whole!r}\n"
            "→ 한글에서 해당 자리표시자를 지우고, 서식 변경 없이 한 번에 다시 입력하세요."
        )
    return keys_whole


def _replace_in_paragraph(p, mapping: dict[str, str]) -> None:
    for node, attr in _own_text_nodes(p):
        s = getattr(node, attr)
        if s and "{{" in s:
            setattr(node, attr, PLACEHOLDER.sub(lambda m: mapping[m.group(1)], s))
    # hp:linesegarray는 한글이 계산해 둔 '줄 배치 캐시'다. 글자가 바뀌면 낡은 값이
    # 되므로 지워서 한글이 파일을 열 때 다시 계산하게 한다.
    for lsa in p.findall("hp:linesegarray", NS):
        p.remove(lsa)


def _new_paragraph_id(used: set[str]) -> str:
    while True:
        pid = str(random.randint(1, 2**31 - 1))
        if pid not in used:
            used.add(pid)
            return pid


def _clone_for_line(p, used_ids: set[str]):
    """여러 줄 값을 위해 문단을 복제한다. 구역 설정은 첫 문단에만 있어야 하므로 뺀다."""
    clone = copy.deepcopy(p)
    # 복제본에는 글자(hp:t)만 남긴다. 그래야 hp:secPr(용지·여백 등 구역 설정), hp:ctrl(단 설정),
    # 그림(hp:pic, 예: 서명)이 줄 수만큼 복제되는 사고가 없다.
    for run in clone.findall("hp:run", NS):
        for child in list(run):
            if child.tag != f"{{{HP}}}t":
                run.remove(child)
    clone.set("id", _new_paragraph_id(used_ids))
    return clone


# ---------------------------------------------------------------------------
# 핵심 함수
# ---------------------------------------------------------------------------
def _open_template(template: bytes):
    """ZIP을 열고 본문 구역(section) XML들을 파싱해서 돌려준다."""
    try:
        src = zipfile.ZipFile(io.BytesIO(template))
    except zipfile.BadZipFile:
        raise TemplateError("ZIP 형식이 아닙니다. .hwp(구형 바이너리)가 아니라 .hwpx 템플릿을 쓰세요.")

    names = src.namelist()
    if "mimetype" not in names or src.read("mimetype").strip() != b"application/hwp+zip":
        raise TemplateError("HWPX 파일이 아닙니다 (mimetype 확인 실패).")
    section_names = [n for n in names if SECTION_RE.match(n)]
    if not section_names:
        raise TemplateError("본문(Contents/section*.xml)을 찾을 수 없습니다.")
    return src, {n: etree.fromstring(src.read(n)) for n in section_names}


def _cell_text(tc) -> str:
    return " ".join(_paragraph_text(p) for p in tc.findall("hp:subList/hp:p", NS)).strip()


def _describe_location(p, table_no: dict) -> str:
    """문단이 표 안에 있으면 '표1 2행 2열 (왼쪽 칸: 작성자)'처럼 사람이 읽을 위치를 만든다."""
    tc = next((a for a in p.iterancestors(f"{{{HP}}}tc")), None)
    if tc is None:
        return "본문"
    tbl = next(tc.iterancestors(f"{{{HP}}}tbl"))
    addr = tc.find("hp:cellAddr", NS)
    row, col = int(addr.get("rowAddr")), int(addr.get("colAddr"))
    # 같은 행에서 바로 왼쪽에 있는 칸 = 보통 항목명
    left = None
    for other in tbl.iterfind("hp:tr/hp:tc", NS):
        a = other.find("hp:cellAddr", NS)
        if int(a.get("rowAddr")) == row and int(a.get("colAddr")) < col:
            if left is None or int(a.get("colAddr")) > int(left.find("hp:cellAddr", NS).get("colAddr")):
                left = other
    where = f"표{table_no[tbl]} {row + 1}행 {col + 1}열"
    if left is not None and _cell_text(left):
        where += f" (왼쪽 칸: {_cell_text(left)[:20]})"
    return where


def inspect_template(template: bytes) -> list[tuple[str, str]]:
    """템플릿에 있는 자리표시자와 그 위치 목록. 쪼개진 run이 있으면 TemplateError."""
    _, trees = _open_template(template)
    result = []
    for root in trees.values():
        # lxml 요소 객체 자체를 키로 쓴다 (id()는 프록시 객체가 재생성되면 달라짐)
        table_no = {t: i for i, t in enumerate(root.iter(f"{{{HP}}}tbl"), start=1)}
        for p in root.iter(f"{{{HP}}}p"):
            for key in _keys_in_paragraph(p):
                result.append((key, _describe_location(p, table_no)))
    return result


def fill_template(template: bytes, values: dict[str, str], *,
                  doc_title: str | None = None, warn_unused: bool = True) -> bytes:
    """템플릿 .hwpx(bytes)에 값을 채운 새 .hwpx(bytes)를 돌려준다.

    템플릿 원본은 절대 수정하지 않는다. 서명 그림(BinData/) 등 본문 XML이 아닌
    파일은 바이트 그대로 복사되므로, 같은 템플릿을 매일 재사용할 수 있다.
    """
    values = {k: clean_value(v) for k, v in values.items()}
    src, trees = _open_template(template)

    # 1차: 자리표시자 키를 모으고 값이 다 있는지 확인한다.
    found: set[str] = set()
    used_ids: set[str] = set()
    for root in trees.values():
        for p in root.iter(f"{{{HP}}}p"):
            found.update(_keys_in_paragraph(p))
            if p.get("id"):
                used_ids.add(p.get("id"))

    missing = sorted(found - values.keys())
    if missing:
        raise TemplateError(f"값이 없는 자리표시자: {', '.join(missing)}")
    unused = sorted(values.keys() - found)
    if unused and warn_unused:
        print(f"[경고] 템플릿에 없는 키는 무시합니다: {', '.join(unused)}", file=sys.stderr)

    # 2차: 치환. 문단 전체가 자리표시자 하나뿐이고 값이 여러 줄이면 → 줄마다 문단 복제.
    plain_text_lines: list[str] = []
    for name, root in trees.items():
        for p in list(root.iter(f"{{{HP}}}p")):
            keys = _keys_in_paragraph(p)
            if not keys:
                continue
            whole = _paragraph_text(p).strip()
            key = keys[0]
            lines = values[key].strip("\n").split("\n")
            if len(keys) == 1 and whole == f"{{{{{key}}}}}" and len(lines) > 1:
                prev = p
                originals = copy.deepcopy(p)  # 복제 원본 (치환 전 상태)
                _replace_in_paragraph(p, {key: lines[0]})
                for line in lines[1:]:
                    clone = _clone_for_line(originals, used_ids)
                    _replace_in_paragraph(clone, {key: line})
                    prev.addnext(clone)
                    prev = clone
            else:
                # 문장 중간의 자리표시자에 여러 줄이 들어오면 공백으로 이어 붙인다.
                one_line = {k: " ".join(values[k].split("\n")) for k in keys}
                _replace_in_paragraph(p, one_line)

    for root in trees.values():
        for p in root.iter(f"{{{HP}}}p"):
            plain_text_lines.append(_paragraph_text(p))

    overrides = {name: serialize_xml(root) for name, root in trees.items()}
    if doc_title and "Contents/content.hpf" in src.namelist():
        overrides["Contents/content.hpf"] = _set_doc_title(
            src.read("Contents/content.hpf"), clean_value(doc_title))
    if "Preview/PrvText.txt" in src.namelist():
        overrides["Preview/PrvText.txt"] = _preview_text(
            src.read("Preview/PrvText.txt"), plain_text_lines)
    return write_package(src, overrides)


def serialize_xml(root) -> bytes:
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def write_package(src: zipfile.ZipFile, overrides: dict[str, bytes]) -> bytes:
    """원본 ZIP의 항목 순서·압축 방식을 유지하면서, overrides에 있는 항목만 바꿔 새 ZIP을 만든다.

    mimetype은 반드시 첫 항목 + 무압축(STORED)이어야 한다
    (EPUB·ODF와 같은 규칙: 프로그램이 파일 맨 앞 바이트만 보고 형식을 알아낸다).
    """
    infos = sorted(src.infolist(), key=lambda i: i.filename != "mimetype")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as dst:
        for info in infos:
            data = overrides.get(info.filename)
            if data is None:
                data = src.read(info.filename)   # 서명 그림 등은 바이트 그대로 복사
            new_info = zipfile.ZipInfo(info.filename, date_time=info.date_time)
            new_info.external_attr = info.external_attr
            new_info.compress_type = (zipfile.ZIP_STORED if info.filename == "mimetype"
                                      else info.compress_type)
            dst.writestr(new_info, data)
    return out.getvalue()


def _set_doc_title(hpf: bytes, title: str) -> bytes:
    """문서 정보(파일 → 문서 정보)에 보이는 제목 메타데이터를 채운다."""
    root = etree.fromstring(hpf)
    el = root.find(f".//{{{OPF}}}metadata/{{{OPF}}}title")
    if el is not None:
        el.text = title
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _preview_text(original: bytes, lines: list[str]) -> bytes:
    """탐색기/파인더 미리보기용 텍스트. 원본의 인코딩(UTF-16 BOM 여부)을 따른다."""
    text = "\r\n".join(lines)[:1024]
    if original.startswith(b"\xff\xfe"):
        return b"\xff\xfe" + text.encode("utf-16-le")
    return text.encode("utf-8")


def make_filename(values: dict[str, str], pattern: str = "{날짜}_{제목}") -> str:
    """윈도우·맥 모두에서 안전한 파일명을 만든다."""
    try:
        name = pattern.format(**{k: str(v).strip() for k, v in values.items()})
    except KeyError as e:
        raise TemplateError(f"파일명 패턴에 필요한 값이 없습니다: {e.args[0]}")
    name = unicodedata.normalize("NFC", name)          # 맥 NFD → NFC (자모 분리 방지)
    name = FORBIDDEN_FILENAME_CHARS.sub("", name)       # 윈도우 금지 문자 제거
    name = re.sub(r"\s+", " ", name).strip(" .")        # 윈도우는 끝의 공백·점을 허용 안 함
    name = name[:80] or "문서"
    return f"{name}.hwpx"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="HWPX 템플릿 자리표시자 채우기")
    ap.add_argument("template", type=Path, help="템플릿 .hwpx")
    ap.add_argument("values", type=Path, nargs="?", help="값이 담긴 JSON 파일")
    ap.add_argument("-o", "--outdir", type=Path, default=Path("."))
    ap.add_argument("--pattern", default="{날짜}_{제목}", help="파일명 패턴")
    ap.add_argument("--inspect", action="store_true",
                    help="채우지 않고, 템플릿의 자리표시자와 위치만 보여준다")
    args = ap.parse_args(argv)

    if args.inspect:
        try:
            found = inspect_template(args.template.read_bytes())
        except TemplateError as e:
            print(f"[오류] {e}", file=sys.stderr)
            return 2
        if not found:
            print("자리표시자를 찾지 못했습니다. {{키}} 형식으로 입력했는지 확인하세요.")
        for key, where in found:
            print(f"  {{{{{key}}}}}  →  {where}")
        return 0

    if args.values is None:
        ap.error("values JSON 파일이 필요합니다 (--inspect가 아닐 때)")
    values = json.loads(args.values.read_text(encoding="utf-8"))
    values.setdefault("날짜", date.today().isoformat())

    try:
        result = fill_template(args.template.read_bytes(), values, doc_title=values.get("제목"))
        filename = make_filename(values, args.pattern)
    except TemplateError as e:
        print(f"[오류] {e}", file=sys.stderr)
        return 2

    args.outdir.mkdir(parents=True, exist_ok=True)
    out_path = args.outdir / filename
    out_path.write_bytes(result)
    print(f"생성 완료: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
