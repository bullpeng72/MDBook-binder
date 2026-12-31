"""manifest.resolve()의 3단계 우선순위 검증."""

import unicodedata
from pathlib import Path

import yaml

from mdbook_binder.manifest import (
    BookConfig,
    OrderConfig,
    SplitConfig,
    TranslationConfig,
    dedupe_suffix,
    resolve,
    resolve_split_targets,
    write_minimal_book_yaml,
)


def _write(root: Path, rel: str, content: str = "# Title\n\nbody\n") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def test_broken_book_yaml_falls_back_without_crashing(tmp_path: Path, capsys):
    """book.yaml이 깨진 YAML이어도 빌드는 죽지 않고 자동 감지로 폴백해야 한다.

    파싱 실패 경고에 YAMLError의 줄/컬럼 상세를 그대로 문자열 보간하면, 뒤에
    이어지는 안내 문구가 여러 줄짜리 에러 메시지의 마지막 줄에 그대로
    이어붙어 버린다 — 안내 문구가 항상 첫 줄에 온전히 나오는지 확인한다.
    """
    _write(tmp_path, "book.yaml", "a: [1, 2\nb: broken\n")

    config = BookConfig.load(tmp_path)

    assert config is None
    out = capsys.readouterr().out
    first_line = out.splitlines()[0]
    assert first_line.endswith("book.yaml 파싱 실패 — 설정 없이 자동 감지로 진행")


def test_natural_sort_fallback_includes_all_loose_files(tmp_path: Path):
    """1/1.5/2순위가 전부 실패하면(명명 규칙 없음) 트리 전체를 자연정렬로 포함한다."""
    _write(tmp_path, "b.md")
    _write(tmp_path, "a.md")
    _write(tmp_path, "sub/c.md")

    chapters = resolve(tmp_path, config=None)

    assert [c.path.name for c in chapters] == ["a.md", "b.md", "c.md"]


def test_explicit_config_order_wins_over_alphabetical(tmp_path: Path):
    """book.yaml의 order.files가 자연정렬보다 우선한다."""
    _write(tmp_path, "a.md")
    _write(tmp_path, "b.md")
    config = BookConfig(order=OrderConfig(files=["b.md", "a.md"]))

    chapters = resolve(tmp_path, config)

    assert [c.path.name for c in chapters] == ["b.md", "a.md"]


def test_part_chapter_convention_orders_by_roman_numeral(tmp_path: Path):
    """Part_로마숫자 규칙이 있으면 II보다 III이 뒤에, 알파벳순이 아니라 로마숫자 순으로 온다."""
    _write(tmp_path, "Part_III_third/Chapter_01_x.md")
    _write(tmp_path, "Part_I_first/Chapter_01_x.md")
    _write(tmp_path, "Part_II_second/Chapter_01_x.md")

    chapters = resolve(tmp_path, config=None)

    parts = [c.path.parent.name for c in chapters]
    assert parts == ["Part_I_first", "Part_II_second", "Part_III_third"]


def test_part_chapter_convention_orders_roman_numerals_past_ten(tmp_path: Path):
    """Part XI 이상은 I~X만 담은 조견표에 없어 전부 같은 보정값(99)으로 묶여
    상대 순서가 디렉터리 순회 순서에 좌우되던 버그(실사용 재현 — Part XIII까지
    있는 코퍼스를 빌드하려면 별도 몽키패치로 우회해야 했다)."""
    _write(tmp_path, "Part_XIII_c13/Chapter_01_x.md")
    _write(tmp_path, "Part_I_c1/Chapter_01_x.md")
    _write(tmp_path, "Part_XI_c11/Chapter_01_x.md")
    _write(tmp_path, "Part_X_c10/Chapter_01_x.md")
    _write(tmp_path, "Part_II_c2/Chapter_01_x.md")
    _write(tmp_path, "Part_XII_c12/Chapter_01_x.md")

    chapters = resolve(tmp_path, config=None)

    parts = [c.path.parent.name for c in chapters]
    assert parts == [
        "Part_I_c1",
        "Part_II_c2",
        "Part_X_c10",
        "Part_XI_c11",
        "Part_XII_c12",
        "Part_XIII_c13",
    ]


