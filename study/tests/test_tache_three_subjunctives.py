"""Curated subjunctive clauses reviewed in their complete spoken context."""

from hashlib import sha256
import json
from pathlib import Path

from django.test import SimpleTestCase

from study.expression.eo.tache_3.responses import load_tache_three_models, spoken_text


REVIEWED_CLAUSES = {
    "2026-eo3-m01": "il faut qu’il ait assez de clients",
    "2026-eo3-m02": "Il faut que chacun puisse donner son avis",
    "2026-eo3-m03": "il faut que les adultes soient prêts à prendre le relais",
    "2026-eo3-m04": "jusqu’à ce que j’aie une vraie raison de le remplacer",
    "2026-eo3-m05": "je serais content qu’on me fasse visiter les locaux",
    "2026-eo3-m06": "je voudrais que les élèves apprennent à vérifier une information",
    "2026-eo3-m07": "je ne suis pas convaincu qu’un jeune s’adapte toujours plus vite",
    "2026-eo3-m08": "il se peut que la famille ait tout simplement moins de dépenses à couvrir",
    "culture-p1": "sans qu'on se sente obligé de tout changer d'un coup",
    "culture-p10": "n'exige pas que chaque pratique soit reproduite exactement",
    "culture-p11": "qu'un passage piéton soit aménagé près de l'école",
    "culture-p12": "pour que la télévision devienne une perte de temps",
    "culture-p13": "sans que les parents aient à payer des cours privés",
    "culture-p14": "Bien que ces moyens soient utiles",
    "culture-p15": "Bien que la cuisine donne accès à une partie importante d'une culture",
    "culture-p16": "sans qu'on ait d'amis",
    "culture-p17": "Il arrive qu'on ne puisse pas rentrer",
    "culture-p18": "il serait dommage qu'ils fassent totalement disparaître le geste d'écrire à la main",
    "culture-p19": "Bien qu'il ne comprenne pas les conversations",
    "culture-p2": "Il est normal qu'un parent s'inquiète si son enfant prend des risques",
    "culture-p20": "Bien qu'on n'ait pas absolument besoin de lire pour être cultivé",
    "culture-p21": "il se peut que certaines personnes aient besoin de partager leurs émotions sur le moment",
    "culture-p24": "pour que l'on vive bien à l'étranger",
    "culture-p25": "sans qu'un gain financier soit nécessaire",
    "culture-p26": "Je voudrais que mon projet soit réaliste avant de partir",
    "culture-p27": "pour que ce lien reste vivant",
    "culture-p29": "pour qu'une visite soit possible",
    "culture-p3": "il faut que les habitants sachent l'utiliser",
    "culture-p30": "que la société d'accueil soit ouverte et accorde du temps aux nouveaux arrivants",
    "culture-p31": "Pour que cette influence soit limitée, il faut que les parents et l'école développent l'esprit critique des jeunes",
    "culture-p33": "Il est normal qu'on pose à une célébrité les mêmes questions qu'aux autres candidats",
    "culture-p34": "bien que l'achat d'occasion soit souvent plus économique",
    "culture-p35": "sans qu'elle ait à prouver son utilité économique",
    "culture-p4": "il faut qu'on puisse au moins manger à sa faim et avoir un toit",
    "culture-p5": "Il faut que le pays choisi offre de réelles possibilités pour son projet",
    "culture-p6": "Je ne pense pas que le livre soit devenu inutile",
    "culture-p7": "Cela ne signifie pas que toute œuvre doive plaire à tout le monde",
    "culture-p8": "pourrait craindre que la violence soit fréquente chez les jeunes",
    "culture-p9": "il arrive qu'on ne sache même pas à qui demander de l'aide",
    "economie-p1": "je ne supposerais pas que tous les postes exigent le même bilinguisme",
    "economie-p10": "Il faut aussi qu'on examine les obstacles",
    "economie-p14": "Il faut donc qu'on regarde les possibilités réelles de chaque personne",
    "economie-p15": "Il faut donc qu'on apprenne à se faire comprendre",
    "economie-p16": "prévoir qu'une partie des recettes serve à l'entretien et à des visites commentées",
    "economie-p17": "que cette personne soit un homme ou une femme",
    "economie-p18": "Je ne pense pas qu'il faille gagner beaucoup d'argent",
    "economie-p2": "pour que sa marque apparaisse",
    "economie-p20": "Il faut qu'on examine le poste réel",
    "economie-p22": "à condition qu'il n'en bénéficie pas déjà et que le service lui soit utile",
    "economie-p23": "sans que la personne puisse y accéder seule",
    "economie-p24": "sans que chacun doive marcher",
    "economie-p3": "exige que l'on connaisse les ressources disponibles",
    "economie-p4": "à condition qu'on ait aussi le temps de se réveiller correctement",
    "economie-p6": "demande que le travail soit bien organisé",
    "economie-p9": "Il faut qu'on regarde au-delà du salaire mensuel",
    "education-p1": "en attendant qu'un employeur lui donne sa chance",
    "education-p10": "pour que l'équipe puisse chercher une solution",
    "education-p12": "exigent qu'on ait une formation précise",
    "education-p13": "sans que les progrès soient immédiatement visibles",
    "education-p14": "attendre d'un seul livre qu'il explique tout",
    "education-p15": "demander que chacun vérifie tout en permanence",
    "education-p16": "Je ne pense pas qu'un salaire exactement identique pour tous soit toujours juste",
    "education-p17": "pour que d'autres l'appellent",
    "education-p18": "sans que les enseignants aient à remplacer tous les autres adultes",
    "education-p19": "il faut que le contenu et la durée soient adaptés à l'âge et aux besoins de l'enfant",
    "education-p2": "sans qu'il soit nécessaire d'obtenir une qualification",
    "education-p20": "Je souhaite que l'université soit accessible",
    "education-p21": "je ne pense pas que les notes mesurent toutes les compétences ni les qualités humaines",
    "education-p22": "sans attendre qu'un cours collectif y revienne",
    "education-p23": "à condition qu'on lui laisse le temps de s'exprimer",
    "education-p3": "Pour que cette possibilité soit réelle",
    "education-p4": "accepter que les autres ne procèdent pas comme lui",
    "education-p5": "il faut aussi que chacun puisse s'adapter à sa nouvelle vie",
    "education-p6": "évite ainsi que tous les volontaires arrivent au même moment",
    "education-p7": "quel que soit l'âge du départ",
    "environnement-p1": "sans exiger qu'elles racontent toute leur vie",
    "environnement-p11": "J'attendrais que les résultats servent à améliorer le service",
    "environnement-p13": "sans que tout se résume à une opposition entre deux camps",
    "environnement-p14": "éviter que les gains soient annulés",
    "environnement-p2": "ne garantit pas que l'animal soit respecté",
    "environnement-p3": "sans supposer que chaque ménage gaspille volontairement",
    "environnement-p4": "pour que les animaux puissent s'éloigner des visiteurs",
    "environnement-p6": "à condition que les correspondances suivent",
    "environnement-p7": "Il faut que le label soit contrôlé",
    "environnement-p8": "Il faut aussi que les transports de liaison soient accessibles",
    "environnement-p9": "doivent guider une organisation qui permette de visiter un territoire",
    "famille-p1": "il faut que l'enfant puisse",
    "famille-p10": "L'amitié suppose qu'on puisse s'écouter",
    "famille-p11": "il faut qu'on puisse obtenir de l'aide",
    "famille-p12": "Il faut que l'enfant comprenne pourquoi une limite existe",
    "famille-p13": "il faut que l'enfant puisse aussi pratiquer",
    "famille-p14": "jusqu'à ce qu'il puisse laver ses vêtements sans aide",
    "famille-p16": "Il n'est pas nécessaire que tout soit parfaitement égal",
    "famille-p2": "il faut que cette cohabitation convienne",
    "famille-p3": "il faut aussi qu'il tienne compte",
    "famille-p4": "Il faut donc que la vérité soit adaptée",
    "famille-p5": "qu'on sache qui appeler en cas d'imprévu",
    "famille-p6": "Je comprends qu'un parent veuille encourager son enfant",
    "famille-p7": "Je ne pense pas qu'il faille",
    "famille-p9": "Je ne pense pas qu'il soit indispensable",
    "sante-p1": "il faut que chacun tienne compte de ce que ses partenaires savent faire",
    "sante-p10": "ne garantit pas que toute consommation cesse",
    "sante-p11": "que la vente soit publique ou privée",
    "sante-p13": "sans demander que tout le monde change son alimentation",
    "sante-p14": "il faut que la personne connaisse l'activité, puisse entrer dans le lieu et s'y sente accueillie",
    "sante-p15": "ne prouve pas qu'un âge de 70 ans convienne à tous ni qu'un dispositif unique soit suffisant",
    "sante-p16": "il ne faut pas que les repas partagés deviennent une obligation pour ceux qui vivent seuls",
    "sante-p17": "il faut aussi qu'on change les horaires ou répartisse autrement le travail",
    "sante-p19": "sans qu'on suppose que jouer le rend agressif",
    "sante-p2": "Il faut qu'il y ait des règles réalistes et des alternatives accessibles",
    "sante-p20": "Il faut qu'on puisse payer son logement, sa nourriture et les déplacements nécessaires",
    "sante-p22": "il faut qu'on prenne du temps l'un pour l'autre et qu'on s'écoute",
    "sante-p23": "il faut que la personne puisse l'obtenir et être suivie",
    "sante-p3": "Il faut donc qu'un planning réalisable prévoie du repos",
    "sante-p4": "il faut que les personnes aidées gardent une voix dans les décisions",
    "sante-p6": "Il faut qu'on regarde ce que l'on mange toute la journée",
    "sante-p7": "Il faut aussi que le budget alimentaire laisse de la place au logement et aux autres dépenses essentielles",
    "sante-p8": "quelles que soient leurs difficultés",
    "sante-p9": "Il faut que l'information éclaire le choix et ne serve pas de simple formalité",
    "technologie-p1": "sans qu'il soit nécessaire de connaître déjà ses membres",
    "technologie-p10": "à condition que l'auteur soit identifiable",
    "technologie-p11": "Cela suppose que les interlocuteurs acceptent le délai",
    "technologie-p12": "Il est important que les lettres gardent leur dimension affective",
    "technologie-p13": "à condition qu'elle reçoive le message à temps",
    "technologie-p15": "il faut que la société conserve des accès adaptés",
    "technologie-p16": "Il faut que l'accompagnement soit toujours adapté aux capacités de l'enfant",
    "technologie-p17": "Il faut donc qu'une présence humaine apporte quelque chose à l'objectif",
    "technologie-p18": "Il faut que l'interface soit utilisable",
    "technologie-p19": "afin que ses personnages puissent se rencontrer",
    "technologie-p2": "il faut qu'on ait d'autres outils",
    "technologie-p20": "Il faut qu'on améliore les alternatives",
    "technologie-p21": "Encore faut-il qu'on fasse cette recherche",
    "technologie-p22": "Il faut que les règles définissent les urgences et les délais de réponse",
    "technologie-p24": "Il faut toujours qu'on vérifie l'auteur, la date et les sources utilisées",
    "technologie-p3": "quels qu'ils soient",
    "technologie-p4": "Il faut aussi que les plateformes limitent les sollicitations envahissantes",
    "technologie-p5": "qu'il s'agisse de la télévision ou des réseaux sociaux",
    "technologie-p6": "à condition qu'elles soient accompagnées d'explications claires",
    "technologie-p7": "sans que personne ne lui demande comment elle va"
}


