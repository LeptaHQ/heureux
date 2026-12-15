"""Restore corrected writing audio locally without paid speech generation."""

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from study.audio.french import EE2_NARRATION_PREFIX
from study.catalogue.loader import ee_writing_canonical_slug_by_slug
from study.expression.ee.audio_cleanup import (
    has_playable_recovery, recovery_source, restore_prefix_recording,
)
from study.expression.eo.tache_3.audio import NarrationError
from study.models import FrenchNarration, WritingSujet


class Command(BaseCommand):
    help = "Trim removed writing-prompt introductions from saved audio; keep every original."

    def handle(self, *args, **options):
        sujets = list(WritingSujet.objects.filter(
            task__part__slug="ee", task__slug="tache-2", is_active=True,
        ).only("pk", "slug", "prompt", "task_id"))
        by_id = {sujet.pk: sujet for sujet in sujets}
        by_slug = {(sujet.task_id, sujet.slug): sujet for sujet in sujets}
        canonicals = ee_writing_canonical_slug_by_slug(2)
        journals = FrenchNarration.objects.filter(
            target_group__startswith=EE2_NARRATION_PREFIX, status__in=("ready", "superseded"),
        ).filter(
            Q(text__istartswith="Analysez le sujet")
            | Q(text__istartswith="INFOS FAMILLES")
            | Q(text__istartswith="Copier le sujet")
        ).defer("audio").order_by("pk")
        restored, reused, skipped = 0, 0, 0
        required, recovered = set(), set()
        for journal in journals.iterator():
            subject_id = journal.target_group.removeprefix(EE2_NARRATION_PREFIX).partition("/")[0]
            sujet = by_id.get(int(subject_id)) if subject_id.isdecimal() else None
            if sujet is None:
                skipped += 1
                continue
            canonical = by_slug.get((sujet.task_id, canonicals.get(sujet.slug, sujet.slug)))
            if canonical is None:
                skipped += 1
                continue
            try:
                source = recovery_source(journal, sujet, canonical)
            except NarrationError as exc:
                skipped += 1
                self.stderr.write(f"Kept original {journal.pk}: {exc}")
                continue
            required.add(source)
            try:
                if restore_prefix_recording(journal, source):
                    restored += 1
                else:
                    reused += 1
                recovered.add(source)
            except NarrationError as exc:
                skipped += 1
                self.stderr.write(f"Kept original {journal.pk}: {exc}")
        self.stdout.write(
            f"Writing audio: {restored} restored locally, {reused} already ready, "
            f"{skipped} originals retained for review. No speech generation requested."
        )
        unresolved = [
            source for source in required - recovered if not has_playable_recovery(source)
        ]
        if unresolved:
            raise CommandError(
                f"{len(unresolved)} current writing audio sources remain unavailable; "
                "originals are intact and no speech generation was requested."
            )
