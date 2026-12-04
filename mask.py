"""2-1단계: LLM에 보내기 전 개인정보 가명처리(mask)와 복원(unmask).

    result = mask("김민수님이 010-1234-5678로 연락함", load_roster("roster.txt"))
    result.text      # '⟦교육생1⟧님이 ⟦전화1⟧로 연락함'   ← 이것만 외부 API로 보낸다
    result.summary() # '교육생 1명, 전화 1건을 가렸습니다'
    unmask(llm_output, result.mapping)

설계 원칙
  1. 이름은 명단(roster.txt)에 있는 것만 가린다. 한국어 이름은 정규식으로 못 찾는다.
     - 성 없이 부르는 이름("민수")은 님/씨/학생/교육생이 붙을 때만 이름으로 본다.
     - 앞에 한글이 붙어 있으면 단어의 일부로 본다("대박준비"의 "박준"은 이름 아님).
  2. 실패하면 막는다(fail-closed). 주민등록번호가 보이거나 입력에 ⟦ ⟧가 이미 있으면 거부.
  3. LLM 출력을 믿지 않는다. 모르는 토큰·깨진 토큰이 있으면 복원 거부. 토큰 누락은 허용.
  4. 복원할 때 원래 말의 받침을 보고 조사(은/는, 이/가, 을/를, 과/와, 으로/로)를 다시 고른다.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

OPEN, CLOSE = "⟦", "⟧"
HONORIFICS = ("교육생", "학생", "님", "씨")      # 긴 것부터: '교육생'이 '학생'보다 먼저
COMPOUND_SURNAMES = {"남궁", "황보", "제갈", "선우", "독고", "사공", "서문", "동방"}

# 종류별 토큰 이름과 요약에 쓸 단위
KINDS = {"교육생": "명", "전화": "건", "이메일": "건"}

HANGUL = "가-힣"
EMAIL_RE = r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
PHONE_RE = r"(?<!\d)(?:01[016789]-?\d{3,4}-?\d{4}|0\d{1,2}-\d{3,4}-\d{4})(?!\d)"
# 생년월일(월·일 범위 검사) + 성별자리 1~8 + 6자리
RRN_RE = re.compile(r"(?<!\d)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\s?-?\s?[1-8]\d{6}(?!\d)")
TOKEN_RE = re.compile(rf"{OPEN}([^{OPEN}{CLOSE}]*){CLOSE}")


class MaskError(ValueError):
    """가명처리를 할 수 없어 전송을 막아야 하는 입력."""


class UnmaskError(ValueError):
    """LLM 출력을 믿을 수 없어 복원을 거부함."""


# ── 명단 ─────────────────────────────────────────────────────────────

def load_roster(path: str | Path) -> list[str]:
    """한 줄에 이름 하나. 빈 줄과 #으로 시작하는 줄은 무시, 중복 제거."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(
            f"명단 파일이 없습니다: {p}  (roster.example.txt를 복사해 roster.txt를 만드세요)")
    names: list[str] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        name = line.split("#", 1)[0].strip()
        if name and name not in names:
            names.append(name)
    return names


def given_name(full: str) -> str:
    """성을 뗀 이름. 두 글자 복성(남궁 등)을 고려한다."""
    if len(full) >= 4 and full[:2] in COMPOUND_SURNAMES:
        return full[2:]
    return full[1:]


# ── 받침과 조사 ───────────────────────────────────────────────────────

# 숫자는 읽는 소리로 받침을 정한다: 영(ㅇ) 일(ㄹ) 이 삼(ㅁ) 사 오 육(ㄱ) 칠(ㄹ) 팔(ㄹ) 구
_DIGIT_JONG = {"0": 21, "1": 8, "2": 0, "3": 16, "4": 0, "5": 0, "6": 1, "7": 8, "8": 8, "9": 0}
JONG_RIEUL = 8


def final_consonant(word: str) -> int | None:
    """마지막 글자의 종성 번호. 0=받침 없음, 8=ㄹ. 판단할 수 없으면 None.

    완성형 한글 코드 = 0xAC00 + (초성×21 + 중성)×28 + 종성
    → 종성 = (code − 0xAC00) % 28
    """
    if not word:
        return None
    ch = word[-1]
    if "가" <= ch <= "힣":
        return (ord(ch) - 0xAC00) % 28
    return _DIGIT_JONG.get(ch)


# 조사 → (받침 있을 때, 받침 없을 때)
JOSA_PAIRS = {
    "은": ("은", "는"), "는": ("은", "는"),
    "이": ("이", "가"), "가": ("이", "가"),
    "을": ("을", "를"), "를": ("을", "를"),
    "과": ("과", "와"), "와": ("과", "와"),
    "으로": ("으로", "로"), "로": ("으로", "로"),
}


