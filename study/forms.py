from __future__ import annotations

import re

from django import forms
from django.contrib.auth import get_user_model

from study.catalogue.loader import fit_ee_tache_three_answer
from .models import AccountAccess, Annotation, Task
from study.expression.personalization import effective_response

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,29}$")
PIN_MIN_LENGTH = 6
PIN_MAX_LENGTH = 128
PIN_PATTERN = rf"[A-Za-z0-9]{{{PIN_MIN_LENGTH},{PIN_MAX_LENGTH}}}"
PIN_RE = re.compile(rf"\A{PIN_PATTERN}\Z")
PIN_HELP_TEXT = (
    f"De {PIN_MIN_LENGTH} à {PIN_MAX_LENGTH} caractères : lettres (A-Z, a-z) "
    "et chiffres. Respectez les majuscules et minuscules."
)
RESET_CONFIRMATION = "REINITIALISER"


def normalize_username(value: str) -> str:
    return value.strip().lower()


def pin_field(label: str, *, autocomplete: str) -> forms.CharField:
    return forms.RegexField(
        regex=PIN_RE,
        label=label,
        min_length=PIN_MIN_LENGTH,
        max_length=PIN_MAX_LENGTH,
        strip=False,
        help_text=PIN_HELP_TEXT,
        error_messages={
            "invalid": (
                f"Le code PIN doit contenir de {PIN_MIN_LENGTH} à "
                f"{PIN_MAX_LENGTH} lettres (A-Z, a-z) ou chiffres."
            ),
        },
        widget=forms.PasswordInput(
            attrs={
                "autocomplete": autocomplete,
                "inputmode": "text",
                "autocapitalize": "none",
                "autocorrect": "off",
                "spellcheck": "false",
                "pattern": PIN_PATTERN,
            }
        ),
    )


class UsernamePinForm(forms.Form):
    username = forms.CharField(
        label="Nom d'utilisateur",
        min_length=3,
        max_length=30,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "username",
                "autocapitalize": "none",
                "spellcheck": "false",
            }
        ),
    )
    pin = pin_field("Code PIN", autocomplete="current-password")

    def clean_username(self):
        username = normalize_username(self.cleaned_data["username"])
        if not USERNAME_RE.fullmatch(username):
            raise forms.ValidationError(
                "Utilisez 3 à 30 caractères : lettres, chiffres, point, tiret ou soulignement."
            )
        return username


class LearnerCreationForm(UsernamePinForm, forms.ModelForm):
    pin = pin_field("Code PIN initial", autocomplete="new-password")
    pin_confirm = pin_field(
        "Confirmer le code PIN",
        autocomplete="new-password",
    )

    class Meta:
        model = get_user_model()
        fields = ("username",)

    def clean_username(self):
        username = super().clean_username()
        if get_user_model().objects.filter(username__iexact=username).exists():
            raise forms.ValidationError("Ce nom d'utilisateur est déjà utilisé.")
        return username

    def clean(self):
        cleaned = super().clean()
        pin = cleaned.get("pin")
        confirmation = cleaned.get("pin_confirm")
        if pin and confirmation and pin != confirmation:
            self.add_error("pin_confirm", "Les deux codes PIN ne correspondent pas.")
        return cleaned

    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_password(self.cleaned_data["pin"])
        if commit:
            user.save()
            self.save_m2m()
        return user


