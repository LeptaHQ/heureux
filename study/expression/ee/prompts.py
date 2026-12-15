"""Remove extraction boilerplate from writing prompts and narration inputs."""

import re


CORRECTED_EE2_AUDIO_PROMPTS = frozenset({
    "janvier-combinaison-9", "mars-combinaison-4", "mai-combinaison-3-bis",
    "octobre-combinaison-3", "decembre-combinaison-2",
})


_PREFIX = re.compile(
    r"^\s*(?:Copier le sujet|Analysez le sujet d['’]examen suivant\s*:|INFOS FAMILLES)"
    r"(?:\s+|$)",
    re.IGNORECASE,
)


def display_writing_prompt(text):
    while match := _PREFIX.match(text):
        text = text[match.end():]
    return text
