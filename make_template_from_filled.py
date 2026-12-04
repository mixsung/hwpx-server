"""이미 작성된 업무일지(.hwpx) 한 부 → 자리표시자 템플릿으로 변환 (최초 1회).

    uv run make_template_from_filled.py 작성된_업무일지.hwpx -o 개인템플릿.hwpx

원리
- 셀을 '위치(몇 행 몇 열)'가 아니라 '왼쪽 항목명'으로 찾는다.
  양식에 행이 하나 추가되거나 순서가 바뀌어도 항목명만 같으면 동작한다.
- 서명 그림, 표 테두리, 글꼴, '붙임1' 머리표 등 내용 칸이 아닌 것은 전혀 건드리지 않는다.
- 회사 양식이 바뀌면, 새 양식으로 하루치를 손으로 작성해 저장한 뒤 이 스크립트를 다시 돌리면 된다.
"""
from __future__ import annotations

import argparse
import io
import re
import sys
import zipfile
from pathlib import Path

from PIL import Image

from fill_hwpx import (HP, NS, TemplateError, _open_template, _paragraph_text,
                       _preview_text, inspect_template, serialize_xml, write_package)

# 왼쪽 항목명(공백 제거 후 '시작 문자열') → 오른쪽 내용 칸에 넣을 자리표시자
LABEL_TO_KEY = {
    "작성일": "작성일",
    "팀원구성": "팀원구성",
    "오늘업무요약": "업무요약",
    "교육생문의및조치상세": "상세_문의조치",
    "학습관련상담및참여독려상세": "상세_상담독려",
    "학습지도및가이드상세": "상세_학습지도",
    "운영팀전달및건의사항": "건의사항",
}
# '주요 과업 수행 현황'의 구분 칸 → (수행 여부 키, 건수 키)
TASK_ROWS = {
    "운영지원": ("과업_운영지원", "건수_운영지원"),
    "1차응대": ("과업_1차응대", "건수_1차응대"),
    "학습지원": ("과업_학습지원", "건수_학습지원"),
    "가이드": ("과업_가이드", "건수_가이드"),
}


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


def _cell_text(tc) -> str:
    return "".join(_paragraph_text(p) for p in tc.findall("hp:subList/hp:p", NS))


def _addr(tc) -> tuple[int, int]:
    a = tc.find("hp:cellAddr", NS)
    return int(a.get("rowAddr")), int(a.get("colAddr"))


def _cells_right_of(tc, all_cells) -> list:
    """같은 행에서 tc보다 오른쪽에 있는 칸들 (왼쪽부터)."""
    row, col = _addr(tc)
    same_row = [c for c in all_cells if _addr(c)[0] == row and _addr(c)[1] > col]
    return sorted(same_row, key=lambda c: _addr(c)[1])


def _first_t(tc):
    t = tc.find("hp:subList/hp:p/hp:run/hp:t", NS)
    if t is None:
        raise TemplateError(f"{_addr(tc)} 칸에 글자 자리가 없습니다.")
    return t


def _set_cell(tc, text: str) -> None:
    """칸의 내용을 text 하나로 바꾼다. 첫 문단·첫 글자 run의 서식(글꼴, 정렬)은 유지."""
    paras = tc.findall("hp:subList/hp:p", NS)
    for extra in paras[1:]:
        extra.getparent().remove(extra)
    first = _first_t(tc)
    for t in paras[0].iterfind("hp:run/hp:t", NS):
        for child in list(t):          # <hp:lineBreak/> 등 제거
            t.remove(child)
        t.text = ""
    first.text = text


def _sub_in_first_t(tc, pattern: str, repl: str, what: str) -> None:
    t = _first_t(tc)
    new, n = re.subn(pattern, repl, t.text or "", count=1)
    if n != 1:
        raise TemplateError(f"{what} 칸의 형식이 예상과 다릅니다: {t.text!r}")
    t.text = new


def blank_preview_png() -> bytes:
    """미리보기 그림을 빈 A4로 교체 (예전 날짜 내용이 썸네일에 남지 않게)."""
    buf = io.BytesIO()
    Image.new("RGB", (724, 1024), "white").save(buf, format="PNG")
    return buf.getvalue()


def convert(filled: bytes) -> bytes:
    src, trees = _open_template(filled)
    if len(trees) != 1:
        raise TemplateError("구역(section)이 하나인 양식만 지원합니다.")
    name, root = next(iter(trees.items()))

    # 가장 칸이 많은 표 = 업무일지 본표 ('붙임1' 머리표는 작은 표)
    tables = list(root.iter(f"{{{HP}}}tbl"))
    main = max(tables, key=lambda t: len(t.findall("hp:tr/hp:tc", NS)))
    cells = main.findall("hp:tr/hp:tc", NS)

    done: set[str] = set()
    for tc in cells:
        label = _norm(_cell_text(tc))
        if not label:
            continue

        if label == "작성자":
            target = _cells_right_of(tc, cells)[0]
            # "  김미성    (" + [서명 그림] + "인)" 에서 이름만 바꾼다. 그림은 그대로.
            _sub_in_first_t(target, r"^(\s*)\S+", r"\g<1>{{작성자}}", "작성자")
            done.add("작성자")
            continue

        if label in TASK_ROWS:
            ox_key, count_key = TASK_ROWS[label]
            _detail, ox_cell, note_cell = _cells_right_of(tc, cells)[:3]
            _set_cell(ox_cell, f"{{{{{ox_key}}}}}")
            _sub_in_first_t(note_cell, r"\(\s*\d*\s*\)", f"({{{{{count_key}}}}})", f"{label} 비고")
            done.update([ox_key, count_key])
            continue

        for prefix, key in LABEL_TO_KEY.items():
            if label.startswith(prefix):
                if key in done:
                    raise TemplateError(f"'{prefix}' 항목이 두 번 나옵니다.")
                _set_cell(_cells_right_of(tc, cells)[0], f"{{{{{key}}}}}")
                done.add(key)
                break

    expected = set(LABEL_TO_KEY.values()) | {"작성자"} | {k for pair in TASK_ROWS.values() for k in pair}
    missing = expected - done
    if missing:
        raise TemplateError(f"양식에서 찾지 못한 항목: {', '.join(sorted(missing))}")

    lines = [_paragraph_text(p) for p in root.iter(f"{{{HP}}}p")]
    overrides = {name: serialize_xml(root)}
    if "Preview/PrvText.txt" in src.namelist():
        overrides["Preview/PrvText.txt"] = _preview_text(src.read("Preview/PrvText.txt"), lines)
    if "Preview/PrvImage.png" in src.namelist():
        overrides["Preview/PrvImage.png"] = blank_preview_png()
    return write_package(src, overrides)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="작성된 업무일지 → 자리표시자 템플릿")
    ap.add_argument("filled", type=Path, help="이미 작성된 업무일지 .hwpx")
    ap.add_argument("-o", "--output", type=Path, default=Path("개인템플릿.hwpx"))
    args = ap.parse_args(argv)
    try:
        result = convert(args.filled.read_bytes())
        found = inspect_template(result)
    except TemplateError as e:
        print(f"[오류] {e}", file=sys.stderr)
        return 2
    args.output.write_bytes(result)
    print(f"템플릿 생성: {args.output}")
    for key, where in found:
        print(f"  {{{{{key}}}}}  →  {where}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
