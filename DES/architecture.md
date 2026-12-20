# Workspace removal policy (main sessions)

Decided 2026-12-19 (chat thread "Hermes Serenity").

## The rule

A main session's workspace tree is removed from the managed area only when the
gateway itself disposes of the session, or when the user explicitly retires it.
Nothing else — in particular, no time-based idle sweep, and never a
detach/finalize event — may remove or mark a main-session workspace.

## Triggers (authoritative list)

1. **Session deleted** (`hermes sessions delete`) — the conversation row, its
   messages, its local lineage, its recursive delegate children, and its
   retained media are removed in one upstream transaction; the ids are retired
   permanently. The workspace tree must go with it.
2. **Session pruned** (`hermes sessions prune`) — bulk delete of *ended*
   sessions by age/filters, same upstream machinery as delete. Default skips
   archived and pinned sessions. Whatever prune removes, the workspace goes too.
3. **Session archived** (`hermes sessions archive`, or the gateway's
   configured **auto-archive** — both set the same stored flag and count as
   authoritative: the user set auto-archive up, so an idle-archive is an
   external trigger by consent, 90 days by default here). Soft-hide upstream;
   no data deleted. The workspace tree is removed, but the ledger keeps the
   row so the binding history survives. Archive is *resumable* upstream and
   we accept that: an un-archived session whose tree was removed simply mints
   a fresh one on its next workspace use — the full-id naming makes the
   re-mint deterministic, and the dirty guard guaranteed nothing unique was
   in the old tree (decided 2026-12-19).
4. **Explicit retire** — the user (or the session itself, on request) runs the
   plugin's retire verb for that workspace. User intent always wins.

**Pinned sessions (verified upstream)**: pin is a durable keep flag the
gateway already honors — prune excludes pinned by default, auto-archive
excludes pinned by default, bulk archive skips them, and the orphan/stale
sweeps spare them. The only paths that still dispose of a pinned session are
an explicit single `sessions delete` (extra "(this session is PINNED)"
confirmation) or a deliberate `--include-pinned` override — both explicit
user intent. Treeps therefore implements **no separate pinned shield**: the
protection is inherited, and what leaks through it should.

**Rebinding is not a removal trigger** — it is recorded membership (below).

## Non-triggers (explicitly)

- **Detach / finalize** — TUI websocket disconnects, gateway SIGTERM shutdowns,
  `/new` boundaries, session resets. These pause a session; the gateway keeps
  the row resumable. Treeps must treat these as *not death*. (This is the
  mass-stamper bug: `_on_session_finalize` stamps `session_ended_at` on
  paused-but-live sessions.)
- **Idle age** — a workspace that has simply not been touched in N days is not
  a removal candidate for main sessions. Main-session trees live until an
  authoritative trigger fires.
- **Child workspaces** — out of scope here; children have their own lifecycle
  (subagent stop / reclaim) and their own rules.

## Open questions

- Does the gateway emit `on_session_delete` (it is a valid hook name) per
  session on bulk paths too (prune, export `--delete-after-verified`), or only
  for single delete? Prune runs offline-capable; if no hook fires, the plugin
  must reconcile against state.db (missing rows = removed sessions) rather
  than rely on events.
- Archive is a flag flip, not a lifecycle event — detection is necessarily a
  reconciliation read (`archived` column), not a hook. (Deliberate archive
  additionally fires `on_session_delete` with reason "archive"; auto-archive
  fires nothing, so the reconciler read is the authoritative detector for both.)
- ~~When a session rebinds to a different workspace, the abandoned tree becomes
  unheld; decide whether that is a removal trigger or drift to report.~~
  Resolved 2026-12-19: rebinding is **not** a trigger; it is recorded
  membership. See "Membership vs current binding" below.

## Dirty-tree guard (pre-deletion, always)

No trigger — deliberate or automatic — may delete a worktree that still holds
unsaved work. Before any removal:

- **Check — the full dirty definition**: a tree is dirty when *any* of:
  - tracked working-copy changes (git: uncommitted; jj: non-empty `@` description or modified files),
  - **any untracked, non-ignored file** — a clean `git status` says nothing
    about files git never saw (`.env` secrets, local notes, session dumps);
    they count as dirty,
  - commits not pushed anywhere the wider repo knows about (incl. local-only
    branches/bookmarks),
  - the directory is not a vcs checkout at all (plain workspace — no clean
    concept, so held),
  - the check itself errors (vcs missing, repo corrupt).
