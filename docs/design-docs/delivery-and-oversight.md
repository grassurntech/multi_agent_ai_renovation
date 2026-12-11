# Delivery and oversight (user testing batch 4)

**Status:** Shipped (2026-12-11, PRs #27, #28 and #29) · **Last updated:** 2026-12-11
**Part of:** [user testing round 1](user-testing-2026-12.md), batch 4

## Why

Testers asked for five things:
- workflow tasks and assigning them;
- a schedule where one item has to be done before another;
- commissioning tasks to a different vendor;
- unit stages and milestones;
- a unit overview: budgeted, commissioned, invoiced, balance, value generated, scheduled and
  actual timelines, leased status, move-in date, and timeline severity.

**Who and what for (owner's words).** The PM reads the unit overview and milestones to judge how
the unit is going and what needs escalating. It must answer three things: **unit status,
timeline status and budget status.** Vendors never log in: the PM records and updates their
work. That record is kept so there is a full picture per unit and a summary across units for the
admin.

**Today.**
- On approval, every included line gets one task with a trade, hours and planned dates.
- Trades run in a fixed order (`TRADE_ORDER`: demo, rough-in, repairs, paint, flooring, fixtures
  and appliances, hardware, clean). Tasks in one trade step run in parallel, and a task waits for
  its materials.
- Nobody is named on a task, and the order can't be changed.
- Stages are recorded as `StageEvent`s. The unit page has a roadmap, a timeline and a budget
  section. The daily run escalates a slip of more than 7 days, a projected overspend of more than
  10%, and a task blocked for more than 2 days.
- Leasing ends at "Ready to lease". The app stores no rent, leased status or move-in date.
- "Work started" means the unit's first `FIRST_PO_SIGNED` stage event. Today that's the first
  signed PO, or **Start work** for a unit with no PO. (A separate "Start unit" design was
  dropped by the owner on 2026-12-11.)

## Goals, non-goals, anti-goals

**Goals**
- The top of the unit page tells the PM, in one look, the unit, timeline and budget status, each
  with a severity, and the milestones with planned and actual dates.
- The PM can commission tasks to vendors at a quoted price, reassign them, and record their
  invoices. A quote above the plan needs the asset manager.
- The PM can say that one task must finish before another, and the schedule follows.
- The admin can see, across units, what each vendor has open, late, committed and invoiced.

**Non-goals**
- Vendor logins or a vendor portal, bidding, or messages to vendors.
- Leasing listings, tenants, rents or leases. Only a leased date and a move-in date are added.
- **"Value generated"**: it needs rents the app doesn't have, and it doesn't help the PM judge
  progress or escalate. It belongs to a later owner or portfolio view.
- Vendor capacity: a vendor working two units at once is not checked.
- Paying vendors. Invoices are recorded, not paid.

**Anti-goals.** Batch 4 fails, even if it technically works, if any of these happen:
- the overview and the daily escalation email disagree about slip, overspend or a blocked task;
- money is committed to a vendor above the plan without the asset manager;
- a status, date or amount comes from a model rather than code;
- a PM's reassignment, quote change or date change is lost without a trace;
- a task link makes the schedule loop or silently drops a task.

**Reopened v1 non-goals.** [System design](reno-agents-system.md) §10 ruled out "contractor
scheduling" and "managing leasing listings". This batch reopens them only as far as above:
vendors are records the PM keeps, task order is a PM-set link between tasks, and leasing gains two dates. System design §10 now says so.

## Approaches

| | Approach | Trade-off | Decision |
|---|---|---|---|
| A | Three PRs: overview first, then vendors and commissioning, then task order and the admin summary | Each PR ships and gets tested on its own. The PM gets the screen they decide from soonest. The riskiest change, to the schedule, goes last and alone. The overview's "committed" counts only POs until PR 2. | **Chosen** |
| B | Two PRs: delivery first, then oversight | The overview has every number from day one, but the PM waits longest, and the first PR is large | No |
| C | One PR | No half-filled overview, but a very large review, and bugs in one area hide behind another | No |

Task order options (owner chose A):
- **A.** Trade order stays the default, and the PM adds "must finish before" links. **Chosen.**
- **B.** The PM orders every task by hand. Rejected: ordering work on every unit, and easy to
  break the materials rule.
- **C.** The PM types each task's dates. Rejected: the app could no longer tell when a slip
  pushes later work back.

---

## PR 1: overview and milestones

### 1. Two dates and a leased mark

- **Ready-to-lease date**: our target for handing the unit to leasing. Only the unit's PM sets it.
  - It's optional from Draft to In progress.
  - **It's required to mark the work complete.** Marking work complete starts QA, so this is the
    moment "QA is about to start". Without the date, the guard refuses with "Set the
    ready-to-lease date first", alongside the existing after-photo reasons.
  - It can be changed later, and each change is logged with the old and new date.
  - A new value can't be in the past. Units already past In progress when this ships have no
    date: the overview shows "Not set" with a link to set it, and nothing is blocked.
- **Move-in date**: the tenant's date. It's optional at any stage. The unit's PM can set it, and so
  can a leasing user while the unit is ready to lease. Each change is logged.
- **Leased**: a leasing user (or an admin) marks a ready unit as leased on the leasing page, with
  the leased date (default today) and an optional move-in date. They can undo it, and both are
  logged. *Builder's choice recorded here:* this is a `leased_on` date on the unit, **not a new
  stage**. The unit stays Ready to lease, so leasing photo access and stage rules don't change. The
  leasing page gets "Ready" and "Leased" tabs, with Ready as the default.

### 2. Milestones

The stages the app already records, each with a planned date (where one exists) and an actual
date. There's no separate list to maintain.

| Milestone | Planned | Actual |
|---|---|---|
| Assessed | — | first Assessor run |
| Scope approved | — | approval |
| Work started | baseline start (estimate before) | work started |
| Work complete | baseline planned finish, plus projected finish | work completed |
| Ready to lease | ready-to-lease date | QA passed |
| Leased | — | `leased_on` |
| Move-in | move-in date | — |

A milestone that's done shows its actual date, and how early or late that was where a planned
date exists. The next milestone is highlighted.

### 3. Three statuses and their severity

Each status is **On track**, **At risk** or **Late / Over**, shown as a word and a colour (never
colour alone). The thresholds are the daily run's settings (`slip_alert_days`,
`overspend_alert_pct`, `blocked_alert_days`), and the overview computes them **with the same
functions** as the daily run. For slip, overspend and blocked tasks on a unit in progress, red on
the overview means the PM has been, or will be, escalated.

**The date checks are on screen only (owner's decision).** A missed ready-to-lease date and
"Handover after move-in" can turn the overview Late, but they send no email. They're labelled
"On screen only, no email", so the PM knows nobody else was told.

- **Measured from work started.** Approved units not yet started show Timeline "Not started" with
  the estimate, because their schedule is re-dated at Start. Once the work is complete, slip is
  fixed at actual finish minus planned finish. *Builder's call*, from the reviewer's question.
- **"Handover"** means the projected end of work until the work is complete, never earlier than
  today (every task can be done while the work still waits to be marked complete), and today
  after that (until QA passes).
- **Unit status**: stage, next milestone, tasks done of total, and blocked tasks.
  - Late: a task has been blocked longer than `blocked_alert_days`.
  - At risk: any task is blocked.
  - Blocked tasks count only while the unit is approved or in progress: one left blocked at
    completion can no longer be changed, and the daily run no longer looks at it.
- **Timeline status**: the worst of these.
  - Slip against plan, meaning projected finish minus baseline planned finish, in calendar days
    as the escalation counts it. At risk from 1 day, Late above `slip_alert_days`.
  - Once a ready-to-lease date is set and the unit isn't ready yet: projected finish (or today,
    once the work is complete) against that date. At risk on the date itself, Late once past it.
  - A move-in date that the handover would land on or after counts as Late, labelled "Handover
    after move-in".
- **Budget status**: shows budget (if set), approved (latest baseline), committed, invoiced, and
  balance (approved minus invoiced).
  - Severity is projected spend against approved: At risk above 0%, Over above
    `overspend_alert_pct`.
  - Until PR 2, "Committed" is signed POs and is labelled "Committed (orders)".
- **Before approval** there's no baseline. Timeline and budget show "Not started", and budget shows
  the plan total against the unit's budget, as on the plan page.

```
 Unit 4B · In progress                      Ready-to-lease 23 Jan · Move-in 1 Feb
 ┌ Unit ─────────────┐ ┌ Timeline ──────────────┐ ┌ Budget ────────────────────┐
 │ AT RISK           │ │ LATE                   │ │ ON TRACK                   │
 │ 14 of 22 done     │ │ 9 days behind plan     │ │ Approved   12,400          │
 │ 1 blocked (1 day) │ │ Finish 17 Jan → 28 Jan │ │ Committed   9,800          │
 │ Next: Work done   │ │ Handover after move-in │ │ Invoiced    6,150  Bal 6,250│
 └───────────────────┘ └────────────────────────┘ └────────────────────────────┘
 Assessed 2 Dec ─ Approved 5 Dec ─ Started 8 Dec ─ [Work complete 17 Jan → 28 Jan] ─ Ready 23 Jan ─ Leased ─ Move-in 1 Feb
```

### 4. Where it shows

- **At the top of the unit page**, for anyone who can open the unit. The existing timeline and
  budget sections stay below it, trimmed where they only repeat it.
- *Builder's choice:* the **dashboard's unit rows** get the three statuses as short labels, so a PM
  can see which unit to open first.

**Migration 0008:** `units.ready_by` (date), `units.move_in_on` (date), `units.leased_on` (date).
Activity actions: `ready_by_changed`, `move_in_changed`, `unit_leased`, `unit_lease_undone`.

---

## PR 2: vendors and commissioning

### 5. Vendors

- A **company-wide vendor list**. Each vendor has a name (unique, case-insensitive), the trades
  they do (from `TRADE_ORDER`), a contact name, phone, email, and a note (up to 500 characters).
  The contact details are a business contact, not a login.
- Admins and PMs add and edit vendors. Only admins deactivate one. A deactivated vendor keeps its
  history and can't receive new work.
- Sample data and tests use made-up vendors with `example.com` emails.

### 6. Commissions

A **commission** is one vendor, one or more of a unit's tasks, and the vendor's **quote** for
those tasks. Vendors quote a job ("all the painting"), not a line, so a commission can cover
several tasks.

- **Who:** the unit's PM, while the unit is approved or in progress (rework tasks after a failed
  QA included). A task belongs to at most one open commission. A task with no commission shows
  "No vendor".
