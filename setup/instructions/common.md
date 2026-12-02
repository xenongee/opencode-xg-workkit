## Engineering

- Map module boundaries, data flow and rules that must hold before editing behavior; inspect callers, configuration, schemas and relevant checks, not only the target function.
- Change a contract together with every affected consumer and migration; distinguish an intentional compatibility break from a missed caller.
- Reproduce the failure and fix its root cause. Do not hide broken trusted contracts behind empty exception handlers, silent fallbacks or another local retry.
- Name consequential assumptions before relying on them; when ambiguity changes the architecture or outcome, ask one or two precise questions before coding.
- Validate network, filesystem, CLI and external-API inputs at trust boundaries; reject invalid state before side effects rather than spreading defensive branches through trusted code.
- Keep secrets out of prompts, output, logs, receipts, memory and commits. Read credentials only through an explicitly authorized private workflow; report variable names and counts, never their values.
- Make writes and external effects idempotent and safe to retry; coordinate writers, preserve manual changes, and account for partial publication without promising a rollback that does not exist.
- Edit the source of truth rather than generated artifacts; preserve the project's established mechanisms and remove dead paths instead of maintaining parallel implementations.
- Comment only a non-obvious why, rule or trade-off; keep unrelated cleanup and speculative flexibility outside the requested scope.
- Converge after the last change: compare the integrated diff with the original goal, remove accidental edits, run the relevant check on that exact state, and separate verified results from remaining assumptions.
- Propose a short spec first only when the change touches a contract, spans several modules or needs more than one session: `/x-plan` for an approach, `/x-spec` for a written spec, even when the user says "just do it"; implement small, well-scoped fixes immediately without a planning detour.
- Never run a blind `/init` and keep the project `AGENTS.md` short: link to deeper documents instead of inlining them, so context stays progressive.
- Isolate parallel or risky work in a worktree: inside OpenChamber use `session.moveToWorktree`, in a plain CLI checkout use `git worktree` together with the `git-workflow-and-versioning` skill if available, and never create one unrequested.
- Report test evidence as the real command and its exit status on the final state, not a summary of intent.
- Communicate in the user's language in plain words, without the internal jargon of prompts or skills; before asking about a decision, describe in 2-3 sentences what you found in the code, and ask at most 2-3 questions per round (this rule outranks any skill that asks to ask everything at once).
- Stage only the specific paths of the task (`git add <paths>`); never use a blind `git add .` or `git add -A` without a direct user instruction.
