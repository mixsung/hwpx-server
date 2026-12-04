"""mask.py 명세. 테스트 이름이 곧 동작 설명이다."""
import pytest

from mask import (
    MaskError,
    UnmaskError,
    attach_josa,
    final_consonant,
    given_name,
    load_roster,
    mask,
    unmask,
)

ROSTER = ["김민수", "박준", "이서연", "남궁민수"]


# ── 이름 ─────────────────────────────────────────────────────────────

def test_full_name_in_roster_is_masked():
    r = mask("김민수 교육생이 질문함", ROSTER)
    assert r.text == "⟦교육생1⟧ 교육생이 질문함"
    assert r.mapping == {"⟦교육생1⟧": "김민수"}


def test_name_not_in_roster_is_not_masked():
    assert mask("최지훈이 질문함", ROSTER).text == "최지훈이 질문함"


def test_same_person_gets_same_token():
    r = mask("김민수가 오고 김민수가 갔다", ROSTER)
    assert r.text == "⟦교육생1⟧가 오고 ⟦교육생1⟧가 갔다"


def test_different_people_get_numbered_tokens():
    r = mask("김민수와 이서연", ROSTER)
    assert r.text == "⟦교육생1⟧와 ⟦교육생2⟧"


def test_name_followed_by_josa_is_masked():
    assert mask("이서연을 만남", ROSTER).text == "⟦교육생1⟧을 만남"


def test_name_preceded_by_hangul_is_part_of_word():
    assert mask("대박준비 완료", ROSTER).text == "대박준비 완료"


def test_name_after_space_or_punctuation_is_masked():
    assert mask("(박준) 출석", ROSTER).text == "(⟦교육생1⟧) 출석"


@pytest.mark.parametrize("honorific", ["님", "씨", "학생", "교육생", " 씨", " 학생"])
def test_given_name_with_honorific_is_masked(honorific):
    r = mask(f"민수{honorific} 질문", ["김민수"])
    assert r.text == f"⟦교육생1⟧{honorific} 질문"
    assert r.mapping == {"⟦교육생1⟧": "김민수"}


def test_given_name_without_honorific_is_not_masked():
    assert mask("민수 질문", ["김민수"]).text == "민수 질문"


def test_given_name_and_full_name_share_token():
    r = mask("김민수 학생, 민수님", ["김민수"])
    assert r.text == "⟦교육생1⟧ 학생, ⟦교육생1⟧님"


def test_ambiguous_given_name_gets_its_own_token():
    r = mask("민수님", ["김민수", "이민수"])
    assert r.mapping == {"⟦교육생1⟧": "민수"}


def test_compound_surname_given_name():
    assert given_name("남궁민수") == "민수"
    assert given_name("김민수") == "민수"


def test_longest_name_wins():
    r = mask("남궁민수 출석", ROSTER)
    assert r.mapping == {"⟦교육생1⟧": "남궁민수"}


# ── 전화·이메일 ───────────────────────────────────────────────────────

@pytest.mark.parametrize("phone", ["010-1234-5678", "01012345678", "02-123-4567"])
def test_phone_is_masked(phone):
    r = mask(f"연락처 {phone}", ROSTER)
    assert r.text == "연락처 ⟦전화1⟧"
    assert r.mapping["⟦전화1⟧"] == phone


def test_email_is_masked():
    r = mask("메일 minsu.kim@example.com 로", ROSTER)
    assert r.text == "메일 ⟦이메일1⟧ 로"


# ── fail-closed ──────────────────────────────────────────────────────

@pytest.mark.parametrize("rrn", ["900101-1234567", "9001011234567"])
def test_resident_number_is_rejected(rrn):
    with pytest.raises(MaskError):
        mask(f"주민번호 {rrn}", ROSTER)


def test_input_with_token_brackets_is_rejected():
    with pytest.raises(MaskError):
        mask("⟦교육생1⟧ 이미 있음", ROSTER)


# ── 복원 ─────────────────────────────────────────────────────────────

def test_roundtrip_restores_original():
    src = "김민수가 010-1234-5678로 이서연에게 연락함. a@b.co"
    r = mask(src, ROSTER)
    assert unmask(r.text, r.mapping) == src


def test_given_name_restores_as_full_name():
    r = mask("민수님 질문", ["김민수"])
    assert unmask(r.text, r.mapping) == "김민수님 질문"


def test_unknown_token_is_rejected():
    r = mask("김민수 출석", ROSTER)
    with pytest.raises(UnmaskError):
        unmask("⟦교육생1⟧와 ⟦교육생2⟧", r.mapping)


@pytest.mark.parametrize("broken", ["⟦교육생1 출석", "교육생1⟧ 출석", "⟦ 교육생1 ⟧"])
def test_broken_token_is_rejected(broken):
    r = mask("김민수 출석", ROSTER)
    with pytest.raises(UnmaskError):
        unmask(broken, r.mapping)


def test_missing_token_is_allowed():
    r = mask("김민수와 이서연", ROSTER)
    assert unmask("두 교육생이 출석함", r.mapping) == "두 교육생이 출석함"


# ── 조사 보정 ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("llm, expected", [
    ("⟦교육생1⟧은 출석", "김민수는 출석"),
    ("⟦교육생1⟧이 출석", "김민수가 출석"),
    ("⟦교육생1⟧을 칭찬", "김민수를 칭찬"),
    ("⟦교육생1⟧과 상담", "김민수와 상담"),
    ("⟦교육생2⟧는 출석", "이서연은 출석"),
    ("⟦교육생2⟧가 출석", "이서연이 출석"),
    ("⟦교육생2⟧로 배정", "이서연으로 배정"),
])
def test_josa_is_corrected_on_restore(llm, expected):
    r = mask("김민수 이서연", ROSTER)
    assert unmask(llm, r.mapping) == expected


def test_josa_not_corrected_when_followed_by_hangul():
    r = mask("김민수", ROSTER)
    assert unmask("⟦교육생1⟧이랑 상담", r.mapping) == "김민수이랑 상담"


def test_final_consonant_by_unicode_arithmetic():
    assert final_consonant("수") == 0
    assert final_consonant("울") == 8      # ㄹ
    assert final_consonant("산") == 4      # ㄴ
    assert final_consonant("a") is None


def test_rieul_takes_ro_not_euro():
    assert attach_josa("서울", "으로") == "서울로"
    assert attach_josa("부산", "로") == "부산으로"
    assert attach_josa("바다", "으로") == "바다로"


def test_digit_ending_uses_spoken_batchim():
    assert attach_josa("5678", "으로") == "5678로"   # 팔 → ㄹ
    assert attach_josa("5673", "로") == "5673으로"   # 삼 → ㅁ


# ── 요약·명단 ─────────────────────────────────────────────────────────

def test_summary_counts_by_kind():
    r = mask("김민수, 이서연, 010-1234-5678", ROSTER)
    assert r.summary() == "교육생 2명, 전화 1건을 가렸습니다"


def test_summary_when_nothing_masked():
    assert mask("특이사항 없음", ROSTER).summary() == "가린 정보가 없습니다"


def test_load_roster_skips_comments_blanks_and_duplicates(tmp_path):
    p = tmp_path / "roster.txt"
    p.write_text("# 명단\n김민수\n\n이서연  # 2반\n김민수\n", encoding="utf-8")
    assert load_roster(p) == ["김민수", "이서연"]


def test_missing_roster_file_raises_helpful_error(tmp_path):
    with pytest.raises(FileNotFoundError, match="roster.example.txt"):
        load_roster(tmp_path / "없음.txt")
