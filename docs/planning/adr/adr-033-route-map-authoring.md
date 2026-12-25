---
title: "ADR-033: Route-map authoring"
schema_type: planning
status: accepted
owner: core-maintainer
purpose: "Record the authoring method that reuses only a skeleton's layout (where pages lead and how
  much each choice matters) and plans a new story on it, why it exists beside the skeleton fill, and
  what it does not yet cover."
tags:
  - planning
  - architecture
  - decisions
  - generation
---

# ADR-033: Route-map authoring

> **Status**: Accepted (2026-12-25), as an option. The skeleton fill stays the default.
> **Date**: 2026-12-25
> **Serves**: K3, K11, G4, A8, A11, S3, S8 in the [capability register](../capability-register.md)
> **Relates to**: [ADR-003](./adr-003-frontier-llm-generation.md) (providers),
> [ADR-005](./adr-005-mandatory-human-approval.md) (approval, unchanged),
> [ADR-011](./adr-011-story-scale-framework.md) (bands and lengths),
> [ADR-019](./adr-019-parameterized-skeletons-theme-contracts.md) (the fill this sits beside)

## TL;DR

An admin can now choose **New story on a route map** for an approved request. The job takes a catalog
skeleton and keeps only its layout: which page leads where, how long each page is, which pages end the
book, and how much each choice matters. Everything that makes a story is thrown away and planned again
from the family's request. After the pages are written, the planning model follows every route and
reports pages that do not fit a route leading to them, and those pages are rewritten. It is also the
writer unless the admin picks a separate writing model, so this check does not replace the safety review.

The same change lets family requests use the direct Anthropic key, which the
[D1 ruling](../generation-review-workstream-plan-2026-08-22.md) had forbidden.

## Context

Skeletons were meant to be reusable within a family by carrying only the positions of the pages and the
effect of the decisions. As built they carry much more: named scenes, beats, a cast of roles, a
mood, and choice labels. Two books filled from one skeleton therefore tell the same story with
different nouns. That was bearable while a skeleton was used once per family. It stopped being
bearable when books began to be shared between families, because a shared book uses up its skeleton for
everybody who can open it.

Asking for a book with no skeleton at all avoids the sameness and loses the structure: the validator
rejects most of what comes back, and the branches that survive often do not matter.

### What was measured

All figures come from scratch runs on 2026-12-24: six requests, two short layouts, one age band (8 to
11). The readers were models reading blind, not children, so they rank methods against each other and
say nothing about how much a child would like a book.

| Measure | Route map | Current fill prompt |
| --- | --- | --- |
| Blind score out of 5 | 4.26 to 4.53 | 1.92 to 2.56 |
| Reader would read another by the same author | 24 of 24 | 0 of 8 |
| Shared wording per 1000 words, two books on one skeleton | 0.6 to 2.8 | 131.6 |

Readers asked to sort route-map books into groups never put two books from one skeleton together.

The planning model matters most. A strong one at a low effort setting scored 4.00 to 4.08, and at full
effort 4.17 to 4.58; a mid-sized one scored 2.83 to 3.00 on the same maps. The writing model matters
much less.

One fault was common to every method. Each book, fills included, held 15 to 27 confirmed pages that did
not fit some route to them: a friend greeted who was never met that way, a lamp lit twice. About a
third would confuse a child. The validator caught none of them, because it reads pages and not routes.
The route check is therefore part of this method and not an extra.

## Decision

### 1. An option, not a replacement

`method="route_map"` joins `skeleton_fill` and `fresh_generation` on the authoring plan. Nothing about
the other two changes. The code lives in `generation/route_map/`.

### 2. What is carried over

Page positions and links, word targets, how a page can be reached, which pages end the book and whether
the ending is happy, and how much each choice changes, which is computed from the graph. Nothing else.
Page ids are renumbered, because catalog ids such as `n_cellar_door` tell the story.

The fixed text of the prompts avoids everyday words that are also first names, because the privacy guard
refuses any prompt that holds a family's child's name. Two words cannot be avoided: a family with a child
called Page or Story cannot use this method.

### 3. Four stages, one ledger

1. **Plan.** One call plans the whole book: people, objects, facts, what each page does, which facts
   it needs and which it teaches. Code then follows every route and lists each page that needs a fact
   some route never taught. The planner fixes those before a word is written, and a need it does not
   fix is dropped from the plan and left to the last stage.
2. **Write.** Pages are written in large batches. Each batch gets the story's shared plan (people,
   facts, shape), the plans of its own pages, what happened on the pages that lead into them, and what
   the reader already knows on arrival. It is not told what an option leads to in another batch.
3. **Gate and level.** The existing validator runs unchanged. The reading-level loop runs one way only: it
   simplifies pages that are too hard and never makes an easy page harder (see section 8).
4. **Follow the routes.** The planning model reads the finished book route by route and lists slips. Each
   slip names the page to change, which is often an earlier one: an option that promised too much. The
   writing model rewrites those pages, and the check reads them again. This can happen twice.