class AccountAccessForm(forms.ModelForm):
    sections = (
        ("learn", "Apprendre", "graduation-cap", ()),
        ("comprehension", "Compréhension", "book-open", (("ce", "Écrite"), ("co", "Orale"))),
        ("expression", "Expression", "target", (("ee", "Écrite"), ("eo", "Orale"))),
    )
    titles = {
        "ee1": "Message", "ee2": "Récit", "ee3": "Point de vue",
        "eo1": "Entretien dirigé", "eo2": "Interaction", "eo3": "Point de vue",
    }

    class Meta:
        model = AccountAccess
        fields = (
            "learn", "comprehension", "expression",
            "ce", "co", "ee", "eo", "ee1", "ee2", "ee3", "eo1", "eo2", "eo3",
            "sim_comprehension", "sim_expression",
            "sim_ce", "sim_co", "sim_ee", "sim_eo", "sim_ee1", "sim_ee2", "sim_ee3", "sim_eo2", "sim_eo3",
        )

    def _row(self, code, label, level, *, parent=None, icon=None, tone=None):
        practice = self[code]
        simulation = self[f"sim_{code}"] if f"sim_{code}" in self.fields else None
        title = f"{code.upper()} · {label}" if parent else label
        for field, mode, prefix in ((practice, "Pratique", ""), (simulation, "Simulation", "sim_")):
            if field:
                attrs = field.field.widget.attrs
                attrs.update({"role": "switch", "aria-label": f"{mode} · {title}"})
                if parent:
                    attrs["data-parent"] = self[prefix + parent].auto_id
        return {
            "code": code.upper(), "label": label, "icon": icon, "level": level, "tone": tone or code,
            "practice": practice, "simulation": simulation,
        }

    def groups(self):
        for section, label, icon, areas in self.sections:
            tone = "learning" if section == "learn" else section
            rows = [self._row(section, label, "section", icon=icon, tone=tone)]
            for area, direction in areas:
                rows.append(self._row(area, direction, "area", parent=section))
                for number in AccountAccess.TASKS.get(area, ()):
                    task = f"{area}{number}"
                    rows.append(self._row(task, self.titles[task], "task", parent=area, tone=area))
            yield rows


class PinConfirmationMixin:
    pin_field_name = "new_pin"
    confirmation_field_name = "new_pin_confirm"

    def clean(self):
        cleaned = super().clean()
        pin = cleaned.get(self.pin_field_name)
        confirmation = cleaned.get(self.confirmation_field_name)
        if pin and confirmation and pin != confirmation:
            self.add_error(
                self.confirmation_field_name,
                "Les deux codes PIN ne correspondent pas.",
            )
        return cleaned


class ChangePinForm(PinConfirmationMixin, forms.Form):
    current_pin = pin_field("Code PIN actuel", autocomplete="current-password")
    new_pin = pin_field("Nouveau code PIN", autocomplete="new-password")
    new_pin_confirm = pin_field(
        "Confirmer le nouveau code PIN",
        autocomplete="new-password",
    )

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_current_pin(self):
        pin = self.cleaned_data["current_pin"]
        if not self.user.check_password(pin):
            raise forms.ValidationError("Le code PIN actuel est incorrect.")
        return pin

    def clean(self):
        cleaned = super().clean()
        if (
            cleaned.get("current_pin")
            and cleaned.get("new_pin") == cleaned.get("current_pin")
        ):
            self.add_error(
                "new_pin",
                "Choisissez un code PIN différent du code actuel.",
            )
        return cleaned


class RecoveryForm(PinConfirmationMixin, forms.Form):
    username = UsernamePinForm.base_fields["username"]
    recovery_code = forms.CharField(
        label="Code de récupération",
        min_length=12,
        max_length=20,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "one-time-code",
                "autocapitalize": "characters",
                "spellcheck": "false",
                "placeholder": "XXXX-XXXX-XXXX",
            }
        ),
    )
    new_pin = pin_field("Nouveau code PIN", autocomplete="new-password")
    new_pin_confirm = pin_field(
        "Confirmer le nouveau code PIN",
        autocomplete="new-password",
    )

    def clean_username(self):
        username = normalize_username(self.cleaned_data["username"])
        if not USERNAME_RE.fullmatch(username):
            raise forms.ValidationError(
                "Utilisez un nom d'utilisateur valide."
            )
        return username

class CurrentPinForm(forms.Form):
    current_pin = pin_field("Code PIN actuel", autocomplete="current-password")

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_current_pin(self):
        pin = self.cleaned_data["current_pin"]
        if not self.user.check_password(pin):
            raise forms.ValidationError("Le code PIN actuel est incorrect.")
        return pin


