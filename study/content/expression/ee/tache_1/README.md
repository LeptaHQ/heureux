# EE — Tâche 1 — sujets 2025

Corpus **verbatim** des consignes d'**Expression écrite, Tâche 1** publiées en 2025
(message court : inviter, répondre, décrire, demander ou donner une information).

Le parcours actif s'appuie sur le corpus source 2025 :

- `subjects/<mois>.json` + `sujets-2025.json` / `.md` — corpus **source** 2025,
  recopié tel quel depuis les combinaisons publiées.
- `responses/<theme>.json` — **63 réponses modèles** de **60 à 120 mots**,
  une par exercice distinct.
- `ai_examiner_prompt.md` — prompt d’évaluation propre à la Tâche 1, disponible
  depuis la vue d’ensemble avant de copier un sujet.
- `formulations.json` — parcours pédagogique par fonctions et par thèmes.
- `formulation_vocabulary.json` — **110 mots et expressions utiles**, soit 10
  références issues des réponses pour chacun des 11 thèmes.

`load_ee_writing_categories(1)` vérifie les limites et l’unicité du modèle,
puis fournit les 138 publications à l’importeur. Chaque publication conserve
sa date et sa consigne, mais partage le modèle, la réponse personnelle et la
progression avec son sujet canonique. Le modèle reste visible à côté de la
réponse personnelle.

### Méthodologie appliquée

Les réponses appliquent une salutation et un registre adaptés, couvrent l’objet
et les détails essentiels dans un corps concis, puis emploient une formule de
fermeture appropriée. Elles respectent la limite officielle de 60–120 mots.
FEI fixe **60 minutes pour les trois tâches réunies**, sans temps officiel par tâche.

## Corpus source 2025

- `subjects/<mois>.json` — un fichier par mois, même convention que `tache_3/subjects/`.
- `sujets-2025.json` — index structuré complet.
- `sujets-2025.md` — document lisible, mois par mois.

**138 sujets sur 11 mois.** *Février 2025 : aucune page publiée sur la source.*

| Mois | Sujets | Mois | Sujets |
|---|---|---|---|
| Janvier | 15 | Août | 16 |
| Mars | 14 | Septembre | 6 |
| Avril | 20 | Octobre | 4 |
| Mai | 8 | Novembre | 12 |
| Juin | 5 | Décembre | 19 |
| Juillet | 19 | **Total** | **138** |

### Format d'un sujet

```json
{
  "id": 281,
  "combinaison": "Combinaison 1",
  "key": "ee-tache1:janvier:combinaison-1",
  "prompt": "consigne recopiée mot pour mot"
}
```

La clé `key` est l'identifiant stable du sujet. Mai 2025 publiant **deux** panneaux
« Combinaison 3 », le second porte le suffixe `-bis`
(`ee-tache1:mai:combinaison-3-bis`) ; la convention est partagée par les trois tâches,
et les Tâches 1, 2 et 3 d'une même combinaison portent donc la même clé au préfixe près.

## Thèmes et sujets équivalents

- `subject_themes.json` — 11 thèmes (`slug`, `name`, `icon`, `order`) et la table
  `content_key → thème` couvrant **les 138 sujets**.
- `equivalent_groups.json` — **41 groupes** (116 sujets) publiés sous des consignes
  équivalentes, dans le même mois ou d'un mois à l'autre. Les écarts admis sont
  uniquement éditoriaux (`week-end`/`weekend`, abréviation `RDV`, salutation
  initiale, instruction de description formulée en une ou deux phrases, etc.). Le membre
  `canonical` est toujours le plus ancien du groupe ; un sujet n'appartient qu'à un
  seul groupe et tous les membres partagent son thème.
  **63 sujets distincts** subsistent une fois les doublons regroupés.

Les combinaisons 6 et 10 de janvier (déjeuner en plein air pour Barbara)
partagent le modèle de la combinaison 6. Les deux publications conservent
leurs identifiants.

L'audit de septembre 2026 couvre les 138 publications des 11 thèmes. Les nouvelles
liaisons incluent notamment les journées entre amis, les visites au restaurant,
les festivals de cinéma, les rencontres d'auteur, la garde de maison, les annonces
de colocation et la recherche d'un partenaire sportif.

Un sujet simplement proche reste indépendant : un avis après une visite au
restaurant n'est pas une invitation à le découvrir ; les transports pour un
visiteur de passage ne sont pas ceux d'un nouvel habitant ; demander de l'aide
pour déménager n'est pas coordonner des amis qui ont déjà accepté.

Pour les paraphrases, le champ `audit` documente la justification et le SHA-256
de la signature normalisée de **chaque membre**. Une modification de fond d'une
consigne invalide ces empreintes et exige une nouvelle revue. Il n'y a pas de
regroupement automatique sur la seule similarité ou le thème.

| Thème | Slug | Sujets |
|---|---|---|
| Invitations & fêtes | `invitations` | 20 |
| Sorties & visites | `sorties` | 16 |
| Accueillir un invité | `accueil` | 12 |
| Voyages & vacances | `voyages` | 24 |
| Ville & quartier | `ville` | 5 |
| Logement & déménagement | `logement` | 12 |
| Transports & orientation | `transport` | 7 |
| Travail & emploi | `travail` | 12 |
| École & langue | `ecole` | 7 |
| Sport & bien-être | `sport` | 19 |
| Annonces & réclamations | `annonces` | 4 |

Chargement et validation : `load_ee_subject_themes(1)` et
`load_ee_equivalent_groups(1)` dans `study/catalogue/loader.py`. Les règles sont celles
de l'Expression orale Tâche 2 : version 1, identifiants en `kebab-case` uniques, au
moins deux membres, `canonical` le plus ancien, aucun chevauchement entre groupes,
aucun franchissement de thème, et consigne normalisée identique ou paraphrase
explicitement auditée et protégée par ses empreintes.

## Reproduction

Les consignes ont été relevées sur les pages mensuelles publiques de la source, chaque
combinaison étant dépliée avant extraction. Le texte est repris **sans modification**
(ponctuation et typographie d'origine comprises).
