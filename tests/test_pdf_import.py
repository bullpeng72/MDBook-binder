"""pdf_import.py의 텍스트 정리(순수 함수) + PDF→코퍼스 추출 회귀 테스트."""

from collections.abc import Sequence
from pathlib import Path

import pytest

from mdbook_binder.manifest import TIER_NATURAL_SORT, resolve_verbose
from mdbook_binder.pdf_import import (
    _CODE_FENCE_CLOSE_SENTINEL,
    _CODE_FENCE_OPEN_SENTINEL,
    _HEADING_SENTINEL,
    _detect_document_bullet_chars,
    _filter_repeated_images,
    _group_into_rows,
    _heading_matches_outside_fences,
    _is_code_row,
    _mark_heading_words,
    _row_groups,
    _rows_to_table_markdown,
    _rows_to_text,
    _save_images_and_build_elements,
    calibrate_body_font_size,
    calibrate_word_x_tolerance,
    clean_paragraphs,
    detect_columns,
    detect_heading_rows,
    detect_table,
    detect_text_language,
    filter_garbled_words,
    filter_page_number_words,
    import_pdf,
    join_page_texts,
    slugify_chapter_title,
    split_body_into_chapters,
    strip_repeated_lines,
)


def _word(
    text: str,
    x0: float,
    top: float,
    *,
    char_width: float = 6.0,
    height: float = 12.0,
    fontname: str = "Helvetica",
) -> dict:
    """pdfplumber의 extract_words() 반환 형식(x0/x1/top/bottom/fontname)을 흉내낸 단어 dict를 만든다."""
    return {
        "text": text,
        "x0": x0,
        "x1": x0 + len(text) * char_width,
        "top": top,
        "bottom": top + height,
        "fontname": fontname,
    }


def _prose_words(
    lines: list[str], *, x_start: float = 72.0, y_start: float = 100.0, y_step: float = 20.0
) -> list[dict]:
    """실제 산문처럼 줄마다 단어 시작 위치가 들쭉날쭉한 가짜 단어 목록을 만든다."""
    words: list[dict] = []
    for i, line in enumerate(lines):
        x = x_start
        for w in line.split():
            words.append(_word(w, x, y_start + i * y_step))
            x += len(w) * 6 + 4
    return words


def _code_words(
    lines: list[str], *, x_start: float = 72.0, y_start: float = 100.0, y_step: float = 14.0
) -> list[dict]:
    """고정폭 폰트(Courier)로 조판된 것처럼 fontname을 채운 가짜 단어 목록을 만든다."""
    words: list[dict] = []
    for i, line in enumerate(lines):
        x = x_start
        for w in line.split():
            words.append(_word(w, x, y_start + i * y_step, fontname="ABCDEF+CourierNewPSMT"))
            x += len(w) * 6 + 4
    return words


def _make_minimal_pdf(lines: list[str]) -> bytes:
    """텍스트만 추출 가능하면 되는 최소 유효 PDF를 바이트 단위로 직접 구성한다.

    pypdf.PdfWriter는 페이지 병합/조작용이라 새 텍스트 콘텐츠 스트림을 쓰는
    공개 API가 없고, reportlab 같은 저작 라이브러리를 테스트 전용으로 새로
    들이는 것도 과하다 — PDF 포맷 자체가 단순 텍스트 객체만 쓰면 손으로도
    충분히 구성 가능해 별도 의존성/바이너리 픽스처 없이 이 방식을 쓴다.
    """
    text_ops = (
        "BT /F1 12 Tf 72 720 Td\n" + "\n".join(f"({line}) Tj 0 -14 Td" for line in lines) + "\nET"
    )
    stream = text_ops.encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> "
            b"/MediaBox [0 0 612 792] /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref_offset = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets[1:]:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF".encode()
    return bytes(out)


def _make_positioned_pdf(placements: Sequence[tuple[str, float, float]]) -> bytes:
    """(텍스트, x, y) 절대좌표 배치를 받아 최소 유효 PDF를 만든다 — 2단
    레이아웃·표처럼 특정 x좌표에 텍스트를 놓아야 하는 픽스처용. _make_minimal_pdf()는
    순차적인 줄내림(Td)만 지원해 이런 배치를 표현할 수 없다."""
    ops = ["BT /F1 12 Tf"]
    for text, x, y in placements:
        ops.append(f"1 0 0 1 {x} {y} Tm ({text}) Tj")
    ops.append("ET")
    stream = "\n".join(ops).encode("latin-1")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> "
            b"/MediaBox [0 0 612 792] /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref_offset = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets[1:]:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF".encode()
    return bytes(out)


def _make_pdf_with_font_sizes(placements: Sequence[tuple[str, float, float, float]]) -> bytes:
    """(텍스트, x, y, 폰트크기) 배치를 받아 최소 유효 PDF를 만든다 — 챕터
    제목 후보 감지(폰트 크기 기반)를 검증하려면 줄마다 다른 크기가 필요한데
    `_make_positioned_pdf()`는 고정 12pt만 지원해 이 용도로 못 쓴다."""
    ops = []
    for text, x, y, size in placements:
        ops.append(f"BT /F1 {size} Tf 1 0 0 1 {x} {y} Tm ({text}) Tj ET")
    stream = "\n".join(ops).encode("latin-1")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> "
            b"/MediaBox [0 0 612 792] /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref_offset = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets[1:]:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF".encode()
    return bytes(out)


def _make_pdf_with_fonts(placements: Sequence[tuple[str, float, float, str]]) -> bytes:
    """(텍스트, x, y, 폰트별칭) 배치를 받아 최소 유효 PDF를 만든다 — 코드 블록
    감지는 fontname으로 판정하므로, 같은 페이지에 프로즈용 /F1(Helvetica)과
    코드용 /F2(Courier)가 섞여야 검증할 수 있다. 둘 다 PDF 표준 14 폰트라
    별도 임베딩 없이도 pdfminer.six가 내장 AFM 메트릭으로 정확한 글자
    위치를 계산한다."""
    ops = []
    for text, x, y, font in placements:
        ops.append(f"BT /{font} 12 Tf 1 0 0 1 {x} {y} Tm ({text}) Tj ET")
    stream = "\n".join(ops).encode("latin-1")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> "
            b"/MediaBox [0 0 612 792] /Contents 6 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref_offset = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets[1:]:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF".encode()
    return bytes(out)


def _make_pdf_with_image(
    text_lines: list[tuple[str, float, float]],
    *,
    image_xy: tuple[float, float] = (100, 400),
    image_wh: tuple[int, int] = (40, 30),
    image_scale: float = 4.0,
    image_rgb: tuple[int, int, int] = (255, 0, 0),
) -> bytes:
    """텍스트 배치 + 실제로 페이지에 그려진(Do 연산자로 호출된) 단색 RGB
    이미지 하나를 포함한 최소 유효 PDF를 만든다.

    XObject를 리소스 딕셔너리에만 등록하고 콘텐츠 스트림에서 `Do`로 실제
    호출하지 않으면 pypdf는 찾아내도(리소스 딕셔너리를 그냥 순회) pdfplumber는
    못 찾는다(콘텐츠 스트림에 실제로 그려진 것만 image로 본다) — 이 픽스처는
    반드시 `Do`까지 호출해 두 라이브러리 모두에서 이미지가 보이게 한다.
    """
    w, h = image_wh
    img_bytes = bytes(image_rgb) * (w * h)
    text_ops = " ".join(
        f"BT /F1 12 Tf 1 0 0 1 {x} {y} Tm ({text}) Tj ET" for text, x, y in text_lines
    )
    ix, iy = image_xy
    img_ops = f"q {w * image_scale} 0 0 {h * image_scale} {ix} {iy} cm /Im1 Do Q"
    content = (text_ops + " " + img_ops).encode("latin-1")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> /XObject << /Im1 6 0 R >> >> "
            b"/MediaBox [0 0 612 792] /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        (
            f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} /ColorSpace /DeviceRGB "
            f"/BitsPerComponent 8 /Length {len(img_bytes)} >>\nstream\n"
        ).encode()
        + img_bytes
        + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref_offset = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets[1:]:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF".encode()
    return bytes(out)


