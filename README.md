# Heureux

Heureux is a Django study application. It combines guided French lessons,
model responses, reusable vocabulary, comprehension practice, spaced
repetition, notes, highlights, and explicit completion tracking.

## Learner accounts

Public signup is disabled. With `ADMIN_PIN` configured, the existing active
`corn` account becomes the sole admin on its next successful sign-in. Use
Corn's own login PIN, which must differ from the shared `ADMIN_PIN`. If already
signed in, sign out and back in. Activation expires old sessions and recovery
codes once, without changing the login PIN or deleting any accounts. Generate
fresh recovery codes under **Réglages → Compte**.

The **Admin** account menu and **Réglages → Compte** offer two shortcuts:

- **Créer un compte**: enter the learner's username and initial PIN. Share
  those credentials privately. Learners can change their PIN in settings.
- **Gérer les comptes**: search all accounts, enable or disable a learner,
  or select one, several or all other accounts. Choose **Supprimer les comptes
  sélectionnés** and review the names before confirming. Deletion permanently
  removes those accounts and their personal data. Corn cannot be selected.

The signed-in admin confirms ElevenLabs recordings and oral simulations without
re-entering a PIN. Learners still need the shared code. On older deployments,
rename `AI_PIN` to `ADMIN_PIN`.

For operator-assisted PIN rotation, run the following in a trusted terminal.
It prompts for the shared code and a new private PIN of 12–128 letters or
digits. The optional `--delete-other-users` flag permanently deletes all
other accounts.

```bash
python manage.py activate_account_admin
```

## Local development

Local development uses Python 3.12. Render runs Python 3.11, so application code and migrations must also work on 3.11.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
python manage.py migrate
python manage.py import_content --if-changed
python manage.py runserver
```

Run the regular test suite with `python manage.py test`. Browser tests are kept
out of Django's default discovery because they require Playwright:

```bash
python -m playwright install chromium
python manage.py test study.tests.browser_tests study.tests.eo3_audio_browser_tests
```

For request/query regressions, use a **disposable PostgreSQL instance only**,
with a test role allowed to create databases. CI uses PostgreSQL 16. Replace the
local URL below with your owned test instance, never a production database.
Disabling server-side cursors matches the production Neon/PgBouncer configuration:

```bash
DATABASE_URL=postgresql://test_user@127.0.0.1:55439/heureux_test \
DB_DISABLE_SERVER_SIDE_CURSORS=True python manage.py test \
  study.tests.test_query_budgets \
  study.tests.test_retirement_query_performance \
  study.tests.test_expression_landing_performance \
  study.tests.test_eo3_detail_performance \
  study.tests.test_writing_request_performance
```

These cover the bundled corpus, private-response freshness, batched writing
activity dates, lean subject navigation, and retirement checks
against the original query semantics. A SQLite-only execution-step guard also
covers unrelated vocabulary growth, but cannot establish PostgreSQL performance.
Subject progress uses response-only queries for response cards and phrase-only
queries for vocabulary cards, retaining retirement checks and suspended activity.
Use `EXPLAIN (ANALYZE, BUFFERS)` on representative reads in an isolated seeded
PostgreSQL database to evaluate planner changes; production network round trips,
cold starts, concurrency and browser rendering require separate measurement.

EO2/EO3 subject directories and CO test detail pages expose aggregate `Server-Timing` response metrics:
`app` includes session/authentication, view work and template rendering; `db`
measures SQL execution, with the query count in its description. It excludes
connection setup/health checks and result fetching, which remain inside `app`.
Compression, upstream queueing, network transfer and browser work are outside
`app`. These headers contain no SQL text, parameters or learner identities;
they do not cache progress or change the page's private/no-store policy.

The Expression hub and oral/written landing pages are metadata-only navigation:
titles, descriptions, icons and links, without catalogue/progress/due counts or
statistics requests. Oral and written task links and their overview shortcuts
reuse `destination_link.html`: a circular icon, title, description and arrow in
the same flat, compact layout regardless of the saved collection view. Overview
shortcuts no longer repeat card counts or progress bars; learning pages retain
their progress controls.
Study breadcrumbs start with the area and skill, for example
**Compréhension › Orale › Test 17 › Question 3** or **Expression › Écrite › Tâche 2**.
In simulations the first link is **Simulation**, followed by the full track
name so that returning to a test or task stays in the simulator.
**Simulation** sits between **Notes** and search in the main navigation and opens
`/simulation/`. Its written and oral tracks reuse the compact Expression task
links and show the word limits or timings. **Stats** is in the profile dropdown,
above **Réglages**.
EO2 and EO3 use one speaking simulator. EO3 opens the selected question and
allows 4 min 30 of speaking without preparation. All three EE tasks use one
private writing simulator with frozen prompts, draft saving and task-specific
limits. **Expression → Écrite → Tâche 3 → Simulation** opens the EE3 picker directly.
Read both documents before starting the timer. EE3 freezes the pair and checks
the neutral synthesis (40–60 words) and supported opinion (80–120) separately.
An optional title counts toward the 120–180-word total, not either section.
Subjects originally published with missing, invalid or duplicate documents have
practice versions for study, but cannot start an EE3 simulation.
**Séances enregistrées** in the
picker still opens private drafts and bilans when a publication is retired.
Studios use the subject pages’ breadcrumb, theme back link and previous/next
subject picker. The arrows open another subject’s studio without starting it.
The existing **Dédupliquer** control is on by default in subject lists and
next/previous navigation. Equivalent publications share completion and retry
markers; each saved session still belongs to its exact consigne.
The shared stage bar stays above the studio title. In writing, **Consigne →
Rédaction → Bilan** marks the current stage without skipping ahead. Each
writing stage uses the same collapsible **Sujet** card; its bilan adds the
session status and metrics. The writing bilan’s heading also offers **À refaire**
and **Terminé**, using the same subject markers as the picker
without changing or rerunning the bilan. Oral bilans use the same subject card
with transcript metrics.
Icon-only actions have accessible labels; task titles, limits and timers remain
visible.
Oral and written studios use the same saved-session list. Its trash icon
permanently deletes the chosen session and its bilan after confirmation.
On a selected subject, the list shows its sessions eight at a time.
The session templates live under `study/templates/study/simulation/`, and the
shared evaluation code lives in `study/simulation/`.
Writing sends the exact subject, the response, its word count and limits, and
the task’s grading instructions to the disclosed provider. Like the oral grader,
it verifies citations using numbered passages from the learner’s original words.
EE1 grading with Gemini 3.8 Flash uses the same `GEMINI_API_KEY` as the voice
simulator. Check [Google’s data-use terms](https://aistudio.google.com/docs/terms)
before grading learner responses: Google may use free-tier inputs to improve
its models. To configure **Workers** ([Gemma 4 26B on Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/models/gemma-4-26b-a4b-it/)) for EE1 and oral bilans, set `CLOUDFLARE_WORKERS_API_KEY` and
`CLOUDFLARE_ACCOUNT_ID` on Render using the [Workers AI REST setup](https://developers.cloudflare.com/workers-ai/get-started/rest-api/).
Heureux calls Workers AI directly; see [Cloudflare’s data-use terms](https://developers.cloudflare.com/workers-ai/platform/data-usage/).
Gemma uses the [Workers AI daily free allocation](https://developers.cloudflare.com/workers-ai/platform/pricing/).
The model applies to new Workers reports; saved Workers bilans stay as they are.
Submitting a written answer records the bilan request in the same database
transaction as the answer. **Bilan en attente** means the request is queued;
**Bilan en préparation** means the worker has started it.
New Groq writing bilans use
[Qwen 3.8 27B](https://console.groq.com/docs/model/qwen/qwen3.8-27b); saved bilans
are not regraded. EE1 defaults to Groq when configured, otherwise to Workers
if available. `EE1_EVALUATION_PROVIDER` can override the EE1 preference; EE2
and EE3 use Groq when GitHub is not linked. If there is no automatic grader, submission saves the
answer without sending it. Saving a draft or abandoning a session never
sends it. The timer counts past zero and leaves the draft open; changing the
timer cannot overwrite a newer draft saved in another tab. If another tab
has already finished, any unsaved text is shown separately so it can be copied
without changing the saved response.

With GitHub connected, explicitly submitting EE1, EE2, or EE3 starts **MAI**
automatically, using that GitHub account’s Copilot credits. The bilan’s sparkle
button offers **Astra**, **MAI**, and **Opus** for manual requests. If the provider or
GitHub connection changes after the editor opens, the answer is saved without
automatically sending it.
The current report stays visible until the chosen model returns
one, and switching back opens the saved report without grading again.
On reopening, the studio opens the last saved Copilot model or prefers the saved Groq
report when available. Disconnecting GitHub leaves existing reports intact.
Status checks back off to once every four seconds while a report is in progress.
A stalled status read times out after eight seconds, and failed reads keep retrying
for about two minutes, long enough to ride out a server restart, without
starting another evaluation. Reopening a ready report skips the status request.
Reading an existing writing job or saved report via the status endpoint does not
recheck GitHub connectivity. All writing providers use the same evidence checks.
The three criteria’s verified citations can also support the grade rationale.
Non-Copilot transports can retry a temporary failure once within the
three-minute deadline. Groq can also
use its one retry to recover from a writing schema rejection in JSON mode.
After a restart, a writing request that never started can resume for up to five
minutes from submission, with the original provider and GitHub link. After that
it needs a new request. Once grading starts, the worker renews a 45-second
lease. A clean shutdown releases it immediately; a killed worker leaves it to
expire. In either case, retrying a started writing job requires an explicit
request. The saved answer and any previous report remain available.
The writing and oral grading prompts ask the model to interpret the exact
consigne first: purpose, role, register, required content, and time cues.
They ask it to judge tense and mood in context before grading the original.
Each writing provider returns the grade, corrections, and practice proposal in
one generation request. Corrections come from the original and appear in source
order. Next-time checks give a short French example or a concrete content check.
Off-topic asides go under relevance, not as extra checklist requirements.
Strengths explain why a specific choice helps the reader. A **Développer**
suggestion shows how to turn a vague claim into a reason or benefit. It appears
only when the proposal uses that wording. The complete proposal aims at NCLC 7
and answers every part of the assigned scenario without changing the learner’s
grade. It can supply ordinary descriptive details in an assigned fictional role,
or propose an event date when the task leaves that choice to the writer. It
does not guess existing facts or add sources to the EE3 synthesis. The model
uses the next-time checks and optional edits when writing the proposal. The app checks
the word limits, checkable facts, grounded corrections, and evidence for repaired
gaps. It can apply unambiguous corrections and suggestions locally and verify
the result without another request. If a complete proposal cannot be verified,
Heureux can still show a local correction of the original, labeled **Version
partielle** when task requirements remain to be checked or completed. Learners
can copy the original or the proposal, and save their own edit. Edits are private,
saved per model, and do not change the original, the corrections, or the grade.

Saved writing and oral bilans record their grader version, starting at `0`.
Unversioned reports are treated as older. **Actualiser le bilan** runs the
current grader on the same saved attempt, for the selected available model only.
Opening a report does not regenerate it. A successful refresh replaces that
model's report without keeping a copy; a failure leaves the report intact.
A saved personal proposal stays visible and editable even if the new report has
no verified draft. Bump `GRADER_VERSION` in the relevant grader when a change
warrants refreshing its existing bilans.

On Render, one Gunicorn process with four request threads shares Django, the
catalogue and the lazily loaded Copilot SDK. The oral and written queues each
run at most one direct HTTP evaluation at a time. They share one Copilot runtime
slot per instance. A Copilot job waits for that slot **before** claiming its
lease, loading credentials or starting its grading deadline. Startup and status
checks wake the queues; idle consumers exit. No separate queue service is needed.
If saving a result loses its database connection, the worker retries the save
up to twice without calling the grader again. If the browser loses the queue
acknowledgement or waits 15 seconds for it, it checks the saved session rather
than resending the request.

In Render logs, filter for `writing evaluation` or `oral evaluation` and the
attempt ID. The worker reports time before it started (`queue_ms`) separately
from its own `elapsed_ms`. `phases_ms` breaks down loading, grading, and saving.
Within grading, `request` measures the provider call; Copilot also times
credential resolution (`copilot_auth`, including any refresh) and SDK import
(`sdk_import`). `session` includes `runtime_start` (launch and connect) and
`session_create`. `reply` measures the wait for the SDK to report turn completion
(SDK, network, and provider), before decoding and cleanup. The `*_at` milestones
are first observed SDK events in milliseconds from session readiness, not extra
durations. Compare `model_start_at`, `first_output_at`, `message_at`, `turn_end_at`,
and `idle_at` with `reply` to see where a wait occurred. Not all runtimes emit
every event; a missing milestone is not proof that its stage never ran.
Browser polling is outside these timings.
If the report fails verification, the log names the failed field and a reason code.
These logs omit the learner’s answer, prompt, model output, and API keys.

### Connect GitHub to an existing Heureux account

1. [Register a GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app)
   under the account or organization that will manage Heureux. Set the homepage
   to your Heureux origin and the callback to that origin plus `/compte/github/retour/`.
   Keep expiring user tokens enabled. Disable webhooks and do not grant repository
   or organization permissions; [user authorization](https://docs.github.com/en/copilot/how-tos/copilot-sdk/setup/github-oauth)
   does not use a repository installation or an organization-billed token.
2. In Render’s **Environment** tab, add `COPILOT_GITHUB_CLIENT_ID`,
   `COPILOT_GITHUB_CLIENT_SECRET`, `COPILOT_GITHUB_CALLBACK_URL` (the exact
   registered callback), and `COPILOT_TOKEN_ENCRYPTION_KEY` (a dedicated,
   stable Fernet key; generate it privately). Save and deploy the service.
   The build bundles the pinned Copilot runtime with the app when a client ID
   is configured. Web workers do not download it. If you manage the Render
   service manually, use both the build and start commands from `render.yaml`.
3. Sign into Heureux as usual. In the account dropdown, choose **Connecter GitHub**
   and authorize the app. You return to the Heureux page you connected from.
   Submit a writing response (EE1, EE2, or EE3), or complete an EO2 or EO3 voice
   session after authorizing its review, to automatically request a MAI bilan.
   Use the sparkle menu to request another model. Model access depends on your
   Copilot subscription.

Heureux stores only the linked GitHub user ID, encrypted tokens and their
expiration dates. No token is exposed to the page or included in the account
export. Only the grading inputs go to Copilot; see
GitHub’s [model data handling](https://docs.github.com/en/copilot/reference/ai-models/model-hosting).
Reports are saved in Heureux, not in GitHub. **Déconnecter GitHub** removes the
local credentials; you can also revoke authorization in GitHub’s **Applications**
settings. Rotating the encryption key requires existing users to reconnect.

Generate the encryption key in a private terminal, then enter it directly in Render:

```shell
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