- **Hold, don't delete**: a dirty tree is held and reported as drift
  (`worktree_dirty_hold`) with the reason; removal waits for the user (or the
  owning session, if alive) to commit/push or explicitly retire it.
- **Fail-closed**: see the check definition — every unknown counts as dirty.
  A held tree is the failure mode, never a lost one.

This guard is what makes auto-archive safe as an external trigger: the user
consented to the trigger, the guard protects the content.

## Teardown mechanics (vcs-aware, always)

Never a plain `rm`. Removing a worktree by hand leaves debris in the parent
repo: git worktree metadata, the session's branch, and — in colocated jj
repos — jj's workspace tracking.

- **Sequence**: dirty check → `git worktree remove` (or the jj equivalent)
  from the parent repo → delete the session's branch → stamp the ledger row
  removed.
- **Safe by construction**: unpushed commits already hold the tree as dirty,
  so a tree reaching teardown holds nothing local — branch deletion cannot
  lose work.
- **Idempotent**: metadata already gone → finish the directory and the ledger
  row; re-running a completed teardown is a no-op.
- **Partial failure** (worktree remove refuses, lock, vcs error) → hold the
  tree and report drift (`worktree_teardown_hold`), same fail-closed posture
  as the dirty guard.

## External directory bindings

An external bind (a directory the plugin did not mint — the `pylon-main`
class) is never removed by any trigger: **we don't own what we didn't
create.** No delete/prune/archive/retire cascade touches it.

- Removal verbs refuse external paths — teardown only ever applies to managed
  trees minted by the creation path.
- An external dir whose binding sessions are all gone is reported as drift
  (`external_dir_abandoned`) — the user decides what happens to their own
  directory, not the plugin.
- Binding an external dir records it in the ledger with `mode=external`; the
  membership and naming rules above apply to *created* worktrees only.

## Subagent (child) workspaces

Children exist to serve one dispatch. The removal trigger is **the run ending**
(`subagent_stop` — success, failure, or kill), plus the dirty guard and
explicit retire. The parent session's own fate is irrelevant to the child:
the child is almost always gone long before the parent.

- **Creation base**: a child diverges from the **parent's working-copy
  commit**, not trunk — tracked *and* untracked files, because jj snapshots
  every non-ignored file into the working-copy commit.
- **Fail-closed base (fix, 2026-12-19)**: when the parent's working-copy
  commit cannot be read, child creation must **refuse** — never silently fall
  back to trunk. A child silently based on trunk is a child working against
  the wrong state, which is worse than no child.
- **Ignored files** (decided 2026-12-19): **do NOT copy.** Ignored means
  intentionally untracked — secrets, build junk, large artifacts — and
  copying them multiplies secret sprawl across trees. Instead the creation
  result *reports* which ignored files exist in the parent, so the parent
  knows exactly what did not propagate and can pass a value explicitly when a
  child genuinely needs one.
- `continue` on a finished child resurrects its conversation — if its tree
  was already removed, it re-mints (same rule as archive-resume on mains);
  re-mint is idempotent (full-id name), so a `continue` racing an in-flight
  teardown just gets a fresh clean tree. Teardown fires after the child's
  result is delivered, which `subagent_stop` already guarantees.

### Interaction rules (decided 2026-12-19)