class TestCleanParagraphs:
    def test_hard_wrapped_lines_joined_into_one_paragraph(self):
        raw = "This is a sentence that got\nhard wrapped across two lines."
        assert clean_paragraphs(raw) == "This is a sentence that got hard wrapped across two lines."

    def test_sentence_ending_punctuation_starts_new_paragraph(self):
        raw = "First sentence.\nSecond paragraph starts here, no blank line."
        # 문장부호로 끝난 줄 다음은 새 단락으로 취급된다(빈 줄이 없어도).
        assert (
            clean_paragraphs(raw)
            == "First sentence.\n\nSecond paragraph starts here, no blank line."
        )

    def test_hyphenated_word_break_dehyphenated(self):
        raw = "This is an exam-\nple of hyphenation."
        assert clean_paragraphs(raw) == "This is an example of hyphenation."

    def test_hyphen_before_capitalized_word_left_untouched(self):
        """다음 줄이 대문자로 시작하면(고유명사 등) 의도적 하이픈일 수 있어 건드리지 않는다."""
        raw = "We visited South-\nKorea last year."
        assert clean_paragraphs(raw) == "We visited South- Korea last year."

    def test_multiple_blank_lines_collapse_to_single_separator(self):
        raw = "Para one.\n\n\n\n\nPara two."
        assert clean_paragraphs(raw) == "Para one.\n\nPara two."

    def test_empty_input_returns_empty_string(self):
        assert clean_paragraphs("") == ""

    def test_bullet_marker_starts_new_paragraph_without_terminal_punctuation(self):
        """슬라이드형 PDF는 불릿 항목이 문장부호로 안 끝나는 경우가 많다 —
        새 불릿 마커를 만나면 이전 줄이 문장부호로 안 끝났어도 단락을 끊는다."""
        raw = "Heading with no period\n- First point\n- Second point"
        assert clean_paragraphs(raw) == "Heading with no period\n\n- First point\n\n- Second point"

    def test_wrapped_continuation_of_bullet_stays_in_same_paragraph(self):
        raw = "- A bullet that wraps\n  across two lines."
        assert clean_paragraphs(raw) == "- A bullet that wraps across two lines."

    def test_leading_hash_is_escaped_to_avoid_accidental_heading(self):
        """원문의 "#1) ..." 같은 순번 표기가 python-markdown에서 공백 없이도
        ATX 헤딩(<h1>)으로 오인식되는 것을 막기 위해 줄 맨 앞 "#"을 이스케이프한다."""
        raw = "#1) Load the model We start by loading the tokenizer."
        assert clean_paragraphs(raw) == "\\#1) Load the model We start by loading the tokenizer."

    def test_leading_hash_run_escaped_with_single_backslash(self):
        raw = "## Not a real heading either"
        assert clean_paragraphs(raw) == "\\## Not a real heading either"

    def test_numbered_and_lettered_markers_also_split(self):
        raw = "1. First item\na. Sub item\n* Star item"
        assert clean_paragraphs(raw) == "1. First item\n\na. Sub item\n\n* Star item"

    def test_multiple_bullets_on_one_physical_line_are_split(self):
        """슬라이드형 PDF는 여러 불릿을 한 줄에 가로로 배치하기도 한다 —
        각 불릿 앞에서 줄을 쪼갠 뒤 별도 단락으로 취급해야 한다."""
        raw = "● The model ● LoRA low-rank (r) ● Modules for fine-tuning, etc."
        assert clean_paragraphs(raw) == (
            "● The model\n\n● LoRA low-rank (r)\n\n● Modules for fine-tuning, etc."
        )

    def test_bullet_symbol_variants_split_mid_line(self):
        raw = "◦ First ‣ Second • Third"
        assert clean_paragraphs(raw) == "◦ First\n\n‣ Second\n\n• Third"

    def test_hyphen_and_star_not_split_mid_line(self):
        """ "-"/"*"는 하이픈 복합어·강조 마크업과 흔히 섞여 줄 중간에서
        쪼개면 위험하므로 줄 시작에서만 불릿으로 인식한다."""
        raw = "This well-known model uses **bold** text, not a bullet list."
        assert clean_paragraphs(raw) == raw

    def test_step_marker_glued_to_preceding_bullet_is_split_out(self):
        """ "#4) Define reward functions ..."처럼 순번 표기가 앞 불릿과 한
        줄에 뭉쳐 나오면 그 앞에서 쪼개고 별도 단락으로 취급해야 한다."""
        raw = "● The answer in the required format #4) Define reward functions In GRPO, we validate the response."
        assert clean_paragraphs(raw) == (
            "● The answer in the required format\n\n"
            "\\#4) Define reward functions In GRPO, we validate the response."
        )

    def test_step_marker_with_subsection_number_recognized(self):
        raw = "Some intro text. #3.1) Custom tools While agents are great at reasoning."
        assert clean_paragraphs(raw) == (
            "Some intro text.\n\n\\#3.1) Custom tools While agents are great at reasoning."
        )

    def test_dash_without_following_space_is_not_treated_as_bullet(self):
        """행 앞에 나온 하이픈이라도 뒤에 공백이 없으면(예: 음수, 복합어) 불릿으로
        오인해 단락을 끊지 않는다."""
        raw = "The value is\n-5 degrees today."
        assert clean_paragraphs(raw) == "The value is -5 degrees today."

    def test_heading_sentinel_converted_to_real_h2_and_kept_standalone(self):
        """_mark_heading_words()가 붙인 센티널은 하드랩 해제 대상이 아니고,
        최종 마크다운에는 진짜 "## "로 남아야 한다."""
        raw = f"Intro paragraph.\n{_HEADING_SENTINEL} Chapter One\nBody after heading."
        assert clean_paragraphs(raw) == (
            "Intro paragraph.\n\n## Chapter One\n\nBody after heading."
        )

    def test_literal_hash_run_from_raw_pdf_text_still_escaped(self):
        """센티널이 아니라 원문 PDF 텍스트에 우연히 등장한 "##"(예: 해시태그)은
        여전히 이스케이프된다 — 헤딩 감지 마커와 혼동되면 안 된다(회귀 대상)."""
        raw = "## Not a real heading either"
        assert clean_paragraphs(raw) == "\\## Not a real heading either"


class TestCleanParagraphsCodeBlock:
    def test_code_fence_sentinels_become_markdown_fence(self):
        raw = (
            "Intro paragraph.\n"
            f"{_CODE_FENCE_OPEN_SENTINEL}\n"
            "def hello():\n"
            "print('world')\n"
            f"{_CODE_FENCE_CLOSE_SENTINEL}\n"
            "Outro paragraph."
        )
        assert clean_paragraphs(raw) == (
            "Intro paragraph.\n\n```\ndef hello():\nprint('world')\n```\n\nOutro paragraph."
        )

    def test_lines_inside_code_block_are_not_hard_wrap_joined(self):
        """코드 줄은 문장부호로 안 끝나도(대부분의 코드 줄이 그렇다) 다음
        줄과 합쳐지면 안 된다 — 산문에만 적용되는 하드랩 해제 규칙 예외."""
        raw = f"{_CODE_FENCE_OPEN_SENTINEL}\nline one\nline two\n{_CODE_FENCE_CLOSE_SENTINEL}"
        assert clean_paragraphs(raw) == "```\nline one\nline two\n```"

    def test_lines_inside_code_block_are_not_bullet_split(self):
        """"-"로 시작하는 코드 줄(음수 리터럴, CLI 플래그 등)이 불릿 마커로
        오인돼 쪼개지면 안 된다."""
        raw = f"{_CODE_FENCE_OPEN_SENTINEL}\n- 5\nx = -5\n{_CODE_FENCE_CLOSE_SENTINEL}"
        assert clean_paragraphs(raw) == "```\n- 5\nx = -5\n```"

    def test_leading_hash_inside_code_block_not_escaped(self):
        """"#"으로 시작하는 코드 줄(파이썬 주석 등)은 헤딩 오인 방지용
        이스케이프 대상이 아니다 — 코드 블록 밖에서만 적용되는 규칙."""
        raw = f"{_CODE_FENCE_OPEN_SENTINEL}\n# comment\nx = 1\n{_CODE_FENCE_CLOSE_SENTINEL}"
        assert clean_paragraphs(raw) == "```\n# comment\nx = 1\n```"

    def test_blank_line_inside_code_block_preserved_not_treated_as_paragraph_break(self):
        raw = f"{_CODE_FENCE_OPEN_SENTINEL}\ndef f():\n\n    pass\n{_CODE_FENCE_CLOSE_SENTINEL}"
        assert clean_paragraphs(raw) == "```\ndef f():\n\n    pass\n```"


