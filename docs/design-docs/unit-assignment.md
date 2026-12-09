# Unit assignment: people see their own units

Status: Accepted, shipped (PR #16) · Last updated: 2026-12-08 · Plan: [2026-12-08-unit-assignment.md](../exec-plans/completed/2026-12-08-unit-assignment.md)

## Intent

Today any signed-in staff member can open any unit. The owner wants each person's dashboard to be
their working dashboard: an admin sees every unit, everyone else sees only the units that are
theirs, "and not units of any other user or PM". The daily summary is team-level and for admins.

## Goals, non-goals, anti-goals

**Goals**

- Each unit has one project manager, one field inspector and one QA reviewer.
- A person sees, and acts on, only the units that are theirs by the rules below.
- The daily summary email goes to admins only. (Showing the dashboard section to admins only is
  already built.)

**Non-goals**

- More than one person per slot, teams, or hand-over history beyond the audit log.
- Emails or other notices to someone who has just been assigned.
- Changing which roles may open which screens. For example, an admin still cannot add photos, and
  gains no screen they cannot open today.
- Assigning from the command line, or several units at once.
- Guessing assignments for existing units from their history.

**Anti-goals**

- A unit that is hidden from a list but opens from a direct link, a photo URL or a download.
- A PM choosing who checks their own work, unless that PM is also an admin (see Who assigns).
- A page that reveals that another person's unit exists.

## Constraints

- A unit someone may not see answers exactly like a unit that does not exist (404). The role
  check comes first, as today, so a 403 never says that a unit exists.
- The existing separation rule stays: the QA reviewer is not the unit's PM and has not acted as
  its PM or marked its work complete.
- Roles and deactivation apply at once, as today.
- SQLite and PostgreSQL; an Alembic migration; no new dependency. The repo is public.

## Approaches

| Way | What it gives | What it costs | Decision |
|-----|---------------|---------------|----------|
| Assign people per unit | Every role gets a real "my units" list | Two new fields, a People box, someone has to assign | **Chosen by the owner** |
| Limit PMs only, using the PM a unit already has | No new data, much smaller | Inspectors and reviewers still see everything | Rejected by the owner |

## The rules the owner approved

### Who sees which units

| Role | Units shown |
|------|-------------|
| Admin | All units, with team figures and the daily summary |
| PM | Units where they are the PM |
| Field inspector | Units where they are the inspector |
| QA reviewer | Units where they are the reviewer |
| Asset manager | Units with an approval waiting, and ones they have decided |
| Leasing | Units ready to lease |

A person with several roles sees all of those together.

### Who assigns

- Each unit gets one PM, one inspector and one QA reviewer, in a new "People" box on the unit
  page.
- A PM who creates a unit becomes its PM.
- An admin or that PM picks the inspector.
- Only an admin picks the QA reviewer. An admin who is also that unit's PM may pick too (decided
  by the owner, 2026-12-08, so a team with one admin is never stuck). The audit log records who
  chose. The reviewer still cannot be that PM.

### Everything else

- A direct link to someone else's unit shows "Not found".
- Dashboard figures, the upload list and approvals cover only your units.
- The daily summary email goes to admins only. Alerts about one unit still go to its PM.
- Units with nobody assigned show only to admins.
- Admins still cannot add photos.
- This is its own pull request, after the testing-fixes work.

## Calls made in this design

These follow from the rules above; the owner has not been asked about each one.

### Data

- Two new nullable columns on `units`: the inspector and the QA reviewer. `pm_user_id` stays.
- No backfill. After the upgrade, inspectors and QA reviewers see nothing until they are
  assigned.

### What makes a unit visible

- A slot counts only while the person is active and still holds that role. The assignment stays
  stored, so the People box can show it as needing a replacement ("no longer active", "no longer
  holds the role").
- Asset manager: any approval on the unit with decision pending, or decided by them. A plan that
  was approved automatically does not count. An automatic approval stores the submitting PM as its
  decider, so the rule counts only a person's approve or reject.
- Leasing: a ready-to-lease unit gives the leasing view only (the leasing page and finished-work
  photos), never the unit page, as today.

### Acting needs the matching slot

Seeing a unit through one role does not let a person act on it through another.

| Action | Who, among those whose role allows it today |
|--------|---------------------------------------------|
| Upload photos, review issues, queue the Assessor or Planner | The unit's inspector or PM |
| PM actions (plan, POs, tracking, change requests, complete work) | The unit's PM |
| Decide QA | The unit's QA reviewer, still subject to the separation rule |
| Re-run QA | The unit's QA reviewer or PM |
| Decide an approval | Any asset manager except the requester (unchanged) |
| Retry a failed job | Admin or the unit's PM (unchanged) |

The rule "any PM may act on a unit that has no PM" is removed from both the screens and the
services. A unit with no PM waits for an admin to assign one.

### Changing assignments

- Only an admin changes the PM or the QA reviewer. An admin or the unit's PM changes or clears the
  inspector.
- The person chosen must be active and hold the role. People who share a name are listed with their
  email, so they can be told apart.
- A QA reviewer who is the unit's PM, was its PM before a change in the People box, has acted as
  it or marked its work complete is refused. So is making the current reviewer the PM.
- Each change is written to the audit log with the person before and after, which is how a former
  PM is known. A save that changes nothing writes nothing.
- A change takes effect on the next request. Work already queued still runs.

### Screens

- People box, below the unit header. Someone who may change a slot gets a list to pick from; others
  see the name or "Not assigned".

  ```
  People
  Project manager   <name>
  Field inspector   [ choose ▾ ]
  QA reviewer       Not assigned (an admin chooses)
                    [ Save ]
  ```

- Dashboard: counts, budget, pending decisions, at-risk and completed-yesterday figures, the table
  and the filter choices all come from the visible units. With none, a non-admin reads "No units
  are assigned to you yet."
- Admins also get a "Needs people" filter and a marker in the table for units that are not ready
  to lease and have an empty slot, or a person who no longer counts. This is how a unit waiting for
  a QA reviewer is found.
- Upload picker and the PO list: visible units on which the person may act.
- Leasing page: leasing and admin see every ready unit; a PM or asset manager sees the ready units
  visible to them.
- Media: full media needs the unit to be visible through a working role or admin; otherwise a
  leasing user gets finished-work photos of a ready unit; otherwise 404.
- Creating a unit with a code that is already taken still says so.
- An asset manager who decides an approval another has just decided still gets today's "already
  decided" answer, not "Not found". It names no unit.

### Email

- Daily summary: active admins.
- An alert for a unit with no active PM goes to the admins, with the note reworded to match
  (today it goes to the asset managers, who may not be able to open the unit).
- Asset managers and PMs stop receiving the daily summary.

## Left to the builder

- Where the one visibility rule lives and how lists query it. It must be one rule that every route
  uses, not a copy per screen.
- The route that saves the People box, and its markup within [DESIGN.md](../DESIGN.md).
- Tests. At the least: for every route that names a unit or one of its files, a person with the
  right role but not assigned gets 404; a new unit route without that case fails the suite.
