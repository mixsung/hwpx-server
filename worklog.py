"""코디세이 퍼실리테이터 일일업무일지 규칙 (업무 규칙 계층).

fill_hwpx.py는 '어떤 hwpx든 {{키}}를 채우는' 범용 엔진이고,
이 파일은 '우리 업무일지는 이렇게 채운다'는 규칙만 담는다.
  - 날짜 하나로 작성일 문구와 파일명을 만든다
  - 주요 과업: 수행 여부(O/X)와 건수가 서로 모순되지 않는지 검사
  - 상세 칸이 비면 "특이사항 없음"
  - 작성자·팀원 구성 같은 고정값은 profile.json에서 가져온다

    uv run worklog.py 개인템플릿.hwpx today.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fill_hwpx import TemplateError, fill_template, make_filename

KST = ZoneInfo("Asia/Seoul")
WEEKDAYS = "월화수목금토일"          # date.weekday(): 월=0 … 일=6
DEFAULT_DETAIL = "특이사항 없음"

PROFILE_KEYS = ["작성자", "팀원구성", "기관", "직무"]
TASKS = ["운영지원", "1차응대", "학습지원", "가이드"]   # 양식의 '구분' 칸
DETAIL_KEYS = ["상세_문의조치", "상세_상담독려", "상세_학습지도", "건의사항"]
FILENAME_PATTERN = "[{기관}]{파일날짜}_{작성자}_{직무} 일일업무일지"

# 사람이 실제로 입력할 법한 변형들을 O / X 로 통일한다.
OX_ALIASES = {"O": "O", "o": "O", "○": "O", "◯": "O", "ㅇ": "O",
              "X": "X", "x": "X", "×": "X", "✕": "X"}


def today_kst() -> date:
    """서버가 UTC로 돌아도 '한국 날짜'를 쓴다. (KST 오전 8시 = UTC 전날 23시)"""
    return datetime.now(KST).date()


def format_written_date(d: date) -> str:
    """2026. 12. 02. (수요일)"""
    return f"{d.year}. {d.month:02d}. {d.day:02d}. ({WEEKDAYS[d.weekday()]}요일)"


def format_file_date(d: date) -> str:
    """1202(수)"""
    return f"{d.month:02d}{d.day:02d}({WEEKDAYS[d.weekday()]})"


def parse_task(name: str, raw) -> tuple[str, int]:
    """과업 하나 → (O/X, 건수). 규칙: X ⇔ 0건, O ⇔ 1건 이상."""
    if not isinstance(raw, dict):
        raise TemplateError(f"과업 '{name}': {{\"수행\": \"O\", \"건수\": 1}} 형식이어야 합니다")

    ox = OX_ALIASES.get(str(raw.get("수행", "")).strip())
    if ox is None:
        raise TemplateError(f"과업 '{name}': 수행 여부는 O 또는 X만 됩니다 (입력값: {raw.get('수행')!r})")

    count_raw = raw.get("건수")
    if count_raw in (None, ""):
        if ox == "X":
            return ox, 0                     # X면 건수는 당연히 0
        raise TemplateError(f"과업 '{name}': O인데 건수가 없습니다")
    try:
        count = int(count_raw)
    except (TypeError, ValueError):
        raise TemplateError(f"과업 '{name}': 건수는 숫자여야 합니다 (입력값: {count_raw!r})")
    if count < 0:
        raise TemplateError(f"과업 '{name}': 건수는 0 이상이어야 합니다")
    if ox == "X" and count > 0:
        raise TemplateError(f"과업 '{name}': X인데 건수가 {count}건입니다")
    if ox == "O" and count == 0:
        raise TemplateError(f"과업 '{name}': O인데 건수가 0건입니다")
    return ox, count


def build_values(daily: dict, profile: dict) -> tuple[dict[str, str], str]:
    """하루치 입력 + 프로필 → (템플릿에 넣을 값, 파일명)."""
    errors = []

    missing_profile = [k for k in PROFILE_KEYS if not str(profile.get(k, "")).strip()]
    if missing_profile:
        errors.append(f"profile.json에 빠진 값: {', '.join(missing_profile)}")

    raw_date = daily.get("날짜")
    try:
        d = date.fromisoformat(raw_date) if raw_date else today_kst()
    except ValueError:
        errors.append(f"날짜는 2026-12-02 형식으로 입력하세요 (입력값: {raw_date!r})")
        d = today_kst()

    summary = str(daily.get("업무요약", "")).strip()
    if not summary:
        errors.append("업무요약은 비워둘 수 없습니다")

    task_values: dict[str, str] = {}
    tasks_in = daily.get("과업") or {}
    for name in TASKS:
        try:
            ox, count = parse_task(name, tasks_in.get(name))
            task_values[f"과업_{name}"] = ox
            task_values[f"건수_{name}"] = str(count)
        except TemplateError as e:
            errors.append(str(e))
    unknown = set(tasks_in) - set(TASKS)
    if unknown:
        errors.append(f"모르는 과업 이름: {', '.join(sorted(unknown))} (가능: {', '.join(TASKS)})")

    if errors:  # 오류를 하나씩이 아니라 한 번에 다 보여준다
        raise TemplateError("\n".join(f"- {e}" for e in errors))

    details = {k: (str(daily.get(k) or "").strip() or DEFAULT_DETAIL) for k in DETAIL_KEYS}

    values = {
        "작성일": format_written_date(d),
        "작성자": profile["작성자"],
        "팀원구성": profile["팀원구성"],
        "업무요약": summary,
        **task_values,
        **details,
    }
    filename = make_filename({**profile, "파일날짜": format_file_date(d)}, FILENAME_PATTERN)
    return values, filename


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="퍼실리테이터 일일업무일지 생성")
    ap.add_argument("template", type=Path, help="개인 템플릿 .hwpx (서명 포함)")
    ap.add_argument("daily", type=Path, help="오늘 입력 JSON")
    ap.add_argument("--profile", type=Path, default=Path("profile.json"))
    ap.add_argument("-o", "--outdir", type=Path, default=Path("out"))
    args = ap.parse_args(argv)

    try:
        profile = json.loads(args.profile.read_text(encoding="utf-8"))
        daily = json.loads(args.daily.read_text(encoding="utf-8"))
        values, filename = build_values(daily, profile)
        result = fill_template(args.template.read_bytes(), values,
                               doc_title=filename.removesuffix(".hwpx"))
    except TemplateError as e:
        print(f"[오류]\n{e}", file=sys.stderr)
        return 2

    args.outdir.mkdir(parents=True, exist_ok=True)
    out_path = args.outdir / filename
    out_path.write_bytes(result)
    print(f"생성 완료: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