class TestHeadingDetection:
    def test_row_with_much_larger_font_is_a_heading_candidate(self):
        rows = [[_word("Chapter", 72, 100)], [_word("Body text here.", 72, 130)]]
        rows[0][0]["size"] = 20.0
        rows[1][0]["size"] = 12.0

        assert detect_heading_rows(rows, body_size=12.0) == {0}

    def test_row_close_in_size_to_body_is_not_a_heading(self):
        rows = [[_word("Slightly bigger", 72, 100)]]
        rows[0][0]["size"] = 13.0

        assert detect_heading_rows(rows, body_size=12.0) == set()

    def test_long_row_even_with_large_font_is_not_a_heading(self):
        """진짜 헤딩은 짧다 — 강조 인용문처럼 폰트만 크고 긴 문단은 제외한다."""
        words = [_word(f"word{i}", 72 + i * 40, 100) for i in range(20)]
        for w in words:
            w["size"] = 20.0

        assert detect_heading_rows([words], body_size=12.0) == set()

    def test_mixed_size_row_is_not_a_heading(self):
        """줄 안에 큰 글자와 작은 글자가 섞여 있으면(장식 첫 글자 등) 헤딩으로 보지 않는다."""
        w1, w2 = _word("D", 72, 100), _word("rop cap paragraph", 90, 100)
        w1["size"] = 24.0
        w2["size"] = 12.0

        assert detect_heading_rows([[w1, w2]], body_size=12.0) == set()

    def test_row_without_size_info_is_not_a_heading(self):
        """이미지 참조처럼 size 키가 없는 요소만 있는 줄은 판단 근거가 없어 제외한다."""
        image_element = {"text": "![](images/x.png)", "x0": 72, "x1": 90, "top": 100, "bottom": 112}
        assert detect_heading_rows([[image_element]], body_size=12.0) == set()

    def test_mark_heading_words_prepends_sentinel_at_row_start(self):
        heading_word = _word("Chapter One", 72, 100)
        rows = [[heading_word]]

        marked = _mark_heading_words([heading_word], rows, {0})

        assert len(marked) == 2
        marker = next(w for w in marked if w["text"] == _HEADING_SENTINEL)
        assert marker["x0"] < heading_word["x0"]

    def test_mark_heading_words_no_indices_returns_words_unchanged(self):
        words = [_word("Body", 72, 100)]
        assert _mark_heading_words(words, [words], set()) is words


class TestCalibrateBodyFontSize:
    def test_most_common_size_wins_over_a_few_large_headings(self):
        sizes = [12.0] * 40 + [20.0] * 3
        assert calibrate_body_font_size(sizes) == 12.0

    def test_too_few_samples_returns_none(self):
        assert calibrate_body_font_size([12.0, 12.0]) is None

    def test_close_sizes_bucketed_to_same_value(self):
        """부동소수 오차로 미세하게 다른 크기(11.9/12.0/12.1 등)도 0.5pt
        단위로 묶여 같은 본문 크기로 집계돼야 한다."""
        sizes = [11.9, 12.0, 12.1, 11.95, 12.05] * 6
        assert calibrate_body_font_size(sizes) == 12.0


class TestGroupIntoRows:
    def test_words_at_same_y_grouped_into_one_row(self):
        words = [_word("Hello", 72, 100), _word("world", 110, 100)]
        rows = _group_into_rows(words)
        assert len(rows) == 1
        assert [w["text"] for w in rows[0]] == ["Hello", "world"]

    def test_words_at_different_y_form_separate_rows(self):
        words = [_word("Line", 72, 100), _word("one", 72, 130)]
        rows = _group_into_rows(words)
        assert len(rows) == 2

    def test_row_words_sorted_by_x_regardless_of_input_order(self):
        words = [_word("world", 110, 100), _word("Hello", 72, 100)]
        rows = _group_into_rows(words)
        assert [w["text"] for w in rows[0]] == ["Hello", "world"]

    def test_empty_input_returns_no_rows(self):
        assert _group_into_rows([]) == []


class TestIsCodeRow:
    def test_all_monospace_words_is_code_row(self):
        row = [
            _word("def", 72, 100, fontname="ABCDEF+CourierNewPSMT"),
            _word("hello():", 100, 100, fontname="ABCDEF+CourierNewPSMT"),
        ]
        assert _is_code_row(row) is True

    def test_prose_fontname_is_not_code_row(self):
        row = [_word("Hello", 72, 100, fontname="Helvetica")]
        assert _is_code_row(row) is False

    def test_mixed_fonts_in_one_row_is_not_code_row(self):
        """강조를 위해 한 단어만 고정폭 폰트로 조판된 산문 줄(드묾)까지
        코드로 오인하면 안 된다 — 줄 전체가 고정폭이어야 한다."""
        row = [
            _word("normal", 72, 100, fontname="Helvetica"),
            _word("code()", 110, 100, fontname="Courier"),
        ]
        assert _is_code_row(row) is False

    def test_word_without_fontname_key_is_not_code_row(self):
        """_mark_heading_words()/_save_images_and_build_elements()가 끼워 넣는
        합성 요소는 fontname이 아예 없다 — 판단 근거 부족으로 코드가 아니다."""
        row = [{"text": "## heading", "x0": 72, "x1": 100, "top": 100, "bottom": 112}]
        assert _is_code_row(row) is False

    def test_empty_row_is_not_code_row(self):
        assert _is_code_row([]) is False


class TestRowsToText:
    def test_two_or_more_consecutive_code_rows_get_fenced(self):
        rows = _group_into_rows(_code_words(["def hello():", "print('world')"]))
        text = _rows_to_text(rows)
        assert text.split("\n") == [
            _CODE_FENCE_OPEN_SENTINEL,
            "def hello():",
            "print('world')",
            _CODE_FENCE_CLOSE_SENTINEL,
        ]

    def test_single_code_row_is_not_fenced(self):
        """오탐 방지 최소 신뢰 기준(_MIN_CODE_BLOCK_ROWS) 미만이면 조용히
        평문으로 남는다 — 기존 동작과 동일해 실패해도 손해가 없다."""
        rows = _group_into_rows(_code_words(["pip install foo"]))
        text = _rows_to_text(rows)
        assert text == "pip install foo"
        assert _CODE_FENCE_OPEN_SENTINEL not in text

    def test_prose_rows_are_not_fenced(self):
        rows = _group_into_rows(_prose_words(["Just a normal paragraph line here"]))
        text = _rows_to_text(rows)
        assert _CODE_FENCE_OPEN_SENTINEL not in text

    def test_code_block_surrounded_by_prose(self):
        rows = [
            *_group_into_rows(_prose_words(["Intro line before the code sample"])),
            *_group_into_rows(_code_words(["def hello():", "print('world')"])),
            *_group_into_rows(_prose_words(["Outro line after the code sample"])),
        ]
        lines = _rows_to_text(rows).split("\n")
        assert lines[0] == "Intro line before the code sample"
        assert lines[1] == _CODE_FENCE_OPEN_SENTINEL
        assert lines[-2] == _CODE_FENCE_CLOSE_SENTINEL
        assert lines[-1] == "Outro line after the code sample"