- **No ad-hoc git trees for treeps-bound children.** The `hermes-subagent/*`
  git-worktree convention creates trees *inside the parent's tree*: invisible
  to the ledger and polluting the parent's dirty check (an untracked directory
  reads dirty forever). For a treeps-bound child, the treeps child workspace
  **is** the isolation — deterministic `child:` slug, jj, parent's
  working-copy commit as base (strictly better than a fresh git worktree off
  a branch: it carries the parent's untracked files too). The convention
  stays only for children with no treeps binding.
- **Orphan sweep is the backstop, not the trigger.** `subagent_stop` decides;
  a child whose stop was missed (gateway killed mid-run, hook lost) is caught
  by reconciliation when the gateway's orphan sweep closes its row upstream —
  same authority, slower, exceptional case only. Never a 90-day floor on
  cleanup.

Open: whether the parent's gitignored files (`.env`, local config) should be
copied into a child on creation — an explicit opt-in step, never implicit.

## Membership vs current binding

Today the bindings row is a single upserted pointer per session: rebinding
overwrites it, and the previous workspace link is lost. That is a defect for
this policy — removal decisions need the *set* of workspaces a session ever
used, and the *set* of sessions a workspace ever served. Split it:

1. **currentlyBound** — the existing binding row: one per session, the live
   pointer to the workspace it is working in *now*. Overwritten on rebind.
2. **belongsTo** — an append-only membership table
   (`session_id, repo, slug, first_bound, last_bound`): every workspace a
   session has ever bound, never overwritten, only appended and updated.

**Hard invariant — one worktree, one session, forever.** Two sessions must
never be bound to the same worktree. Ever. And no handoff: **only the session
that created the worktree may ever write to it** — no other session may bind
or adopt it, not even after the creator ends. The binding path refuses any
bind to a tree created by a different session (fail-closed, both identities
named in the refusal), and reconciler reports violations as drift class
`worktree_double_bind`.

Consequences:

- Ownership is set at creation and permanent: the answer to "who owns this
  tree" is exactly one name, from creation to removal.
- A workspace is removed when its **creating session** hits an authoritative
  trigger (delete/prune/archive/retire). Nothing else can release it.
- A creator that rebinds elsewhere abandons its old tree — frozen, untouched
  by any other session — until the creator's own trigger fires. It is
  reported drift (membership row with no current pointer), never adopted.
- The two markers also separate the questions "where am I working" (pointer)
  from "what is mine" (history): membership records the creator and every
  point-in-time fact, but adoption is not among them.

**Membership end-reason (decided 2026-12-19: yes — record the why).** Membership rows carry an
end-reason (retired / archived-with / deleted-with / abandoned-on-rebind),
written by the same code path that stamps the end. A tree's removal decision
and its audit trail then come from one row.

## Gate modes (decided 2026-12-20)

The gate is the enforcement layer for everything in this note; it has three
modes per session, and each mode seals one bypass:

- **Unresolved (unbound)** — the gate already blocks the mutating tool set
  until a workspace exists (existing behaviour, kept). No changes.
- **`chatting`** — mutating tools are **capability-blocked**: terminal
  (wholesale — parsing shell strings to separate a quick `ls` from
  mutations is a leaky sieve), `execute_code`, `write_file`, `patch`,
  `browser_exec`, `computer_use`, `cronjob_manage`, `process_manage`. The
  block message routes to `ws_new`. Reads stay available via the dedicated
  read-only tools (`read_file`, `search_files`) — the "read-only diagnosis
  is never gated" principle survives.
- **`repo`** — mutating calls are **confined to repo roots**: a call whose
  target (or terminal workdir) falls under a repo root *other than the
  bound workspace* is blocked; scratch, `/tmp`, and hermes home stay
  allowed. `ws_new` and the treeps tools are exempt — the sanctioned rebind
  route (abandoned-on-rebind through the membership ledger). Rebinding to
  another repo's worktree therefore stays a first-class `ws_new` away,
  never a raw `git worktree` away.

**Honest limit**: parameter-level checks are airtight; free-form shell
strings are best-effort even with root scoping. A true seal needs a sandbox
(future work, explicitly out of scope here).

Design check: see "Design check — gate extension" below (TreepsGate.tla).

## Legacy cleanup — by hand

Existing state that violates this policy is **not migrated automatically**;
it is cleaned by hand, once, with evidence saved (delete-over-backfill rule):

- legacy tree names (6-char slugs, ad-hoc names like `pylon-main`),
- the wrongly-ended live binding rows (stamped by the finalize bug),
- leftover probe rows and other known debris.

## TODO

1. Fix the mass-stamper: `_on_session_finalize` must stop stamping
   `session_ended_at` on paused-but-live sessions (detach is not death).
   **Done** — PR #84 (merged 2026-12-19); deployed 2026-12-20 with the
   gateway restart.
2. Deploy #82 (`on_session_end`) + gateway restart. **Done** — live checkout
   moved to `4223b89` and the gateway restarted 2026-12-20 02:20.
3. Un-stamp the wrongly-ended live bindings (hand repair, evidence saved).
   **Done 2026-12-20** — 21 rows (the stamper kept firing until the restart),
   backup at `~/.hermes/cache/scratch/data.db.bak-unstamp-20261220`.
4. Hand-clean legacy trees and rows. **Partly done 2026-12-20** — the six
   `/tmp` probe rows deleted (152 rows remain); the 90 dead-path rows are
   audited and awaiting the user's go. External bindings are hands-off.
5. Implement membership table with end-reason + currentlyBound split.
   **Done** — PR #90 (merged 2026-12-19).
6. Implement creation-side rules: creator-forever invariant, full-id naming,
   fail-closed child base, ignored-files report. **Done** — PR #88
   (merged 2026-12-19).
7. Implement triggers: `on_session_delete` (delete/prune/archive) +
   reconciliation against state.db as safety net. **Done** — PR #89
   (merged 2026-12-19).
8. Implement dirty guard + vcs-aware teardown for managed trees. **Done** —
   PR #87 (merged 2026-12-19).

Post-audit TODOs 9–18: **all done** via PRs #84–#90 (see the audit section
below for what each was).

