import { Plugin } from "@opencode/plugin"
import { ROLE_HINTS, setupAgents } from "./agents.ts"
import { setupCommands } from "./commands.ts"
import { activeSkills, frameText, readFrame, recordSkills, skillsText } from "./frame.ts"

/** The public registration handle; `@opencode/plugin` does not re-export the type. */
type Registration = { readonly dispose: () => Promise<void> }

/**
 * Contributes three things and nothing else: a role hint per built-in agent, the
 * five `/x-*` commands, and the `/x-execute` frame with active-skill retention.
 *
 * `agent.instructions` does not reach a primary agent's system prompt on v2.3.0,
 * so hints are appended in the context hook; the frame lives in `ctx.storage`
 * keyed by session and is re-appended after compaction.
 */
export default Plugin.define({
    id: "x-workkit",
    setup: async (ctx) => {
        const registrations: Registration[] = []
        try {
            registrations.push(await setupAgents(ctx), await setupCommands(ctx))

            registrations.push(await ctx.session.hook("context", async (input) => {
                const hint = ROLE_HINTS[input.agent]
                if (hint) input.system.push({ type: "text", text: hint })
                if (input.agent === "build") {
                    const frame = await readFrame(ctx, input.sessionID)
                    if (frame) input.system.push({ type: "text", text: frameText(frame) })
                }
            }))

            // Only the summarizer sees the frame and the loaded skills; execution rules stay out.
            registrations.push(await ctx.session.hook("compaction", async (input) => {
                const frame = await readFrame(ctx, input.sessionID)
                if (frame) input.system.push({ type: "text", text: frameText(frame) })
                const loaded = activeSkills(input.sessionID)
                if (loaded.length) input.system.push({ type: "text", text: skillsText(loaded) })
            }))

            registrations.push(await ctx.session.hook("prompt", (input) => {
                recordSkills(input.sessionID, (input.prompt.skills ?? []).map((skill) => skill.id))
            }))

            registrations.push(await ctx.tool.hook("execute.after", (input) => {
                if (input.tool === "skill" && input.status === "completed") {
                    const id = (input.input as { id?: unknown } | undefined)?.id
                    if (typeof id === "string") recordSkills(input.sessionID, [id])
                }
            }))
        } catch (error) {
            for (const registration of registrations) {
                try {
                    await registration.dispose()
                } catch {
                    // Keep the original failure as the one that surfaces.
                }
            }
            throw error
        }

        return async () => {
            for (const registration of registrations) {
                try {
                    await registration.dispose()
                } catch {
                    // The host may already be unloading.
                }
            }
        }
    },
})