class TestDetectColumns:
    def test_single_column_returns_one_band(self):
        words = _prose_words(["Just a single column of normal text here"])
        columns = detect_columns(words)
        assert len(columns) == 1

    def test_two_column_layout_detected_via_gutter(self):
        """실제 2단 레이아웃(같은 높이에 좌/우 컬럼)을 흉내낸 좌표로 거터를 감지한다."""
        words = [
            _word("Left", 72, 100),
            _word("column", 100, 100),
            _word("Right", 320, 100),
            _word("column", 348, 100),
            _word("Left", 72, 120),
            _word("column", 100, 120),
            _word("Right", 320, 120),
            _word("column", 348, 120),
        ]
        columns = detect_columns(words)
        assert len(columns) == 2
        assert columns[0][1] < 320  # 왼쪽 컬럼 대역은 오른쪽 컬럼 시작 전에 끝남
        assert columns[1][0] > 200  # 오른쪽 컬럼 대역은 왼쪽 컬럼 다음에서 시작

    def test_gap_near_page_edge_not_treated_as_gutter(self):
        """가장자리 여백은 컬럼 사이 거터가 아니라 그냥 페이지 여백이다."""
        words = _prose_words(["A single paragraph with normal left-aligned margins only"])
        columns = detect_columns(words)
        assert len(columns) == 1

    def test_empty_words_returns_no_columns(self):
        assert detect_columns([]) == []


class TestFilterGarbledWords:
    def test_word_with_null_byte_is_removed(self):
        """회귀 대상: 특정 PDF의 폰트 인코딩이 깨져(ToUnicode CMap 불량 등)
        추출된 단어에 NUL 바이트가 글자 사이에 섞여 나온 사례 — 실사용 PDF로 확인."""
        words = [_word("Hello", 72, 100), _word("e\x00n\x00g", 110, 100), _word("world", 150, 100)]
        result = filter_garbled_words(words)
        assert [w["text"] for w in result] == ["Hello", "world"]

    def test_clean_words_all_kept(self):
        words = [_word("Hello", 72, 100), _word("world", 110, 100)]
        assert filter_garbled_words(words) == words

    def test_empty_input_returns_empty_list(self):
        assert filter_garbled_words([]) == []


class TestFilterPageNumberWords:
    _PAGE_HEIGHT = 792.0  # US Letter, points

    def test_standalone_number_in_top_margin_removed(self):
        """회귀 대상: 쪽번호는 페이지마다 값이 달라 strip_repeated_lines()로는
        못 잡는다 — 위치(상/하단 여백)와 형태(그 줄에 홀로)로 판단해야 한다."""
        words = [_word("7", 300, 20)]  # 상단 여백(10% = 79.2pt) 안
        assert filter_page_number_words(words, self._PAGE_HEIGHT) == []

    def test_standalone_number_in_bottom_margin_removed(self):
        words = [_word("42", 300, 770)]  # 하단 여백(90% = 712.8pt) 안
        assert filter_page_number_words(words, self._PAGE_HEIGHT) == []

    def test_number_in_body_area_kept(self):
        """여백 밖(본문 영역)에 있는 숫자는 쪽번호가 아니라 진짜 본문 내용일 수 있어 건드리지 않는다."""
        words = [_word("42", 300, 400)]
        assert filter_page_number_words(words, self._PAGE_HEIGHT) == words

    def test_number_sharing_row_with_other_words_kept(self):
        """같은 줄에 다른 단어가 있으면(예: "Page 7") 쪽번호 단독 줄이 아니므로 보존한다."""
        words = [_word("Page", 300, 20), _word("7", 340, 20)]
        assert filter_page_number_words(words, self._PAGE_HEIGHT) == words

    def test_non_numeric_standalone_word_in_margin_kept(self):
        words = [_word("Chapter", 300, 20)]
        assert filter_page_number_words(words, self._PAGE_HEIGHT) == words

    def test_empty_input_returns_empty_list(self):
        assert filter_page_number_words([], self._PAGE_HEIGHT) == []


class TestCalibrateWordXTolerance:
    def test_too_few_samples_returns_default(self):
        assert calibrate_word_x_tolerance([0.0, 0.1, 3.0]) == 3.0

    def test_tight_word_spacing_lowers_threshold(self):
        """회귀 대상: 실사용 PDF(2009년 발행 서적)에서 단어 사이 간격이 기본값
        3pt보다 좁아(약 2.8pt) 문장 전체가 한 단어로 붙어버린 사례."""
        within_word = [0.0] * 40 + [0.1] * 20
        between_word = [2.8] * 30
        gaps = within_word + between_word
        threshold = calibrate_word_x_tolerance(gaps)
        assert 0.1 < threshold < 2.8

    def test_wide_word_spacing_still_below_default(self):
        """단어 사이 간격이 기본값(3pt)보다 넓은 문서라도, 보정값은 여전히
        그 문서의 실제 간격보다 확실히 낮게 잡혀 정상 단어 분리를 해치지
        않는다 — default를 넘어서는 일은 없다."""
        within_word = [0.0] * 40
        between_word = [3.5] * 30 + [4.0] * 20
        gaps = within_word + between_word
        threshold = calibrate_word_x_tolerance(gaps)
        assert threshold <= 3.0
        assert threshold < min(between_word)

    def test_never_exceeds_default_even_with_wide_gaps(self):
        gaps = [0.0] * 30 + [10.0] * 30
        assert calibrate_word_x_tolerance(gaps) <= 3.0

    def test_first_jump_used_not_largest_jump(self):
        """전체에서 가장 큰 도약이 아니라, 0 근처 군집을 벗어나는 첫 도약을
        경계로 써야 한다 — 뒤쪽의 드문 이상치 구간에 더 큰 도약이 있어도
        속으면 안 된다."""
        gaps = [0.0] * 30 + [1.5] * 30 + [16.0] * 30  # 1.5 근처가 진짜 경계
        threshold = calibrate_word_x_tolerance(gaps)
        assert threshold < 2.0


class TestDetectDocumentBulletChars:
    def test_frequently_repeated_leading_letter_detected(self):
        """회귀 대상: 특정 PDF의 커스텀 불릿 폰트가 글리프를 알파벳 한 글자
        (구두점 없음)로 잘못 매핑해 내보내는 경우 — 실사용 PDF로 확인된 문제."""
        raw = "\n".join([f"q Item number {i} in the list" for i in range(6)])
        assert _detect_document_bullet_chars(raw) == {"q"}

    def test_below_threshold_not_detected(self):
        raw = "\n".join([f"q Item number {i}" for i in range(3)])
        assert _detect_document_bullet_chars(raw, min_occurrences=5) == set()

    def test_private_use_area_symbol_font_glyph_detected(self):
        """회귀 대상: Word 등에서 만든 오래된 PDF는 Wingdings류 심볼 폰트의
        불릿 글리프를 유니코드 사용자영역(U+E000~U+F8FF)에 매핑한다 — 실사용
        PDF에서 3천 번 넘게 등장하는 불릿이 전혀 인식되지 않던 사례로 확인."""
        bullet = ""
        raw = "\n".join([f"{bullet} Item number {i} in the list" for i in range(6)])
        assert _detect_document_bullet_chars(raw) == {bullet}

    def test_common_single_letter_words_excluded_even_if_frequent(self):
        """ "a"/"i"는 실제 영어 단어라 아무리 반복돼도 불릿으로 오인하면 안 된다."""
        raw = "\n".join([f"a book about topic {i}" for i in range(10)])
        assert _detect_document_bullet_chars(raw) == set()

    def test_no_candidates_returns_empty_set(self):
        raw = "Just a normal paragraph with no repeated single-letter line starts."
        assert _detect_document_bullet_chars(raw) == set()


class TestCleanParagraphsDocumentBullets:
    def test_document_specific_bullet_char_splits_paragraphs(self):
        """clean_paragraphs()가 _detect_document_bullet_chars()로 추론한 불릿도
        _BULLET_MARKER_RE와 동일하게 단락 경계로 취급해야 한다."""
        raw = "\n".join([f"q Item number {i} in the list" for i in range(6)])
        result = clean_paragraphs(raw)
        assert result.count("\n\n") == 5  # 6개 항목 → 단락 5번 구분

    def test_infrequent_single_letter_line_not_treated_as_bullet(self):
        """빈도가 낮으면(우연) 불릿으로 취급하지 않아 하드랩 해제 로직이 그대로 적용된다."""
        raw = "q\nis a rare standalone letter here"
        result = clean_paragraphs(raw)
        assert "\n\n" not in result