def attach_josa(word: str, josa: str) -> str:
    """word 뒤에 맞는 형태의 조사를 붙인다. 받침을 모르면 josa를 그대로 둔다."""
    jong = final_consonant(word)
    if josa not in JOSA_PAIRS or jong is None:
        return word + josa
    with_batchim, without = JOSA_PAIRS[josa]
    if josa in ("으로", "로"):
        # ㄹ 받침 뒤에는 '로': 서울로, 부산으로
        return word + (without if jong in (0, JONG_RIEUL) else with_batchim)
    return word + (with_batchim if jong else without)


# ── 가명처리 ──────────────────────────────────────────────────────────

@dataclass
class MaskResult:
    text: str
    mapping: dict[str, str] = field(default_factory=dict)   # '⟦교육생1⟧' → '김민수'

    def counts(self) -> dict[str, int]:
        c = Counter(TOKEN_RE.fullmatch(t).group(1).rstrip("0123456789") for t in self.mapping)
        return {k: c[k] for k in KINDS if c[k]}

    def summary(self) -> str:
        parts = [f"{kind} {n}{KINDS[kind]}" for kind, n in self.counts().items()]
        if not parts:
            return "가린 정보가 없습니다"
        return ", ".join(parts) + "을 가렸습니다"      # 명·건 모두 받침 있음 → '을'


def _alternation(words) -> str:
    return "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))


def mask(text: str, roster: list[str]) -> MaskResult:
    if OPEN in text or CLOSE in text:
        raise MaskError(f"입력에 {OPEN} {CLOSE} 문자가 있어 토큰과 구별할 수 없습니다")
    if RRN_RE.search(text):
        raise MaskError("주민등록번호로 보이는 값이 있어 전송하지 않습니다")

    full_names = [n for n in roster if n]
    by_given: dict[str, list[str]] = {}
    for n in full_names:
        by_given.setdefault(given_name(n), []).append(n)
    given_names = [g for g in by_given if g]

    alts = [rf"(?P<email>{EMAIL_RE})", rf"(?P<phone>{PHONE_RE})"]
    if full_names:
        alts.append(rf"(?<![{HANGUL}])(?P<full>{_alternation(full_names)})")
    if given_names:
        honor = "|".join(HONORIFICS)
        alts.append(rf"(?<![{HANGUL}])(?P<given>{_alternation(given_names)})(?=\s?(?:{honor}))")
    pattern = re.compile("|".join(alts))

    mapping: dict[str, str] = {}
    reverse: dict[tuple[str, str], str] = {}
    seq: Counter = Counter()

    def token_for(kind: str, original: str) -> str:
        key = (kind, original)
        if key not in reverse:
            seq[kind] += 1
            tok = f"{OPEN}{kind}{seq[kind]}{CLOSE}"
            reverse[key] = tok
            mapping[tok] = original
        return reverse[key]

    def repl(m: re.Match) -> str:
        if m.group("email") is not None:
            return token_for("이메일", m.group("email"))
        if m.group("phone") is not None:
            return token_for("전화", m.group("phone"))
        if m.lastgroup == "full":
            return token_for("교육생", m.group("full"))
        g = m.group("given")
        owners = by_given[g]
        # 명단에서 한 사람으로 특정되면 그 사람의 토큰, 아니면 이름 자체를 따로 가린다
        return token_for("교육생", owners[0] if len(owners) == 1 else g)

    return MaskResult(pattern.sub(repl, text), mapping)


# ── 복원 ─────────────────────────────────────────────────────────────

_JOSA_ALT = "으로|로|은|는|이|가|을|를|과|와"
_RESTORE_RE = re.compile(
    rf"{OPEN}(?P<key>[^{OPEN}{CLOSE}]*){CLOSE}(?:(?P<josa>{_JOSA_ALT})(?![{HANGUL}]))?")


def unmask(text: str, mapping: dict[str, str]) -> str:
    unknown = [m.group(0) for m in TOKEN_RE.finditer(text) if m.group(0) not in mapping]
    if unknown:
        raise UnmaskError(f"원문에 없던 토큰이 있습니다: {', '.join(unknown)}")
    if OPEN in TOKEN_RE.sub("", text) or CLOSE in TOKEN_RE.sub("", text):
        raise UnmaskError("깨진 토큰이 있습니다")

    def repl(m: re.Match) -> str:
        original = mapping[f"{OPEN}{m.group('key')}{CLOSE}"]
        josa = m.group("josa")
        return attach_josa(original, josa) if josa else original

    return _RESTORE_RE.sub(repl, text)