No book comes out of a job in four cases: the model cannot be reached to plan or write it, no plan
covers the map, a page never comes back from the writer, or the validator still objects to the book
after one mend. Every other book reaches the
reviewer with the result of the check: `clean`, `mended`, `slips_left`, `not_confirmed` or `not_run`. A
run that ran out of time or lost its checker says so; it never reads as checked. Neither does a book
whose text changed afterwards: an edit by a person or a repair by moderation turns `clean` and `mended`
into `not_confirmed`. The same goes for a check that reported a fault nobody could read.

The model that reviews a book for safety may neither plan nor write it, since titles and some option
labels are the planner's own words. Such a plan is refused when the admin submits it. That covers the
same model reached with another key, and a model that stands in when the chosen one does not answer.

### 4. The planner is shown the family's shelf

It is told about the 40 newest books the family can already open, its own before the shared catalog's.
Its own come with a short card (title, premise, setting, names). A shared book made by another family is
described only by its title, themes and opening lines, which this family can read anyway: its card was
written from that family's request, and no reviewer ever saw it. **Drafts are left out.** A draft may still echo what a
brother or sister asked for in their own words, which is the rule `prior_titles` already follows.
Drafts lend only two things, neither of which is anybody's words: which layout they used, and which
random starting points.

Cards are stored on the book's version, not on the job, because job reports are deleted after 30 days
([ADR-007](./adr-007-raw-output-retention.md)). Editing a page or screening a book again replaces
the stored validator report, so both now carry this block over. An edit also empties the card, because
a person may have taken out exactly what the card still says.

### 5. Layouts take turns

The least used layout that fits the request is picked. Two books on one layout tell different stories,
but their branches fall in the same places, so repeats are spread as far apart as the cell allows. A
layout with more than `route_map_max_pages` (130) pages is refused, as is one that tracks story state
or belongs to a series.

### 6. Family requests may use the direct Anthropic key

D1 kept them off it because the only account then was a personal subscription, whose terms do not cover
serving other people. The owner now has an API key with monthly credits, and decided on 2026-12-25 to
allow it. `FAMILY_LANE_PROVIDERS`, the
allowlist seeds and the database constraint permit `anthropic`. The lane rule itself stays: a provider
added later is refused until somebody rules on it.

> **#CRITICAL: security**: this leg does not pass through the OpenRouter workspace whose settings
> forbid keeping or training on what we send. By Anthropic's published default, prompts and answers are
> kept for 30 days, and longer when flagged. The words of a child's request are in the prompt.
> **#VERIFY**: before the first real family job, confirm two things with Anthropic and record them in
> the [processor checklist](../../compliance/processor-dpa-checklist.md). First, that the account is on
> the Commercial Terms, which carry the data-processing addendum. Second, that credits which come with
> a subscription may pay for books made for other families; the published terms do not say.

### 7. Two things left out on purpose

- **No automatic switch to another model when one refuses.** The vendor offers it on the server side.
  The book would then be recorded against a model that did not write it. A refusal fails the call, and
  the existing error path handles it.
- **No prompt caching yet.** Only the plan repeats between calls, and the calls are few.

### 8. Easy pages are left alone

Models write this kind of story in short beats, and the reading-grade formula scores that far below the
band: grade 1.3 to 1.6 against 4.5 for ages 8 to 11, and 2.1 against 7 for ages 13 to 16. Both ways of
closing the gap made the books worse. Rewriting finished pages lost every blind comparison (28 of 28).
Asking for longer sentences while drafting lost 41 of 48, and the readers judged the shorter version the
better fit for the age as well (43 of 48). A lighter rule, never three clipped statements in a row and
never explain a joke, came out about even (27 to 21) and is in the writing prompt. So the method only
ever simplifies. The reviewer still sees the advisory
`RL-13` notes. Whether that target is right for these ages is open (`UW-C482`).

## Consequences

### Good

- A skeleton is no longer used up by one book. Its layout can serve many.
- Skeletons get cheaper to write. One meant only for this needs no scenes at all.
- Reviewers are told which pages do not fit a route, which no check reported before.

### Costs

- The estimate is $0.90 for a book of 31 pages, $1.20 for 65 and $1.90 for 124, with a strong planner at
  low effort, a mid-sized writer and all three route checks. It comes from the size of real requests and
  answers in the trials. Thinking was guessed, and nothing has been billed yet.
- A run makes more calls and takes longer than a fill. No polishing call starts after 60 percent of
  `generation_job_timeout_seconds`, and one still running at 75 percent is cut off, so that the job can
  still save its book. The one mend that rescues a blocked book may start late and run until 90
  percent, because a blocked book is not saved at all.

### Not covered yet

- **Longer books for older readers.** Ages 3 to 11 are covered at short and medium length. Ages 10 to
  13 are covered at short length only, ages 13 to 16 have two layouts, and 16+ has none.
- **Story state.** Items, flags and counters are refused, so gamebooks that depend on them are out.
- **Children.** Nobody has asked one yet. Every blind reader so far was a model.

## Alternatives considered

- **Keep skeletons to one use per family and write more of them.** The catalog would have to grow as
  fast as the shared shelf. The books would still be fills of somebody else's story.
- **Strip the skeletons themselves.** This would break the fill for every book that uses it today, for
  no gain over reading the layout out at run time.
- **Plan with a smaller model.** Tried. It lost most of the improvement (2.83 to 3.00).