class ResetProgressForm(CurrentPinForm):
    confirmation = forms.CharField(
        label=f'Tapez « {RESET_CONFIRMATION} »',
        max_length=30,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "off",
                "autocapitalize": "characters",
                "spellcheck": "false",
            }
        ),
    )

    def clean_confirmation(self):
        value = self.cleaned_data["confirmation"].strip().upper()
        if value != RESET_CONFIRMATION:
            raise forms.ValidationError(
                f'Tapez exactement « {RESET_CONFIRMATION} ».'
            )
        return value


class DeleteAccountForm(CurrentPinForm):
    username_confirmation = forms.CharField(
        label="Votre nom d'utilisateur",
        max_length=30,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "off",
                "autocapitalize": "none",
                "spellcheck": "false",
            }
        ),
    )

    def clean_username_confirmation(self):
        value = normalize_username(
            self.cleaned_data["username_confirmation"]
        )
        if value != normalize_username(self.user.get_username()):
            raise forms.ValidationError(
                "Le nom d'utilisateur ne correspond pas."
            )
        return value


class PersonalResponseForm(forms.Form):
    reformulation = forms.CharField(
        label="Reformulation",
        required=False,
        max_length=5000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    position = forms.CharField(
        label="Position",
        required=False,
        max_length=5000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    position_claire = forms.CharField(
        label="Introduction",
        required=False,
        max_length=5000,
        widget=forms.Textarea(attrs={"rows": 2}),
    )
    nuance = forms.CharField(
        label="Nuance",
        required=False,
        max_length=5000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    conclusion = forms.CharField(
        label="Conclusion",
        required=False,
        max_length=5000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    argument_parts = (
        ("idea", "Idée principale", 3),
        ("developpement", "Développement", 4),
        ("exemple", "Exemple concret", 4),
        ("consequence", "Conséquence", 3),
    )

    def __init__(
        self,
        response,
        user,
        *args,
        prompt=None,
        ee_tache_three=False,
        **kwargs,
    ):
        self.response = response
        self.user = user
        self.ee_tache_three = ee_tache_three
        super().__init__(*args, **kwargs)
        content = effective_response(response, user, prompt=prompt)
        from study.expression.eo.tache_3.responses import annotation_arguments, reviewed_model

        self.structured_eo3 = not ee_tache_three and reviewed_model(response, prompt) is not None
        self.argument_annotation_ids = {}
        if self.structured_eo3:
            self.argument_annotation_ids = {
                argument.order: getattr(argument, "annotation_id", index)
                for index, argument in enumerate(annotation_arguments(prompt, content), 1)
            }
            self.fields["reformulation"].widget = forms.HiddenInput()
            self.fields["position"].label = "Position (Pistes)"
            self.fields["position"].help_text = (
                "Repère affiché dans les Pistes, pas dans le texte de la réponse."
            )
            self.order_fields(("reformulation", "position_claire", "position"))
        self.argument_orders = []
        effective_arguments = {
            argument.order: argument for argument in content.arguments
        }
        for shared_argument in content.arguments:
            order = shared_argument.order
            self.argument_orders.append(order)
            argument = effective_arguments.get(order)
            for key, label, rows in self.argument_parts:
                field_name = f"argument_{order}_{key}"
                self.fields[field_name] = forms.CharField(
                    label=label,
                    required=False,
                    max_length=5000,
                    initial=(
                        getattr(argument, key)
                        if argument is not None
                        else getattr(shared_argument, key)
                    ),
                    widget=forms.Textarea(attrs={"rows": rows}),
                )
        if not self.is_bound:
            for field_name in (
                "reformulation",
                "position",
                "position_claire",
                "nuance",
                "conclusion",
            ):
                self.fields[field_name].initial = getattr(content, field_name)

    def clean(self):
        cleaned_data = super().clean()
        if not self.ee_tache_three:
            return cleaned_data
        heading, synthese, point_de_vue = fit_ee_tache_three_answer(
            cleaned_data.get("reformulation", ""),
            cleaned_data.get("position", ""),
            cleaned_data.get("position_claire", ""),
        )
        cleaned_data.update(
            reformulation=heading,
            position=synthese,
            position_claire=point_de_vue,
        )
        return cleaned_data

    def personal_defaults(self):
        if not self.is_valid():
            raise ValueError("Cannot save an invalid personal response form.")
        arguments = []
        for order in self.argument_orders:
            argument = {"order": order}
            if order in self.argument_annotation_ids:
                argument["annotation_id"] = self.argument_annotation_ids[order]
            for key, _label, _rows in self.argument_parts:
                argument[key] = self.cleaned_data[
                    f"argument_{order}_{key}"
                ]
            arguments.append(argument)
        return {
            "reformulation": self.cleaned_data["reformulation"],
            "position": self.cleaned_data["position"],
            "position_claire": self.cleaned_data["position_claire"],
            "arguments": arguments,
            "nuance": self.cleaned_data["nuance"],
            "conclusion": self.cleaned_data["conclusion"],
        }


class TacheTwoConversationForm(forms.Form):
    prompt_note = forms.CharField(
        label="Ma note sur la consigne (en anglais)",
        max_length=1000,
        required=False,
        help_text="Cette note reste privée. Laissez vide pour utiliser la note d'origine.",
        widget=forms.Textarea(attrs={"rows": 3, "lang": "en"}),
    )
    opening = forms.CharField(
        label="Salutation et mise en situation (facultatif)",
        max_length=1000,
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )
    closing = forms.CharField(
        label="Conclusion et remerciement (facultatif)",
        max_length=1000,
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )


class TacheTwoQuestionForm(forms.Form):
    question = forms.CharField(
        label="Question",
        max_length=5000,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": "Écrivez la question à poser…",
            }
        ),
    )
    response = forms.CharField(
        label="Réponse préparée ou notes (facultatif)",
        max_length=10000,
        required=False,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": (
                    "Ajoutez une réponse possible, du vocabulaire ou des notes…"
                ),
            }
        ),
    )


