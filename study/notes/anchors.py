"""Carry EO2 and EE3 selections across edits without reusing anchors on changed text."""

from contextlib import contextmanager
from difflib import SequenceMatcher
from functools import cache
from html.parser import HTMLParser
import re
from types import SimpleNamespace

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from study.catalogue import registry as catalogue
from study.catalogue import loader as content_module
from study.models import Annotation, AnnotationKind, Prompt
from study.expression.eo.history import variant_annotation_key
from study.expression.personalization import effective_response
from study.navigation.routing import TACHE_TWO_PROMPT_KEY, prompt_detail_url
from study.expression.eo.tache_2.dialogues import dialogue_response, published_dialogue, question_presentation


_EE_TACHE_THREE_POSITION_PATTERN = re.compile(
    r"(?P<stance>Pour ma part,.*?\s+)"
    r"(?P<argument_1>(?:Tout d[’']abord,|En effet,(?!.*Tout d[’']abord,)).*?\s+)"
    r"(?P<argument_2>De plus,.*?\s+)?"
    r"(?P<nuance>(?:Cependant|Toutefois|Néanmoins|En revanche),.*?\s+)?"
    r"(?P<conclusion>En conclusion,.*)",
    re.DOTALL,
)


def ee_tache_three_position_blocks(text):
    match = _EE_TACHE_THREE_POSITION_PATTERN.fullmatch(text)
    if not match:
        return ()
    blocks = []
    first_label = "Argument 1" if match["argument_2"] else "Argument"
    for label, value in zip(
        ("Position", first_label, "Argument 2", "Nuance", "Conclusion"),
        match.groups(),
    ):
        if value:
            # Keep personal line breaks in the annotation text, outside the labels.
            block = value.rstrip()
            blocks.append({"label": label, "text": block, "separator": value[len(block):]})
    return tuple(blocks)


class QuestionText(HTMLParser):
    """Read the actual template's text offsets in browser UTF-16 units."""

    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.length = 0
        self.stack = []
        self.fields = {}
        self.container = None
        self.feed(html)
        self.text = b"".join(self.parts)
        if self.container is not None:
            start, end = self.container
            self.text = self.text[start * 2:end * 2]
            self.fields = {
                key: (left - start, right - start)
                for key, (left, right) in self.fields.items()
            }
        self.units = tuple(
            int.from_bytes(self.text[index:index + 2], "little")
            for index in range(0, len(self.text), 2)
        )

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "hr", "img", "input", "meta", "link", "wbr"}:
            return
        attrs = dict(attrs)
        field = next(
            (
                (int(attrs[name]), kind)
                for name, kind in (
                    ("data-question-highlight-text", "question"),
                    ("data-question-highlight-response", "response"),
                    ("data-question-highlight-topic", "topic"),
                )
                if name in attrs
            ),
            None,
        )
        if "data-question-highlight-boundary" in attrs:
            field = (0, attrs["data-question-highlight-boundary"])
        excluded = (
            (self.stack[-1][3] if self.stack else False)
            or "data-annotation-exclude" in attrs
        )
        self.stack.append((field, "data-annotation-root" in attrs, self.length, excluded))

    def handle_endtag(self, tag):
        if tag in {"br", "hr", "img", "input", "meta", "link", "wbr"}:
            return
        field, container, start, excluded = self.stack.pop()
        if field is not None and not excluded:
            self.fields[field] = (start, self.length)
        if container:
            self.container = (start, self.length)

    def handle_data(self, data):
        if self.stack and self.stack[-1][3]:
            return
        encoded = data.encode("utf-16-le")
        self.parts.append(encoded)
        self.length += len(encoded) // 2

    def slice(self, start, end):
        return self.text[start * 2:end * 2].decode("utf-16-le", errors="ignore")