class TestRowsToTableMarkdown:
    def test_cell_containing_pipe_character_is_escaped(self):
        """회귀 테스트: CLI 플래그 설명("true|false"), 타입 유니온("str|None")
        같은 기술 문서 표에 흔한 "|" 문자가 셀 안에 있으면 이스케이프 없이
        그대로 파이프 표 구분자로 오인돼 열이 어긋났다(실사용 재현·확인됨)."""
        rows = [
            [_word("Col1", 0, 0), _word("Col2", 100, 0), _word("Col3", 200, 0)],
            [_word("cmd", 0, 20), _word("a|b", 100, 20), _word("note", 200, 20)],
        ]
        md = _rows_to_table_markdown(rows)

        import markdown

        html = markdown.markdown(md, extensions=["tables"])
        assert "<td>a|b</td>" in html  # 한 셀로 유지됨(2개 셀로 안 쪼개짐)
        assert html.count("<td>") == 3  # 헤더 3열 그대로, 행이 안 늘어남


class TestDetectTable:
    def test_prose_is_not_misidentified_as_table(self):
        """회귀 대상: 단어 x0를 문서 전체에서 무작정 클러스터링하면 왼쪽 정렬된
        산문도 표로 오인된다 — 실제로 검증된 오탐. within-row 간격 분석으로
        고쳐진 뒤에는 산문이 표로 감지되지 않아야 한다."""
        rows = _group_into_rows(
            _prose_words(
                [
                    "This is the first line of a normal paragraph that wraps naturally",
                    "across several lines without any consistent word alignment at all",
                    "because real prose text reflows differently on every single line",
                ]
            )
        )
        assert detect_table(rows) is None

    def test_genuine_table_detected(self):
        data = [
            ["Name", "Age", "City"],
            ["Alice", "30", "Seoul"],
            ["Bob", "25", "Busan"],
            ["Carol", "40", "Incheon"],
        ]
        words = [
            w
            for i, row in enumerate(data)
            for w in (
                _word(row[0], 72, 100 + i * 20),
                _word(row[1], 250, 100 + i * 20),
                _word(row[2], 400, 100 + i * 20),
            )
        ]
        rows = _group_into_rows(words)
        region = detect_table(rows)
        assert region == (0, 4)

    def test_too_few_rows_not_detected_as_table(self):
        data = [["Name", "Age"], ["Alice", "30"]]
        words = [
            w
            for i, row in enumerate(data)
            for w in (_word(row[0], 72, 100 + i * 20), _word(row[1], 250, 100 + i * 20))
        ]
        rows = _group_into_rows(words)
        assert detect_table(rows, min_rows=3) is None


class TestRowGroups:
    def test_close_words_form_one_group(self):
        row = [_word("Hello", 72, 100), _word("world", 110, 100)]
        assert len(_row_groups(row)) == 1

    def test_widely_spaced_words_form_separate_groups(self):
        row = [_word("Name", 72, 100), _word("Alice", 250, 100)]
        groups = _row_groups(row)
        assert len(groups) == 2

    def test_empty_row_returns_no_groups(self):
        assert _row_groups([]) == []


class TestStripRepeatedLines:
    def test_line_repeated_on_every_page_is_removed(self):
        pages = [
            "Title A\nFooter\ncontent 1",
            "Title B\nFooter\ncontent 2",
            "Title C\nFooter\ncontent 3",
        ]
        result = strip_repeated_lines(pages)
        assert all("Footer" not in p for p in result)
        assert "Title A" in result[0] and "content 1" in result[0]

    def test_single_page_returned_unchanged(self):
        """반복 여부를 판단할 표본(2페이지 이상)이 없으면 그대로 반환한다."""
        pages = ["Title\nFooter\ncontent"]
        assert strip_repeated_lines(pages) == pages

    def test_line_below_threshold_is_kept(self):
        """min_fraction 미만으로만 등장하는 줄은 진짜 본문일 수 있어 지우지 않는다."""
        pages = ["Footer\npage one", "page two", "page three", "page four"]
        result = strip_repeated_lines(pages, min_fraction=0.5)
        assert "Footer" in result[0]

    def test_repeated_line_within_same_page_counts_once(self):
        """같은 페이지 안에서 같은 줄이 여러 번 나와도 그 페이지는 1회로만 센다."""
        pages = ["Footer\nFooter\ncontent 1", "unique page two"]
        result = strip_repeated_lines(pages, min_fraction=0.5)
        # 2페이지 중 1페이지에만 등장(중복 카운트 안 함) → threshold(max(2, 1)=2) 미달로 유지
        assert "Footer" in result[0]

    def test_no_repeated_lines_returns_pages_unchanged(self):
        pages = ["unique one", "unique two", "unique three"]
        assert strip_repeated_lines(pages) == pages

    def test_table_header_repeated_across_pages_is_preserved(self):
        """회귀 테스트: 긴 표가 페이지를 넘어갈 때 매 페이지 표 헤더를
        반복하는 건 실제 PDF의 흔한 조판 관행인데, 예전엔 이 헤더·구분선을
        "동일 문자열이 여러 페이지에 반복 = 러닝 헤더"로 오인해 모든
        페이지에서 지워버렸다(실사용 재현·확인됨) — 헤더·구분선이 없으면
        이어지는 데이터 행만 남아 표 자체로 인식되지 않는다."""
        pages = [
            "| Name | Value |\n| ---- | ----- |\n| a | 1 |\n| b | 2 |",
            "| Name | Value |\n| ---- | ----- |\n| c | 3 |\n| d | 4 |",
            "| Name | Value |\n| ---- | ----- |\n| e | 5 |\n| f | 6 |",
        ]
        result = strip_repeated_lines(pages)
        for page in result:
            assert "| Name | Value |" in page
            assert "| ---- | ----- |" in page

    def test_non_table_running_header_still_removed_alongside_table(self):
        """표 행 보존 예외가 일반 러닝 헤더/푸터 제거까지 막으면 안 된다."""
        pages = [
            "Running Header\n| Name | Value |\n| ---- | ----- |\n| a | 1 |",
            "Running Header\n| Name | Value |\n| ---- | ----- |\n| b | 2 |",
        ]
        result = strip_repeated_lines(pages)
        assert all("Running Header" not in p for p in result)
        assert all("| Name | Value |" in p for p in result)

    def test_malformed_row_missing_closing_pipe_is_still_treated_as_repeatable(self):
        """회귀 테스트: 표 행 판정을 단순히 `line.startswith("|")`로만 하면,
        닫는 "|"가 없는 기형/잘린 줄(우연히 "|"로 시작하는 러닝 헤더 등)까지
        표 행으로 오판해 반복 제거 대상에서 빠뜨린다 — clean_paragraphs()가
        쓰는 `_TABLE_ROW_RE`(양쪽 끝 `|` 모두 확인)와 같은 기준을 써야 한다."""
        pages = [
            "| malformed row without close\ncontent 1",
            "| malformed row without close\ncontent 2",
            "| malformed row without close\ncontent 3",
        ]
        result = strip_repeated_lines(pages)
        assert all("malformed" not in p for p in result)