Gate TODOs (decided 2026-12-20, chat thread):

19. **Chatting-mode capability block.** While a binding is in `chatting`
    mode the gate refuses the mutating tool set — terminal (wholesale;
    parsing shell strings to separate a quick `ls` from mutations is a
    leaky sieve), `execute_code`, `write_file`, `patch`, `browser_exec`,
    `computer_use`, `cronjob_manage`, `process_manage` — with a block
    message routing to `ws_new`. Reads stay available via the dedicated
    read-only tools (`read_file`, `search_files`), preserving the
    "read-only diagnosis is never gated" principle.
20. **Repo-mode path confinement (repo roots only).** For a bound session,
    mutating tool calls whose target (or terminal workdir) falls under a
    repo root **other than the bound workspace** are blocked; scratch,
    `/tmp` and hermes home stay allowed. `ws_new` and the treeps tools are
    exempt — the sanctioned rebind route (abandoned-on-rebind through the
    membership ledger). Honest limit: parameter-level checks are airtight,
    free-form shell strings are best-effort even with root scoping — a true
    seal needs a sandbox (future work, out of scope).

## Design check (TLA+ / TLC, 2026-12-19)

Spec: `~/.hermes/cache/scratch/treeps-lifecycle/TreepsLifecycle.tla` — the
binding/membership lifecycle of this note as a state machine (bind, abandon,
dispose, stamp-end, finalize, teardown, dirty), with three guard switches to
flip between the design and the current code.

**Invariants** (checked, 2 sessions × 2 trees, bounded):

- `OneLiveHolder` — at most one live binding per tree.
- `EndImpliesDisposed` — an end stamp implies gateway disposal.
- `TreeAliveWhileCreatorAlive` — nothing but the creator's authoritative
  end removes a tree.
- `DirtyTreeNeverRemoved` — no removal of a dirty tree.

**Outcomes:**

- **Design guards ON**: all four invariants hold (4,197 states, depth 11,
  no violation found within bounds).
- **Current code (finalize stamps death)**: `EndImpliesDisposed` violated
  in ≤ 4 steps (the mass-stamper), and with teardown reachable from the fake
  stamp, `TreeAliveWhileCreatorAlive` violated — the model's recipe for the
  gc-eats-a-live-tree failure mode.
- **Current code (retire ignores dirty)**: `DirtyTreeNeverRemoved` violated
  (780 states to the counterexample).
- **Notable negative result**: with the creator-forever guard on, the
  separate double-bind check is *redundant* — the second session can never
  bind a tree whose creator differs. The real picker bug is silent
  abandonment (drift), not double occupancy; the guard that matters is
  creator-forever on the bind path, plus drift reporting for abandoned
  trees.

Bounds: 2 sessions, 2 trees, no external-delete or membership end-reason
data modelled — bounded model check, "no violation found", not a proof.

## Design check — gate extension (TLA+ / TLC, 2026-12-20)

Spec: `~/.hermes/cache/scratch/treeps-lifecycle/TreepsGate.tla` — extends
the lifecycle spec with the gate state machine (`unbound` / `chat` / `repo`),
a mutating `Attempt`, an unsanctioned `RawWorktree` creation, and two guard
switches (`GuardChatCapability` = TODO 19, `GuardRepoRootConfine` = TODO 20).
The original four invariants are still checked, plus two new ones:

- `ChatNeverMutates` — a chatting session never executes a mutating call.
- `TreesOnlyViaBind` — every tree is a treeps-minted tree; raw
  worktrees/clones never come into existence outside the mint path.

**Outcomes** (2 sessions × 2 trees, bounded):