class AnnotationRootText(HTMLParser):
    """Read one annotation root while excluding its controls."""

    VOID_TAGS = {"br", "hr", "img", "input", "meta", "link", "wbr"}

    def __init__(self, html, *, root_class=None):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.stack = []
        self.in_root = False
        self.root_class = root_class
        self.length = 0
        self.response_fields = {}
        self.feed(html)
        self.text = b"".join(self.parts)
        self.units = tuple(
            int.from_bytes(self.text[index:index + 2], "little")
            for index in range(0, len(self.text), 2)
        )

    def handle_starttag(self, tag, attrs):
        if tag in self.VOID_TAGS:
            return
        attrs = dict(attrs)
        excluded = (
            (self.stack[-1][0] if self.stack else False)
            or "data-annotation-exclude" in attrs
        )
        is_root = "data-annotation-root" in attrs and (
            self.root_class is None
            or self.root_class in attrs.get("class", "").split()
        )
        if is_root:
            self.in_root = True
        field = attrs.get("data-response-field") if self.in_root and not excluded else None
        self.stack.append((excluded, is_root, field, self.length))

    def handle_endtag(self, tag):
        if tag in self.VOID_TAGS:
            return
        _excluded, is_root, field, start = self.stack.pop()
        if field is not None:
            self.response_fields[field] = (start, self.length)
        if is_root:
            self.in_root = False

    def handle_data(self, data):
        if self.in_root and not (self.stack and self.stack[-1][0]):
            data = data.replace("\r\n", "\n").replace("\r", "\n")
            encoded = data.encode("utf-16-le")
            self.parts.append(encoded)
            self.length += len(encoded) // 2

    def slice(self, start, end):
        return self.text[start * 2:end * 2].decode("utf-16-le", errors="ignore")


def _ee_tache_three_root_context(prompt, content):
    source_row = catalogue.ee_tache_three_sources_by_key().get(prompt.content_key)
    if source_row is None:
        raise RuntimeError("EE Tâche 3 content is not synchronized")
    _month, source = source_row
    copy_text = ""
    if content.position or content.position_claire:
        copy_text = content_module.ee_tache_three_answer_text(
            content.reformulation,
            content.position,
            content.position_claire,
        )
    return {
        "response_content": content,
        "selected_prompt": prompt,
        "task": prompt.theme.task,
        "part": prompt.theme.task.part,
        "can_edit_response": False,
        "ee_annotation_key": variant_annotation_key(prompt, content),
        "ee_annotation_legacy_keys": "",
        "ee_source_note": source.source_note,
        "source_documents_html": content_module._ee_tache_three_documents_html(
            (source.document1, source.document2)
        ),
        "ee_response_copy_text": copy_text,
        "ee_position_blocks": ee_tache_three_position_blocks(
            content.position_claire
        ),
    }


def _render_ee_tache_three_root(prompt, content):
    return AnnotationRootText(
        render_to_string(
            "study/expression/ee/tache_3/partials/ee_tache_three_annotation_root.html",
            _ee_tache_three_root_context(prompt, content),
        )
    )


def _unchanged_matching_blocks(old, new):
    if old.text == new.text:
        return [(0, 0, len(old.units))]
    return SequenceMatcher(None, old.units, new.units, autojunk=False).get_matching_blocks()


def _project_unchanged_annotation(
    annotation,
    old,
    new,
    *,
    validate_context=False,
    recover_shifted=False,
    matching_blocks=_unchanged_matching_blocks,
):
    start, end = annotation.start_offset, annotation.end_offset
    if start is None or end is None:
        return None
    expected = None
    if old.slice(start, end) != annotation.quote:
        # EE3 layout changes can shift the text without changing its variant key.
        if not recover_shifted or not (annotation.prefix or annotation.suffix):
            return None
        before = _find_contextual_anchor(annotation, old)
        after = _find_contextual_anchor(annotation, new)
        if len(before) != 1 or len(after) != 1:
            return None
        start, end = before[0]
        expected = after[0]
    if validate_context and (
        annotation.prefix
        and not old.slice(0, start).endswith(annotation.prefix)
        or annotation.suffix
        and not old.slice(end, len(old.units)).startswith(annotation.suffix)
    ):
        return None
    for old_start, new_offset, size in matching_blocks(old, new):
        if old_start <= start and end <= old_start + size:
            new_start = new_offset + start - old_start
            new_end = new_start + end - start
            if expected is not None and expected != (new_start, new_end):
                return None
            if new.slice(new_start, new_end) == annotation.quote:
                return new_start, new_end
    return None