class TestJoinPageTexts:
    """join_page_texts()의 페이지 경계 이어붙이기(순수 함수)."""

    def test_sentence_cut_at_page_end_is_joined_with_single_newline(self):
        """페이지 끝 줄이 문장부호로 안 끝나면(문장이 페이지 중간에
        잘렸다는 뜻) 빈 줄이 아니라 줄바꿈 하나로 이어붙여야
        clean_paragraphs()의 하드랩 해제가 페이지 경계에도 그대로 먹는다."""
        pages = ["This sentence runs across the page", "boundary without a period in between."]
        result = join_page_texts(pages)
        assert result == (
            "This sentence runs across the page\n"
            "boundary without a period in between."
        )

    def test_sentence_ending_cleanly_is_joined_with_blank_line(self):
        """페이지가 문장부호로 깔끔하게 끝나면 기존처럼 빈 줄(강한 단락
        구분)로 이어붙인다 — 다음 페이지가 새 단락이라는 기존 가정을
        안전하게 유지한다."""
        pages = ["First page ends cleanly.", "Second page starts fresh."]
        result = join_page_texts(pages)
        assert result == "First page ends cleanly.\n\nSecond page starts fresh."

    def test_end_to_end_merge_survives_clean_paragraphs(self):
        """join_page_texts() → clean_paragraphs() 전체 경로로, 페이지
        경계에서 잘린 문장이 최종적으로 하나의 단락으로 합쳐지는지
        확인한다(회귀 테스트 — 이전엔 "\\n\\n".join(pages)이라 이 지점에서
        무조건 단락이 갈라졌다)."""
        pages = ["The quick brown fox jumps over the", "lazy dog in the morning sun."]
        result = clean_paragraphs(join_page_texts(pages))
        assert result == "The quick brown fox jumps over the lazy dog in the morning sun."
        assert "\n\n" not in result

    def test_hyphenated_word_split_across_page_boundary_is_rejoined(self):
        """단어 중간 하이픈 개행이 페이지 경계에 걸쳐도(페이지 끝이
        "exam-"처럼 하이픈으로 끝남) clean_paragraphs()의 하이픈 이어붙이기
        규칙이 페이지 내부와 동일하게 적용돼야 한다."""
        pages = ["This is an exam-", "ple of a hyphenated word break."]
        result = clean_paragraphs(join_page_texts(pages))
        assert result == "This is an example of a hyphenated word break."

    def test_table_row_at_page_end_is_still_handled_correctly_by_clean_paragraphs(self):
        """표 행으로 끝나는 페이지도(문장부호로 안 끝나 줄바꿈 하나로
        이어붙여짐) clean_paragraphs()가 표 행 자체의 패턴만 보고 표 블록을
        올바르게 닫으므로 다음 페이지 내용과 뒤섞이지 않는다."""
        pages = ["| a | b |\n| - | - |\n| 1 | 2 |", "New paragraph after the table."]
        result = clean_paragraphs(join_page_texts(pages))
        assert "| a | b |" in result
        assert "New paragraph after the table." in result
        assert result.index("| 1 | 2 |") < result.index("New paragraph after the table.")

    def test_empty_page_falls_back_to_blank_line_separator(self):
        """마지막 줄이 없는(완전히 빈) 페이지는 판단 근거가 없으므로
        안전하게 빈 줄로 유지한다."""
        pages = ["First page.", "", "Third page."]
        result = join_page_texts(pages)
        assert result == "First page.\n\n\n\nThird page."

    def test_single_page_returned_unchanged(self):
        assert join_page_texts(["only page"]) == "only page"

    def test_empty_list_returns_empty_string(self):
        assert join_page_texts([]) == ""


class TestSlugifyChapterTitle:
    """slugify_chapter_title()의 파일명 안전 slug 변환(순수 함수)."""

    def test_spaces_become_underscores(self):
        assert slugify_chapter_title("Getting Started") == "Getting_Started"

    def test_punctuation_and_path_unsafe_chars_are_stripped(self):
        assert slugify_chapter_title("Step 1: Setup/Config?") == "Step_1_Setup_Config"

    def test_korean_text_is_preserved(self):
        assert slugify_chapter_title("스킬 설계와 등록") == "스킬_설계와_등록"

    def test_long_title_is_truncated(self):
        result = slugify_chapter_title("word " * 20, max_len=20)
        assert len(result) <= 20

    def test_symbols_only_falls_back_to_untitled(self):
        assert slugify_chapter_title("### !!! ???") == "untitled"

    def test_empty_string_falls_back_to_untitled(self):
        assert slugify_chapter_title("") == "untitled"


class TestSplitBodyIntoChapters:
    """split_body_into_chapters()의 "## " 경계 분할(순수 함수)."""

    def test_splits_at_each_heading_marker(self):
        body = "## Intro\n\nIntro text.\n\n## Chapter Two\n\nSecond text."
        result = split_body_into_chapters(body, doc_title="Book")
        assert result == [
            ("Intro", "Intro text."),
            ("Chapter Two", "Second text."),
        ]

    def test_content_before_first_heading_becomes_doc_title_chapter(self):
        """첫 "## " 이전에 내용이 있으면(표지·서문 등) 버리지 않고
        doc_title 챕터로 보존해야 한다."""
        body = "Cover page text.\n\n## Chapter One\n\nFirst chapter text."
        result = split_body_into_chapters(body, doc_title="My Book")
        assert result == [
            ("My Book", "Cover page text."),
            ("Chapter One", "First chapter text."),
        ]

    def test_no_heading_markers_returns_single_doc_title_chapter(self):
        body = "Just plain text with no headings at all."
        result = split_body_into_chapters(body, doc_title="My Book")
        assert result == [("My Book", body)]

    def test_empty_body_with_no_headings_returns_single_empty_chapter(self):
        assert split_body_into_chapters("", doc_title="My Book") == [("My Book", "")]

    def test_ignores_heading_marker_literally_inside_code_fence(self):
        """코드펜스 안의 리터럴 "## " 줄(마크다운 문법을 설명하는 PDF 등)은
        챕터 경계로 오인하면 안 된다 — chapter_split.py의
        find_heading_boundaries()가 build html/pdf 경로에서 이미 펜스 블록을
        피하는 것과 같은 보호가 import 직후 분할에도 있어야 한다(실사용
        재현됨: 닫는 펜스 없는 챕터 + 코드 안 문자열이 챕터 제목이 되는 버그)."""
        body = (
            "## Chapter One\n\n"
            "Body text.\n\n"
            "```\n"
            "## not a real heading\n"
            "print('hello')\n"
            "```\n\n"
            "More body text.\n\n"
            "## Chapter Two\n\n"
            "Second chapter text."
        )
        result = split_body_into_chapters(body, doc_title="Book")
        assert result == [
            (
                "Chapter One",
                "Body text.\n\n```\n## not a real heading\nprint('hello')\n```\n\nMore body text.",
            ),
            ("Chapter Two", "Second chapter text."),
        ]
        assert len(_heading_matches_outside_fences(body)) == 2


def test_import_pdf_produces_buildable_corpus(tmp_path: Path):
    """import_pdf()의 산출물이 manifest.resolve()로 실제 빌드 가능한 단일
    챕터 코퍼스(3순위 자연정렬)로 해석되는지 확인한다 — 파일 존재만으로는
    "빌드 가능한 코퍼스"라는 실제 계약을 증명하지 못한다."""
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(_make_minimal_pdf(["Hello world.", "This is a test PDF."]))
    out_dir = tmp_path / "corpus"

    md_path = import_pdf(pdf_path, out_dir)

    assert md_path.exists()
    content = md_path.read_text(encoding="utf-8")
    assert content.startswith("# book\n\n")
    assert "Hello world." in content

    from mdbook_binder.manifest import BookConfig

    config = BookConfig.load(out_dir)
    chapters, tier = resolve_verbose(out_dir, config)
    assert tier == TIER_NATURAL_SORT
    assert len(chapters) == 1
    assert chapters[0].path == md_path


def test_import_pdf_merges_sentence_cut_across_real_page_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """import_pdf()가 extract_pdf_text()의 페이지별 결과를 join_page_texts()로
    이어붙이는지 확인하는 배선 테스트 — extract_pdf_text()를 가짜로
    바꿔 "페이지 경계에서 문장이 잘림"을 직접 재현한다(진짜 다단 PDF를
    손으로 구성하는 것보다 간단하고, 단위 테스트(TestJoinPageTexts)가
    이미 검증한 순수 로직을 여기서 다시 증명할 필요는 없다 — 여기서는
    import_pdf()가 그 로직을 실제로 호출하는지만 본다)."""

    def fake_extract_pdf_text(pdf_path, *, images_dir=None, detect_headings=True):
        return ["This sentence runs across the page", "boundary without a period."]

    monkeypatch.setattr("mdbook_binder.pdf_import.extract_pdf_text", fake_extract_pdf_text)
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(_make_minimal_pdf(["placeholder"]))
    out_dir = tmp_path / "corpus"

    md_path = import_pdf(pdf_path, out_dir)
    content = md_path.read_text(encoding="utf-8")

    assert "This sentence runs across the page boundary without a period." in content


def test_import_pdf_writes_minimal_book_yaml_with_english_language(tmp_path: Path):
    """회귀 테스트: 본문에 한글이 없는 PDF는 detect_text_language()가 "en"을
    반환해 이전과 동일한 book.yaml이 나와야 한다(하위호환)."""
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(_make_minimal_pdf(["Hello world."]))
    out_dir = tmp_path / "corpus"

    import_pdf(pdf_path, out_dir)

    import yaml

    data = yaml.safe_load((out_dir / "book.yaml").read_text(encoding="utf-8"))
    assert data == {"language": "en"}