- **The plan cost** of a commission is what is **still left** of its tasks' lines' plan for that
  vendor's work (*builder's call*, so a second vendor can't be committed up to the full plan again):
  - *install only*: the line's labor (rate × quantity);
  - *supply and install*: the line's full supply-and-install price;
  - minus what was invoiced against commissions that no longer hold the work (cancelled or
    replaced). Each task's share is fixed when the commission is made.
  - **Rework tasks** after a failed QA have a plan cost of **0**: rework wasn't in the approved
    plan. A free fix by the same vendor (quote 0) commits at once, and any paid rework goes to the
    asset manager, including when rework is added to a commission that already exists: such a
    commission gets no headroom beyond its accepted price.
- **Quote at or under plan cost:** committed at once.
- **Quote over plan cost:** an `Approval` of kind `commission` goes to the asset manager's inbox,
  with the total = quote, `original_total` = plan cost, and "Quote over plan by $X". It's
  committed only when approved. **Approving raises the approved budget by the overage (owner's
  decision):** a new baseline with the same dates and budget + (quote − plan cost), written the way
  an approved change request writes one, which also restarts the slip and overspend alert history.
  So money the asset manager has accepted doesn't show as overspend. **The raise follows the
  commitment** (*builder's call*): a lower quote or a cancelled commission takes its raise back
  out in a new baseline, except what has already been spent above plan, and a revision only adds
  the difference from the version it replaces. If rejected, it's kept as rejected, and the PM can
  enter another quote or vendor. The PM never decides their own overage, and the inbox says what
  approving will do to the budget; a decision is refused if an invoice has moved that figure since
  the page was shown. A quote waiting for a vendor who was deactivated meanwhile can only be sent
  back.
- While a commission waits for the asset manager, the work can't be marked complete, the same
  rule as a pending change request.
- **Reassigning ("a different vendor")** means editing commissions:
  - Moving a task out of a commission, or changing its quote, saves a new version and runs the
    same check. The old version stays committed until the new one is committed. A version that
    keeps every task may use the price already accepted for them (plus the plan for tasks it
    adds); one that drops a task is held to the plan alone.
  - Cancelling a commission releases its tasks. Anything invoiced against it stays, and its
    committed amount becomes what was invoiced; anything billed after the cancel is accepted and
    flagged over quote.
  - Every change is logged with the vendor, the tasks, and the old and new quote.
- **The tracking page** shows each task's vendor and lets the PM commission several selected tasks
  at once.

### 7. Invoices and money

- A labor or supply-and-install invoice can be recorded **against a commission**. A
  supply-and-install invoice is stored as `materials`, as batch 3 stores that cost, so the cost
  kinds don't change. The amount is
  split across the commission's lines, filling each up to its share of the quote first (shares are
  in proportion to plan cost, the remainder goes to the last line), and stored as cost entries
  linked to the commission. Existing invoice rules stay: one reference per kind per unit, and
  in-progress or complete units only.