def _find_contextual_anchor(annotation, rendered):
    quote = annotation.quote.encode("utf-16-le")
    if not quote:
        return []

    matches = []
    offset = 0
    while True:
        byte_offset = rendered.text.find(quote, offset)
        if byte_offset < 0:
            break
        start = byte_offset // 2
        end = start + len(quote) // 2
        if (
            annotation.prefix and rendered.slice(0, start).endswith(annotation.prefix)
            or annotation.suffix and rendered.slice(end, len(rendered.units)).startswith(annotation.suffix)
        ):
            matches.append((start, end))
        offset = byte_offset + 2
    return matches


@contextmanager
def preserve_ee_tache_three_highlights(response, user):
    """Carry EE3 anchors that remain inside unchanged rendered text."""
    with transaction.atomic():
        by_path = {
            prompt_detail_url(prompt): prompt
            for prompt in response.prompts.filter(
                is_active=True,
                theme__is_active=True,
            ).select_related("theme__task__part", "response")
        }
        detail_filter = Q(source_path__in=by_path)
        for path in by_path:
            detail_filter |= Q(source_path__startswith=f"{path}?")
        highlights = Annotation.objects.select_for_update().filter(
            detail_filter,
            user=user,
            kind=AnnotationKind.HIGHLIGHT,
            start_offset__isnull=False,
            end_offset__isnull=False,
        ).order_by("pk")

        @cache
        def before(prompt):
            content = effective_response(response, user, prompt=prompt)
            return content, variant_annotation_key(prompt, content)

        affected = []
        for annotation in highlights:
            prompt = by_path[annotation.source_path.partition("?")[0]]
            content, key = before(prompt)
            legacy = not content.is_personal and annotation.source_key == f"response:{response.content_key}"
            if legacy or annotation.source_key == key:
                affected.append((annotation, prompt, legacy))
        yield

        @cache
        def rendered(prompt):
            current = effective_response(response, user, prompt=prompt)
            return (
                _render_ee_tache_three_root(prompt, before(prompt)[0]),
                _render_ee_tache_three_root(prompt, current),
                variant_annotation_key(prompt, current),
            )

        # A save may move many highlights on the same publication.
        matching_blocks = cache(_unchanged_matching_blocks)
        for annotation, prompt, legacy in affected:
            old, new, new_key = rendered(prompt)
            offsets = _project_unchanged_annotation(
                annotation, old, new,
                validate_context=legacy,
                recover_shifted=not legacy,
                matching_blocks=matching_blocks,
            )
            if offsets is None:
                continue
            start, end = offsets
            _move_anchor(
                annotation,
                {
                    "source_key": new_key,
                    "start_offset": start,
                    "end_offset": end,
                    "prefix": new.slice(max(0, start - 160), start),
                    "suffix": new.slice(end, end + 160),
                },
            )


def _render_questions(prompt, content, surface, prompts, *, dialogue=None):
    context = {
        **question_presentation(prompt, content, dialogue=dialogue),
        "response_content": content,
    }
    if surface == "back":
        return QuestionText(render_to_string("study/review/partials/card_back.html", {
            **context,
            "kind": "spine",
            "tache_two_subject": True,
            "arguments": content.arguments,
            "aliases": [item for item in prompts if item.pk != prompt.pk],
            "canonical_prompt": prompt,
            "detail_url": prompt_detail_url(prompt),
        }))
    return QuestionText(render_to_string("study/expression/eo/tache_2/partials/tache_two_questions.html", {
        **context,
    }))


