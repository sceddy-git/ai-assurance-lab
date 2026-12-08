# Pre/Post-Event Survey Forms

The two standalone survey pages students use at the start and end of an
AI & MCP Day event.

## Where these actually live and run

- **Live URLs:** `https://ai.thousandeyeschannel.com/survey/pre` and `/survey/post`
- **Real files:** `/var/www/html/survey/pre.html` and `post.html` on the EC2
  instance, served by an nginx `alias` outside Flask (`app.py` has no
  `/survey` route).
- **`deploy.sh` copies these files** after `git pull`, so a change in
  `survey-forms/` ships with the rest of the lab. Do not edit only the
  instance copies; the next deploy will overwrite them.

## How each form works

Self-contained HTML + vanilla JS, no backend of its own. All questions live
in a single `QUESTIONS` array near the top of the `<script>` block - each
entry is `{id, type, title, options/low/high/descriptors, required, ...}`
depending on `type` (`dropdown`, `rating`, `text`, `multi`, `choice`,
`scale_desc`). On submit, the whole set of answers is POSTed as JSON straight
to a hardcoded Power Automate webhook URL (`WEBHOOK_URL` near the top of the
script), which writes the response into the corresponding SharePoint List -
see the `ai-day-reports` skill for which list and the exact field mapping.

## Question 1 (event location) is now synced to the platform (2026-11-11)

Question 1's `options` array in each file is a **fallback only**. On page
load, before the wizard renders its first question, both forms fetch
`GET /api/survey/locations` (a public, unauthenticated, read-only route in
`app.py`) and - if it returns a non-empty list within 2.5s - **replace**
Question 1's options with that list. The API maps live class locations
through `SURVEY_LOCATION_ALIASES` onto the closed SharePoint choice list
`SHAREPOINT_SURVEY_EVENTS` (Mexico City → Mexico, Washington DC →
Washington, DC, Ft. Lauderdale → Florida). Names that still do not match
are dropped and logged, so the form cannot 400. If the fetch fails, times
out, or returns nothing, the hardcoded list already in the file is used
untouched. The HTML also maps those aliases on submit, so a cached page
that still shows "Mexico City" stores "Mexico".

`deploy.sh` copies `survey-forms/pre.html` and `post.html` to
`/var/www/html/survey/` on every deploy. Editing only the instance files
will be overwritten on the next deploy.

When you add a new city: put the SharePoint choice on both survey lists
first, then add the exact string to `SHAREPOINT_SURVEY_EVENTS` (and an
alias in `SURVEY_LOCATION_ALIASES` if the class form uses a longer name).

**Known gap, accepted deliberately:** `AIAssuranceLab-Classes` only gets an
entry for cohorts run through the QR self-registration flow
(`/admin/classes`). A cohort added via plain CSV bulk-upload
(`/admin/students`, no QR) has no Class entry and so **won't appear in the
synced list** until a proctor also creates a Class entry for it (the QR
code itself doesn't need to ever be shared/used - creating the Class
record is what matters here). Going forward, **proctors should create a
Class entry for every cohort**, even CSV-only ones, so that location shows
up here. The old hardcoded list is left in each file's `QUESTIONS[0]` as a
static reference of locations covered before this change, but it is
**not** read if the live fetch succeeds.

## THE ONE RULE THAT MATTERS: question order is a contract

The destination SharePoint list columns are generic, positional `field_N`
names (`field_4`, `field_5`, ...) with **no semantic names of their own** -
their meaning is defined entirely by "whichever question was in that slot
when the Power Automate flow and the reporting skill's field-mapping table
were written." This means:

- **Safe to edit freely:** question wording, `placeholder` text, `subtitle`,
  rating label text (`low`/`high`), `descriptors` text. None of this affects
  field position.
- **Only safe for `question "event"` (always question #1):** adding new
  values to its `options` array (e.g. a new event location) - this changes
  what can be *selected*, not the field's position, so it's always safe
  on its own.
- **NOT safe without coordinated changes elsewhere:** adding, removing, or
  reordering a *question* anywhere in the `QUESTIONS` array. This shifts
  every `field_N` after the change point, which will silently corrupt the
  field mapping for every response collected after the edit, and the
  `ai-day-reports` skill's hardcoded field-mapping table (in this workspace's
  skills directory, not this repo) will need to be updated to match, or
  every report built after that point will misattribute answers to the
  wrong questions with no error raised anywhere.

If a structural change (not just option-list growth) is ever needed, update
the Power Automate flow's field mapping and the reporting skill's
documentation in the same change, and note the cutover date so historical
reports built on the old mapping aren't silently reread with the new one.

## How to deploy an edit

Edit `survey-forms/pre.html` or `post.html`, commit, push, and run
`./deploy.sh`. That copies both files onto `/var/www/html/survey/` after
`git pull`. Students may need a hard refresh if the browser cached the
old page.