def test_back_matter_and_appendix_ordered_after_parts(tmp_path: Path):
    """9x_ 접두사 후주와 Appendix/는 Part 챕터들 뒤에 온다(정면 회귀 대상 버그)."""
    _write(tmp_path, "00_intro.md")
    _write(tmp_path, "99_afterword.md")
    _write(tmp_path, "Part_I_only/Chapter_01_x.md")
    _write(tmp_path, "Appendix/A_glossary.md")

    chapters = resolve(tmp_path, config=None)

    names = [c.path.name for c in chapters]
    assert names == ["00_intro.md", "Chapter_01_x.md", "99_afterword.md", "A_glossary.md"]


def test_exclude_matches_despite_nfc_nfd_mismatch(tmp_path: Path):
    """macOS(APFS)는 파일명을 NFD로 저장하지만 book.yaml은 보통 NFC로 작성된다 —
    exclude 패턴이 시각적으로 동일한 파일명을 정규화형 차이로 놓치면 안 된다."""
    nfc_name = unicodedata.normalize("NFC", "00_기획안.md")
    nfd_name = unicodedata.normalize("NFD", "00_기획안.md")
    assert nfc_name != nfd_name  # 바이트열은 실제로 다름을 전제로 검증

    _write(tmp_path, nfd_name)  # 디스크엔 NFD로 존재(macOS 기본 동작 재현)
    _write(tmp_path, "Part_I_only/Chapter_01_x.md")
    config = BookConfig(exclude=[nfc_name])  # book.yaml엔 NFC로 작성

    chapters = resolve(tmp_path, config)

    assert [c.path.name for c in chapters] == ["Chapter_01_x.md"]


def test_toc_manifest_auto_detected_without_config(tmp_path: Path):
    """book.yaml 없이도 ```toc 펜스가 있는 파일을 자동으로 매니페스트로 채택한다."""
    _write(tmp_path, "Part_I_intro/Chapter_01_hello.md")
    _write(
        tmp_path,
        "00_toc.md",
        "# 목차\n\n```toc\n1|서론|1|hello|narrative\n```\n",
    )

    chapters = resolve(tmp_path, config=None)

    assert len(chapters) == 1
    assert chapters[0].path.name == "Chapter_01_hello.md"
    assert chapters[0].part_label == "Part 1. 서론"


class TestTranslationConfig:
    def test_defaults_to_none_when_absent(self, tmp_path: Path):
        """book.yaml에 translation: 섹션이 없으면 order와 마찬가지로 None이어야 한다."""
        _write(tmp_path, "book.yaml", "title: 예시\n")

        config = BookConfig.load(tmp_path)
        assert config is not None

        assert config.translation is None

    def test_parses_full_section_from_book_yaml(self, tmp_path: Path):
        _write(
            tmp_path,
            "book.yaml",
            "translation:\n"
            "  model: llama3:8b\n"
            "  host: http://remote:11434\n"
            "  timeout: 120\n"
            "  chunk_chars: 500\n"
            "  temperature: 0.1\n"
            "  num_ctx: 16384\n",
        )

        config = BookConfig.load(tmp_path)
        assert config is not None

        assert config.translation == TranslationConfig(
            model="llama3:8b",
            host="http://remote:11434",
            timeout=120,
            chunk_chars=500,
            temperature=0.1,
            num_ctx=16384,
        )

    def test_partial_section_falls_back_to_dataclass_defaults(self, tmp_path: Path):
        """일부 필드만 지정하면 나머지는 TranslationConfig 기본값을 그대로 쓴다."""
        _write(tmp_path, "book.yaml", "translation:\n  model: llama3:8b\n")

        config = BookConfig.load(tmp_path)
        assert config is not None
        assert config.translation is not None

        assert config.translation.model == "llama3:8b"
        assert config.translation.host == TranslationConfig().host
        assert config.translation.timeout == TranslationConfig().timeout
        assert config.translation.chunk_chars == TranslationConfig().chunk_chars
        assert config.translation.temperature == TranslationConfig().temperature
        assert config.translation.num_ctx == TranslationConfig().num_ctx