- **Invoiced above the quote** is flagged on the commission and the overview ("Invoiced $X over
  quote").
- **Committed** on the overview becomes signed POs plus committed commissions, plus what was
  invoiced on commissions the work was taken from.
- **Projected spend** (overview and daily run alike), per line, *builder's call*:
  - an install-only line keeps its planned materials, and its labor becomes its share of the
    commission's quote;
  - a supply-and-install line becomes its share of the quote;
  - in each case, the commission-linked invoices are used instead where they're higher, and money
    spent with a vendor the work was taken from is added;
  - a rework commission comes on top of the line's plan, never in place of it;
  - the existing `max(all cost entries, line total)` rule still applies on top.

**Migration 0009:**
- `vendors`;
- `commissions` (unit, vendor, quote, plan cost, status
  `pending | committed | rejected | cancelled | superseded`, approval id, the version it replaces,
  what it still adds to the budget, what had been invoiced when it was cancelled, created and
  decided by and at);
- `commission_tasks` (with each task's share of the plan when the commission was made);
- `cost_entries.commission_id`.

Approval kind `commission`.

---

## PR 3: task order and the admin summary

### 8. "Must finish before" links

- **Where:** the tracking page. The unit's PM picks, for a task, the tasks that must finish
  first, from the same unit. Tasks exist from approval, so links can only be added from then on.
- **The schedule rule:** a task starts after all its predecessors finish and after its materials
  arrive.
  - Its default predecessors are every task in the nearest earlier trade step that has tasks
    (today's order).
  - A PM link adds a predecessor. A link that **reverses** the trade order between neighbouring
    steps (paint after flooring) replaces the default edge between those two tasks only.
  - A reversal across steps that aren't next to each other (fixtures before paint, with flooring
    between) still loops through the step in between, so it's refused as a loop naming those
    tasks. *Builder's call:* this keeps one simple graph rule for every scheduler.
  - *As built:* the task moved ahead of its neighbour takes over the waits of the task it now
    comes before, so "floor before paint" still follows demolition and repairs.
  - A link that would make a loop is refused, naming the tasks in the loop. A link to a done task
    is kept but changes nothing, yet the loop check counts done tasks, so reopening one can't
    bring a stored loop to life. A change request that a stored reversal would turn into a loop
    is refused with a message saying a task-order link is in the way (no task ids).
- **Effect:** saving a link re-plans the unit's unfinished tasks at once. The baseline stays, so a
  link that lengthens the job shows up as slip. That's correct, because the plan got longer.
- **Everywhere that schedules uses the same rule:** approval, change requests (`check_schedule`),
  projections, and the daily run.
- **Limits:** 10 predecessors per task, 300 links per unit. Removing a link is allowed and logged.

### 9. Admin vendor summary

- **A Vendors page for admins.** One row per vendor: units with open work, open tasks, late tasks
  (planned finish passed and not done), blocked tasks, committed, invoiced, and over-quote. Each
  vendor opens a list of its commissions by unit. PMs see the vendor list for picking and editing,
  but not the cross-unit figures: they see only their own units.
- **The daily summary** (to admins) gains one line: vendors with late or blocked tasks, and how
  many. *As built:* the line is always printed ("0" when all is well), written by code; the model
  is given the count only, never the vendor names. Open work counts only on units that are
  approved or in progress, so a task left open on a finished unit is history, as in the overview.
- **Known gap (TD-045):** a link add or remove re-dates every unfinished task from today, so the
  late counts can drop to 0. The owner's call.

**Migration 0010:** `task_links` (unit, predecessor task, successor task, created by and at),
unique per pair.

---

## Left to the builder
- Copy, layout and CSS within the design tokens. The ASCII sketch is a guide, not a spec.
- How the overview's partials replace or trim the existing timeline and budget partials.
- Paging and sorting on the vendor and commission lists.
- Whether the dashboard labels are a column or a strip.
- Exact activity-log wording.

## Settled after the builder check
- **Owner:** the date checks stay on screen only (§3). An approved over-plan quote raises the
  approved budget (§6).
- **Builder's calls** (marked in place):
  - timeline status counts from work started;
  - "handover" defined (§3);
  - the plan cost is what's left of the plan, and rework is 0 (§6);
  - supply-and-install invoices stay `materials`, and projected spend is worked out per line (§7);
  - reversals across non-neighbouring steps are refused, and the moved task keeps the steps before its neighbour (§8);
  - the vendor line is always printed, and names never reach the model (§9).