def _project_location_annotation(annotation, old, new, replacements):
    """Map selections through only the recorded, exact geographic substitutions."""
    start, end = annotation.start_offset, annotation.end_offset
    if (
        start is None or end is None or not 0 <= start < end <= len(old.units)
        or old.slice(start, end) != annotation.quote
        or annotation.prefix and not old.slice(0, start).endswith(annotation.prefix)
        or annotation.suffix and not old.slice(end, len(old.units)).startswith(annotation.suffix)
    ):
        return None
    text = old.text
    for before, after in replacements:
        before_bytes, after_bytes = before.encode("utf-16-le"), after.encode("utf-16-le")
        positions, cursor = [], 0
        while (position := text.find(before_bytes, cursor)) != -1:
            if position % 2 == 0:
                positions.append(position)
                cursor = position + len(before_bytes)
            else:
                cursor = position + 1
        for position in reversed(positions):
            left, right = position // 2, (position + len(before_bytes)) // 2
            replacement_end = left + len(after_bytes) // 2
            delta = (len(after_bytes) - len(before_bytes)) // 2
            if start >= right:
                start += delta
            elif start > left:
                start = left
            if end >= right:
                end += delta
            elif end > left:
                end = replacement_end
            text = text[:position] + after_bytes + text[position + len(before_bytes):]
    # A later editorial rewrite is not authorization to remap a location selection.
    if text != new.text or not 0 <= start < end <= len(new.units):
        return None
    return start, end


_PUBLISHED_EO2_KEY = re.compile(
    r"^response:(tache2:[a-z0-9-]+:batch-\d+:subject-\d+)"
    r":variant-[0-9a-f]{16}(?::(?:front|back))?$"
)


def _unique_question_mapping(before, after):
    mapping = {}
    for old_number, argument in enumerate(before.arguments, 1):
        matches = [
            number for number, item in enumerate(after.arguments, 1)
            if item.idea == argument.idea
        ]
        if len(matches) == 1:
            mapping[old_number] = matches[0]
    return mapping


def recover_published_tache_two_highlights(user, source_filter):
    """Recover this learner's scoped anchors without changing their personal text."""
    with transaction.atomic():
        annotations = list(Annotation.objects.select_for_update().filter(
            source_filter, user=user, kind=AnnotationKind.HIGHLIGHT,
            source_key__startswith="response:tache2:",
        ).order_by("pk"))
        keys = {
            match[1] for annotation in annotations
            if (match := _PUBLISHED_EO2_KEY.fullmatch(annotation.source_key))
        }
        if not keys:
            return
        history = catalogue.tache_two_location_history()
        prompts = Prompt.objects.filter(
            content_key__in=keys, is_active=True, response__is_active=True,
            theme__task__part__slug="eo", theme__task__slug="tache-2",
        ).select_related("response", "theme__task__part")
        for prompt in prompts:
            published = published_dialogue(prompt)
            if published is None or published.group not in history:
                continue
            entry = history[published.group]
            current = effective_response(prompt.response, user, prompt=prompt)
            current_key = variant_annotation_key(prompt, current)
            aliases = list(prompt.response.prompts.filter(is_active=True).select_related(
                "theme__task__part",
            ))
            for revision in entry.revisions:
                previous = dialogue_response(revision)
                old_key = variant_annotation_key(
                    prompt, previous, tache_two_dialogue=revision,
                )
                for surface, suffix in (("front", ":front"), ("detail", ""), ("back", ":back")):
                    candidates = [
                        annotation for annotation in annotations
                        if annotation.source_key == old_key + suffix
                        and annotation.source_key != current_key + suffix
                    ]
                    if not candidates:
                        continue
                    if surface == "front":
                        # Model edits do not alter the immutable source prompt.
                        for annotation in candidates:
                            _move_anchor(annotation, {"source_key": current_key + suffix})
                        continue
                    old = _render_questions(prompt, previous, surface, aliases, dialogue=revision)
                    new = _render_questions(prompt, current, surface, aliases)
                    mapping = _unique_question_mapping(previous, current)
                    for annotation in candidates:
                        offsets = _project_location_annotation(annotation, old, new, entry.replacements)
                        if offsets is None and _project_unchanged_annotation(
                            annotation, old, old, validate_context=True,
                        ) is not None:
                            offsets = _project(
                                annotation, old, new,
                                _matching_fields(previous, current, old, new, mapping),
                            )
                        if offsets is None and entry.replacements:
                            for intermediate in entry.revisions:
                                if intermediate == revision:
                                    continue
                                content = dialogue_response(intermediate)
                                rendered = _render_questions(
                                    prompt, content, surface, aliases, dialogue=intermediate,
                                )
                                projected = _project_location_annotation(
                                    annotation, old, rendered, entry.replacements,
                                )
                                if projected is None:
                                    continue
                                start, end = projected
                                anchor = SimpleNamespace(
                                    start_offset=start, end_offset=end,
                                    quote=rendered.slice(start, end),
                                )
                                offsets = _project(
                                    anchor, rendered, new,
                                    _matching_fields(
                                        content, current, rendered, new,
                                        _unique_question_mapping(content, current),
                                    ),
                                )
                                if offsets is not None:
                                    break
                        if offsets is None:
                            continue
                        start, end = offsets
                        _move_anchor(annotation, {
                            "source_key": current_key + suffix,
                            "quote": new.slice(start, end),
                            "start_offset": start, "end_offset": end,
                            "prefix": new.slice(max(0, start - 160), start),
                            "suffix": new.slice(end, end + 160),
                        })