class TestSplitConfig:
    def test_defaults_to_none_when_absent(self, tmp_path: Path):
        _write(tmp_path, "book.yaml", "title: 예시\n")

        config = BookConfig.load(tmp_path)
        assert config is not None

        assert config.split is None

    def test_parses_files_and_heading_level(self, tmp_path: Path):
        _write(
            tmp_path,
            "book.yaml",
            "split:\n  files: [My_Book.md]\n  heading_level: 3\n",
        )

        config = BookConfig.load(tmp_path)
        assert config is not None

        assert config.split == SplitConfig(files=["My_Book.md"], heading_level=3)

    def test_heading_level_defaults_to_2_when_omitted(self, tmp_path: Path):
        _write(tmp_path, "book.yaml", "split:\n  files: [My_Book.md]\n")

        config = BookConfig.load(tmp_path)
        assert config is not None
        assert config.split is not None

        assert config.split.heading_level == 2


class TestResolveSplitTargets:
    def test_no_config_returns_empty_set(self, tmp_path: Path):
        assert resolve_split_targets(tmp_path, None) == set()

    def test_no_split_section_returns_empty_set(self, tmp_path: Path):
        config = BookConfig()
        assert resolve_split_targets(tmp_path, config) == set()

    def test_literal_filename_resolved(self, tmp_path: Path):
        target = _write(tmp_path, "My_Book.md")
        _write(tmp_path, "other.md")
        config = BookConfig(split=SplitConfig(files=["My_Book.md"]))

        result = resolve_split_targets(tmp_path, config)

        assert result == {target.resolve()}

    def test_glob_pattern_matches_multiple_files(self, tmp_path: Path):
        a = _write(tmp_path, "corpus_a.md")
        b = _write(tmp_path, "corpus_b.md")
        _write(tmp_path, "notes.md")
        config = BookConfig(split=SplitConfig(files=["corpus_*.md"]))

        result = resolve_split_targets(tmp_path, config)

        assert result == {a.resolve(), b.resolve()}

    def test_missing_file_silently_excluded(self, tmp_path: Path):
        config = BookConfig(split=SplitConfig(files=["nope.md"]))

        assert resolve_split_targets(tmp_path, config) == set()


class TestDedupeSuffix:
    """html_book.py(섹션 id 충돌 방지)와 pdf_book.py(split 조각 파일명
    충돌 방지)가 공유하는 알고리즘 — 두 곳이 각자 손으로 다시 구현하다
    어긋날 위험을 없애기 위해 공용 함수로 뺐다."""

    def test_first_occurrence_has_no_suffix(self):
        assert dedupe_suffix("개요", {}) == ""

    def test_second_occurrence_gets_dash_two(self):
        seen: dict[str, int] = {}
        dedupe_suffix("개요", seen)
        assert dedupe_suffix("개요", seen) == "-2"

    def test_third_occurrence_gets_dash_three(self):
        seen: dict[str, int] = {}
        dedupe_suffix("개요", seen)
        dedupe_suffix("개요", seen)
        assert dedupe_suffix("개요", seen) == "-3"

    def test_different_keys_tracked_independently(self):
        seen: dict[str, int] = {}
        dedupe_suffix("a", seen)
        assert dedupe_suffix("b", seen) == ""  # a와 무관하게 b는 첫 등장

    def test_works_with_non_string_hashable_keys(self):
        """pdf_book.py는 str이 아니라 Path를 key로 쓴다."""
        seen: dict[Path, int] = {}
        dedupe_suffix(Path("ch1.md"), seen)
        assert dedupe_suffix(Path("ch1.md"), seen) == "-2"


class TestWriteMinimalBookYaml:
    def test_writes_language_only(self, tmp_path: Path):
        path = tmp_path / "book.yaml"

        write_minimal_book_yaml(path, language="en")

        assert yaml.safe_load(path.read_text(encoding="utf-8")) == {"language": "en"}

    def test_writes_extra_fields(self, tmp_path: Path):
        path = tmp_path / "book.yaml"

        write_minimal_book_yaml(path, language="ko", title="번역된 책")

        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert data == {"language": "ko", "title": "번역된 책"}
