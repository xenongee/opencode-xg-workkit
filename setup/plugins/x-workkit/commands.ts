import type { PromptInput } from "@opencode/schema/prompt-input"
import type { Plugin } from "@opencode/plugin"
import { clearFrame, dropFrame, writeFrame } from "./frame.ts"

/** The public registration handle; `@opencode/plugin` does not re-export the type. */
type Registration = { readonly dispose: () => Promise<void> }

/** What a command's `execute` receives; `@opencode/plugin` does not re-export that type either. */
type CommandInvocation = {
    readonly sessionID: string
    readonly prompt: PromptInput.Prompt
    readonly delivery?: "steer" | "queue"
}

/**
 * Five thin commands. Each one is a prompt, not an implementation: it tells the
 * current agent what to read, which tools to prefer when available, and where to
 * stop. `AGENTS.md` stays the source of durable rules.
 */
interface Command {
    name: string
    description: string
    prompt: (argument: string) => string
}

/** `/x-execute done` releases the frame instead of starting a new one. */
const RELEASE = new Set(["done", "close", "off", "clear", "stop"])

const PHASE_COMMANDS = new Set(["x-plan", "x-spec", "x-tasks", "x-review"])
const WRITE_COMMANDS = new Set(["x-spec", "x-tasks"])

export function isRelease(argument: string): boolean {
    return RELEASE.has(argument.trim().toLowerCase())
}

function readOnlyNotice(commandName: string, raw: string): string {
    const repeat = raw ? `/${commandName} ${raw}` : `/${commandName}`
    return `Эта сессия работает под read-only агентом \`plan\`, поэтому ничего не записано. Переключись на \`build\` и повтори \`${repeat}\`.`
}

function mentionNotice(mentions: readonly string[]): string {
    return `Пользователь также упомянул: ${mentions.join(", ")}. Если навык с таким именем есть — загрузи его инструментом \`skill\`; если это команда плагина — скажи, что её нужно отправить отдельным сообщением.`
}

const framing = (title: string, body: string[]): string => [
    `## ${title}`,
    ...(body.length ? ["", ...body] : []),
].join("\n")

