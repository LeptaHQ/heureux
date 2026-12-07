# EE — Tâche 2 — sujets 2025

Corpus **verbatim** des consignes d'**Expression écrite, Tâche 2** publiées en 2025
(article de blog, message sur un forum ou page d'un site : raconter une expérience,
la décrire et l'expliquer).

La tâche est active dans `sections.json`. Son parcours conserve les 138 publications,
les classe par thème et relie les republications à 70 exercices canoniques :

- `responses/<theme>.json` contient **92 versions modèles**. Les 31 versions
  `origin: practice` reprennent les réponses principales enregistrées dans
  Heureux pour Voyages, Vie de quartier, Travail et Études. Seul le modèle du
  pique-nique a été complété par le détail sur la météo demandé en mai (C6).
  Les autres modèles restent à **120 à 150 mots**. Les versions
  `origin: author` viennent de la
  [banque personnelle de l'auteur](https://dot-ear-743.notion.site/2d82e3acbb10809eb5d2c44ed17bccbf?v=3d02e3acbb1080e5878b000c3c0edec0) ;
  les réponses manquantes ont été rédigées dans le même registre et contrôlées
  contre leur consigne.
- `load_ee_writing_categories(2)` valide la couverture, l'ordre, les limites et
  place les versions de l'auteur en premier.
- Chaque occurrence garde son mois et son numéro de combinaison, tandis que la
  réponse personnelle et la progression sont partagées avec son sujet canonique.
- `ai_examiner_prompt.md` — prompt d’évaluation propre à la Tâche 2, disponible
  depuis la vue d’ensemble avant de copier un sujet.

Les 13 thèmes sont accessibles dans **Sujets** et **Simulation**. Le référentiel
**Formulations** et son vocabulaire couvrent les trois thèmes déjà accompagnés
de fiches : Voyages & découvertes, Vie de quartier & entraide et Travail & vie
professionnelle.

### Méthodologie appliquée

Conformément à la description officielle, la Tâche 2 est un **compte rendu
d’expérience ou un récit**, accompagné des commentaires, opinions ou arguments
demandés par la consigne. Chaque réponse situe l’expérience, raconte des actions
avec des détails et des émotions, puis répond à l’objectif précis. FEI fixe
**60 minutes pour les trois tâches réunies**, sans temps officiel par tâche.

Les articles, billets de blog et témoignages autonomes ont un titre dans le corps
de la réponse. Les courriels, lettres et réponses directes conservent leur format
propre. Le titre, la salutation et la signature sont compris dans le compteur
de l’application. Un titre n’est pas présenté comme une obligation universelle
de la tâche.

Sur Heureux, l’éditeur, la simulation et les modèles `practice` suivent
un objectif d’entraînement de 120 à 180 mots. À l’épreuve officielle, la
limite reste de 150 mots : il faut adapter les modèles qui la dépassent.

Le courriel de juin, combinaison 2, est distinct des articles de formation
d’avril 14 et mai 7. `response_key_updates.json` décrit les changements exacts
d’identifiants des modèles afin de conserver les modifications personnelles et
de rattacher les annotations du courriel au bon sujet. Il relie aussi les
anciens identifiants des 31 réponses principales à leurs modèles `practice`.
La progression partagée reste sur l’ancien sujet canonique ; elle n’est pas
dupliquée sur le courriel.

## Contenu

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
  "key": "ee-tache2:janvier:combinaison-1",
  "prompt": "consigne recopiée mot pour mot"
}
```

La clé `key` est l'identifiant stable du sujet. Mai 2025 publiant **deux** panneaux
« Combinaison 3 », le second porte le suffixe `-bis`
(`ee-tache2:mai:combinaison-3-bis`) ; la convention est partagée par les trois tâches,
et les Tâches 1, 2 et 3 d'une même combinaison portent donc la même clé au préfixe près.

## Thèmes et sujets équivalents

- `subject_themes.json` — 13 thèmes (`slug`, `name`, `icon`, `order`) et la table
  `content_key → thème` couvrant **les 138 sujets**.
- `equivalent_groups.json` — **36 groupes** (104 sujets) publiés sous des
  consignes équivalentes. Outre les artefacts source (préfixe « Analysez le sujet… »,
  ponctuation ou bloc accidentellement dupliqué), des paraphrases sont
  explicitement auditées. Le membre
  `canonical` est toujours le plus ancien du groupe ; un sujet n'appartient qu'à un
  seul groupe et tous les membres partagent son thème.
  **70 sujets distincts** subsistent une fois les doublons regroupés.

L'audit de septembre 2026 couvre les 138 publications, les 11 thèmes d'alors et les
92 versions de réponse. Treize groupes sont ajoutés ou étendus, notamment pour
les séjours à l'étranger, les cours de sport, l'apprentissage en ligne, les
réclamations aux agences de voyages et les journées de formation entre collègues.
Cet audit avait conservé mot pour mot les 92 modèles d'alors, dont les
16 versions de l'auteur. Les mises à jour ultérieures des réponses ne changent
pas les regroupements.

Le champ `audit` conserve une justification et les empreintes SHA-256 des
signatures normalisées de tous les membres d'un groupe de paraphrases. Une
modification de fond exige une nouvelle revue ; aucune similarité lexicale
ni appartenance au même thème ne suffit à créer une liaison automatiquement.

Les consignes proches mais distinctes restent séparées : un témoignage public
n'est pas systématiquement un message privé à des amis ; une fête familiale
n'est pas tout événement mémorable ; une journée de photographie ne satisfait
pas une consigne imposant une école de musique.

La proposition de salle à la direction (mars C7, juillet C12 et décembre C12)
relève du thème Travail : le but est de faire une recommandation professionnelle,
pas de raconter une fête. Les trois publications gardent le même sujet canonique.

L'ancien thème Loisirs & culture est remplacé par trois thèmes à part entière :
Sorties & événements culturels (10 exercices distincts), Artistes & personnalités
(3) et Activités & participation (3). Les consignes, modèles et équivalences ne changent pas.

| Thème | Slug | Sujets |
|---|---|---|
| Voyages & découvertes | `voyages` | 22 |
| Vie de quartier & entraide | `vie-quartier` | 5 |
| Travail & vie professionnelle | `travail` | 15 |
| Études & langues | `etudes-langues` | 26 |
| Sorties & événements culturels | `sorties-evenements` | 14 |
| Artistes & personnalités | `artistes-personnalites` | 10 |
| Activités & participation | `activites-participation` | 4 |
| Sport & santé | `sport-sante` | 8 |
| Numérique & réseaux | `numerique` | 3 |
| Environnement & consommation | `environnement` | 12 |
| Rencontres & relations | `rencontres` | 4 |
| Fêtes & traditions | `fetes-traditions` | 10 |
| Logement & cadre de vie | `logement-ville` | 5 |

Chargement et validation : `load_ee_subject_themes(2)` et
`load_ee_equivalent_groups(2)` dans `study/catalogue/loader.py`. Les règles sont celles
de l'Expression orale Tâche 2 : version 1, identifiants en `kebab-case` uniques, au
moins deux membres, `canonical` le plus ancien, aucun chevauchement entre groupes,
aucun franchissement de thème, et consigne normalisée identique ou paraphrase
explicitement auditée et protégée par ses empreintes.

## Reproduction

Les consignes ont été relevées sur les pages mensuelles publiques de la source, chaque
combinaison étant dépliée avant extraction. Le texte est repris **sans modification**
(ponctuation et typographie d'origine comprises).
