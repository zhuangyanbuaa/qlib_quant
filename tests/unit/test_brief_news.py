# ruff: noqa: RUF001
import pytest

from quant_system.board.brief_news import NO_BRIEF, READ_FAILED, brief_news, safe_markdown

WHY = "- **大盘为什么涨跌**：芯片股下跌（[来源](https://example.com)，2026-12-24）"
BRIEF = f"""## 1. 结论
x
生成时间（UTC）：2026-12-24T22:00:00+00:00

## 3. 新闻、基本面、宏观
{WHY}
生成时间（UTC）：1999-01-01

## 4. 情景分析
y
"""


def write(root, text, session="2026-12-24"):
    path = root / "reports" / "briefs" / f"{session}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())


def test_section_time_and_why(tmp_path):
    write(tmp_path, BRIEF)
    got = brief_news(tmp_path, "2026-12-24")
    assert got["error"] is None and got["why"] == WHY
    assert got["generated_at"] == "2026-12-24T22:00:00+00:00"
    assert got["section"].startswith("## 3.") and "## 4." not in got["section"]


def test_old_format_has_no_time_or_why(tmp_path):
    write(tmp_path, "## 3. 新闻\n- 旧格式\n## 4. x\n")
    got = brief_news(tmp_path, "2026-12-24")
    assert (got["error"], got["generated_at"], got["why"]) == (None, None, None)


def test_an_older_brief_never_stands_in(tmp_path):
    write(tmp_path, BRIEF, "2026-12-23")
    assert brief_news(tmp_path, "2026-12-24")["error"] == NO_BRIEF


@pytest.mark.parametrize("text", ["## 1. 结论\n", b"\xff\xfe## 3."])
def test_unreadable_or_without_section(tmp_path, text):
    write(tmp_path, text)
    assert brief_news(tmp_path, "2026-12-24")["error"] == READ_FAILED


def test_read_error(tmp_path):
    (tmp_path / "reports" / "briefs" / "2026-12-24.md").mkdir(parents=True)
    assert brief_news(tmp_path, "2026-12-24")["error"] == READ_FAILED


def test_safe_markdown():
    assert safe_markdown("![a](http://x/y.png)") == "!\\[a](http://x/y.png)"
    assert safe_markdown("$5 and \\$6 and \\\\$7") == "\\$5 and \\$6 and \\\\\\$7"


def test_page_shows_news_without_images_or_html(tmp_path):
    from streamlit.testing.v1 import AppTest

    write(tmp_path, "## 3. 新闻\n![a](http://x/y.png) <img src=x> $1$\n## 4. x\n")
    page = AppTest.from_string(
        "from pathlib import Path\n"
        "from apps.decision_dashboard import _render_brief_news\n"
        f"_render_brief_news(Path({str(tmp_path)!r}), '2026-12-24')\n",
        default_timeout=30,
    ).run()
    assert not page.exception
    [shown] = page.markdown
    assert not shown.proto.allow_html and "![" not in shown.value and "\\$1\\$" in shown.value
    assert [c.value for c in page.caption] == ["生成时间未知"]
