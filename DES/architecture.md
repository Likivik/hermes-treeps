# Workspace lifecycle policy (main sessions)

The desired end state for hermes-treeps workspace management. Everything in
this note is implemented and enforced by the plugin; the design checks at the
end record why the rules are sound.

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
   in the old tree.
4. **Explicit retire** — the user (or the session itself, on request) runs the
   plugin's retire verb for that workspace. User intent always wins.

**Detection — events plus reconciliation.** `on_session_delete` is the fast
path (it fires for single delete and for deliberate archive, with the
reason). Auto-archive and any missed or offline bulk path fire nothing, so the
authoritative backstop is a reconciliation read against the gateway's state
(missing or archived session rows), reported as drift (`binding_session_gone`,
`binding_session_archived`). Either signal alone is sufficient; neither is
required to be complete.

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
  the row resumable. Treeps treats these as *not death* — no end stamp, no
  teardown, ever.
- **Idle age** — a workspace that has simply not been touched in N days is not
  a removal candidate for main sessions. Main-session trees live until an
  authoritative trigger fires. gc is therefore not a removal path for mains
  at all (children only, below).
- **Child workspaces** — out of scope here; children have their own lifecycle
  (subagent stop / reclaim) and their own rules.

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
  directory, not the plugin. It is never mislabelled as an orphan binding.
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
- **Fail-closed base**: when the parent's working-copy commit cannot be read,
  child creation **refuses** — never silently falls back to trunk. A child
  silently based on trunk is a child working against the wrong state, which is
  worse than no child.
- **Ignored files — do NOT copy.** Ignored means intentionally untracked —
  secrets, build junk, large artifacts — and copying them multiplies secret
  sprawl across trees. Instead the creation result *reports* which ignored
  files exist in the parent, so the parent knows exactly what did not
  propagate and can pass a value explicitly when a child genuinely needs one.
- `continue` on a finished child resurrects its conversation — if its tree
  was already removed, it re-mints (same rule as archive-resume on mains);
  re-mint is idempotent (full-id name), so a `continue` racing an in-flight
  teardown just gets a fresh clean tree. Teardown fires after the child's
  result is delivered, which `subagent_stop` already guarantees.

### Interaction rules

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

## Membership vs current binding

The binding state is split into a live pointer and an append-only history:

1. **currentlyBound** — the binding row: one per session, the live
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

**Membership end-reasons are recorded** (retired / archived-with /
deleted-with / abandoned-on-rebind), written by the same code path that
stamps the end. A tree's removal decision and its audit trail then come from
one row. **A rebind preserves the end state**: writing a new binding for a
session never clears an existing end stamp or end-reason — only an explicit
authoritative supersede may.

## Gate modes

The gate is the enforcement layer for everything in this note; it has three
modes per session, and each mode seals one bypass:

- **Unresolved (unbound)** — the gate blocks the mutating tool set
  until a workspace exists. No changes from the original behaviour.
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

## Worktree naming (strict)

The slug is not a choice; it is derived, and the creation path enforces it:

- **Shape**: `<repo>-<full creating session id>` — always, no exceptions.
  The full id, not a 6-char suffix — the tree name must be self-describing:
  `ls` alone tells you who owns it, no db lookup. The name follows the
  session id, never the title; a title change must never rename a tree
  (renaming would also break the creator-owns rule's audit trail — there is
  no rename verb at all).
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
  whose name does not parse as `<repo>-<full session id>`.

## Legacy state

State predating this policy is **never migrated automatically**: it is cleaned
by hand, once, with evidence saved (delete-over-backfill — no backfills, no
invented history).

## Design verification (TLA+ / TLC)

Two bounded model checks validate the rule set. Both are "no violation
found" within their bounds, not proofs; specs live in
`~/.hermes/cache/scratch/treeps-lifecycle/`.

### Lifecycle (`TreepsLifecycle.tla`, 2026-12-19)

The binding/membership lifecycle as a state machine (bind, abandon, dispose,
stamp-end, finalize, teardown, dirty), with guard switches to flip between
the design and the pre-policy code.

Invariants (2 sessions × 2 trees, bounded): `OneLiveHolder` — at most one
live binding per tree; `EndImpliesDisposed` — an end stamp implies gateway
disposal; `TreeAliveWhileCreatorAlive` — nothing but the creator's
authoritative end removes a tree; `DirtyTreeNeverRemoved` — no removal of a
dirty tree.

- **Design guards ON**: all four invariants hold (4,197 states, depth 11).
- **Pre-policy code (finalize stamps death)**: `EndImpliesDisposed` violated
  in ≤ 4 steps, and with teardown reachable from the fake stamp,
  `TreeAliveWhileCreatorAlive` violated — the model's recipe for the
  gc-eats-a-live-tree failure mode.
- **Pre-policy code (retire ignores dirty)**: `DirtyTreeNeverRemoved`
  violated (780 states to the counterexample).
- **Notable negative result**: with the creator-forever guard on, the
  separate double-bind check is *redundant* — the second session can never
  bind a tree whose creator differs. The real picker bug is silent
  abandonment (drift), not double occupancy; the guard that matters is
  creator-forever on the bind path, plus drift reporting for abandoned
  trees.

### Gate modes (`TreepsGate.tla`, 2026-12-20)

Extends the lifecycle with the gate state machine (`unbound` / `chat` /
`repo`), a mutating `Attempt`, an unsanctioned `RawWorktree` creation, and
two guard switches (chat capability block, repo-root confinement). All six
invariants — the four above plus `ChatNeverMutates` (a chatting session
never executes a mutating call) and `TreesOnlyViaBind` (every tree is a
treeps-minted tree; raw worktrees never appear outside the mint path) — are
checked together.

- **Both guards ON**: all six invariants hold (10,855 states, depth 11).
- **Chat capability off** (pre-policy code): `ChatNeverMutates` violated in
  ≤ 5 steps.
- **Repo-root confinement off** (pre-policy code): `TreesOnlyViaBind`
  violated in ≤ 5 steps.

Free-form shell strings are modelled as atomic actions; the model says the
guards close the modelled bypasses, not every shell escape (see the gate's
honest limit).
