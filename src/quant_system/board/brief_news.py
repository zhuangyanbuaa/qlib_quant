"""Section 3 (news) of one day's brief, for the dashboard; display only.

The text is web-derived and untrusted: render it only through `safe_markdown`.
"""

# ruff: noqa: RUF001

from __future__ import annotations

import re
from pathlib import Path

NO_BRIEF = "当天没有查新闻"
READ_FAILED = "新闻读取失败，状态未知"
WHY = "- **大盘为什么涨跌**："


def brief_news(data_root: Path, session: str) -> dict[str, str | None]:
    """Only the brief of `session` itself; an older one never stands in for it."""
    news: dict[str, str | None] = {
        "error": None, "section": None, "generated_at": None, "why": None,
    }  # fmt: skip
    try:
        text = (data_root / "reports" / "briefs" / f"{session}.md").read_text(encoding="utf-8")
    except FileNotFoundError:
        return news | {"error": NO_BRIEF}
    except (OSError, UnicodeError):
        return news | {"error": READ_FAILED}
    found = re.search(r"^## 3\..*?(?=^## 4\.|\Z)", text, re.MULTILINE | re.DOTALL)
    if found is None:
        return news | {"error": READ_FAILED}
    # Only the text before section 3: nothing inside the news can pose as the time.
    times = re.findall(r"^生成时间（UTC）：(.+)$", text[: found.start()], re.MULTILINE)
    section = found.group().strip()
    return news | {
        "section": section,
        "generated_at": times[-1].strip() if times else None,
        "why": next((line for line in section.splitlines() if line.startswith(WHY)), None),
    }


def safe_markdown(text: str) -> str:
    """No remote image loading and no LaTeX; HTML stays off because Streamlit escapes it."""
    text = text.replace("![", "!\\[")
    return re.sub(r"(?<!\\)((?:\\\\)*)\$", r"\1\\$", text)