TacheTwoQuestionFormSet = forms.formset_factory(
    TacheTwoQuestionForm,
    extra=0,
    can_delete=True,
    min_num=1,
    max_num=30,
    validate_min=True,
    validate_max=True,
)


class NoteForm(forms.ModelForm):
    class Meta:
        model = Annotation
        fields = ("title", "body")
        labels = {
            "title": "Titre (facultatif)",
            "body": "Votre note",
        }
        widgets = {
            "title": forms.TextInput(
                attrs={"placeholder": "Ex. Connecteurs pour nuancer"}
            ),
            "body": forms.Textarea(
                attrs={
                    "rows": 5,
                    "placeholder": (
                        "Écrivez ce que vous voulez retenir… "
                        "Markdown pris en charge."
                    ),
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["body"].required = False

    def clean(self):
        cleaned = super().clean()
        body = (cleaned.get("body") or "").strip()
        if not body and not self.instance.quote.strip():
            self.add_error("body", "Écrivez une note avant de l'enregistrer.")
        return cleaned


class NewNoteForm(NoteForm):
    task = forms.ModelChoiceField(
        queryset=Task.objects.none(),
        required=False,
        label="Groupe",
        empty_label="Personnelles",
        help_text=(
            "Personnelles par défaut. "
            "Choisissez une tâche pour classer cette note autrement."
        ),
        widget=forms.Select(attrs={"class": "search-form__select"}),
    )

    class Meta(NoteForm.Meta):
        fields = (*NoteForm.Meta.fields, "task")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["task"].queryset = (
            Task.objects.filter(is_active=True)
            .select_related("part")
            .order_by("part__order", "order", "part__slug", "slug")
        )