export const COMMANDS: Command[] = [
    {
        name: "x-plan",
        description: "Read the real code, then produce a compact plan; keeps the current agent",
        prompt: (argument) => framing("Plan", [
            argument ? `Idea: ${argument}` : "Idea: (not given; ask for one line before planning).",
            "",
            "1. Read the code this touches before proposing anything: `codebase-memory-mcp` for structure (when available), `ast-grep run -p '<pattern>' -l <lang>` or `grep` for call sites, the real schemas and tests.",
            "2. Name what else this change affects: which contracts change, who calls or depends on them, and what must be updated together.",
            "3. Verify the external API instead of recalling it: `context7` or `gh_grep` when available, otherwise say it is unverified.",
            "4. Work through only the forks this repository does not already decide, using `grilling` if it is available; do not ask what the codebase answers. Before asking, explain in 2-3 sentences what you found in the code, and ask no more than 2-3 questions per round.",
            "5. Return a compact plan: ordered steps, the check for each, and the risk you cannot remove.",
            "",
            "Do not edit files or run state-changing commands; this is investigation plus a plan.",
            "Keep the current agent and stop for approval.",
            "Recommend the route using the same rule as AGENTS.md: if the change does not touch a contract, stays within one module and fits in one short session, recommend switching to `build` and executing the plan directly (without `/x-spec` or `/x-tasks`); if it touches a contract, spans several modules or needs more than one session, recommend `/x-spec`, then `/x-tasks`.",
        ]),
    },
    {
        name: "x-spec",
        description: "Write or update a compact spec with affected callers and checkable acceptance checks",
        prompt: (argument) => framing("Spec", [
            argument ? `Context: ${argument}` : "Context: from this conversation.",
            "",
            "Write the spec to `docs/specs/`, or update the spec already covering this work; do not create a second one.",
            "Do not save the spec to `openchamber_knowledge` (Plans/Todos) unless the user explicitly asks for it; write only real files in `docs/specs/`.",
            "If a permanent spec for this component already exists, update it as the target behavior, not as a migration history.",
            "Include: the goal in one paragraph, the contracts that change, every consumer and migration, what must stay true, and the alternatives you rejected with the reason.",
            "Acceptance checks must be a table of real commands the project already uses (`npm run ...`, `uv run ...`, test scripts): the command, the expected exit code and where to see the result. Do not put one-off `rg` or shell one-liners with `|` and escaping into a markdown table. \"Works correctly\" is not a criterion.",
            "Link the source you relied on instead of inlining it, so the spec stays short.",
            "",
            "Then stop and ask for review; do not start implementing.",
        ]),
    },
    {
        name: "x-tasks",
        description: "Slice an approved spec into taskmd entries with dependencies and verify steps",
        prompt: (argument) => framing("Tasks", [
            argument ? `Spec: ${argument}` : "Spec: the one just discussed.",
            "",
            "Queue: use the `task-dir` from `.taskmd.yaml` when present, else the existing `./tasks`, else `./docs/tasks` with `task-dir: ./docs/tasks`; never create a second queue.",
            "Do not save the tasks to `openchamber_knowledge` (Plans/Todos) unless the user explicitly asks for it; write only real files in the queue (`task-dir` from `.taskmd.yaml`, else `./tasks`, else `./docs/tasks`).",
            "Read the spec and the change surface first, then create one task per independently verifiable unit, not per file.",
            "Each entry needs: an imperative title, `dependencies`, `touches`, `context` paths, and a `verify` list whose steps really fail on a broken result.",
            "Prefer four to eight steps per task; split anything that would need more than one session to verify.",
            "Check for duplicates with `taskmd list` before creating an entry, and extend an existing task instead of adding a near copy.",
            "",
            "Report the created or updated IDs and what is still unassigned. Do not implement.",
        ]),
    },
    {
        name: "x-execute",
        description: "Execute task IDs, a phase or a spec within a fixed boundary; `done` releases the frame",
        prompt: (argument) => framing("Execute", [
            argument ? `Boundary: ${argument}` : "Boundary: (not given; ask which IDs, phase or spec before starting).",
            "",
            "Preflight: `git status` and the affected files; use `--root` when the checkout is elsewhere; offer a worktree without creating one unrequested.",
            "If this session runs the read-only `plan` agent, say so and stop; execution belongs in `build`.",
            "Work one step at a time: read before editing, change the contract with its consumers, and delegate discovery to `@explore` and bounded implementation to `@general`.",
            "Before finishing a step, tick `- [x]` in the task file, and give the real command with its exit status as proof of work: `taskmd verify <ID>`, or its `verify` command run directly in PowerShell on native Windows, where `taskmd verify` can report `exit_code: -1`. A plan or a summary is not proof.",
            "When a contract changes, verify the consumers with `codebase-memory-mcp` or `ast-grep` (when available), not by reading only the edited function.",
            "Fix user findings one by one in the current task; do not rewrite the spec to match the code.",
            "",
            "Limit: after two failed repair rounds on the same check, stop, report what you tried and the evidence, and ask how to proceed.",
            "Finish by reporting what is done, what is verified, and what remains.",
        ]),
    },
    {
        name: "x-review",
        description: "Fresh review of a diff, branch, commit or spec, outside this conversation's history",
        prompt: (argument) => framing("Review", [
            argument ? `Target: ${argument}` : "Target: the current working tree against its base; confirm the base before reading.",
            "",
            "Hand this to a fresh `@general` subagent with only the target and the requirements, so it is not anchored by this conversation.",
            "For code: follow `ponytail-review` if that skill is available. Read the connected code, not only the diff; check affected callers and consumers with `codebase-memory-mcp` or `ast-grep` when available, and run `jscpd` on a large diff when it is installed.",
            "For a spec: check it against the real code, not against itself; list hidden assumptions, contradictions and checks that can never fail.",
            "Verify each finding against the source before reporting it, and mark anything unverified as a question instead of a defect.",
            "Report two separate sections:",
            "1. `Product and code` - real breakage: data loss, security, broken callers, runtime errors.",
            "2. `Paperwork and harness` - spec, task statuses and test wording: discrepancies fixed by synchronization, never called product breakage.",
            "Give the overall verdict from section 1 and assess section 2 separately. Rank by damage: data loss, security, broken callers, then clarity and size. Say plainly what you did not check.",
            "",
            "This is a review: do not change the code in it.",
        ]),
    },
]