def _matching_fields(before, after, old, new, question_mapping=None):
    before_rows = [(arg.idea, arg.developpement) for arg in before.arguments]
    after_rows = [(arg.idea, arg.developpement) for arg in after.arguments]
    if question_mapping is not None:
        pairs = question_mapping
    elif len(before_rows) == len(after_rows):
        pairs = {index: index for index in range(1, len(before_rows) + 1)}
    else:
        pairs = {
            block.a + offset + 1: block.b + offset + 1
            for block in SequenceMatcher(None, before_rows, after_rows, autojunk=False).get_matching_blocks()
            for offset in range(block.size)
        }
    # A row can keep its question while only its prepared answer changes (or vice versa).
    used = set(pairs.values())
    if question_mapping is None:
        for index in range(1, min(len(before_rows), len(after_rows)) + 1):
            if index not in pairs and index not in used:
                pairs[index] = index
    result = {}
    for (number, field), old_span in old.fields.items():
        new_span = new.fields.get((0 if number == 0 else pairs.get(number), field))
        if new_span is not None and old.slice(*old_span) == new.slice(*new_span):
            result[(number, field)] = (old_span, new_span)
    return result


def _project(annotation, old, new, fields):
    start, end = annotation.start_offset, annotation.end_offset
    if start is None or end is None or old.slice(start, end) != annotation.quote:
        return None
    intersected = {
        key for key, (left, right) in old.fields.items()
        if left < end and right > start
    }
    if not intersected or not intersected <= fields.keys():
        return None
    starts = [
        new_span[0] + start - old_span[0]
        for old_span, new_span in fields.values() if old_span[0] <= start < old_span[1]
    ]
    ends = [
        new_span[0] + end - old_span[0]
        for old_span, new_span in fields.values() if old_span[0] < end <= old_span[1]
    ]
    if not starts or not ends or new.slice(starts[0], ends[0]) != annotation.quote:
        return None
    return starts[0], ends[0]


@contextmanager
def preserve_tache_two_highlights(response, user, *, question_mapping=None):
    with transaction.atomic():
        if not response.semantic_group:
            yield
            return
        prompts = list(response.prompts.filter(is_active=True).select_related(
            "theme__task__part", "family", "response",
        ))
        paths = {}
        source_filter = Q(pk__in=[])
        review_paths = {
            reverse("study:review"),
            reverse("study:part_review", args=["eo"]),
            reverse("study:task_review", args=["eo", "tache-2"]),
        }
        review_filter = Q(pk__in=[])
        for path in review_paths:
            review_filter |= Q(source_path=path) | Q(source_path__startswith=f"{path}?")
        for prompt in prompts:
            prompt_paths = [
                prompt_detail_url(prompt),
                reverse("study:response_detail", args=["eo", "tache-2", prompt.pk]),
            ]
            match = TACHE_TWO_PROMPT_KEY.fullmatch(prompt.content_key)
            if match:
                prompt_paths.append(reverse("study:task_subject_detail", args=[
                    "eo", "tache-2", match["month"], int(match["batch"]), int(match["subject"]),
                ]))
            paths[prompt.pk] = set(prompt_paths) | review_paths
            for path in prompt_paths:
                source_filter |= Q(source_path=path) | Q(source_path__startswith=f"{path}?")
            source_filter |= review_filter & Q(
                source_key__startswith=f"response:{prompt.content_key}:",
            )
        annotations = list(Annotation.objects.select_for_update().filter(
            source_filter, user=user, kind=AnnotationKind.HIGHLIGHT,
            start_offset__isnull=False, end_offset__isnull=False,
        ).order_by("pk"))
        if not annotations:
            yield
            return
        before = {
            prompt.pk: effective_response(response, user, prompt=prompt)
            for prompt in prompts
        }
        yield
        for prompt in prompts:
            after = effective_response(response, user, prompt=prompt)
            # Also recover unchanged model selections hidden by an earlier personalization.
            model = effective_response(response, user, prompt=prompt, model_only=True)
            versions = [(before[prompt.pk], question_mapping)]
            if model != before[prompt.pk] and len(model.arguments) == len(after.arguments):
                versions.append((model, None))
            for previous, mapping in versions:
                _carry_prompt_highlights(
                    prompt, previous, after, prompts, paths[prompt.pk], annotations, mapping,
                )


