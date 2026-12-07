import re

from django import template
from django.utils.safestring import mark_safe
from markdown_it import MarkdownIt
from markdown_it.common.utils import escapeHtml

from study.catalogue.loader import _ee_word_count

register = template.Library()


def _make_renderer():
    return MarkdownIt(
        "commonmark",
        {
            "breaks": True,
            "html": False,
            "linkify": False,
        },
    ).enable(["strikethrough", "table"])


def _french_text(tokens, index, options, env):
    return re.sub(
        r"«([^»]+)»",
        r'<span lang="fr">«\1»</span>',
        escapeHtml(tokens[index].content),
    )


def _french_inline_code(tokens, index, options, env):
    content = escapeHtml(tokens[index].content).replace("/", "/<wbr>")
    return f'<code lang="fr">{content}</code>'


def _line_break(tokens, index, options, env):
    # Match Django's linebreaks text nodes so saved highlight quotes still anchor.
    return "<br>"


def _pipe_cells(line):
    cells = re.split(r"(?<!\\)\|", line.strip())
    if not cells[0]:
        cells.pop(0)
    if cells and not cells[-1]:
        cells.pop()
    return [cell.strip() for cell in cells]


def _pasted_pipe_tables(state):
    if not state.env.get("pasted_pipe_tables"):
        return
    tokens = state.tokens
    # Only infer a missing separator in standalone, rectangular paragraphs.
    for index in range(len(tokens) - 1, -1, -1):
        token = tokens[index]
        if token.type != "paragraph_open" or token.level != 0:
            continue
        lines = tokens[index + 1].content.split("\n")
        if len(lines) < 3 or "|" not in lines[0] or re.fullmatch(r"[-:|\s]+", lines[1]):
            continue
        header, *rows = lines
        headings = _pipe_cells(header)
        columns = len(headings)
        if columns < 3 or not all(headings):
            continue
        if any(len(cells) != columns or not all(cells) for cells in map(_pipe_cells, rows)):
            continue
        source = "\n".join((header, " | ".join(["---"] * columns), *rows))
        table = []
        state.md.block.parse(source, state.md, {}, table)
        if table and table[0].type == "table_open" and table[0].map[1] == len(lines) + 1:
            tokens[index:index + 3] = table


def _make_prose_renderer():
    # Learner prose often starts paragraphs with tabs; keep them as text, not code.
    renderer = _make_renderer().disable("code")
    renderer.renderer.rules["softbreak"] = _line_break
    renderer.renderer.rules["hardbreak"] = _line_break
    renderer.core.ruler.before("inline", "pasted_pipe_tables", _pasted_pipe_tables)
    return renderer


_renderer = _make_renderer()
_prose_renderer = _make_prose_renderer()
_inline_renderer = _make_renderer()
_inline_renderer.renderer.rules["text"] = _french_text
_inline_renderer.renderer.rules["code_inline"] = _french_inline_code


@register.filter(name="markdown")
def render_markdown(value):
    if not value:
        return ""
    # Raw HTML is disabled, so only renderer-generated markup is marked safe.
    return mark_safe(_renderer.render(str(value)))


@register.filter(name="markdown_prose")
def render_markdown_prose(value, *, pasted_pipe_tables=False):
    if not value:
        return ""
    return mark_safe(_prose_renderer.render(str(value), {"pasted_pipe_tables": pasted_pipe_tables}))


@register.filter(name="markdown_inline")
def render_markdown_inline(value):
    if not value:
        return ""
    return mark_safe(_inline_renderer.renderInline(str(value)))


@register.filter(name="french_wordcount")
def french_wordcount(value):
    return _ee_word_count(str(value or ""))
