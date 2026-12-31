"""마크다운 → HTML 변환 엔진.

Book_forge/Book, Agent-Evaluator/Media/Book, Agent-Evaluator/Media/AOO 세 곳에
복붙되어 갈라졌던 md_to_html()/demote_headings() 로직을 한 곳으로 통합한다.
콜아웃 마커(TIP박스 인식 패턴)는 모듈 레벨 상수가 아니라 호출부에서 주입한다 —
코퍼스마다 다른 관례를 코드 수정 없이 book.yaml로 바꿀 수 있어야 하기 때문이다.
"""

from __future__ import annotations

import re
from html import escape as _html_escape
from html import unescape as _html_unescape

import markdown as md_lib
from markdown.extensions.toc import slugify_unicode

from mdbook_binder.manifest import dedupe_suffix
from mdbook_binder.mermaid_wrap import auto_wrap_long_labels

# translation.py도 재사용한다 — 번역 전 "손대면 안 되는" 블록을 가리는 경계와
# HTML 렌더링 전 마크다운 파서로부터 블록을 보호하는 경계가 동일해야 한다.
HTML_BLOCK_RE = re.compile(r"@@HTML_START@@\s*\n(.*?)@@HTML_END@@", re.DOTALL)
# 여는/닫는 펜스 모두 줄 시작(^, MULTILINE)에 앵커링한다 — 앵커링 없이 그냥
# "```mermaid"만 찾으면 blockquote 안의 "> ```mermaid"(줄 시작이 "> "이지 실제
# 펜스는 줄 중간)에서도 매칭되는데, 그 콘텐츠엔 "> " 접두어가 그대로 남아있어
# Mermaid가 못 읽는 소스가 되고 BQ_CODE_FENCE_RE보다 먼저 낚아채가 버려
# blockquote 코드펜스 처리 자체를 무력화한다(실사용 재현·확인됨 — 콜아웃 안에
# 다이어그램을 넣고 싶은 저자가 자연스럽게 마주칠 수 있는 조합인데도 에러 없이
# 조용히 깨진 다이어그램이 나왔다). 닫는 펜스 뒤를 [ \t]*(줄 안 공백만)로
# 끊는 이유는 BQ_CODE_FENCE_RE와 동일 — DOTALL에서 \s는 개행도 먹으므로 \s*$였을
# 때 블록 뒤의 빈 줄(다음 문단과의 구분선)까지 집어삼켜, 치환 후
# "@@BLOCK_n@@\n\n다음 문단"이 "@@BLOCK_n@@\n다음 문단"으로 줄어들었다 — markdown
# 파서가 둘을 별개 <p>가 아니라 <br>로 이어붙인 한 문단으로 오인하는 회귀였다.
MERMAID_FENCE_RE = re.compile(r"^```mermaid\s*\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL)
BQ_CODE_FENCE_RE = re.compile(r"^> ```(\w*)\n(.*?)^> ```[ \t]*$", re.MULTILINE | re.DOTALL)


def tip_start_pattern(markers: list[str]) -> re.Pattern:
    """콜아웃(TIP박스) 시작 마커 패턴을 만든다.

    markers가 비어 있으면 항상 불일치하는 패턴을 반환해 모든 blockquote가
    일반 콜아웃으로만 렌더되게 한다 — 코퍼스가 이 관례를 안 쓰면 조용히
    아무 영향도 주지 않아야 한다.
    """
    if not markers:
        return re.compile(r"(?!x)x")
    return re.compile(r"^[\s]*(?:" + "|".join(re.escape(m) for m in markers) + r")")


def md_to_html(text: str, tip_pattern: re.Pattern) -> str:
    """mermaid / raw-HTML 블록을 보존하면서 markdown → HTML 변환."""
    saved_blocks: list[tuple[str, str]] = []

    def extract_html_block(m: re.Match) -> str:
        saved_blocks.append(("custom_html", m.group(1).strip()))
        return f"@@BLOCK_{len(saved_blocks) - 1}@@"

    text = HTML_BLOCK_RE.sub(extract_html_block, text)

    def extract_mermaid(m: re.Match) -> str:
        saved_blocks.append(("mermaid", auto_wrap_long_labels(m.group(1))))
        return f"@@BLOCK_{len(saved_blocks) - 1}@@"

    text = MERMAID_FENCE_RE.sub(extract_mermaid, text)

    def extract_bq_code(m: re.Match) -> str:
        lang = (m.group(1) or "").strip()
        body = m.group(2)
        lines: list[str] = []
        for line in body.split("\n"):
            if line.startswith("> "):
                lines.append(line[2:])
            elif line.rstrip() == ">":
                lines.append("")
        code = "\n".join(lines).rstrip("\n")
        escaped = _html_escape(code)
        cls_attr = f' class="language-{lang}"' if lang else ""
        raw_html = f"<pre><code{cls_attr}>{escaped}</code></pre>"
        saved_blocks.append(("html", raw_html))
        return f"@@BLOCK_{len(saved_blocks) - 1}@@"

    text = BQ_CODE_FENCE_RE.sub(extract_bq_code, text)

    converter = md_lib.Markdown(
        extensions=["fenced_code", "tables", "toc", "attr_list", "def_list", "nl2br", "sane_lists"],
        # slugify 기본값은 ASCII 전용(markdown.extensions.toc.slugify)이라 한글
        # 전용 헤딩은 빈 문자열로 깎여 toc 확장의 폴백인 "_1", "_2"...로
        # 떨어진다(실사용 재현·확인됨) — 비ASCII 스크립트를 위해 라이브러리가
        # 함께 제공하는 slugify_unicode로 바꿔 "이-장의-결론"처럼 의미 있는
        # id가 나오게 한다.
        extension_configs={"toc": {"permalink": False, "slugify": slugify_unicode}},
    )
    html = converter.convert(text)

    def restore_block(m: re.Match) -> str:
        idx = int(m.group(1))
        kind, content = saved_blocks[idx]
        if kind == "mermaid":
            return f'<div class="mermaid" data-lf-preserve="mermaid">{content}</div>'
        if kind == "custom_html":
            if content.strip().startswith("<style"):
                return content
            return f'<div class="lf-html-block" data-lf-preserve="html">{content}</div>'
        return content

    html = re.sub(r"<p>\s*@@BLOCK_(\d+)@@\s*</p>", restore_block, html)
    html = re.sub(r"<p>\s*@@BLOCK_(\d+)@@\s*<br\s*/?>\s*</p>", restore_block, html)
    html = re.sub(r"@@BLOCK_(\d+)@@", restore_block, html)

    def _split_blockquote(m: re.Match) -> str:
        inner = m.group(1)
        segs = re.split(r"(?=<p[\s>])", inner)
        bq_buf: list[str] = []
        tip_buf: list[str] = []
        result: list[str] = []

        def _flush_bq() -> None:
            if bq_buf:
                result.append(f"<blockquote>{''.join(bq_buf)}</blockquote>")
                bq_buf.clear()

        def _flush_tip() -> None:
            if tip_buf:
                result.append(f'<div class="tip-box">{"".join(tip_buf)}</div>')
                tip_buf.clear()

        for seg in segs:
            if not seg.strip():
                continue
            plain = re.sub(r"<[^>]+>", "", seg).strip()
            if tip_pattern.match(plain):
                _flush_bq()
                tip_buf.append(seg)
            else:
                _flush_tip()
                bq_buf.append(seg)

        _flush_bq()
        _flush_tip()
        return "\n".join(result) if result else m.group(0)

    html = re.sub(r"<blockquote>(.*?)</blockquote>", _split_blockquote, html, flags=re.DOTALL)

    html = re.sub(r"(<table\b)", r'<div class="table-wrap">\1', html)
    html = re.sub(r"(</table>)", r"\1</div>", html)

    return html


def dedupe_heading_ids(html_body: str, seen: dict[str, int]) -> str:
    """챕터를 넘나드는 소제목(h1~h6) id 충돌을 막는다.

    toc 확장의 자체 중복-id 방지(`used_ids`)는 `Markdown()` 인스턴스 하나의
    생애주기에서만 작동하는데, md_to_html()은 챕터 파일마다 새 인스턴스를
    만들어 이 추적이 챕터 경계를 넘지 못한다 — 여러 장이 "이 장의 결론" 같은
    같은 소제목을 쓰면, 한 HTML로 합쳐졌을 때 그 id가 장 수만큼 중복된다.
    html_book.py의 섹션 id 중복 방지(_dedupe_slug)와 같은 seen 딕셔너리를
    공유해서 호출해야, 소제목 id가 다른 챕터의 섹션 id와도 충돌하지 않는다
    (한 HTML 문서 안에서 id는 종류와 무관하게 전부 같은 네임스페이스다).
    """

    def _replace(m: re.Match) -> str:
        tag, slug = m.group(1), m.group(2)
        suffix = dedupe_suffix(slug, seen)
        return f'<{tag} id="{slug}{suffix}"' if suffix else m.group(0)

    return re.sub(r'<(h[1-6]) id="([^"]*)"', _replace, html_body)


def demote_headings(html: str) -> str:
    """섹션 body 헤딩을 1레벨 강등 (h1→h2, h2→h3, h3→h4, h4→h5).

    여러 마크다운 문서를 하나의 HTML로 이어붙일 때, 각 문서의 h1이 문서 전체의
    h1과 충돌하지 않도록 한 단계씩 낮춘다. 역순 치환으로 이중 치환을 방지한다.
    """
    for level in range(4, 0, -1):

        def _promote(m: re.Match[str], lv: int = level) -> str:
            return f"{m.group(1)}{lv + 1}{m.group(2)}"

        html = re.sub(rf"(</?h){level}(\s|>)", _promote, html)
    return html


def extract_h1_text(html_body: str) -> str | None:
    """h1 제목을 순수 텍스트로 뽑는다 — 태그 제거 + HTML 엔티티 복원.

    md_to_html()을 거친 입력이라 h1 내용은 이미 이스케이프돼 있다("&" → "&amp;").
    엔티티를 복원하지 않으면 TOC 링크·section 제목 속성처럼 이 값을 다시
    _html_escape()로 감싸는 호출부에서 이중 이스케이프("&amp;amp;")가 나고,
    PDF 북마크(outline)처럼 평문으로 쓰는 호출부에선 "&amp;"가 그대로 노출된다.
    """
    m = re.search(r"<h1[^>]*>(.*?)</h1>", html_body, re.DOTALL)
    if not m:
        return None
    return _html_unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