// shortcut: extracts standalone `/name` tokens separated by whitespace; does not parse
// quoted strings or chained command arguments. Single-segment paths or routes such as
// `/tmp`, `/api` and `/models` are also treated as mentions; paths with extra `/` are skipped.
function extractSlashMentions(raw: string): { text: string; mentions: string[] } {
    const pattern = /(?<!\S)\/([a-zA-Z0-9][a-zA-Z0-9_-]*)(?!\S)/g
    const mentions: string[] = []
    for (const match of raw.matchAll(pattern)) {
        const name = match[1]
        if (name && !mentions.includes(name)) mentions.push(name)
    }
    if (mentions.length === 0) return { text: raw, mentions }
    return { text: raw.replace(pattern, "").trim(), mentions }
}

/** Five commands; nothing else. The frame is set and released through `/x-execute`. */
export async function setupCommands(ctx: Plugin.Context): Promise<Registration> {
    const registration = await ctx.command.transform((editor) => {
        for (const command of COMMANDS) {
            editor.add({
                name: command.name,
                description: command.description,
                execute: async (invocation) => {
                    const raw = (invocation.prompt?.text ?? "").trim()
                    const { text: argument, mentions } = extractSlashMentions(raw)
                    const followUp = mentions.length > 0 ? `\n\n${mentionNotice(mentions)}` : ""
                    if (PHASE_COMMANDS.has(command.name)) {
                        await dropFrame(ctx, invocation.sessionID)
                    }
                    if (WRITE_COMMANDS.has(command.name) && (await isReadOnly(ctx, invocation.sessionID))) {
                        await send(ctx, invocation, readOnlyNotice(command.name, raw))
                        return
                    }
                    if (command.name === "x-execute") {
                        if (isRelease(argument)) {
                            await clearFrame(ctx, invocation.sessionID)
                            await send(ctx, invocation, "The /x-execute frame for this session is released. Continue with the user's next request." + followUp)
                            return
                        }
                        // A frame needs a real boundary; an empty call only asks for one.
                        if (argument && (await isReadOnly(ctx, invocation.sessionID))) {
                            await send(ctx, invocation, readOnlyNotice(command.name, raw))
                            return
                        }
                        if (argument) await writeFrame(ctx, invocation.sessionID, argument)
                    }
                    await send(ctx, invocation, command.prompt(argument) + followUp)
                },
            })
        }
    })
    return registration
}

/** True when the session's agent is the read-only planner. */
async function isReadOnly(ctx: Plugin.Context, sessionID: string): Promise<boolean> {
    try {
        const info = await ctx.session.get({ sessionID })
        return info?.agent === "plan"
    } catch {
        // An unknown agent is not a reason to refuse a frame the user asked for.
        return false
    }
}

/** Deliver the prompt with the attachments the invocation carried. */
async function send(ctx: Plugin.Context, invocation: CommandInvocation, text: string): Promise<void> {
    await ctx.session.prompt({
        ...invocation.prompt,
        sessionID: invocation.sessionID,
        text,
        ...(invocation.delivery ? { delivery: invocation.delivery } : {}),
        // The schema's optional properties admit `undefined`; the client input type does not.
    } as Parameters<Plugin.Context["session"]["prompt"]>[0])
}