def test_import_pdf_language_override_takes_precedence_over_autodetect(tmp_path: Path):
    """--language로 직접 지정하면 본문 언어 자동 추론을 건너뛰고 그 값을
    그대로 book.yaml에 쓴다 — 휴리스틱이 짧은 문서에서 틀릴 수 있는 경우의
    탈출구가 실제로 작동하는지 확인한다(본문은 영문뿐이라 자동 추론만
    했다면 "en"이 나와야 할 상황)."""
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(_make_minimal_pdf(["Hello world."]))
    out_dir = tmp_path / "corpus"

    import_pdf(pdf_path, out_dir, language="ko")

    import yaml

    data = yaml.safe_load((out_dir / "book.yaml").read_text(encoding="utf-8"))
    assert data == {"language": "ko"}


class TestDetectTextLanguage:
    """detect_text_language()의 한글/라틴 비율 기반 언어 추론(순수 함수)."""

    def test_pure_english_text_returns_en(self):
        assert detect_text_language("Hello world, this is an English document.") == "en"

    def test_pure_korean_text_returns_ko(self):
        assert detect_text_language("이것은 한글로만 작성된 문서입니다.") == "ko"

    def test_korean_document_with_english_jargon_still_returns_ko(self):
        """한글 기술 문서에 영문 API 이름·약어가 섞여도(흔한 패턴) 한글
        비율이 과반 미만이 될 수 있으므로, 단순 다수결이 아니라 비교적
        낮은 임계값(기본 0.3)으로 판정해야 한다."""
        text = (
            "이 API는 REST 엔드포인트로 JSON 요청을 받아 처리한 뒤 "
            "결과를 데이터베이스에 저장하고 클라이언트에 반환합니다. "
            "타임아웃·재시도·로깅 설정은 config.yaml에서 관리합니다."
        )
        assert detect_text_language(text) == "ko"

    def test_english_document_with_korean_proper_noun_still_returns_en(self):
        """영문 문서에 한글 고유명사 한두 개가 섞인 정도로는 "ko"로
        오판하지 않아야 한다."""
        text = (
            "This report was prepared by 김민준 for the quarterly review. "
            "It covers revenue growth, cost structure, and next steps for "
            "the engineering team across all regions this fiscal year."
        )
        assert detect_text_language(text) == "en"

    def test_no_letters_at_all_falls_back_to_en(self):
        """숫자·기호만 있어 판단 근거가 없으면 기존 동작과의 하위호환을
        위해 "en"으로 폴백한다."""
        assert detect_text_language("123-456 / 789.00 (#1)") == "en"

    def test_empty_string_falls_back_to_en(self):
        assert detect_text_language("") == "en"

    def test_custom_threshold_is_respected(self):
        text = "가나다 ABCDEFGHIJ"  # 한글 3자 vs 라틴 10자 → 비율 약 0.23
        assert detect_text_language(text, min_hangul_fraction=0.5) == "en"
        assert detect_text_language(text, min_hangul_fraction=0.2) == "ko"


def test_import_pdf_detects_larger_font_heading_and_enables_split(tmp_path: Path):
    """본문보다 눈에 띄게 큰 짧은 줄은 챕터 제목 후보로 감지돼 "## " 마커가
    붙고, book.yaml에 split 설정이 자동으로 생겨 바로 build html만 돌려도
    사이드바가 챕터별로 나뉘게 해야 한다."""
    placements = [
        ("Chapter One", 72, 700, 24),
        (
            "This is the first body paragraph with plenty of words for font size calibration sampling.",
            72,
            670,
            12,
        ),
        (
            "Another body sentence here to make sure enough character samples exist for calibration.",
            72,
            650,
            12,
        ),
    ]
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(_make_pdf_with_font_sizes(placements))
    out_dir = tmp_path / "corpus"

    md_path = import_pdf(pdf_path, out_dir)
    body = md_path.read_text(encoding="utf-8")

    assert "## Chapter One" in body

    import yaml

    data = yaml.safe_load((out_dir / "book.yaml").read_text(encoding="utf-8"))
    assert data == {"language": "en", "split": {"files": [md_path.name], "heading_level": 2}}


def test_import_pdf_split_files_writes_separate_chapter_files(tmp_path: Path):
    """--split-files(split_files=True)로 헤딩이 2개 이상 감지되면 단일 파일
    대신 Chapter_NN_*.md 파일 여러 개로 물리적으로 쪼개지고, 첫 헤딩 이전의
    표지 텍스트는 버려지지 않고 doc_title 챕터로 보존돼야 한다. 그 결과가
    manifest.py의 3순위 자연정렬 폴백으로 올바른 순서의 빌드 가능한
    코퍼스로 해석되는지도 함께 확인한다."""
    placements = [
        ("Cover page text before any heading for lead content test.", 72, 760, 12),
        ("Chapter One", 72, 700, 24),
        (
            "This is the first body paragraph with plenty of words for font size calibration sampling.",
            72,
            670,
            12,
        ),
        (
            "Another body sentence here to make sure enough character samples exist for calibration.",
            72,
            645,
            12,
        ),
        ("Chapter Two", 72, 585, 24),
        (
            "Second chapter body paragraph with plenty of words for font size calibration sampling too.",
            72,
            555,
            12,
        ),
        (
            "Yet another body sentence here to make sure enough character samples exist for calibration.",
            72,
            530,
            12,
        ),
    ]
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(_make_pdf_with_font_sizes(placements))
    out_dir = tmp_path / "corpus"

    result = import_pdf(pdf_path, out_dir, title="Test Book", split_files=True)

    assert isinstance(result, list)
    assert [p.name for p in result] == [
        "Chapter_01_Test_Book.md",
        "Chapter_02_Chapter_One.md",
        "Chapter_03_Chapter_Two.md",
    ]
    assert result[0].read_text(encoding="utf-8").startswith(
        "# Test Book\n\nCover page text before any heading for lead content test.\n"
    )
    assert result[1].read_text(encoding="utf-8").startswith("# Chapter One\n\n")
    assert result[2].read_text(encoding="utf-8").startswith("# Chapter Two\n\n")

    import yaml

    data = yaml.safe_load((out_dir / "book.yaml").read_text(encoding="utf-8"))
    assert data == {"language": "en"}

    from mdbook_binder.manifest import BookConfig

    config = BookConfig.load(out_dir)
    chapters, tier = resolve_verbose(out_dir, config)
    assert tier == TIER_NATURAL_SORT
    assert [c.path.name for c in chapters] == [
        "Chapter_01_Test_Book.md",
        "Chapter_02_Chapter_One.md",
        "Chapter_03_Chapter_Two.md",
    ]


def test_import_pdf_split_files_without_headings_falls_back_to_single_file(tmp_path: Path):
    """헤딩이 하나도 감지되지 않으면 split_files=True여도 쪼갤 경계 자체가
    없으므로 기존처럼 단일 Path를 반환해야 한다."""
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(_make_minimal_pdf(["Hello world.", "This is a test PDF."]))
    out_dir = tmp_path / "corpus"

    result = import_pdf(pdf_path, out_dir, split_files=True)

    assert isinstance(result, Path)
    assert result.exists()


def test_import_pdf_detect_chapter_headings_false_skips_detection(tmp_path: Path):
    """--no-headings(= detect_chapter_headings=False)를 주면 폰트 크기가
    달라도 헤딩을 감지하지 않고 기존 동작(단일 섹션) 그대로여야 한다."""
    placements = [
        ("Chapter One", 72, 700, 24),
        (
            "This is the first body paragraph with plenty of words for font size calibration sampling.",
            72,
            670,
            12,
        ),
        (
            "Another body sentence here to make sure enough character samples exist for calibration.",
            72,
            650,
            12,
        ),
    ]
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(_make_pdf_with_font_sizes(placements))
    out_dir = tmp_path / "corpus"

    md_path = import_pdf(pdf_path, out_dir, detect_chapter_headings=False)
    body = md_path.read_text(encoding="utf-8")

    assert "## Chapter One" not in body
    assert "Chapter One" in body

    import yaml

    data = yaml.safe_load((out_dir / "book.yaml").read_text(encoding="utf-8"))
    assert data == {"language": "en"}


