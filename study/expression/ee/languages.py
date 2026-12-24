"""Editorial English for the displayed EE3 model, including equivalent subjects."""

import hashlib
import json
import logging
import re
from functools import lru_cache

from study.catalogue import loader, registry


logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _translations():
    path = loader.EE_TACHE_THREE_DIR / "translations.en.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.error("EE3 saved translations are invalid or inaccessible.", exc_info=True)
        return {}


def _translate(text, translations):
    # A republished answer can have new paragraph breaks between the same sentences.
    parts = re.split(r"(?<=[.!?])(\s+)", text)
    for index in range(0, len(parts), 2):
        english = translations.get(parts[index])
        if not english:
            return ""
        parts[index] = english
    return "".join(parts)


def language_presentation(content_key, response):
    if response.is_personal:
        return None
    theme = registry.ee_subject_themes(3)[1].get(content_key)
    translations = _translations().get(theme)
    if not translations:
        return None
    fields = {
        field: _translate(text, translations)
        for field, text in (
            ("title", response.reformulation),
            ("synthesis", response.position),
            ("opinion", response.position_claire),
        ) if text
    }
    if not fields:
        return None
    key = ""
    if all(fields.values()):
        revision = json.dumps([content_key, fields], ensure_ascii=False)
        key = "english:ee3:" + hashlib.sha256(revision.encode()).hexdigest()[:32]
    return {"fields": fields, "annotation_key": key}