class TacheThreeSubjunctiveTests(SimpleTestCase):
    def test_every_model_has_its_reviewed_subjunctive_in_spoken_content(self):
        models = load_tache_three_models()
        self.assertEqual(len(REVIEWED_CLAUSES), 139)
        self.assertEqual(set(REVIEWED_CLAUSES), {key.split('/')[-1] for key in models})
        for group, clause in REVIEWED_CLAUSES.items():
            with self.subTest(group=group):
                self.assertIn(clause, spoken_text(models['eo/tache-3/' + group].response))

    def test_requested_book_revision_and_plan_remain_verbatim(self):
        directory = Path(__file__).resolve().parents[1] / 'content' / 'expression' / 'eo' / 'tache_3' / 'themes' / 'education'
        for filename, expected in (
            ('responses.json', '51f549f68b2877be43d002b778966d85a83fcc30690e94b14792e9acebbec8b3'),
            ('hints.json', 'c9abd65a3fe7328c4d69164cbc0d110eda009fac90815af937bc468452ef2935'),
        ):
            with self.subTest(file=filename):
                text = (directory / filename).read_text()
                start = text.index('{', text.index('"culture-p6":'))
                _, end = json.JSONDecoder().raw_decode(text[start:])
                self.assertEqual(sha256(text[start:start + end].encode()).hexdigest(), expected)
