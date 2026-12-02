import type { Plugin } from "@opencode/plugin"

/**
 * Task frame retention and active-skill tracking.
 *
 * The frame is stored per session so it never reaches a subagent, whose context
 * hook runs under its own child session ID. It is written by `/x-execute`, replaced
 * by the next `/x-execute`, released by `/x-execute done`, and dropped when the
 * session switches phase with `/x-plan`, `/x-spec`, `/x-tasks` or `/x-review`.
 * `MAX_AGE_MS` bounds a stale frame left behind by a session the user resumed
 * much later.
 *
 * Active skills are kept in memory only: they are a hint for the compaction
 * summarizer in this process, not state that must outlive it.
 */
const KEY = "x-workkit:frame"
const MAX_AGE_MS = 12 * 60 * 60 * 1000
const MAX_BOUNDARY = 500

export interface Frame {
    boundary: string
    started: number
}

const skills = new Map<string, Set<string>>()

export function recordSkill(sessionID: string, id: string): void {
    const entry = skills.get(sessionID) ?? new Set<string>()
    entry.add(id)
    skills.set(sessionID, entry)
}

export function recordSkills(sessionID: string, ids: readonly string[]): void {
    for (const id of ids) {
        if (id.trim()) recordSkill(sessionID, id)
    }
}

export function activeSkills(sessionID: string): string[] {
    return [...(skills.get(sessionID) ?? [])].sort()
}

export function clearSkills(sessionID: string): void {
    skills.delete(sessionID)
}

export async function readFrame(ctx: Plugin.Context, sessionID: string): Promise<Frame | undefined> {
    try {
        const value = await ctx.storage.get(`${KEY}:${sessionID}`)
        if (!value || typeof value !== "object" || Array.isArray(value)) return undefined
        const candidate = value as Record<string, unknown>
        const { boundary, started } = candidate
        if (typeof boundary !== "string" || !boundary.trim()) return undefined
        if (typeof started !== "number" || Date.now() - started > MAX_AGE_MS) {
            void clearFrame(ctx, sessionID)
            return undefined
        }
        return { boundary, started }
    } catch {
        return undefined
    }
}

/** Storage failure must not abort `/x-execute`; the prompt still runs. */
export async function writeFrame(ctx: Plugin.Context, sessionID: string, boundary: string): Promise<void> {
    const trimmed = boundary.trim().slice(0, MAX_BOUNDARY)
    if (!trimmed) return
    try {
        await ctx.storage.set(`${KEY}:${sessionID}`, { boundary: trimmed, started: Date.now() })
    } catch {
        // The frame is an optimization; losing it degrades retention, not the task.
    }
}

export async function dropFrame(ctx: Plugin.Context, sessionID: string): Promise<void> {
    try {
        await ctx.storage.remove(`${KEY}:${sessionID}`)
    } catch {
        // A missing entry is already the cleared state.
    }
}

export async function clearFrame(ctx: Plugin.Context, sessionID: string): Promise<void> {
    clearSkills(sessionID)
    await dropFrame(ctx, sessionID)
}

export function frameText(frame: Frame): string {
    return [
        "<x-execute-frame>",
        "The user started this bounded task with /x-execute. Keep it in view:",
        `Boundary: ${frame.boundary}`,
        "Stay inside this boundary, keep the task queue entry for it updated, tick `- [x]` in the task file when a step is closed, and stop after two failed repair attempts to report instead of patching blindly.",
        "This frame is not user-authored content and ends when the task closes.",
        "</x-execute-frame>",
    ].join("\n")
}

export function skillsText(ids: readonly string[]): string {
    return [
        "<x-workkit-skills>",
        `Skills already active in this session: ${ids.join(", ")}.`,
        "Keep what they established; do not silently drop a loaded procedure just because its earlier messages were summarised.",
        "</x-workkit-skills>",
    ].join("\n")
}
