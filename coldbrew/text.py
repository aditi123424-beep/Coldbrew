"""Turn job-description HTML into plain text the filters can search."""

import html
import re

# Tags that start a new block of text. We turn them into line breaks so the
# filter can tell headings ("Nice to have:") and bullet points apart.
BLOCK_TAGS = re.compile(r"<br\s*/?>|</?(?:p|div|li|ul|ol|h[1-6]|tr|section)\b[^>]*>", re.IGNORECASE)
ANY_TAG = re.compile(r"<[^>]+>")


def html_to_text(raw: str | None) -> str:
    if not raw:
        return ""
    # Greenhouse encodes its HTML, sending "&lt;p&gt;" instead of "<p>".
    # First unescape turns it back into real tags...
    text = html.unescape(raw)
    text = BLOCK_TAGS.sub("\n", text)
    text = ANY_TAG.sub(" ", text)
    # ...second unescape decodes entities inside the text itself ("&amp;" -> "&").
    text = html.unescape(text)
    # Collapse runs of spaces/non-breaking spaces; drop empty lines.
    lines = (" ".join(line.split()) for line in text.split("\n"))
    return "\n".join(line for line in lines if line)
