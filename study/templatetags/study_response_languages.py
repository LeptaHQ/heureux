from django import template
from django.utils.html import format_html

from study.expression.ee.languages import language_presentation
from study.templatetags.study_markdown import render_markdown_prose


register = template.Library()
register.simple_tag(language_presentation, name="ee3_language")


@register.simple_tag
def language_pill(kind, key, label):
    toggle = {
        "question": "data-eo2-question-toggle",
        "argument": "data-eo3-argument-toggle",
        "section": "data-eo3-section-toggle",
    }[kind]
    return format_html(
        '<button type="button" class="language-pill" {}="{}" data-language-label="{}" '
        'data-flashcard-control data-annotation-exclude aria-pressed="false" disabled>'
        '<span class="recall-controls__option--french">FR</span>'
        '<span class="recall-controls__option--english">AN</span></button>', toggle, key, label,
    )


@register.simple_tag
def ee3_heading(language, field, label, identity=None):
    if not language:
        return label
    key = field if identity in (None, "") else f"argument-{identity}-{field}"
    return format_html('<span data-language-caption>{}</span>{}', label, language_pill("section", key, label))


@register.simple_tag
def ee2_prose(language, prose):
    if not language:
        return prose
    return format_html(
        '<div data-eo3-french="body" lang="fr">{}</div>'
        '<div data-eo3-english="body" data-annotation-exclude lang="en" hidden>{}</div>',
        prose, render_markdown_prose(language["body"]),
    )


@register.simple_tag
def ee3_text(language, field, text):
    if not language or not text:
        return text
    return format_html(
        '<span data-eo3-french="{}" lang="fr">{}</span>'
        '<span data-eo3-english="{}" data-annotation-exclude lang="en" hidden>{}</span>',
        field, text, field, language["fields"][field],
    )


@register.simple_tag
def eo3_gloss(language, field, identity=None):
    if not language:
        return ""
    key = field if identity in (None, "") else f"argument-{identity}-{field}"
    return language["fields"].get(key, "")