- **Both guards ON**: all six invariants hold (10,855 states, depth 11).
- **`GuardChatCapability` off** (today's code): `ChatNeverMutates` violated
  in ≤ 5 steps — a chatting session executes a mutating call.
- **`GuardRepoRootConfine` off** (today's code): `TreesOnlyViaBind` violated
  in ≤ 5 steps — a repo-mode session creates a raw tree outside treeps.

Free-form shell strings are modelled as atomic actions; the model says the
guards close the modelled bypasses, not every shell escape (see TODO 20's
honest limit). Bounded check, "no violation found", not a proof.

## Code misalignments (audit 2026-12-19)

Sweep findings beyond the TODO above — each is a to-do:

9. **`ws_rename` must die** (HIGH). tools.py:375-384 + store.py:549-587:
   any session can rename any workspace to any slug; no ownership check, no
   derivation check. The naming section makes renames impossible by
   construction — remove the tool or reduce it to a no-op that explains the
   policy.
10. **Reconcile mislabels externals**: reconcile.py:126-131 reports every
    external binding as `orphan_binding` (externals carry slug=dirname with
    no workspaces row); `external_dir_abandoned` is never emitted. Split the
    class.
11. **Finalize has no set-once guard** (__init__.py:148 — overwrites an
    existing end stamp, unlike `_on_session_end`). Fold into TODO 1: finalize
    stops stamping death entirely, so this disappears with it.
12. **Rebinding erases the end record**: every bind path builds a fresh state
    dict and `write_binding` upserts `session_ended_at` (db.py:1183), so a
    re-minted/rebound session silently clears its stamp. Bind paths must
    preserve `session_ended_at` (and, with TODO 5, the end-reason).
13. **Teardown is plain rm** (retire.py:127-140): `jj workspace forget` +
    `shutil.rmtree(ignore_errors=True)` then unconditional row deletes —
    errors swallowed, no branch deletion, no `worktree_teardown_hold`.
    Also child reclaim (retire.py:567-600) deletes a *dirty* child tree and
    plain-dir branches skip the dirty check entirely.
14. **`vcs.dirty()` reads clean on failure** (vcs.py:326-341): a non-repo or
    broken checkout makes `git status` exit non-zero with empty stdout —
    unchecked returncode → empty lines → "clean". Fail-closed requires
    treating non-zero exit as dirty.
15. **gc retires main workspaces on the stamp** (gc.py:256-316, 361-403):
    tier1 = "all bound sessions have session_ended_at" + clean + pushed —
    exactly the mass-stamp-fed sweep the policy forbids. gc must not be a
    removal path for mains at all (children only), or must require an
    authoritative trigger from TODO 7.
16. **`_bind_local` double-binds** (telegram_picker.py:344-355): no
    detach-previous check (unlike tools._detach_previous) — a session
    tapping the picker twice claims two trees and abandons the first
    silently. Refuse per the one-worktree-one-session invariant.
17. **`prepare` copies `.env` by default** (prepare.py:102-145, 242):
    ws_new copies gitignored files (default `[".env"]`) into new workspaces
    — contradicts the ignored-files decision. Replace with the
    report-not-copy behaviour (finding: no such report exists anywhere).
18. **Ignored-files report absent** from childspace/creation results —
    part of TODO 6, but call it out: nothing enumerates parent ignored
    files today.

## Worktree naming (strict)

The slug is not a choice; it is derived, and the creation path enforces it:

- **Shape**: `<repo>-<full creating session id>` — always, no exceptions
  (decided 2026-12-19: full id, not the 6-char suffix — the tree name must be
  self-describing: `ls` alone tells you who owns it, no db lookup). The name
  follows the session id, never the title; a title change must never rename a
  tree (renaming would also break the creator-owns rule's audit trail).
- **Minted, not supplied**: the name is computed by the creation path
  (`sanitize_slug` on the repo name + the full session id). A caller-supplied
  slug is refused — there is no API surface for naming a tree yourself.
- **Uniqueness by construction**: the full session id is globally unique, so
  repo + creator id can never collide with another session's tree; a same-session
  re-bind reuses the session's own name only when the original tree is already
  removed — otherwise the bind is refused.
- **Reserved namespaces stay reserved**: `child:` prefix and any other
  reserved marker are rejected for main worktrees.
- Reconciler drift class `worktree_bad_name` for any managed-tree directory
  whose name does not parse as `<repo>-<full session id>` (modulo legacy rows
  recorded before this policy).