def test_import_pdf_title_override_sets_filename_and_heading(tmp_path: Path):
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(_make_minimal_pdf(["Hello world."]))
    out_dir = tmp_path / "corpus"

    md_path = import_pdf(pdf_path, out_dir, title="My Custom Title")

    assert md_path.name == "My Custom Title.md"
    assert md_path.read_text(encoding="utf-8").startswith("# My Custom Title\n\n")


def test_import_pdf_reads_two_column_layout_in_correct_order(tmp_path: Path):
    """회귀 대상: y좌표 대역만으로 줄을 재구성하면(pypdf layout 모드) 2단
    레이아웃에서 같은 높이의 좌/우 컬럼 텍스트가 한 줄에 섞여버렸다 — 왼쪽
    컬럼을 위→아래로 다 읽은 뒤 오른쪽 컬럼으로 넘어가는 순서가 맞아야 한다."""
    placements = [
        ("Left column line one.", 72, 700),
        ("Right column line one.", 320, 700),
        ("Left column line two.", 72, 680),
        ("Right column line two.", 320, 680),
        ("Left column line three.", 72, 660),
        ("Right column line three.", 320, 660),
    ]
    pdf_path = tmp_path / "two_col.pdf"
    pdf_path.write_bytes(_make_positioned_pdf(placements))
    out_dir = tmp_path / "corpus"

    md_path = import_pdf(pdf_path, out_dir)
    body = md_path.read_text(encoding="utf-8")

    left_end = body.index("Left column line three.")
    right_start = body.index("Right column line one.")
    assert left_end < right_start, "왼쪽 컬럼을 다 읽기 전에 오른쪽 컬럼 내용이 먼저 나옴"


def test_import_pdf_renders_genuine_table_as_markdown(tmp_path: Path):
    data = [
        ["Name", "Age", "City"],
        ["Alice", "30", "Seoul"],
        ["Bob", "25", "Busan"],
        ["Carol", "40", "Incheon"],
    ]
    placements = [
        (cell, x, 700 - i * 20)
        for i, row in enumerate(data)
        for cell, x in zip(row, (72, 250, 400))
    ]
    pdf_path = tmp_path / "table.pdf"
    pdf_path.write_bytes(_make_positioned_pdf(placements))
    out_dir = tmp_path / "corpus"

    md_path = import_pdf(pdf_path, out_dir)
    body = md_path.read_text(encoding="utf-8")

    assert "| Name" in body
    assert "| Alice" in body
    assert "-" * 3 in body  # 헤더 구분선(| --- | --- |)이 있어야 유효한 마크다운 표


def test_import_pdf_wraps_courier_lines_in_code_fence(tmp_path: Path):
    """실제 PDF(임베딩 없는 표준 14 폰트 Courier)로 fontname이 pdfplumber를
    거쳐 _is_code_row()까지 온전히 전달되는지 확인하는 종단 간 테스트."""
    placements = [
        ("Intro paragraph before the code sample.", 72, 700, "F1"),
        ("def hello():", 72, 670, "F2"),
        ("print(42)", 72, 656, "F2"),
        ("Outro paragraph after the code sample.", 72, 620, "F1"),
    ]
    pdf_path = tmp_path / "code.pdf"
    pdf_path.write_bytes(_make_pdf_with_fonts(placements))
    out_dir = tmp_path / "corpus"

    md_path = import_pdf(pdf_path, out_dir)
    body = md_path.read_text(encoding="utf-8")

    assert "```\ndef hello():\nprint(42)\n```" in body
    assert "Intro paragraph before the code sample." in body
    assert "Outro paragraph after the code sample." in body
    # 코드 블록 앞뒤 프로즈는 펜스 밖에 있어야 한다(코드로 오인돼 감싸이면 안 됨).
    assert "Intro paragraph before the code sample.\n\n```" in body
    assert "```\n\nOutro paragraph after the code sample." in body


def _fake_image(hash_val: str, x0: float = 0, top: float = 0) -> dict:
    return {
        "x0": x0,
        "x1": x0 + 40,
        "top": top,
        "bottom": top + 40,
        "data": b"fake",
        "ext": "png",
        "hash": hash_val,
    }


class TestFilterRepeatedImages:
    def test_image_repeated_on_every_page_removed(self):
        """회귀 대상은 없지만 strip_repeated_lines()와 동일한 발상 —
        매 페이지 반복되는 로고/아이콘은 본문 내용이 아니라 장식용이다."""
        pages = [[_fake_image("logo")], [_fake_image("logo")], [_fake_image("logo")]]
        result = _filter_repeated_images(pages)
        assert result == [[], [], []]

    def test_unique_images_kept(self):
        pages = [[_fake_image("a")], [_fake_image("b")], [_fake_image("c")]]
        assert _filter_repeated_images(pages) == pages

    def test_single_page_returned_unchanged(self):
        pages = [[_fake_image("logo")]]
        assert _filter_repeated_images(pages) == pages

    def test_below_threshold_kept(self):
        pages = [[_fake_image("logo")], [], [], []]
        result = _filter_repeated_images(pages, min_fraction=0.5)
        assert result[0] == [_fake_image("logo")]


class TestSaveImagesAndBuildElements:
    def test_writes_file_and_returns_positioned_markdown_element(self, tmp_path: Path):
        pages_images = [
            [
                {
                    "x0": 10.0,
                    "x1": 50.0,
                    "top": 20.0,
                    "bottom": 60.0,
                    "data": b"pngdata",
                    "ext": "png",
                }
            ]
        ]
        images_dir = tmp_path / "images"

        result = _save_images_and_build_elements(pages_images, images_dir)

        assert len(result) == 1 and len(result[0]) == 1
        element = result[0][0]
        assert element["text"] == "![](images/page0001_img1.png)"
        assert element["x0"] == 10.0 and element["top"] == 20.0
        saved = images_dir / "page0001_img1.png"
        assert saved.read_bytes() == b"pngdata"

    def test_no_images_creates_no_directory(self, tmp_path: Path):
        images_dir = tmp_path / "images"
        result = _save_images_and_build_elements([[], []], images_dir)
        assert result == [[], []]
        assert not images_dir.exists()


def test_import_pdf_extracts_image_and_places_it_in_reading_order(tmp_path: Path):
    pdf_path = tmp_path / "with_image.pdf"
    pdf_path.write_bytes(
        _make_pdf_with_image(
            [("Before the image.", 72, 700), ("After the image.", 72, 300)], image_xy=(100, 500)
        )
    )
    out_dir = tmp_path / "corpus"

    md_path = import_pdf(pdf_path, out_dir)
    body = md_path.read_text(encoding="utf-8")

    assert (out_dir / "images" / "page0001_img1.png").exists()
    assert "![](images/page0001_img1.png)" in body
    before_idx = body.index("Before the image.")
    image_idx = body.index("![](images/")
    after_idx = body.index("After the image.")
    assert before_idx < image_idx < after_idx, (
        "이미지가 실제 페이지 위치(중간)가 아니라 엉뚱한 순서에 배치됨"
    )


def test_import_pdf_extract_images_false_skips_images(tmp_path: Path):
    pdf_path = tmp_path / "with_image.pdf"
    pdf_path.write_bytes(_make_pdf_with_image([("Hello world.", 72, 700)]))
    out_dir = tmp_path / "corpus"

    md_path = import_pdf(pdf_path, out_dir, extract_images=False)
    body = md_path.read_text(encoding="utf-8")

    assert "![](images/" not in body
    assert not (out_dir / "images").exists()


def test_import_pdf_filters_tiny_decorative_images(tmp_path: Path):
    pdf_path = tmp_path / "tiny_image.pdf"
    pdf_path.write_bytes(
        _make_pdf_with_image([("Hello world.", 72, 700)], image_wh=(2, 2), image_scale=1.0)
    )
    out_dir = tmp_path / "corpus"

    md_path = import_pdf(pdf_path, out_dir)
    body = md_path.read_text(encoding="utf-8")

    assert "![](images/" not in body
    assert not (out_dir / "images").exists()