def _carry_prompt_highlights(prompt, before, after, prompts, paths, annotations, question_mapping):
    old_key = variant_annotation_key(prompt, before)
    new_key = variant_annotation_key(prompt, after)
    storage_key = prompt.model_content.get("storage_key", prompt.response.content_key)
    legacy_key = TACHE_TWO_PROMPT_KEY.fullmatch(storage_key)
    detail_keys = {old_key, f"response:{storage_key}"}
    if legacy_key:
        detail_keys.add(
            f"tache-two:{legacy_key['month']}:batch-{int(legacy_key['batch'])}"
            f":subject-{int(legacy_key['subject'])}"
        )
    # The review's prompt is independent of edits to its prepared questions.
    front_keys = {f"{old_key}:front", f"response:{storage_key}:front"}
    for annotation in annotations:
        if (
            annotation.source_path.split("?", 1)[0] in paths
            and annotation.source_key in front_keys
            and annotation.source_key != f"{new_key}:front"
        ):
            _move_anchor(annotation, {"source_key": f"{new_key}:front"})
    for surface, keys, target_key in (
        ("detail", detail_keys, new_key),
        ("back", {f"{old_key}:back", f"response:{storage_key}:back"}, f"{new_key}:back"),
    ):
        candidates = [
            item for item in annotations
            if item.source_path.split("?", 1)[0] in paths and item.source_key in keys
            and item.source_key != target_key
        ]
        if not candidates:
            continue
        old = _render_questions(prompt, before, surface, prompts)
        new = _render_questions(prompt, after, surface, prompts)
        fields = _matching_fields(before, after, old, new, question_mapping)
        for annotation in candidates:
            if annotation.source_key != old_key + (":back" if surface == "back" else ""):
                if (
                    annotation.prefix
                    and not old.slice(0, annotation.start_offset).endswith(annotation.prefix)
                    or annotation.suffix
                    and not old.slice(annotation.end_offset, len(old.text) // 2).startswith(annotation.suffix)
                ):
                    continue
            offsets = _project(annotation, old, new, fields)
            if offsets is None:
                continue
            start, end = offsets
            _move_anchor(annotation, {
                "source_key": target_key, "start_offset": start, "end_offset": end,
                "prefix": new.slice(max(0, start - 160), start),
                "suffix": new.slice(end, end + 160),
            })


def _move_anchor(annotation, values):
    target = Annotation.objects.filter(
        user_id=annotation.user_id, kind=AnnotationKind.HIGHLIGHT,
        hidden_on_source=annotation.hidden_on_source,
        source_path=annotation.source_path, source_key=values["source_key"],
        start_offset=values.get("start_offset", annotation.start_offset),
        end_offset=values.get("end_offset", annotation.end_offset),
    ).exclude(pk=annotation.pk)
    # An existing current anchor already displays the selection; retain both records.
    if target.exists():
        return
    values["updated_at"] = timezone.now()
    try:
        with transaction.atomic():
            Annotation.objects.filter(pk=annotation.pk).update(**values)
    except IntegrityError:
        if not target.exists():
            raise
        return
    for name, value in values.items():
        setattr(annotation, name, value)
