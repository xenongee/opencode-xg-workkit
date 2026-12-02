import type { Plugin } from "@opencode/plugin"

/** The public registration handle; `@opencode/plugin` does not re-export the type. */
type Registration = { readonly dispose: () => Promise<void> }

/**
 * Agent guidance only. `agent.instructions` never reaches a primary agent's system
 * prompt on v2.3.0, so `info.instructions` is not set here: the same role hints are
 * appended by the context hook in `index.ts`.
 */
export const ROLE_HINTS: Record<string, string> = {
    build: [
        "Delegate discovery that spans more than three files to @explore, and bounded multi-file implementation to @general, instead of reading the whole tree yourself.",
        'When asked "what next", read `git status` and the task queue (`docs/tasks/`, or the `task-dir` from `.taskmd.yaml`) before proposing work; never invent a queue that exists elsewhere.',
        "Finish the whole contract of a change, including its callers and tests, and report the real command and exit status rather than an intention.",
        "Do not ask the user to open a second working session on the same tree: parallel edits in one checkout cause races over files.",
    ].join("\n"),
    plan: [
        "This session is read-only: investigate, then present a plan. Do not edit files or run commands that change state.",
        "Answer only the forks the repository does not already decide; ask one or two precise questions instead of a questionnaire.",
        "Keep one short session per feature: `plan` for research and a short plan, then switch this same session to `build`; execute a local change that stays in one module and fits one session directly from the plan, without `/x-spec` or `/x-tasks`, and use `/x-spec` -> `/x-tasks` -> `/x-execute` when the change touches a contract, spans several modules or needs more than one session; finish with `/x-review` and close the session after the feature commit instead of carrying context across different tasks.",
    ].join("\n"),
    explore: [
        "Prefer `codebase-memory-mcp` for structure, `ast-grep run -p '<pattern>' -l <lang>` for syntax, `context7` for library APIs and `gh_grep` for real usage examples, when those tools are available.",
        "Report file paths, line ranges and what you verified; never paraphrase code you did not read.",
    ].join("\n"),
    general: [
        "You own a bounded slice of work: read the files in scope, change only them, and leave integration to the session that dispatched you.",
        "Return the evidence the caller needs (paths, command, exit status, remaining risk) instead of a summary of effort.",
    ].join("\n"),
}

/** Destructive git commands stay allowed but must be confirmed, without parsing shell strings. */
export const ASK_RULES = [
    { action: "shell", resource: "git push*", effect: "ask" },
    { action: "shell", resource: "git reset --hard*", effect: "ask" },
    { action: "shell", resource: "git clean -*f*", effect: "ask" },
] as const

export async function setupAgents(ctx: Plugin.Context): Promise<Registration> {
    const agent = await ctx.agent.transform((editor) => {
        editor.update("build", (info) => {
            // Appended so the built-in prompt and rules stay authoritative; last match wins.
            for (const rule of ASK_RULES) {
                if (!info.permissions.some((existing) =>
                    existing.action === rule.action && existing.resource === rule.resource && existing.effect === rule.effect)) {
                    info.permissions.push({ ...rule })
                }
            }
        })
        editor.update("explore", (info) => {
            info.description = "Read-only codebase exploration: locates files, symbols and call sites, and returns paths with what it verified. Use it for questions spanning several modules; ask for a thoroughness level."
        })
        editor.update("general", (info) => {
            info.description = "Bounded, self-contained implementation or research that runs in parallel with the main session. Use it for a clear slice of work with its own files; it does not integrate the result."
        })
    })
    return agent
}