### Compare graders locally

With at least one provider configured, this command runs every available
provider on the same invented writing sample, without using learner responses:

```shell
RUN_WRITING_CALIBRATION=1 python manage.py test study.tests.writing_bilan_calibration
```

For a local Copilot comparison, install the optional pilot dependencies. Supply
`COPILOT_GITHUB_TOKEN` in your shell using a GitHub token authorized for Copilot
requests; do not save it in the repository. Set `COPILOT_CALIBRATION_MODEL` to
**Astra** (GPT-6.2 Astra), **MAI** (MAI Code 2 Flash), or **Opus** (Claude Opus 5.5).
The pilot defaults to **MAI** and requires access to the selected model.

```shell
python -m pip install -r requirements-copilot-pilot.txt
RUN_WRITING_CALIBRATION=copilot python manage.py test study.tests.writing_bilan_calibration
```

The pilot sends the invented subject, answer, and grading instructions to
Copilot. It uses your Copilot credits, displays duration and usage in the
terminal, and does not touch learner accounts, simulation history, or repositories.
It cleans up its temporary SDK session state; GitHub’s
[model data handling](https://docs.github.com/en/copilot/reference/ai-models/model-hosting)
still applies to hosted inference. This is not a learner-facing provider.

Writing criteria use qualitative ratings from **Limited** to **Excellent**.
The headline shows a suggested practice range out of 20 for this task, not
a calibrated interval or an official NCLC or TCF result. Bilans check the
subject’s requirements individually and verify citations without displaying
citation IDs. Corrections show the original wording, the fix and the rule;
optional rewrites stay separate.
In **Simulation → Expression orale → Tâche 2 → Choisir un sujet**, the Sujets table
and its **Thème**, **Statut** and **Tri** filters let learners find a topic. Its title
opens the exact publication; the **Séances** count opens its history. **Terminé** is
a manual completion checkbox; **À refaire** is an independent bookmark. Both save
in place, so learners can mark several topics without reloading the page.
A saved EO2 session marks the topic done and adds one dated attempt. Changing
either marker or reopening a bilan never adds an attempt. Existing history
also retains older guided attempts, which have no transcript or audio.
Expiring a voice transcript keeps the practice count; explicitly deleting it removes
that occurrence. A progress reset clears attempts and checkmarks but keeps retry bookmarks.
The EO2 task overview is also metadata-only navigation, retaining its practice
prompt and a link to **Sujets** without summary statistics.
Content-bearing subject, vocabulary and question pages retain their learning
controls and data. Personal statistics remain private, uncached and recalculated
on each request where displayed. Oral annotation owners reuse request-local
identities; writing-model availability is projected without loading model JSON.
No private progress is globally cached.

Exercise lean, JavaScript-free navigation against a disposable PostgreSQL instance:

```bash
DATABASE_URL=postgresql://test_user@127.0.0.1:55439/heureux_test \
DB_DISABLE_SERVER_SIDE_CURSORS=True python manage.py test \
  study.tests.expression_navigation_browser_tests
```

CI runs `database-locking` tests, including public oral annotation preservation,
against PostgreSQL. Use a disposable PostgreSQL `DATABASE_URL` with
`python manage.py test --tag=database-locking --parallel=1` to exercise the same
gate locally. SQLite alone cannot validate PostgreSQL row-lock restrictions on
nullable joins.

`BrowserTests` serializes live-server application work when Django shares an in-memory
SQLite connection between threads; overlapping transactions on that one
connection can otherwise cause spurious HTTP 500s or authentication failures.
Socket handlers stay threaded, including idle browser connections. File-backed
SQLite and PostgreSQL retain concurrent application work. Browser-side asynchronous
response-ordering checks still run with their controlled delays.

## Subject navigation

On EO Tâches 2/3 and EE Tâches 1/2/3 subject pages, the **Sujet N sur M**
counter opens a subject picker for the current theme or category. EO3 choices
are grouped by the display subthemes, in the same order as the subject directory.
Each picker keeps matching numbering, previous/next links, and the
publication-deduplication setting. In study and simulation, green arrows at the
ends of a theme open the first subject of the previous or next available theme
without leaving the current mode. The picker stays within one theme.

**À refaire** is a private subject bookmark shared by Sujets and Simulation,
independent of completion. Mark it in the directory, on the subject page, or
in the simulation picker or bilan. Marked bookmarks are filled red and persist
across visits. In EO2, EO3 and all three EE subject directories, bookmarking and
marking complete save in place.
Counts and filtered rows update without closing an open theme or resetting your
sort. Copying the consigne on the subject page is unchanged.

### Tâche 2 · Exercice en interaction

Choose a topic under **Simulation → Expression orale → Tâche 2**. The session has
three stages: **Préparation → Échange → Bilan**. Notes on the scratch sheet
remain visible during the exchange. If the service is unavailable, the page
says so instead of opening a different exercise.

In the photo-workshop scenario, a French-speaking receptionist answers the
learner’s questions about two workshops. The interlocutor can be interrupted
and may misunderstand or invent facts. **Démarrer** opens the consent dialog.
Learners enter the authorization PIN once for the attempt; the signed-in admin
only confirms. Gemini reads the selected French prompt
with the microphone off and both clocks stopped. When playback finishes,
the **2:00** preparation countdown starts automatically. Skip the remaining
preparation or let it expire to open the exchange. Its **3:30** countdown
starts only when the microphone and the Gemini session are ready. At that
point a connection indicator appears and the interlocutor is asked to say
« Bonjour ! », then leave the first question to the learner. If reading
fails or is interrupted, preparation does not start.
Ending the exercise or leaving the tab closes
the call. The browser builds a speaker-labelled transcript from the live captions;
Gemini is told to expect French, so an accent is less likely to be captioned as another language.
The bilan groups the practice estimate, transcript, and Proposition into separate collapsible cards.
In the transcript, learners can reread their numbered turns with suggested changes shown inline:
the original wording struck through and its replacement highlighted, with the
reason just below the turn. They can reveal the
partner’s replies for context. The transcript is read-only; suggestions do not
replace the words used for scoring. An inline correction is shown only when its
word or phrase can be located unambiguously in that learner turn.
Strengths are illustrated with real questions or follow-ups from the exchange.
Unmarked text is not a blanket endorsement, and a spelling difference is not a pronunciation error. An interrupted
call can show the portion received; no learner speech means no assessment.
At the end of EO2 or EO3, Heureux requests a bilan from the provider named in
the launch consent: MAI via GitHub Copilot when linked, otherwise Workers if
configured or Groq if available. The sparkle button offers Astra, MAI and Opus
when linked, or the configured grading providers otherwise. A new model requires
separate consent, and opening a saved report does not resend the transcript.
Copilot receives the original consigne and transcript, never audio or notes;
Gemini Live still handles the voice session. For Groq, the same text goes
to [`openai/gpt-oss-120b`](https://console.groq.com/docs/model/openai/gpt-oss-120b) on Groq,
which [may log them for up to 30 days](https://console.groq.com/docs/your-data) unless
Zero Data Retention is turned on in its data controls.
Heureux gives Groq three minutes to finish, counted across the whole reply, and logs the
token counts when a bilan is slow or unfinished. If Groq is briefly unavailable or the
connection drops, it resends the transcript once within that time. A failure message names
Groq’s error code, such as `HTTP 400 json_validate_failed`. The server logs the
HTTP status and recognized codes but not upstream error messages. A quota error
also says when to try again whenever Groq does.
The strict response schema avoids length and range bounds, so
Heureux applies those limits after the reply instead. A strict schema rejection
can also use the one retry in JSON mode. The server queues oral grading in the
database and immediately returns a status for the browser to check instead of
holding a web request open. Reopening a session checks its pending job without
resending the transcript. Queued work survives a restart and resumes when the
service is awake. A worker that shuts down cleanly hands its running job back
straight away instead of holding it until the claim expires, and the browser keeps
checking through gateway errors and stalled reads until its five-minute deadline.
An expired non-Copilot job can be sent once more; a late result
from the first worker cannot overwrite the recovered result. A Copilot job
cannot switch GitHub accounts after queueing or run again after an expired
claim without a new request.
The debrief shows four practice marks **out of 5**: task completion, coherence
and flow of ideas, lexical precision, and grammatical accuracy. Each mark uses
Tâche 2 descriptors with indicative CEFR anchors (1 ≈ A2 up to 5 ≈ C2), and its
note says what the exchange showed and what would earn the next mark. Heureux adds them
for one **total out of 20** and maps it to **NCLC** and **CEFR**. This is a
practice rubric, not official TCF weighting. **Au prochain essai** gives one
action to practise, with an example specific to the task. In both studios, Heureux
labels short, unchanged passages of learner speech before grading. The grader selects
an ID for each mark and strength; Heureux displays the original passage linked to
its turn. Partner speech is context only and has no selectable IDs. This verifies
who said the words, not whether the grader interpreted them correctly. Feedback
should distinguish a poor word choice from a simple but precise one, and an
audible grammatical problem from a dictation spelling. A mark without a valid
passage is shown as **Non évalué**, not zero. EO2’s marks must also cover learner turns on either side of
a partner reply; EO3 can be assessed from one developed turn. Older reports
keep their original marks without retrofitting evidence. Up to twelve inline corrections identify the words to
change and why. The bilan also includes a **Proposition**: the learner’s
own turns, rewritten in order as a polished model they can copy and rehearse.
The reviewer receives both speakers’ captured turns in order, even when partner
replies are hidden in the UI. Each proposed line must point to the corresponding
learner turn. The grader is asked to keep questions as questions and personal answers
as answers, preserving who did what and what was known at that point in the
conversation. A proposal may be omitted if the turn references do not match or
if it changes a checkable detail such as a quantity. These checks do not prove
that a paraphrase preserves the learner’s meaning.
An unverifiable edit, strength or proposal is left out without discarding
a supported score. An incomplete rubric is not extrapolated to a total.
Pronunciation, pace and accent are not assessed from text.
To check the live grader after a rubric or model change, use the opt-in synthetic
calibration below with a configured `GROQ_API_KEY`. It makes four grading requests
(subject to provider quota), compares task-specific behavior rather than demanding
an exact mark, and does not read saved learner sessions. These are regression
signals, not validation against examiner ratings.

```bash
RUN_GROQ_CALIBRATION=1 python manage.py test study.tests.oral_bilan_calibration
```

Conversions follow the [TCF speaking scale](https://www.france-education-international.fr/document/grilleniveauxtcf)
and the [IRCC TCF Canada speaking table](https://www.canada.ca/en/immigration-refugees-citizenship/services/immigrate-canada/express-entry/documents/language-test.html#level).
This estimates one transcribed task, not pronunciation or the official
three-task speaking result. If the disclosed grader is unavailable, the transcript
remains available without a new score. Heureux never saves the audio. It saves the
transcript and original consigne when the exercise ends and adds the bilan once it
arrives, keeping the learner’s thirty most recent sessions per task. The setup
screen lists that subject’s retained sessions under **Séances enregistrées**.
Reopening one shows its stored bilan and corrections without calling the grader or
opening the microphone. If it has no bilan yet and its original consigne is saved,
the sparkle icon requests one after confirmation (with the PIN for learners).
On a partial rubric the same icon, **Réévaluer le bilan**, requests a fresh assessment
of that transcript without repeating the simulation. Only a complete new rubric
replaces the saved partial one; marks from separate assessments are never combined.
Account export includes these sessions, and a progress reset deletes them.

With the pilot enabled, open any **EO → Tâche 2 → Sujets** detail page and
select the **headphones icon** just before Copy in the **Consigne** heading. Preparation
uses that exact publication, and Gemini plays its interlocutor using its
reviewed role, facts and `tu`/`vous` register. Personal notes and edited
questions are not included. Bookmarks for the old workshop or a published
topic’s rehearsal redirect to the corresponding simulation.

To enable the pilot for a test account:

1. In [Google AI Studio](https://aistudio.google.com/api-keys), create a key
   for a **dedicated project with Cloud Billing disabled**. Check the
   [model’s free tier](https://aistudio.google.com/docs/pricing#gemini-3.8-live)
   and availability in that project. Do not link a billing account or enable
   a paid tier to work around a quota error.
2. Set `GEMINI_API_KEY` for the conversation and optional Gemini grading, and a [Groq key](https://console.groq.com/keys)
   as `GROQ_API_KEY` for Groq bilans, **only in the server’s secret settings**. The voice pilot uses the existing
   `ADMIN_PIN` for learners; it needs neither an account-ID list nor an ElevenLabs API key.
   Restart the server. An operator must verify billing, age, region and the
   [provider’s terms](https://aistudio.google.com/docs/terms); Heureux does
   not check these. This is a private adult pilot in Canada and the US, not
   an opt-in for the general learner population. Share the PIN only with eligible
   testers trusted to authorize ElevenLabs generation too. Unset `GEMINI_API_KEY`
   to stop new Gemini calls, or only `GROQ_API_KEY` to stop new Groq bilans, without affecting narration.
3. Sign in as an approved tester, choose an EO2 topic under **Simulation**,
   then select **Démarrer**. Heureux verifies the admin session or the learner's
   authorization PIN before reading the prompt. It never sends the PIN to
   Google. The reading and the exchange use separate,
   short-lived, single-use Google tokens. The exchange token is minted after
   microphone permission, so none of its lifetime is lost during preparation.
   The automatic review uses a separate, time-limited authorization bound to the
   same signed-in session and subject. For Copilot, it also binds the provider,
   GitHub link and exact saved attempt. During the exchange, microphone audio
   travels directly to Google, which may retain and review
   free-tier content. Use fictional details. No real recording is needed to
   run the automated tests.

**First listening check:** ask « Je n’ai que mon téléphone ; je peux quand même
venir samedi ? » (yes, for the park walk). Interrupt the reply with « Pardon,
je voulais dire mercredi soir. » The receptionist should change to the indoor
studio and explain the free camera loan **by reservation**, not promise a
booking. Listen for intelligible French, a clean interruption and a response
to the *correction*. An automated transport check cannot judge those.

### Tâche 3 · Expression d’un point de vue

Open **Expression → EO → Tâche 3 → Simulation** for a practice question, or
use the headphones on a subject page to practise that exact question. The same
opt-in voice pilot reads the question with the microphone off. Once the reading
finishes and the microphone is ready, speak for up to **4:30**, without preparation
or interviewer interruptions. The microphone stops at the deadline or when you
end the session. The debrief evaluates the position, supporting reasons,
coherence and language of the transcribed intervention, not pronunciation.
The debrief keeps the question visible while the last captions arrive. Its
**Proposition** is a connected French rewrite of what the learner actually
argued, not a list of turns or an independent model answer. Paragraph breaks
are preserved when copying; reopening a saved report does not regenerate it.
The transcript remains read-only; practice scores are not official TCF results.
Saved sessions can be reopened or deleted; each oral task keeps its own history.

On a phone, allow microphone access for the site and keep the studio tab open.
The EO2 and EO3 studios request a screen wake lock from confirmation
through the end of the session. If the browser cannot keep the screen awake,
keep it on manually. Locking the phone or switching tabs stops the microphone.
During a session the studio shows the browser’s input label (when available) and
whether it receives sound. If the phone suspends audio, tap **Réactiver le son**.
If there is no input, try the same phrase without Bluetooth to isolate the headset route.
The input label and signal indicator stay on the device.

## Compréhension écrite

Migration `0097_reset_reading_catalogue` permanently removes the old CE tests,
attempts, markers, CE notes and CE-only vocabulary with its review history.
It keeps CO tests and cards shared with other sources. Run migrations before
importing new notebooks. With no CE entries, the library shows **Aucun test
disponible** rather than empty batches.

CE and CO each have 40 standard tests. **Custom** tests start at 101 and
are hidden by default. **Admin → Nouveaux contenus** has five independent
publication switches for all accounts: **CO** and **CE** control their respective
custom tests, **EE** controls the 2026 EE2 and EE3 subjects together, and **EO2**
and **EO3** each control their own 2026 series. The 2026 subjects are also hidden by default.
Imports preserve each switch and learners’ progress.

CE Tests 1–40 and 101–104 contain 39 reading passages each. Tests 101–104 use
Séries 41–44 respectively. To add another test, create a
notebook like `ce/test_01.md` under `study/content/comprehension/`
and register its basename in `tests.json` with `mode: "ecrite"`, a stable slug
such as `ce-test-1`, its catalogue number, `expected_question_count` (normally
39) and `is_published`. Keep the source Série number in the notebook header.

- Write one Quick review row per question with the topic, French clues and a tip.
- Order sections from Q39 down to Q1. Use `<details lang="fr" markdown="1" data-layout="notice">`
  for the French disclosure. Choose `article`, `book`, `letter`, `message`,
  `notice`, `poster`, `ticket` or `menu` to suit the document. Put the original
  French text, with its line and paragraph breaks, before `**Question 39.** …`.
- Mark all phrases needed to justify the answer with paired `==` markers,
  including any negation, condition or comparison that changes the meaning.
  For example, `==Dès mardi==, la bibliothèque ouvrira à midi.` answers
  “When do the hours change?” Read the question with just the marked words.
  They should explain why the answer fits. Remove any span that adds no
  evidence: a restatement of the question, a topic label or examples that
  merely repeat an explicit answer. For a *pourquoi* question, keep the words
  that introduce the reason or purpose, such as *histoire de*, with the reason
  itself. Discuss clues that only rule out a distractor in its explanation.
  The reader shows the highlights in corrections and results, not during the test.
- If the source gives no support for the keyed claim, don't mark a related
  phrase as proof. Use `data-evidence="unsupported"` on the French `<details>`
  without `==` markers, explain the gap in the keyed rationale, and record the
  reviewed exception in `ComprehensionContentTests`. This does not change scoring.
- Follow with the English translation and numbered prompt, bilingual choices
  A–D, one answer and four explanations. Keep the answer and rationale specific
  to the test and question, even when the same document appears elsewhere.
  The keyed explanation stands on its own: explain the French clue in plain
  English and show why it leads to that choice. Italicize French quotes in all
  four explanations and bold the decisive English reasoning, for example:
  *“Faites connaissance avec des gens du monde entier”* directly invites
  participants to **meet people from other countries**.
- Finish each section with **Vocabulary & useful expressions** and **Reading
  strategies**. Mark gaps and explain ambiguous choices without filling in
  missing words. Keep private answer summaries and editorial notes out of the
  published notebook.

CE shares CO’s test tables, question navigation, history and corrections.
The French passage replaces the player, with the question just below the
reading panel. Select text in the passage to highlight it. Articles use the
bundled Inter font; prompts, choices and explanations keep the site’s serif
font. Other document types retain their own typography. Choose an answer or
use **Voir la réponse** (no credit) to see the English translation and notes.
Practice runs in ascending order and keeps each attempt’s original corrections.
As in CO, the tests table shows the latest completed practice. The table,
history and results show the percentage of weighted points earned, the point
total and, for a full 39-question practice, the estimated level. Targeted
retries use the original question weights without a level estimate.
Quick review is unscored. Batches hold five tests and appear as tests become
available. Separate 50-entry review decks in `ce/vocabulary/` are optional.

Earlier attempts saved images instead of text. `ce/legacy_cards.tsv` matches
the original question key (including pre-renumbering keys), image, French
prompt and correct letter to a reviewed transcription. Matching cards display
the text and its evidence without rewriting saved answers. Keep the original
images as a fallback. After verifying a correction against the original image,
update `transcription_sha256` with `registry.reading_card_digest` using the
French passage without `==` markers, prompt and correct answer text. Never
reuse a row for a different question.

**Simulation → Compréhension écrite** gives you 60 minutes for 39 questions.
The clock starts with **Démarrer** and keeps running if you leave or reload.
Your choice is saved as soon as you select it. Use **Suivante** or the
numbered buttons to skip questions and revise answers. **Terminer** ends
the test early. At zero the test ends automatically. Corrections, translations
and evidence appear in the results, including for unanswered questions.
The **Score indicatif** uses the same question weights as CO (699 points for
39 questions), not an official TCF score. The simulation percentage is the share of
questions answered correctly. Simulation history is separate from practice.

## Compréhension orale

`study/content/comprehension/co/` contains the notebooks for Test 1 (Série 40),
Test 2 (Série 39), Tests 3–7, Test 8 (Série 31), Test 9 (Série 33),
Test 10 (Série 32), Test 11 (Série 30), Test 12 (Série 29), Test 13 (Série 28),
Test 14 (Série 27), Test 15 (Série 26), Test 16 (Série 25), Test 17 (Série 24),
Test 18 (Série 23), Test 19 (Série 22), Test 20 (Série 21), Test 21 (Série 20),
Test 22 (Série 19), Test 23 (Série 18), Test 24 (Série 17), Test 25 (Série 16),
Test 26 (Série 15), Test 27 (Série 14), Test 28 (Série 13), Test 29 (Série 12),
Test 30 (Série 11), Test 31 (Série 10), Test 32 (Série 9), Test 33 (Série 8),
Test 34 (Série 7), Test 35 (Série 5), Test 36 (Série 4), Test 37 (Série 3),
Test 38 (Série 2), Test 39 (Série 1), Test 40 (Série 6) and Tests 101–103
(Séries 41–43 respectively).
MP3 filenames use the test and question numbers, e.g. `test-101-q1.mp3`.
All notebooks run from Q39 to Q1 for review.
Heureux presents questions, results and bookmarks from Q1 to Q39.
Keep the original numbers, quick-review rows, numbered prompts, four
bilingual options, answer keys and choice explanations together when adding
questions. Update the published count and range in `comprehension/tests.json`.
In **Entraînement**, the numbered navigator sits above the quiz. The single
gold play button plays the full French sequence: dialogue, question and any
spoken options. Saved recordings play immediately. If there is no recording,
Play offers ElevenLabs preparation or the device voice. When preparation is
unavailable, Play uses the device voice. Both support speed, pause, restart
and stop. Speaker labels are displayed but not read aloud. Keep
editorial notes and fragments after the question out of both transcripts.

For spoken options (Tests 1, 3, 11, 16, 22, 23, 27, 28, 31, 36 and 38 Q1–Q9; Test 2 Q1–Q6 and Q8; Tests 4, 6, 8, 15, 17, 19, 24, 39 and 102 Q1–Q8;
Tests 5, 20 and 30 Q1–Q6; Tests 7, 13, 14, 21, 26, 34, 37 and 101 Q1–Q7; Tests 9, 10, 12, 18, 25, 29, 32, 33 and 40 Q1–Q10;
Tests 35 and 103 Q1–Q11), the gold button reads A–D in order.
The importer checks both languages against the choices table,
then uses that table alone for playback and correction. Only the letters
appear on the buttons until correction. The 105 picture questions share
74 full-colour practice illustrations in `study/static/study/images/`.
These cover Q1 in Tests 1, 7, 14, 21 and 25, Q1–Q3 in Tests 2, 6,
8, 28 and 38, Q1, Q2 and Q5 in Test 3, Q1–Q2 in Tests 9, 12, 16, 17, 22, 23, 26, 29, 30, 34, 36, 37, 39, 40, 101, 102 and 103, Q1–Q4 in Tests 10, 18, 24, 27 and 31,
Q1–Q5 in Tests 15 and 33 and Q1–Q8 in Test 35. Test 15 Q3 reuses the winter scene from Test 3 Q2.
Test 11 Q1 and Test 13 Q2 reuse the market scene from Test 6 Q2.
Test 13 Q1 reuses the gym reception desk from Test 2 Q1.
Test 19 Q1 reuses the post office scene from Test 16 Q1.
Test 20 Q1 reuses the birthday present from Test 1 Q1. Q2–Q4 are spoken
exchanges despite the picture instruction on the source cards.
Test 23 Q1 reuses the guitarist from Test 15 Q1, but D now specifies a piano.
Test 26 Q2 reuses the school scene from Test 8 Q2.
Test 27 Q1 reuses the guitarist from Test 15 Q1 and Q4 the street map from Test 9 Q2.
Test 28 Q3 reuses the fitting room from Test 6 Q3.
Test 30 Q1 reuses the post office from Test 18 Q1 with a spoken introduction.
Test 31 Q2 reuses the restaurant from Test 23 Q2.
Test 33 Q3 reuses the map from Test 9 Q2 and Q4–Q5 reuse Test 15 Q4–Q5.
Test 34 Q1 reuses the gallery from Test 6 Q1.
Test 35 adds the cinema queue in Q4. Q1–Q3 reuse Test 1 Q1, Test 31 Q1
and Test 27 Q2; Q5–Q8 reuse Test 3 Q5, Test 29 Q2, Test 12 Q2 and Test 24 Q4.
Test 36 reuses the gallery from Test 6 Q1 and the pool from Test 18 Q4.
Test 37 has new drawings of an airport counter and a fitting room. Unlike
Test 24 Q1, the airport question has no spoken prompt and longer choices C and D.
Test 38 opens with a new post office drawing. Q2 and Q3 reuse the winter
scene from Test 3 Q2 and the restaurant from Test 12 Q2.
Test 39 reuses Test 3 Q1’s office and adds a luggage counter in Q2.
Test 40 Q1 shows a wider view of the bus from Test 27 Q2. Q2 reuses
the restaurant from Test 12 Q2.
Test 101 opens with two people sharing an umbrella and two diners looking
at menus. Q3 and Q8 include the narrator’s instructions. Q8 has written
choices despite the four-proposition label below the transcript.
Test 102 opens at a bakery. Q2 reuses the restaurant picture from Test 101
with different spoken options. The narrator gives instructions in Q3
and Q9; written choices start at Q9.
Test 103 Q1 shows Pierre introducing the chef, not washing dishes as in Test 7.
Q2 shows the same examination as Test 29 Q2. Both start with *Regardez l’image*.
For Test 4 Q1 and Test 5 Q1–Q4, the scenes are based on the spoken choices
and answer key because the source did not include the pictures.
Test 2 Q2–Q3, Test 3 Q1–Q2, Test 15 Q3–Q5, Test 17 Q1–Q2, Test 18 Q1 and Q3,
Test 19 Q1, Test 23 Q2, Test 26 Q1, Test 27 Q4, Test 31 Q1–Q4, Test 33 Q1–Q5,
Tests 34–37 Q1–Q2, Test 38 Q1–Q3 and Tests 39 and 40 Q1–Q2 have no spoken prompt, so only A–D play.
Test 22 Q1 plays the instructions followed directly by A–D. Q3 and Q10
also keep the narrator’s instructions separate from the conversation.
Test 9 Q34 uses choices written for the car-sound passage because the
source repeats Test 1 Q35’s urban-planning options.
When a passage recurs, compare the prompt and all four choices, not just
the question number or answer letter. If the new set resolves a mismatch,
update the earlier notebook’s bilingual choices, explanations and key together.
Keep valid variants: the same snow damage is C in Test 9 Q35 and A in Test 11 Q32.
Test 10 Q33, Q36 and Q37 use reconstructed practice readings because the
on-screen French is garbled and the video has no audio track. The notebook
documents the repairs; all three retain the displayed choices and keys.
Tests 12–17 use the on-screen French transcripts and displayed keys. The
notebooks flag wording reconstructed where the text is unclear and there is
no audio track to check. Test 12 Q37 C uses *équité* (fairness) rather than *équipe*
(team) because the speaker describes reducing discrimination in interviews.
Test 14 follows card order for the misnumbered shoe rental (Q37) and cultural
venues (Q39) questions. Test 15 Q1 explains why both compliments fit the picture.
Test 16 Q2 distinguishes the pointing gesture from the swimmer’s unverified
identity. Q33 explains why the keyed choice says tax revenue while the report
discusses royalties.
Test 17 Q3 uses the shopper’s request as the spoken prompt. The original
replies B–D become A–C, so A is correct. The new D gives a price instead
of a size. Q19 and Q30 explain
where the keyed answers go beyond the transcript. Test 17 Q26 and Test 9 Q25
clarify *ça se fait en quelques jours* in Test 7 Q26.
Test 18 Q2 has the same choices as Test 15 Q2 but a different picture.
Q37 uses *site naturel rare* from Test 13 Q37, consistent with *assez unique*.
Q38 pairs the interview about strain at work with its matching choices from
Test 11 Q38 (B). The source card marks A in an unrelated set of choices.
Test 19 Q9 uses the same choices as Test 4 Q9 but asks about a missing passport
copy in a phone message. Test 19 Q18 clarifies *une rencontre des ministres*
in Test 18 Q18. The bulletins keep their different locations: India and Asia.
Test 19 Q15 clarifies the traffic noise in Test 20 Q16. Martin invites
Laurence in Test 20 Q18, but Laurent in Test 15 Q18 and Test 19 Q19.
The flea market report is Test 20 Q30 despite “Question 31” in the transcript.
Test 21 keeps Mathieu’s advice at Q12 despite the transcript’s “Question 13”.
Q13 is the Seychelles trip. Test 13 Q15 clarifies *remercier* in Test 21 Q16 B.
Test 21 Q23 clarifies *étaient à essayer* in Test 6 Q24. Test 21 Q35 restores
*il y a dix ans* in Test 12 Q34, and Q37 confirms *équité* in Test 12 Q37 C.
Test 22 Q26 follows Test 19 Q27 for *de la gêne*. Test 22 Q28 confirms
*club de sport* in Test 19 Q30.
Test 23 Q7 uses *pull* from Test 14 Q7. Q31 asks about families in the
future, as in the passage and explanation, not the card’s *famille de réfugiés*.
Test 24 Q13 B reads *La durée du voyage*. Q17 is the invitation to sing
despite “Question 16” in the transcript. Q18 follows Test 14: Malo receives
the invitation. Test 23 Q32 clarifies *l’enseignement de la presse à l’école*.
Test 25 Q18 casts the woman as the adviser offering the walks, not the
visitor booking one. Q5 and Q21 clarify the actors and the delivery delay
in Test 14. Tests 24 and 25 Q24 confirm *je suis ce que je porte* in Test 5 Q23.
Test 26 Q22 keeps the printed letter B but replaces the unsupported claim
about adoption with the father’s explanation: his children picked up local
accents where they first went to school. The notebook preserves the source B.
Test 33 Q20 confirms the missing *plus* in Test 27 Q20: *Il fait plus beau qu’hier*.
Test 27 and Test 1 Q32 clarify each other: both partners have access to
pooled income, and women earning money makes separate budgets possible.
Test 28 Q15 follows the card number, not the repeated “Question 14”.
Q22 clarifies the rink and homework examples in Test 23 Q22, and Q28
identifies the school in Test 14 Q28 as De Rochebelle.
Test 29 Q39 restores the negative in Test 27 Q39: distractions leave
no time to simply be present. Q13 asks where Sophie **finds** the file,
not where it was before someone threw it away.
Test 30 Q2 follows the picture (a phone, not a video game). Q32 restores
the Toronto restaurant example from Test 5 Q33, supported by Test 21 Q32.
*Aux dépens des valeurs sûres* means old favourites lose out when menus
keep changing. Q36 asks who loses out, not who sets sales targets:
buyers may throw away food they could still use.
Test 31 Q25 clarifies the exchange in Test 8 Q25: the applicant says
*votre formation* and the adviser says *notre formation*. The centres
are labelled CDV and CDB respectively. Q32 reads the duplicated prompt once.
Test 32 has no pictures. Q26 confirms *Loïc Le Meur* and *Seesmic* in
Test 30 Q26. Q28 restores *à l’heure normale* in Test 17 Q28: the bees
arrive at the usual time even without the smell of jam.
Test 34 Q23 and Q25 clarify *impasse Florimont* and *les Vaillancourt*
in Test 1. Q35 and Q37 help identify the guests in Test 23 Q34 and Q37.
Test 34 Q24 C is incomplete on screen; the notebook flags the proposed wording.
Test 35 Q16 helps restore *n’aient pas de jeu libre* in Test 1 Q16.
Q37 keeps the sociologist’s own question in his turn and restores the
exam prompt from Tests 15 and 21 Q39. Q39 clarifies *l’expression de
Victor Hugo* in Test 22 Q38.
Test 36 Q15 reads *les toiles* for *les étoiles* in the Matisse passage.
Q36 uses *Biographie de la faim* for the printed *fin* and flags the
reconstructed opening. Q38 helps locate Test 6 Q39’s pasta factory in
Sabrevois, Montérégie.
Test 19 Q5 confirms the bus fare in Test 37 Q4: *un euro vingt*.
Test 37 Q37 clarifies the opening of Test 27 Q37: the speakers discuss
toy safety after Christmas, distinguishing safety rules from prior approval.
Test 38 Q16 restores *De choisir une tenue multicolore* in Test 5 Q15,
where the source repeated B as C. Q31 gives a percentage of the bill,
which none of the choices mentions; the notes explain why C is closest.
Test 39 Q19 has 50 applicants, not 150 as in Test 30 Q20. Q38 confirms
*projets miniers* (mining projects) in Test 28 Q38’s report on the Plan Nord.
Test 40 Q23 confirms *plus bas* in Test 34 Q24. Q26 restores *logé,
nourri, blanchi* in Test 8 Q27 and Q39 restores the two clicks in
Test 10 Q38. In Test 40 Q25, the key gives C, but *économiser les engrais
chimiques* means using less chemical fertilizer, not necessarily none.
Test 101 Q17 restores *par un ami de mon père* in Test 2 Q17. Q25 and Q30
clarify *je déteste les conflits* and *on souhaite leur donner* in Test 14.
Q39 swaps A and B compared with Tests 11, 16 and 23; C is still correct.
Test 102 Q18 keeps the keyed B but corrects the direction of the visit:
Julie says *Viens chez moi*. The notebook preserves the printed B and its
translation. Q29 and Q30 restore *ont foré* and *mon film* in Test 2.
The actor describes a motorcycle accident in Test 2 and a car accident
in Test 102. France Inter’s programme listings clarify the names in
Q23 and Q29 of both tests.
Test 103 Q3 uses the same spoken prompt and replies as Test 17 Q3.
Q38 restores the question about *longévité* in
Tests 7 and 27. Q39 confirms *Eyrolles* and *je ne serais pas rentrée*
in Tests 7, 18 and 37.
Keep personal answer annotations out of the shared notebooks.

Each `test_NN.voices.json` beside a CO notebook assigns French voice roles
by question and exact speaker label, not paragraph position. `E` is the exam
narrator; `F` and `M` are female and male roles, with `F2` and `M2` for
distinct additional speakers. These are casting choices, not identifications
from the original audio. Reuse the same role for a returning speaker.
The importer adds `voice_role` to each ordered turn, `prompt_voice_role`
when there is a prompt, and one `spoken_choices_voice_role` for all four
spoken alternatives. In Test 4 Q6 the receptionist speaks first and voices
the alternatives; the applicant speaks the numbered prompt. Run `import_content`
after changing the notebooks or cast. Existing attempts keep their original
questions. Playback prefers the current recording, then a saved take with
the same words, then the most recent recording of that question with compatible
spoken choices. Only when none is available does Heureux offer the device voice.
If the words differ, the player flags the other version and estimates the
highlighting from the displayed transcript instead of using mismatched timestamps.

**Preparing a question.** In free listening, practice or results, press
**Play**, check the character count and credit notice, then confirm to prepare
and play the recording. Learners also enter the generation PIN. **Voix de l’appareil** plays without
a PIN or a paid request. One Text to Dialogue request (`eleven_v3`,
French, at most 2,000 input characters) produces a single MP3 shared by
signed-in learners. `LISTENING_VOICES` in `study/audio/heureux_voices.py`
maps the roles to Guillaume, Emilie, Martin, Sophie and Léo from the Heureux
collection. The ElevenLabs account needs access to those voices and model;
the single-voice picker and `ELEVENLABS_MODEL_ID` do not override the cast.
Preparation requires `FRENCH_AUDIO_ENABLED`, `FRENCH_AUDIO_GENERATION_ENABLED`,
`ELEVENLABS_API_KEY` and a positive `FRENCH_AUDIO_CHARACTER_BUDGET`. Learners
also need `ADMIN_PIN`.
Turning off generation or removing the key or PIN does not disable saved audio.
At playback, Heureux fades out the last 15 ms of speech and adds one second
of silence. This also works for previously saved CO recordings without changing
the originals or using more credits.

When preparation is available, **Télécharger les audios du test** appears
only if a recording is missing or its spoken text or voices have changed.
The check covers all published questions, even during a shorter practice
attempt. The confirmation dialog counts missing recordings and updates
separately and shows their maximum total characters.
Confirm once for that list (learners enter the PIN). Each download prepares
one question at a time, checking authorization, cache and character budget
before each new recording. Different tests can run in parallel. Stopping,
leaving the page or encountering an error stops further requests. A request
already sent can still be billed.
Check uncertain charges before restarting; the next click checks the cache
again. This button saves recordings on Heureux. To keep a local copy, include
available audio when downloading the test under **Hors ligne**.
Once every recording is up to date, a headphones icon with a check mark
replaces the button. **Audios prêts** is a status, not a playback control.
Open a question to listen. When preparation is unavailable or a simulation
of that test is in progress, the header shows neither the button nor the icon.

The arrows and picker at the top and bottom of each test page switch between
published tests in the same comprehension mode without starting an attempt.
The listening library uses the shared five-test batches. **Quick review** shows
the notebook’s English topics, French cues and listening tips. Each row opens
the question without scoring or changing the current practice attempt.
The arrows and test picker above and below the table switch between available
Quick reviews in catalogue order, skipping tests currently in simulation.
**À refaire** adds a question to the same list from the test, practice or
correction page. Marking a test includes all its questions; you can then remove
individual questions. Removing the test keeps questions you bookmarked yourself.
**Terminé** also applies to the whole test unless adjusted for a question.
Neither action affects scores. **Remettre à commencer** ends the current practice
attempt and clears practice progress and completion, keeping results and bookmarks.

In both CE and CO, **Mes erreurs** lists each question once under its test,
with the number of incorrect choices across saved practices and completed
simulations. Skips and revealed answers do not count. Answering correctly
later or removing a bookmark does not erase an earlier mistake.

Listening practice and review default to **1.25×**. Learners can adjust the
speed from the player’s speed menu. In practice and free listening,
**Voir la transcription** expands **Transcription et traduction** without
revealing or submitting an answer. Play opens the transcript automatically
only after correction. By default, playback highlights the current French
sentence, including spoken choices. Select **Mot par mot** in the Reader settings to follow
individual words instead. New recordings use word timestamps from the same
ElevenLabs dialogue request. Older recordings without timestamps use estimated
timing; they are not regenerated. Device voices without word boundaries
always highlight the current sentence.

On CE and CO test pages, **Continuer** resumes the most recently updated
unfinished practice. After a reset or when none remains, **Nouvelle pratique**
starts an untimed attempt with immediate correction.
From **Historique**, resume any unfinished practice, open a completed attempt’s corrections,
or delete one session without changing bookmarks or manual completion.

In CO practice and simulation, available audio starts as soon as an unanswered
question is visible. If the browser blocks playback, tap Play. Autoplay never
prepares a recording or opens a credit confirmation.

**Simulation** opens the selected test in **Simulation → Compréhension orale**,
with a separate history. Only **Démarrer** starts the clock. The
[TCF Canada listening limit](https://www.france-education-international.fr/test/tcf-canada?langue=fr)
is 35 minutes for 39 questions. The clock continues across tabs and reloads.
At zero the simulation ends and only submitted answers count.
Each question allows one full playback at normal speed, even after a refresh.
The server delivers the saved MP3 or device speech only after claiming that
play. Simulation never prepares audio or exposes a reusable recording link.
The 10-second answer timer starts after playback, including the final pause.
This is a simulation rule, not a published TCF Canada time limit.
At zero, the simulation saves your
selection or marks the question **Sans réponse**, then moves on. You can
advance early with **Suivante**, but you can’t go back. **Terminer** opens
the corrections and counts unanswered questions as zero. Practice and Quick
review for that test become available again with practice progress unchanged.

**Pratique** and **Simulation** use the same weights for each original question number.
Tests 1–7 use estimates based on the same scale shown in the recordings:
Q1–4 earn 3 each, Q5–10 earn 9, Q11–19 earn 15, Q20–29 earn 21, Q30–35 earn
26 and Q36–39 earn 33. Only correct answers earn points. The **Score indicatif**
uses the questions saved with the attempt (699 points for all 39). It is not an
official TCF score. **Pratique** shows the percentage of available points earned,
rounded to the nearest whole percent, separately from the correct-answer count.
Older practices missing answer records keep their original percentage without
a point total or estimated level.
**Simulation** keeps its percentage of correct answers.

The CO table shows the latest completed practice, not the best score.
For a full 39-question practice, the table, history and results also show an
estimated level (≈) using the [TCF listening bands](https://www.france-education-international.fr/document/grilleniveauxtcf).
The table colors all three values by weighted score: red below B1 (0–299),
blue for B1 and lower B2 (300–449), and green from upper B2 (450–699).
The 450 midpoint is a display choice, not a separate TCF level.
Scores below 101 are shown as **A1 non atteint**. Shorter practices, including
targeted retries, show the points available without a level or color.

Apply migrations before running `import_content` to populate review topics.
The one-time `0093_clean_listening_catalogue` migration permanently removes
any remaining listening tests outside `co-test-1`, `co-test-2` and `co-test-3`,
including their attempts, answers and markers. It leaves written tests and
progress on those three listening tests alone. The subsequent import adds Tests 4–7.
Each attempt stores its questions in exam order once, so the correction uses
the same material even if a notebook has since changed.
In scored practice, choosing an option or using **Voir la réponse** locks
the correction. Revealing the answer without choosing earns no point and includes the
question in targeted review. Écoute libre does not start a scored attempt.

## French narration across the app

EE model answers, EO1 presentations, EO2 questions, vocabulary, learning examples,
notes, selected text and comprehension readers share one playback transport.
EO3 retains its native player and the same prepared recording on detail/practice
pages. Playback defaults to **0.85x**, adjustable from **0.75x to 2x**, with pitch
preserved. Pause, resume, restart and seeking do not generate audio or spend credits.
Reading starts only after a click and stops on card changes, hidden content,
navigation or another reader. French sources exclude English aids and UI labels.
The voice is AI-generated, not a human recording or pronunciation assessment.
Unavailable EO3 recordings show only a faint play icon, without an empty
narration card. Prepared recordings use a play/pause icon alongside completion.
New EO3, EE2 and EE3 recordings include word timestamps for read-along highlighting in browsers
with the CSS Custom Highlight API. Highlighting follows playback and seeking
without altering the response text or annotations. Existing recordings are reused
unchanged; those without timestamps still play normally. On narrow screens the
player shows elapsed time only; total time remains visible above 600px.

Set the server environment (Render: **Environment**, not Build Command):

```text
ELEVENLABS_API_KEY=<server secret>
ADMIN_PIN=<shared authorization code, not an account sign-in PIN>
ELEVENLABS_VOICE_ID=kENkNtk0xyzG09WW40xE
ELEVENLABS_MODEL_ID=eleven_multilingual_v2
EO3_AUDIO_ENABLED=True
EO3_AUDIO_SAMPLE_ENABLED=True
FRENCH_AUDIO_ENABLED=True
FRENCH_AUDIO_GENERATION_ENABLED=False
FRENCH_AUDIO_CHARACTER_BUDGET=0
DEEPL_API_KEY=<server secret>
DEEPL_TARGET_LANG=EN-GB
EE1_SIMULATION_MINUTES=12
EE2_SIMULATION_MINUTES=18
EE3_SIMULATION_MINUTES=30
```

The configured voice is the default for new recordings. The EE2, EE3 and EO3 picker
uses the bundled Heureux collection in `study/audio/heureux_voices.py`; update
that list to reflect changes to the shared collection. Voices without stable
public previews remain selectable. To use a different collection, set
`ELEVENLABS_VOICE_COLLECTION_ID` to its ID in the account used by the API key.
That override lists voices with public previews. Previewing or shuffling voices
doesn't change saved recordings. Never put the API key in Git, chat, HTML or
browser code. Already prepared audio plays without a provider key. The narration UI and
sample switch default on; an explicit `False` disables them. No additional flag
activation is required when the server already has the voice and key configured.
`EE1_SIMULATION_MINUTES`, `EE2_SIMULATION_MINUTES` and `EE3_SIMULATION_MINUTES`
control new attempts. The defaults are 12, 18 and 30 minutes respectively.
Changing an active timer keeps the current draft; changing a server default
does not alter existing attempts.

**First audition: no shell or deployment command required.** Open **EO Tâche 3 →
Culture → Sujet 1** and click the faint play icon beside the progress badge.
Confirm the displayed voice and character count.
Only that canonical public answer can be generated before audition. The MP3
appears in the existing native player; click the play icon again to listen.
There is **one globally shared potentially billable sample attempt**, not one
per account, text edit or voice change. A failure or interrupted request does
not refund this authorization: inspect provider usage before allowing another attempt.
Other sample icons remain unavailable. No account-role change is required.

**Free-plan voice rejection:** only an exact structured ElevenLabs
`detail.code=free_users_not_allowed` (or legacy `detail.status` when `code` is
absent), on HTTP 401/403 with a complete error body of at most 4 KB, is classified
as a definitive pre-synthesis rejection. No raw provider message/key is saved
or displayed. That sample request becomes `plan_denied`, atomically releasing
the unbilled sample slot. Its conservative character reservation remains.
An administrator can configure a different, explicitly selected default voice
accessible to the account; reload the subject and confirm preparation again.
The app never switches voices, upgrades a plan or retries automatically.
Each denied voice is blocked across users/text/model changes, with at most
three such rejected voices globally. Upgrading access to the same previously
denied voice still needs explicit administrator review; it is not retried
merely because the browser reloads.

All other errors, malformed/truncated/oversized error bodies, HTTP 5xx, connection
failures and timeouts remain potentially billable and locked. A **legacy
`failed` row has no saved provider-code proof**: neither the account email nor
changing the configured voice can reclassify it. For recovery, a trusted
administrator must identify that exact request/fingerprint, obtain provider
confirmation that no synthesis/billing occurred, and explicitly authorize a
reviewed database recovery. Do not erase the row or clear the global claim from
a generic 401/403 message. No public recovery/reset endpoint is provided.

Do **not** append generation commands to Render's Build Command or startup.
If the earlier workaround was configured, restore the ordinary Build Command:

```bash
pip install -r requirements.txt && python manage.py collectstatic --noinput && python manage.py deploy_database
```

The ordinary Gunicorn invocation automatically loads `gunicorn.conf.py`: worker
and graceful-shutdown timeouts are 210 seconds, above both the 180-second Groq
scoring timeout and the 90-second audio preparation timeout. Render needs no
start-command edit. One audio preparation occupies one request thread.
Vercel serves cached playback
but rejects interactive paid preparation because its function runtime is not
configured for these bounded long requests.

Generation uses the official pinned ElevenLabs Python SDK with an explicitly
configured HTTPX client, not its permissive defaults: SDK and transport retries
are zero, redirects and environment proxies are disabled, and requests are
restricted to the fixed ElevenLabs HTTPS text-to-speech and text-to-dialogue
endpoints. The timeout is 90 seconds; input is limited to 10,000 characters
(2,000 for CO dialogue) and streamed MP3 output to 8 MB.
EO3 generation uses the fixed `/with-timestamps` endpoint, returning base64
MP3 audio and character alignment as JSON (up to 16 MB declared response size);
decoded audio retains the 8 MB limit.
A response hook bounds/sanitizes errors before the SDK can buffer them.
Compressed, incomplete, non-MP3 or oversized responses fail without automatic
retry. Installing the declared requirements is sufficient; no CLI OAuth or
local onboarding credential is used by the deployed server.

**Other recordings remain gated until the sample is approved.** After separate
approval, an operator can enable `FRENCH_AUDIO_GENERATION_ENABLED=True` and set a
finite positive `FRENCH_AUDIO_CHARACTER_BUDGET`. This is a **lifetime input
character ceiling**, including the sample and failed/uncertain attempts, not a
currency estimate or daily reset. Model pricing/multipliers still apply at
ElevenLabs. Web requests cannot raise or reset it. New recordings require
explicit cost confirmation, individually or as a fixed CO test selection.
Pressing Play alone never spends credits.

For each preparation, the signed-in admin clicks
**Télécharger l’audio** in the confirmation dialog without entering a PIN.
Learners enter the separate `ADMIN_PIN` in a masked dialog. The PIN stays
in memory only for the confirmed operation, never for later actions. Leaving
it empty blocks learner generation, not cached playback. Incorrect attempts
use the database-backed IP/account throttles. The PIN is never included in a
URL, saved in an audio record, rendered in HTML or sent to ElevenLabs.
Operator generation commands also request it through a masked interactive terminal;
`--dry-run` and already-cached recordings need no PIN. Do not put the PIN in command
arguments or reuse an account login PIN.

**EE2 keeps the model player alongside the learner’s own player.** Each reads the
consigne first, then its response, and offers an MP3 download once recorded.
An equivalent publication shares the canonical recording only if its consigne
matches. Older response-only recordings are not used for full readings. The
confirmation dialog requires approval before sending a personal response to ElevenLabs.

**EE3 reads the consigne, then the response** (title, synthesis and opinion).
The two source documents stay on screen but are not read. Each publication uses
its own wording, and recording a personal response requires the same approval as EE2.

The EO3, EE2 and EE3 progress rows also offer **cached-only continuous reading** (`≫`).
It starts at the current sujet, stays within the current theme and follows the
same publication order/deduplication as the sujet navigation. Missing, empty
or unavailable recordings are skipped. Saved sujet recordings remain playable
after voice changes and response edits. Earlier-text versions are labelled;
private takes remain accessible only to their owner. When a personal answer has
no recording, continuous reading can play the recorded model.
One reusable audio element advances without reloading the page, with a now-playing
source link, pause, next and stop controls. Playback speed is adjustable from
0.5× to 2× (default 0.85×), retaining the chosen speed across tracks. The optional
repeat-two toggle plays each recording twice before advancing; it is not an
infinite loop. Changing speed does not restart the audio, and next skips straight
to the next available recording. These settings last until the page is reloaded.
It requests only cached media and a small read-only playlist; it never prepares
audio, calls ElevenLabs or asks for a
generation PIN. Playback does not mark subjects complete.

**Other read buttons use browser/system speech.** EO1, EO2, writing, vocabulary,
notes, selected text and written comprehension use `SpeechSynthesis`, with French
voice selection, pause/resume, restart and speed controls. They do not look up or
prepare ElevenLabs recordings, even when saved audio or provider credentials exist.
Only the dedicated CO, EO3, EE2 and EE3 audio players use ElevenLabs recordings. Starting another
reader, changing a flashcard or leaving the page stops the previous reading.

The retained server-side audio service accepts only user-bound, signed, server-rendered French source
snapshots, valid for one hour, or a verified substring for selected text.
Reload after editing/expiry. It rejects arbitrary unsigned text, forged or
cross-account grants, over 32 sources, and over 10,000 combined characters.
This signed-source queue is limited to 3 pending and 10 new requests per
account per 24 hours, with 100 pending/working requests globally.

CO, EO3, EE2 and EE3 have no daily recording cap. Different recordings can be
prepared in parallel, subject to ElevenLabs’ limits. Heureux reserves
characters in a short database transaction before each paid call. A second
request for the same recording is blocked while its 45-second lease is active.
Workers renew the lease every 15 seconds. After a crash, a new request can
reclaim the recording once the lease expires.
Failures never refund the reservation. If the browser loses the response,
refresh to check for saved audio before requesting it again. Failed or ambiguous
attempts are never automatically retried. Only the narrowly classified
sample rejection above releases its slot. Pending requests expire
after 24 hours but still occupy the queue until removed by a trusted operator.
Inspect provider usage and interrupted `working` rows before any manual
recovery; never reset `sample_claimed` or `reserved_characters` merely to hide
an error.

**Private text stays on device by default.** Personal answers (including EO1
presentations), notes and unrecognized selections use an explicitly local French
device voice, never a remote OS voice by default. If no local French voice is
available, the reader says so instead of uploading. It briefly waits for a
not-yet-loaded device voice list and allows retry after a French local voice is
enabled. General read controls have no paid-voice preparation or upload option.
Unrecognized/dynamically edited selections also remain device-only. Existing
private recordings remain owner-isolated and cascade on account deletion;
existing annotations, private responses and study state are unchanged.

MP3s persist in PostgreSQL/SQLite, not Render's ephemeral disk. Cache identity
includes exact text, voice, model, output format, synthesis settings and private
owner; EO3 additionally pins its canonical group. These immutable identities
still prevent duplicate generation, but are not a reason to discard paid audio.
EO3 playback first finds a saved take for the sujet and authorized owner, preferring
matching text and the current voice when available. Earlier versions stay available
and never paint word-by-word highlighting over changed text. Creating an updated
recording is a separate download-icon action with explicit credit confirmation.
Learners also enter a fresh PIN. The new configured voice applies to genuinely missing or explicitly
refreshed recordings, not ordinary playback. General read-aloud does not use this
recording cache.

The existing preparation journal binds earlier EO3 takes to their sujet and owner;
legacy audio without this evidence is reused only when its text/owner fingerprint
can still be verified. Operator `generate_eo3_audio` follows the same saved-sujet
policy; `--refresh --dry-run` explicitly estimates a current-text/current-voice
replacement before `--refresh --confirm-cost` and PIN authorization.
Authenticated same-origin media supports byte ranges,
uses identity encoding so gzip cannot corrupt offsets, and private audio is
never stored by the service worker. At 64 kbps, a four-minute recording is about
1.9 MB; budget database storage/backups accordingly. Tests use mocked providers
and silent WAV fixtures, not paid calls or voice-quality claims.

The PWA update banner rechecks the live worker when clicked. If another tab has
already activated it, the button reloads rather than becoming a no-op. An
unresponsive activation becomes retryable after 15 seconds, including after
returning to the tab; another tab's update never forcibly reloads ongoing work.

Optional trusted-operator recovery/preparation of one previously authorized
app-wide request uses the same durable claims and ceiling:

```bash
python manage.py prepare_french_audio --id <request-fingerprint> --dry-run
python manage.py prepare_french_audio --id <request-fingerprint> --confirm-cost
```

The legacy `generate_eo3_audio` command remains an explicit operator-only bulk
tool, separate from the web ceiling; do not run `--all` before separately
approving the corpus and cost.

## Account PINs

PINs accept 6–128 characters: letters (`A–Z`, `a–z`), digits, or a mix of both.
They are case-sensitive and do not allow spaces or punctuation. Registration,
login, PIN changes, recovery, and account confirmations use the same validation.
Existing six-digit PINs remain valid; no account migration or PIN reset is needed.

Open the account avatar. The grid on the left offers **Clair** (sun), **Sombre** (moon),
**Liseuse** (open book) and **Liseuse sombre** (book with a crescent).
A filled circle marks the selected option in each group. Both E Ink
themes underline saved highlights, shade the current selection and reverse the
spoken text. They disable animations and smooth scrolling without changing
whether read-along is enabled. The choice applies across tabs, sign-in and
offline pages in the same browser.

The three icons on the right control **Mise en page**, saved separately in the
same browser. **Auto** keeps the usual responsive layout. **Mobile** keeps
reading pages in a narrow column.
**Tablette** uses the full width in portrait, with larger text and audio
controls. Subject progress and any hints follow the response. The page follows
the device’s actual viewport; Heureux does not request or simulate rotation.

In either E Ink theme, open **Aa · Réglages de lecture** in the account menu
to adjust text size and line spacing. The same appearance, layout and reading
controls work offline. Listening choices, transcripts, explanations and Quick
review follow those settings. The speed options open below the player controls
without covering the question, and both simulation clocks stay in view.
Timed EE2, EE3 and EO3 recordings can
highlight a word or a whole sentence at a time, using the existing recording.
On subject and lesson pages, listening tests, Quick review and corrections,
tap the right or left edge to move one screen forward or back, or use Page Down
and Page Up. Scrolling and pen selection still work. In listening practice,
the question numbers scroll with the page and opening a transcript brings it
into view. Subject and lesson pages reopen at the last paragraph; explicit
links to a section take priority. Positions are local to this browser and
account, not part of study progress. Edge taps and resume can each be turned off.

## Offline reading

While online, open **Hors ligne** in the account menu. On a personal device,
choose **Ouvrir sans code sur cet appareil** once. Anyone using that browser
can then read the downloads until you lock them, sign out or switch accounts.
On a shared device, choose **Protéger par un code local** and use a code
different from your account PIN. If you already have a local code, you can
enter it once and tick **Ouvrir sans code** to keep your existing downloads.

Download an expression theme or task, a CE or CO test, or use **Tout télécharger**.
Expression copies include current responses and any available Pistes, translations
and writing formulation vocabulary. Comprehension tests include the questions,
images, corrections and **Quick review**. You can try answers offline without
recording a score or changing **Mes erreurs**. **Inclure les audios disponibles**
adds existing EE2, EE3, EO3 and CO recordings without spending credits. For missing
CO recordings, a local French voice can read the question and spoken choices.
Wait for **Téléchargement terminé** before disconnecting. An interrupted update
keeps the previous copy of each unfinished download.

Open Heureux as usual in the same browser or installed app. Follow
**Expression** to a downloaded theme or **Compréhension** to a test, or choose
**Reprendre** on the home page. No account sign-in is needed offline. Saved
audio plays locally. Editing, saving notes or highlights, updating progress,
simulations and getting new ElevenLabs audio need a connection. **Gérer le
stockage** lets you refresh downloads manually or automatically, remove audio
or erase local copies without changing the account.

The service worker caches only the public app shell and static assets. Each
account’s index, pages, images and audio are encrypted separately in IndexedDB. The
browser derives the library key from the local code (never sent to the server)
or an account-specific value obtained during online activation. For automatic
access, a non-exportable device key wraps the library key. Locking, signing
out or switching accounts removes the wrapped key, not the downloads. To
restore access, reopen **Hors ligne** with the same account online and enable
the device again, or enter your local code. If you forget that code, reset
the library online and download again. Clearing browser data or storage
eviction can also remove local copies.

## Notes and highlights

On desktop, **Notes / Surlignages** stays centered between **Flouter** and the
view switcher. Folder filters and search actions sit directly below. On phones,
search, status filters, and note actions keep tap targets at least 44 px high.

Selected passages and translations offer separate **save without highlighting**
and **save and highlight** actions. Note-only saving leaves existing highlights
unchanged. If translation is unavailable, the translation dialog can still save
the selected French passage as a note without highlighting it; no translation
is invented or fetched from Google automatically. The **Nouvelle note** dialog
uses icon-only cancel, save and paste-and-close controls with accessible labels;
saving creates a note, not a highlight.

On the selection toolbar, **Translate + save** (`S`) sits to the left of
**Translate** (`T`) and saves the translation to Notes without touching
highlights. **Translate + save + highlight** (`D`) sits to the right and also
highlights the French passage. It reuses existing coverage; partial overlaps
use the same revision-checked merge as the Highlight action.

Both save buttons capture the original French passage and source context in one
background request without opening a dialog or stopping playback. Accepted
requests can finish after navigating away. A spinner and toast report progress
and completion. Both actions require `DEEPL_API_KEY`, accept at most 2,000
selected characters and never fall back to another provider or save a note when
translation fails.
Exact retries reuse the existing note in the same user's source/range/context;
edited notes and identical text in other contexts are not overwritten. If a
highlight changed in another tab, the note remains saved and a separate message
reports the highlight failure; retrying does not duplicate the note.

Visible English text in bilingual EO2 questions and EO3 responses also offers
**Highlight**. English highlights persist separately across language switches
and reloads; revised translations use separate anchors, never the French ones.
French paragraph selections ignore hidden glosses instead of losing their
annotation tools. Notes and both translation save actions use French sources.

Saving a new selection can overwrite an older visible highlight at the exact same
source surface and character range, even if the stored text differs after an edit.
The surviving highlight keeps its identity and study flag; notes, hidden highlights,
other surfaces and other users are not overwritten. Revision checks still protect
against an outdated tab replacing a concurrent edit.

The EO2 and EO3 subject reset returns its status to **À commencer** and clears its
existing highlight paint, including after reloading or reopening practice.
Highlights are marked `hidden_on_source`, not deleted: their text, anchors,
dates and study flags remain in Notes and account exports. Notes themselves
are unchanged. Highlighting the same passage again creates a fresh visible
record without overwriting the hidden one. Private responses and practice/SRS
history remain intact; new practice or highlighting can start the subject again.

**Nouvelle note** always defaults to **Personnelles**, independently of the open
folder. Its optional group selector can explicitly assign an expression task.
Notes captured from EE/EO content keep their source task; contextual CE/CO notes
keep their comprehension folder. Creating a note opens its actual destination
folder, not an unrelated active filter. Migration 0057 corrects legacy standalone
notes that inherited a task despite having no quote, source path or source key;
it changes only their task assignment, retaining IDs, text, dates and study state.

EO3 selections can also carry a field identifier, checksum and relative UTF-16
offsets. These are anchor metadata, not saved response versions. An unchanged
field restores exactly even when both neighbouring paragraphs change. A quote
cannot escape its recorded field into another argument. Existing unscoped
selections acquire field metadata only when their offsets, quote and complete
saved contexts match the current publication. The ordinary conservative matcher
remains the fallback for older or stale clients; unprovable selections stay in
Notes rather than being placed by guesswork. See the staged rollout requirements
in `docs/eo3-editorial.md` before publishing adjacent-field rewrites.
The anchor column has a persistent database default for writes from preceding
workers during deployment; migration 0059 repairs the original 0058 schema.

Notes folders show 50 records per page and load only the active tab. Search and
tab totals cover all matching records; the study total is calculated before the
status filter. Flashcards use the full filtered selection, while the study queue
keeps all marked records in the folder. Page navigation works without JavaScript.
With JavaScript, study bookmarks, completion, pinning, editing, creation and
confirmed deletion save in the background. The active folder, filters, date
groups, counts and pagination are reconciled without reloading; emptied final
pages are clamped. Creating a note keeps the current view even when the chosen
group or active filters exclude it, and reports its saved group. French/English
blur, individual reveals, card/table mode and unsaved search/dialog input remain
intact. Different cards can save concurrently; stale refreshes cannot undo newer
actions. Failed writes retain the draft/state for retry; a failed list refresh
reports that the write already succeeded. Search bookmarks update in place,
including refilling capped results. Study-deck actions retain the queue position,
and edited personal titles update both faces. Source, folder and flashcard links
remain normal navigation; plain POST forms remain available without JavaScript.
Notes can be pinned with the pin action. Within the current folder and filters,
pinned notes appear first in an « Épinglées » section, still within the same
50-record pagination. With JavaScript, they use compact cards with a green dot
and pin icon; clicking a card or its open button shows the complete note in an
accessible dialog with the same note actions, including unpinning. The pin control
sits beside the note label, leaving the other actions in their existing column.
Pinning persists per learner, and unpinning restores the
note's original date position. Without JavaScript, full notes and pin forms
remain available. Apply migration 0067 before deploying this feature.
Throughout Heureux, form fields (including custom dropdowns) and modals have
rounded corners without pill-shaped ends. Icon buttons are circular and text
buttons are pill-shaped, including inside cards, toolbars, and dialogs.
Standard text buttons, menus, and simulation actions share compact padding.
Simulation actions retain a 44 px minimum height on touch devices. Sign-in,
recovery, and signed-in pages load the same versioned stylesheet.
The shared authorization dialog uses compact cancel and confirm controls, with
a download icon for the admin's ElevenLabs confirmation.
Note and translation pop-ups also round the DeepL and Google **G** action links.
Translate works with touch taps as well as mouse and keyboard
activation. When `DEEPL_API_KEY` is set, the panel translates through DeepL on the
server first (`DEEPL_TARGET_LANG`, default `EN-GB`; keys ending in `:fx` use the
free API), then falls back to the browser's on-device engine. Without DeepL, the
on-device engine runs first and the optional `TRANSLATION_API_URL`
(LibreTranslate-compatible) service is the fallback. If nothing works, the panel
suggests **Open DeepL**. The DeepL link reuses one tab across translations (the
site sends `Cross-Origin-Opener-Policy: same-origin-allow-popups` for this);
Google Translate opens a new tab each time because Google severs the opener.
Selected text goes to DeepL only via the configured key or when a link is opened.
The shared `study/shared/partials/pagination.html` pager accepts a Django `page_obj`,
`page_links` (`number` and `url`), previous/next URLs, and an optional accessible label.

Vocabulary theme, category and comprehension-test pages share a compact,
collapsible guided-lots component with completed/active counts. The vocabulary
stays full-width, and the lot links work with keyboard controls or without JavaScript.

## EE writing formulations

`/expression/ecrite/tache-1/formulations/`,
`/expression/ecrite/tache-2/formulations/` and
`/expression/ecrite/tache-3/formulations/` are the EE writing toolkits. Each
catalogue organizes formulations into writing functions and subject themes. EE1
covers practical messages: opening and closing, setting context, invitations,
descriptions, practical information, advice, requests, impressions and complaints.
EE3 covers titles, neutral synthesis, stance, opposition, concession, conditions,
arguments, examples, consequences and conclusions.

The catalogue root uses two progress tables: one for writing functions and one for
themes. Each top-level row expands in place to reveal its individual lessons and
completion controls. A lesson opens one
focused page containing only that formulation, its English meaning, usage and
grammar guidance, every distinct relevant model excerpt found in the effective
corpus, and a transfer exercise for applying it to a different prompt. Search,
whole-subdivision browsing and opt-in recall
practice remain available as separate views.

The EE3 synthesis lessons include reporting verbs such as `mettre en avant`,
`indiquer` and `mettre en garde contre`. The theme references group expressions
by what they help you explain, such as a benefit, risk, condition or solution.
They are part of Formulations, not vocabulary decks or scheduled reviews.
Every EE1 theme also exposes a concise
response-grounded vocabulary reference with common words and phrases, English
meanings, French usage guidance and verbatim examples from its model responses.
Every entry includes an English meaning and all distinct useful complete-sentence
examples supported by the effective Partie 1 and Partie 2 responses. Each expression
has a private completion checkmark, and the page header reports learned entries
against the category total. Learned status is the learner's own assessment of being
able to reproduce and adapt the formulation or expression, not an exam score.
Formulation lessons and subdivision pages reuse the subject pages' circular
bookmark and completion controls. **À refaire** is a private, persistent bookmark
stored separately from **Apprise**; both work in place and without JavaScript.
The lesson sidebar keeps its category progress count below those controls.

The file-backed curricula live in
`study/content/expression/ee/tache_1/formulations.json` and
`study/content/expression/ee/tache_3/formulations.json`. The EE1 vocabulary reference lives in
`study/content/expression/ee/tache_1/formulation_vocabulary.json`.
`study/expression/ee/formulations/catalogue.py` and `study/expression/ee/formulations/vocabulary.py` validate
their task-specific categories, complete effective-source coverage and verbatim
example provenance. Frames and teaching guidance are editorial adaptations, not
quotations. Examples refer to the bundled reference corpus, not live summaries of
edited or personal answers. Source revisions must keep the evidence current, and
workers must restart after catalogue changes.

Bundled content is scoped by skill and task:

```text
study/content/
  comprehension/
    ce/                       # Reading notebooks and optional vocabulary decks
    co/                       # Listening tests
    tests.json                # Shared test catalogue; source basenames stay stable
  expression/
    eo/tache_{1,2,3}/
    ee/tache_{1,2,3}/
  learning/                   # Cross-skill lessons and preservation manifests
  sections.json               # Shared exam/task catalogue
```

EO3's `themes/<current-theme>/` folders follow the nine current display themes.
Each owns `responses.json`, `hints.json`, `prompt_notes.json`, and
`translations.en.json`; a source identity such as `culture-p3` can therefore live
under `societe/` without changing saved notes or model keys. Strict readers reject
missing groups, duplicate ownership, or a theme folder inconsistent with taxonomy.
`sources/` holds the historical source catalogue and phrase/family indexes;
`sources/archive/` preserves original Notion response batches under their original
seven theme names, retired vocabulary decks, and layout history. Archives are
provenance, not competing current models. There is no old-path compatibility tree.

EO3 subject navigation uses `study/content/expression/eo/tache_3/subject_taxonomy.json`:
9 display themes and 61 subthemes cover the original 131 semantic groups and
167 formulations. Publishing the eight practice questions in `sources/2026.json`
brings the totals to 62 subthemes, 139 groups and 175 formulations. These are
original exercises based on topics indexed in `study/content/expression/sources_2026.csv`,
not official exam questions. Every equivalent formulation shares its group's display
category. In the Sujets directory, grey dividers mark the subthemes in both
Cards and Table views. These labels are presentation-only: the seven source/vocabulary themes,
prompt numbers, ownership, URLs, answers and saved learner state remain unchanged.
Source-theme names accompany original prompt numbers; progress counts unique
responses in both the deduplicated and all-formulations views. The strict,
immutable taxonomy is process-cached by `study/catalogue/registry.py`; restart workers after
editing it (tests use `clear_catalogue_cache()`).

Lesson completion keys use `formulation:ee1:v1:<slug>` and
`formulation:ee3:v1:<slug>`. Vocabulary-reference completion keys use
`formulation-language:ee<tache>:v1:<category>:<stable-expression-id>`. A note or
highlight on a formulation lesson marks that lesson as started (`En cours`) without
marking it learned; deleting the last annotation returns it to `À apprendre`.
Materially
changing a learning target requires a new identifier. Removed EE1 and EE3
vocabulary collection URLs return 404; there is no legacy vocabulary interface.

The retired EE1 and EE3 vocabulary source files, parsers, imports and page renderers
are deleted. Migration `0083_retire_written_review` removes written response cards
and writing-only vocabulary and cards. It preserves explicit subject completions,
private answers, notes and phrases shared with other tasks. Formulation lessons
and their language references do not create flashcards.

EO Tâche 3 vocabulary is also retired: its navigation, themed collections,
subject-side vocabulary and vocabulary practice are no longer available.
Historical phrases, cards, schedules, reviews, notes and highlights are retained;
shared expressions remain available in other active tasks. Pistes, audio, editing
and subject completion remain available on the response pages.
The original EO3 vocabulary sources remain archival evidence, but imports no longer
load its themed banks or provision retired vocabulary cards. Other tasks keep their
existing vocabulary features.

Each EE and EO task has shared models. EE1 and EE2 have one model per canonical
subject in `study/content/expression/ee/tache_<n>/responses/`. Equivalent EE3
publications share an opinion and progress, but each title and synthesis follows
the selected month's documents in their published order. EE3 keeps the line
breaks entered by the writer without adding argument labels. Use the book
button to preview the selected publication’s model without changing a draft.
Confirm **Rétablir le modèle** to deactivate the personal version for the group.
EO1 uses `study/content/expression/eo/tache_1/presentation.md`.
Migration `0096` adopts the reviewed answers once and removes the old writing
version controls. Later edits are private; imports never publish them.

## Subject pistes and oral equivalence

EO task 2 provides reviewed **eight-question conversations** for all 164 semantic
situations and their 348 published prompts. The file-backed corpus in
`study/content/expression/eo/tache_2/dialogues/` uses priority-ordered topic headings,
response-grounded follow-ups included in the eight,
and a separate greeting and final thanks. A short English **Comprendre la consigne** note
identifies the roles, objective, chosen tu/vous register and contextual traps;
substantively different publications can have their own note.
Examiner replies in the source files are editorial scaffolding only: they help
review realism and consistency, but are never shown or seeded into learner
responses. Subject pages, practice and the editor display questions only.
English conditional cues explain when a follow-up fits the actual reply.
This is an NCLC 7/8 preparation target, not a score guarantee or a fixed script:
learners should adapt to the actual examiner's reply.

The current **Travail & emploi** theme has 13 models for 28 publications;
**École & études** has 11 models for 19 publications. Their routes distinguish
joining a company, hearing about a friend's first day, preparing with a recruiter
and asking a friend for interview advice. School enquiries distinguish a teacher,
an administrator and another parent's experience. Practical follow-ups concern
the actual task, course, activity or difficulty named, rather than a required
scripted answer. Earlier published layouts remain in the existing EO2 history,
so unchanged questions can retain annotations when they move; personal questions
and private prompt notes are never replaced by the revised public models.

**EO2 question language.** The nine initial themes (arrival, housing, everyday
services, work, school, outings, childcare/pet care, volunteering and tourist
accommodation) support saved French/English question views: 75 models and 600
questions. French is the default. The language control remembers an explicit
choice across subjects; clicking a question number overrides only that row.
Individual overrides reset on navigation. Greetings, thanks, headings and
consignes remain French. Audio still reads the canonical French questions.

English is served only from exact-text DeepL records in
`study/content/expression/eo/tache_2/translations/questions.en.json`. Toggling never calls a
translation provider or changes completion/practice status. French annotation
text and existing highlights remain intact; English glosses are not French
annotation sources. Modified private questions are never uploaded automatically:
only questions matching saved public text can show cached English. Missing,
stale or invalid translations are reported explicitly, with unavailable controls
disabled rather than guessed translations.

Preparation is an operator-only, resumable command. Set `DEEPL_API_KEY` locally
(never commit it); `DEEPL_TARGET_LANG` defaults to `EN-GB`. Inspect the dry run,
then replace `N` with its exact current source-character count:

```bash
python manage.py prepare_eo2_translations --dry-run
python manage.py prepare_eo2_translations --prepare --confirm-characters N
python manage.py prepare_eo2_translations --check
```

Only public French questions and public role-play context are sent to DeepL.
Preparation checks the provider allowance first, skips exact cached questions,
and saves each completed model atomically. After an interrupted request, inspect
the new dry run before resuming; there is no automatic billable retry.
Review the generated English before publishing and record `reviewed_at` only
after that review. New preparation clears this stamp. Reviewed corrections retain
the original DeepL text in `deepl_english` with a short `review_note`.
An empty manifest means translations have not been prepared; the application
does not substitute invented English.

**Transports & mobilité** has 11 models for 26 publications; **Voyages & circuits**
has 15 models for 32 publications. Their routes distinguish network information
from a resident's advice, buying from renting, and occasional from neighbourly
carpooling. Travel questions follow the actual purpose: an agency proposal,
a returned traveller's experience, a future project or planning together with
a friend. Timings, activity seasons, costs and relances stay consistent with the
replies; all earlier published layouts remain available for annotation recovery.

`study/expression/eo/tache_2/dialogues.py` rejects incomplete coverage, malformed dialogues,
duplicate questions, noncontiguous headings and invalid follow-up references.
Subject pages, practice and the personal editor use the same current model.
Personal questions remain private and take precedence; the editor also preserves
editable greetings and thanks. The English consigne explanation is collapsed by
default on the subject and practice front; expanding it reveals **Modifier la
note**, which opens the same personal editor. A personal note stays private and
can be cleared to restore the publication's default note. EO2 uses the generic
response's otherwise unused `nuance` section
for this explanation. Note-only changes preserve the French questions, thematic
layout and their highlights; the English note is not read aloud in French.
Existing private prepared replies remain stored
and exportable, but are not rendered or discarded when saving questions.
The original batches, import models, vocabulary
evidence, semantic memberships and learner progress are unchanged.
EO2 and EO3 public responses now have content-independent annotation identities.
An editorial push replaces only the current authored text: unchanged selections
are relocated by their exact quote and unambiguous saved context, including on
practice fronts and backs. Notes, highlight IDs, personal responses and progress
are retained. Removed or ambiguous selections stay in Notes rather than being
painted onto unrelated replacement text. Existing published identifiers have a
fixed, identifier-only transition bridge; future edits need no response snapshots,
version inventory or new migration identifiers. Older EO2 geographic corrections
retain their existing specialized recovery. Restart workers
after editing the corpus; deployment imports validate the complete corpus without
overwriting personal responses.

The preparation guidance was checked against FEI's
[TCF Canada description](https://www.france-education-international.fr/test/tcf-canada),
[September 2026 candidate handbook, version Q](https://www.france-education-international.fr/document/manuelcandidattoutes20dc3a9clinaisonsi)
(pages 19 and 21), and
[oral assessment criteria](https://www.france-education-international.fr/article/evaluation-epreuves-tcf).
Task 2 allows two minutes of preparation followed by three minutes thirty of
interaction. The objective is obtaining relevant everyday information in the
assigned roles, not reciting a monologue. Assessment considers linguistic control,
interaction/coherence and appropriateness to the situation. Eight questions and
a varied mix of question forms are teaching choices, not official quotas or
mandatory inversion rules. Follow the actual replies and the examiner's timing.
The handbook explicitly warns against reciting memorized texts.

The Canadian job-search scenario distinguishes work-authorization checks with
IRCC from [Service Canada's social insurance number procedure](https://www.canada.ca/en/employment-social-development/services/sin/apply.html).
Required documents depend on the learner's status; a friend's examples are not
legal guarantees or a substitute for the current official requirements.

[IRCC's official conversion](https://www.canada.ca/en/immigration-refugees-citizenship/services/immigrate-canada/express-entry/documents/language-test.html)
maps the **whole oral test** score of 10–11/20 to NCLC 7 and 12–13/20 to NCLC 8.
No single task or fixed set of questions guarantees either level.

EO task 2 subject pages show bilingual **Pistes** (hints): short French information targets
with English meanings, not ready-made questions. The editorial lists in
`study/content/expression/eo/tache_2/subjects/hints.json` cover every semantic group, including
singletons; every equivalent publication shares the same immutable list, whether
the current response is a model or personal. Each group needs 5–10 unique cues,
with both languages and at most 100 characters per language. The loader rejects
missing/unknown groups and malformed entries instead of substituting generic hints.
Pistes are file-backed, require no migration, and never rewrite responses or progress.

EO task 2 separates **Services du quotidien & entraide**, **Garde d'enfants &
d'animaux**, and **Bénévolat & vie associative**. Classification follows the
candidate's objective: an animal-protection association is volunteering, watching
a friend's apartment is practical help, and choosing outings for visitors belongs
to **Sorties, visites & bonnes adresses**. Equivalent consignes always move together. Existing
memory numbers remain stable; the care and volunteering collections are Mémoires
12 and 13. Each theme retains 52 reusable questions. Moved questions retain
their original identity through `legacy_memory_number`. Exact pre-split
question banks are kept in `question_bank_history/`.

The former **Voyages & vacances** theme is likewise split by objective:
**Voyages & circuits** (Mémoire 7) covers whole trips, preparation and travel
experiences; **Escapades & tourisme régional** (Mémoire 14) covers weekend
getaways, regional visits and day excursions; **Hébergements touristiques**
(Mémoire 15) covers hotels, guesthouses, campsites and holiday-house bookings,
not permanent housing.
A tourist-office enquiry follows its subject, not the employee's workplace.
Travel-blog creation belongs to **Culture, lectures & médias**, and Canadian
weekend leisure habits belong to **Loisirs, clubs & jeux**; discovering the
city with friends belongs to **Sorties, visites & bonnes adresses**.
All equivalent publications move together without changing their consignes,
dialogues or Pistes. The original 52 Mémoire 7 questions keep their learning
identities. Each of the three collections contains 52 questions. The pre-split
snapshot is stored in `question_bank_history/travel.json`.

The earlier joint culture reorganization retains **Culture, lectures & médias**
(Mémoire 16), including film/book discussions, libraries and article preparation.
Its exact source snapshot remains in `question_bank_history/culture.json`.

The remaining two broad collections are now separated into **Sorties, visites &
bonnes adresses** (Mémoire 9), **Cours & ateliers** (Mémoire 10), **Cinéma,
spectacles & festivals** (Mémoire 17), and **Loisirs, clubs & jeux** (Mémoire 18).
Classify by the candidate's dominant objective: planning local visits and meals,
learning a skill, attending a screening/performance, or participating in leisure
activities. A television/bookshop game is participation, not media consumption;
an unspecified artistic or gardening activity does not automatically imply
lessons. Occupying visiting nephews includes games and activities at home, so it
belongs with leisure activities rather than venue-based outings.
All 61 affected publications move with their equivalents, retaining their 30
semantic identities, reviewed dialogues and Pistes. Existing slugs and Mémoires
9 and 10 stay stable; 17 and 18 are appended without renumbering other collections.
All 104 previous questions retain their wording and original learning identities
across multiple moves. The four collections each contain 52 questions. Previous
layouts are archived in `question_bank_history/leisure.json`; whole-section
annotation offsets are not projected onto reorganized text. The corpus now has
18 themes, 936 reusable questions, 348 publications and 164 semantic responses.

**Travail & emploi** and **Logement & déménagement** remain single themes.
Retirement and promotion parties belong to **Fêtes & célébrations**; furniture
delivery and help transporting heavy objects without an established household
move belong to **Services du quotidien & entraide**. Renting out one's own home
for income remains a housing question, and working in an association remains
employment unless volunteering is specified. These boundary corrections move
all equivalents and their source-question memory links, without changing
dialogues, learning identities or reusable question banks.

The EO2 sidebar retains completion, personalisation and individual practice controls;
practice statistics and vocabulary are no longer displayed there. Subject-specific
vocabulary retains its own cards and learning history.

EO task 3 provides a collapsed English **Comprendre la consigne** explanation on
the subject and practice front,
using the same disclosure style as EO2. The 139 source-pinned notes in
`study/content/expression/eo/tache_3/themes/<current-theme>/prompt_notes.json` cover all 175 publications. Each explains
the exact question, useful terms, concrete discussion angles and scope traps
without imposing a position or inventing a learner's biography. They remain
editorial guidance, not personal answer content, and are excluded from annotation
offsets and French read-aloud text. EO2's editable notes and all EE surfaces remain
unchanged. The bilingual plans in `study/content/expression/eo/tache_3/themes/<current-theme>/hints.json` appear as
subject-specific **Pistes** on EO3 detail pages and practice backs: introduction
and position, three arguments with examples, nuance and conclusion. English and
French cues use the same presentation as EO2. These shared model plans remain
independent of personal answers and complement **Comprendre la consigne**.
The generic **Expressions liées** block is no longer shown on these detail pages.
Its legacy sidebar markup stays hidden to keep historical annotation offsets
exact; expressions, study lots and saved progress remain available in their
existing study collections.

Reviewed EO task 3 defaults live in `study/content/expression/eo/tache_3/themes/<current-theme>/responses.json`, with
complete theme coverage and every equivalent source question pinned. They use
the existing introduction, three supported arguments, nuance and conclusion
fields. Reviewed practice backs include the supports as well as the claims.
Original published Markdown and vocabulary evidence remain unchanged; active
personal versions still take precedence. Reviewed public defaults keep stable
annotation keys across edits; selections are restored only by exact quotes and
unambiguous saved context, never by replaying old offsets. See the
[oral-task-3 editorial standard](docs/eo3-editorial.md) for timing, grouping,
preservation and revision criteria.

EO3 editing updates one current response per subject and learner, starting with
the reviewed model. Saving again updates the same row; it does not create a new
full-response history snapshot. Edited responses keep the complete introduction,
arguments, examples, nuance and conclusion in both detail and practice. Their
annotation identity and argument field identities stay stable, so unchanged
highlights and quoted notes remain attached. Already disconnected selections can
be recovered from exact current-model anchors or provable, learner-owned legacy
data; unknown namespaces are not guessed. Removed or ambiguous passages remain
saved in Notes rather than being highlighted elsewhere. Reset-hidden highlights
stay hidden. Existing recovery records are retained, not multiplied or deleted.
Private edits never use the public model's narration or silently opt into external
reading. EO2 and EE response-history behavior is unchanged.
Each saved private argument also retains its small identity marker independently
of later public-model rewrites; this is metadata, not another response version.
EO3 subject pages have compact, icon-only **Copier le sujet** and **Copier la réponse**
controls on the prompt header and the first response card, matching the EE controls.
Copying a response uses the learner's current text, with French
paragraphs for the introduction, developed arguments, nuance and conclusion;
hints, annotations and interface labels are not included.

EE task 1 also provides **Pistes** for Invitations & fêtes, Sorties & visites,
Accueillir un invité, Voyages & vacances, Ville & quartier, Logement &
déménagement, and Transports & orientation. The 44 canonical lists in
`study/content/expression/ee/tache_1/hints.json` cover all 96 equivalent publications.
They summarize reviewed current responses, including authorized customizations,
without publishing account identifiers or private contact details. Each list has
5–8 bilingual cues, at most 110 characters per language per cue and 75 French
words in total. These are shared editorial snapshots, not live summaries of an
account's latest answer. The cache contains no learner state. The card follows
progression without a separate header shortcut and stays outside response
annotation roots; other writing themes/tasks remain unchanged.

On EE1 and EE2, **Personnaliser la réponse** starts from the model. Saving a
change creates or updates one private answer. The model remains available in
the editor, on the subject page and offline. Each answer has its own copy and
read controls and its own highlights. Deleting the personal answer or saving
the unchanged model leaves only the model. Removed or ambiguous selections
stay in Notes rather than being attached to unrelated text.

EO task 2 and task 3 use editorial `semantic_groups.json` partitions, including
singletons. A shared answer or question-body hash is **not** proof of equivalence.
The importer rejects missing, incomplete, duplicate or cross-task memberships.
The manifest canonical retains identity; directories display the first publication
in their own order and search all publications before grouping and limiting.

Each prompt keeps its matching model text, questions and vocabulary. Detail pages
and practice show one current response: the learner's active personal response,
or the published model when there is no personal override. There is no version
chooser or oral history page; former history URLs and version-selection parameters
return 404. Saved personal data, schedules, review logs and recovery snapshots remain
stored and available in account exports. Resetting selects the published model
without deleting work. Annotations remain available in Notes rather than being
replayed on a different response text.

An old response's ambiguous shared state belongs only to the corrected group
containing its original canonical key. Occurrence-provenanced annotations and
personal work follow their source prompt. Split vocabulary decks retain original
source IDs where available, otherwise use stable derived IDs with fresh progress.
Imports retain original response/card/log IDs and never fan out old completion to
all previously grouped prompts. Schedule projection snapshots the target and donor
states first and runs once per membership revision, excluding rationale changes.
Historical previous reviews remain inspectable but cannot undo a schedule already
projected into another group, including a surviving canonical card's old reviews.
The importer locks affected review sessions before cards, archives and clears
stale Undo pointers without deleting their logs, and records each projected
card's existing review-log high-water ID. Undo cannot cross that boundary.
Timestamp ties and unchanged imports do not invalidate genuinely later reviews,
including reviews written by an old worker during application replacement.

**Deployment gate:** apply migrations and import both complete manifests before
serving the new application. Render builds call `deploy_database`
(migrations first, then fingerprinted import); Procfile releases do the same.
Vercel builds only run `manage.py check` and never touch the database.
Do not use `[skip db]` for this rollout. For a manual deployment run
`python manage.py deploy_database --force`, then restart workers. Do not regenerate
manifests from body hashes or replace the immutable original source files.
The additive oral columns keep database defaults as well as Python defaults,
so workers using the pre-upgrade ORM can finish inserts during replacement.

## Runtime efficiency

- `study/catalogue/registry.py` shares immutable bundled expression content across requests.
  Restart workers after content changes; learner progress and database querysets
  are never cached there. Custom-path parsers and content imports still validate
  their inputs directly.
  EO3 models, prompt notes, speaking plans and taxonomy share one source parse,
  retaining only immutable prompt/group identities rather than source bodies.
  Detail progress groups repeated oral highlight identities in SQL while retaining
  their earliest/latest activity and resolving ownership with the same priority.
- Subject directories reuse one collection/group/row component and render each
  publication once, with card and table presentations of the same elements.
  Open an EO Tâche 3 theme to see one table. Subthemes are labeled row groups,
  not additional disclosures. Each level counts unique responses for progress.
  Theme-specific labels in `study/content/expression/eo/tache_3/sources/subject_family_labels.json`
  clarify the existing families without changing memberships or saved progress.
  EO/EE subject directories and subject-only searches default to **Dédupliquer**,
  keeping the first displayed occurrence of each equivalent group. The toggle or
  `?deduplicate=0` shows every publication. Search and subject links preserve the
  chosen mode, including previous/next navigation and its within-theme counter.
  Opening an equivalent publication keeps its own text and selected response,
  while its navigation position refers to the shared group when deduplicated.
  The EO2, EO3, and EE1–3 Sujets directories let you filter by theme and study
  progress. Choose **Statut → À refaire** to see bookmarked subjects regardless
  of progress, including those marked in Simulation. Bookmarks and completion
  checkboxes save without reloading. You can mark
  several subjects in succession; equivalent publications, progress counts,
  and filtered results update in place. A failed save restores that marker.
  Sort alphabetically or put in-progress subjects first.
  The filter bar is centered; on phones the action buttons sit centered below
  the fields. The three dropdowns support arrow keys, Enter to choose, and Escape
  to close without changing the selection. Use **Appliquer les filtres** (✓)
  to apply all three choices together, or **Réinitialiser les filtres** (↺)
  to clear them without changing deduplication.
  Filters and sorting are shareable in the directory URL; keyword search still
  searches the whole task, including alternative formulations.
  The removed EO Tâche 3 theme/family and
  practice-overview URLs have no routes and return 404, without redirects.
  Individual practice sessions, study content, and saved progress remain.
  Oral and written completion controls share one JavaScript controller.
  Equivalent EE1/EE2 prompts share the same model, personal answer and progress.
  Only the personal answer can be deleted, with confirmation.
- Vocabulary listings start in table view and remember their card/table choice
  separately from subject and note listings. Study/review sessions retain their
  flashcard behavior. Selecting a guided lot opens its entries in table view;
  a separate practice action starts that lot's available review cards.
- Subject progress filters highlight candidates before transferring rows to Python.
  Existing source-key and URL parsers remain the final matching authority; batching
  keeps larger requests within database parameter limits.
- Notes and highlights have independent ascending/descending date controls within
  each relative-date period. Sorting uses capture time, preserves the period order
  and filters, and runs before pagination; it never changes saved annotations.
- Course exposure checks use an indexed, derived projection of allocated item
  identities, not scored progress or answers. The first access indexes all missing
  attempts in batches; subsequent access processes only newly unindexed attempts.
  Original snapshots and events remain authoritative. Native deletion cascades on
  the projection tables must be preserved by future migrations.

Course attempt/production histories and same-lesson scored-guidance reconstruction
remain history-dependent; the exposure optimization does not truncate or cap them.

## Project structure

| Path                                | Responsibility                                               |
| ----------------------------------- | ------------------------------------------------------------ |
| `config/`                           | Django settings, root URLs, and deployment entry points      |
| `study/models.py`                   | Persistent study, progress, and account data                 |
| `study/accounts/services.py`         | Account provisioning, recovery, and login throttling         |
| `study/catalogue/loader.py`           | Pure parsing and validation of bundled study content         |
| `study/catalogue/registry.py`                | Shared immutable expression catalogues and lookup indexes    |
| `study/expression/ee/formulations/catalogue.py`          | Validated EE1/EE3 writing frames, evidence and categories    |
| `study/learning/catalogue.py`         | Validation and cached loading for the Learn curriculum        |
| `study/learning/courses.py`           | Typed original course and benchmark coverage contracts       |
| `study/learning/practice.py`          | Server-side selection, grading, exposure and delayed review  |
| `study/review/presentation.py`        | Review scope parsing and card response payloads              |
| `study/expression/personalization.py` | Canonical and personalized response resolution               |
| `study/views/`                      | HTTP request handlers and shared view helpers                |
| `study/templates/study/<feature>/` | Domain-owned pages and partials; shared fragments in `shared/partials/` |
| `study/static/study/`               | Versioned CSS, JavaScript, icons, and images                 |
| `study/content/`                    | Source-controlled content imported into the database         |
| `study/content/learning/`           | Source-controlled lessons rendered by the Learn experience   |
| `templates/`                        | Project-wide shell, error, PWA, and service-worker templates |

The preserved reference library is loaded from
`study/content/learning/curriculum.json`. Original course lessons are complete
JSON objects under `study/content/learning/courses/<level>/`. Both catalogs are
validated and cached per process; restart the app after changing content.
Lesson-only edits do not invalidate the database-content import fingerprint;
the importer still checks all imported content, its code, and schema inputs.
Keep lesson IDs, section IDs and slugs stable to preserve saved progress,
annotation anchors and links. `/apprendre/` defaults to the original course
when installed; `?scope=reference` and all old detail URLs retain the library.
An absent course directory falls back to reference reading, not an empty replacement.

Course summaries, objectives and the practice link sit in a right-hand sidebar on
wide screens and above the teaching on smaller screens. Use explicit backticks
for French snippets inside English explanations; the existing inline renderer
marks them as French and gives them a distinct style. Do not automatically style
ambiguous words such as English "on". Plain-text searches ignore those backticks.
Apply this convention throughout A1–B2 and C1-preparation teaching, including
mixed-language section headings, example notes, correction explanations and
production instructions/rubrics. Leave already-French examples and translations
alone unless an English explanation contains a genuine French mention. The
all-course formatting pass preserves wording, identities and every exercise object.
Assessment versions ignore these teaching-only delimiters, so completed checks
and delayed reviews remain current. Previously stored attempts are not rewritten.

The course contains 33 A1, 36 A2, 26 B1 and 25 B2 lessons, with exact
coverage mappings for all 479 public benchmark topics, plus nine C1-oriented
preparation lessons. The teaching-depth follow-up enriched 75 existing lessons
after reading all 479 public teaching bodies: 478 comparisons are complete and
one compound-order variant remains explicitly unassessed. Its 2,513 controlled items and contextual self-review tasks
do not replace independent four-skill assessment. See the
[implementation record](docs/apprendre-rebuild-plan.md) for scope and limitations.

See [the course contract](docs/apprendre-implementation-contract.md) for the
lesson, coverage and depth-report schemas. The immutable `course_manifest.json`
records published identities, sources and preparation links. Validate authored content before deployment:

```bash
python manage.py validate_courses
python manage.py validate_courses --coverage
python manage.py validate_courses --coverage --depth
python manage.py test study.tests.test_course_bundle study.tests.test_course_depth study.tests.test_course_platform study.tests.test_learning
```

Reading completion is self-declared and separate from controlled grammar results.
Practice reveals feedback on request; checks and reviews grade first submitted
answers on the server using frozen item snapshots. The bounded criterion is
80% overall and 75% text accuracy. Review opens seven days after the first
successful check for that content version, including a clearly labelled
rehearsed success after a failure. Previously presented items, even from abandoned
sessions, cannot become fresh evidence through a retry or feedback edit.
Bank exhaustion permits rehearsal, not a false independent-mastery claim.
Open production is saved for model/rubric self-review, never automatically scored.

The separate practice page offers section/item guidance, not a mastery score.
Learning prioritizes recent incorrect or blank first answers, then hint-supported
answers, then untested items, using completed sessions only. It spreads equally
prioritized sections and prefers unseen practice items within the chosen focus;
revisiting a known weakness may deliberately rehearse an old question.
Checks/reviews spread eligible sections while preserving their bounded size,
text-answer quota and fresh-bank preference. Frozen session scope lists omitted
sections and those without eligible items; a short sample is not full coverage.
Section feedback uses only completed checks/reviews, counts the latest first
answer per unchanged item, and labels rehearsed evidence. Unchanged item versions
can inform guidance after teaching edits, explicitly labelled as older evidence;
new or changed items remain untested, and earlier results are never rewritten.

Answer normalization preserves accents and internal punctuation, while allowing
case, typographic apostrophes, whitespace and optional terminal `. ! ? …`.
Items testing capitalization or terminal punctuation can explicitly set
`case_sensitive` or `terminal_punctuation_sensitive` to `true`.
Account export format 21 includes reading, session history, course productions,
saved Gemini Live sessions, personal writing responses, and annotation
completion/source metadata; unfinished and abandoned session answer keys remain
hidden. Confirmed progress reset removes course history, productions and saved
Gemini Live sessions, preserving notes and highlights.
Account deletion cascades all owned course data. No practice percentage converts
to an official CEFR, TCF or NCLC score.

For reference-library provenance only,
`source_type` accepts `pdf`, `notion`, `mixed`, or `editorial-gap-fill`;
source-backed lessons must retain their source labels. Labels record provenance,
not proof that every item in a source is covered.

## Naming conventions

- Python modules use `snake_case` and describe one responsibility. Service,
  loader, presentation, and helper modules carry those roles in their names.
- Browser assets use `kebab-case`; names describe behavior rather than an
  implementation detail or one third-party provider.
- Reusable templates live in their feature's `partials/` directory; genuinely
  cross-feature fragments live in `study/shared/partials/`, without underscore prefixes.
- Collection cards and native tables reuse `progress_card.html` and `table.html`
  in that shared directory. Feature partials extend those shells for their own
  content, attributes and rows; callers retain URL resolution and collection
  loops. Keep existing DOM hooks and CSRF context when extracting a component.
- Numbered task directories use `tache_<number>`. Numbered content packs use
  explicit suffixes such as `_1` or `_01`, according to the source series.
- Database content keys, source IDs, and URL names are stable identifiers. File
  organization may change, but those identifiers must not be renamed.
