import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "setup" / "plugins" / "x-workkit"


class XWorkkitPluginTests(unittest.TestCase):
    def test_declaration_and_sources(self):
        manifest = json.loads((PLUGIN / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["dependencies"], {"@opencode/plugin": "2.4.3"})
        self.assertEqual(manifest["exports"], {".": "./index.ts"})
        for name in ("index.ts", "agents.ts", "commands.ts", "frame.ts", "package.json"):
            self.assertTrue((PLUGIN / name).is_file(), name)
        index = (PLUGIN / "index.ts").read_text(encoding="utf-8")
        commands = (PLUGIN / "commands.ts").read_text(encoding="utf-8")
        self.assertIn('id: "x-workkit"', index)
        self.assertIn('hook("context"', index)
        self.assertIn('hook("compaction"', index)
        for name in ("x-plan", "x-spec", "x-tasks", "x-execute", "x-review"):
            self.assertIn(f'name: "{name}"', commands)
        names = [
            line.strip().removeprefix('name: "').removesuffix('",')
            for line in commands.splitlines() if line.strip().startswith('name: "x-')
        ]
        self.assertEqual(names, ["x-plan", "x-spec", "x-tasks", "x-execute", "x-review"])
        self.assertIn("- [x]", commands)
        self.assertIn("two failed repair rounds", commands)

    def test_compaction_keeps_frame_and_skills_not_role_hints(self):
        index = (PLUGIN / "index.ts").read_text(encoding="utf-8")
        compaction = index.split('hook("compaction"', 1)[1].split('hook("prompt"', 1)[0]
        self.assertIn("frameText", compaction)
        self.assertIn("skillsText", compaction)
        self.assertNotIn("ROLE_HINTS", compaction)
        context = index.split('hook("context"', 1)[1].split('hook("compaction"', 1)[0]
        self.assertIn("ROLE_HINTS", context)
        self.assertIn("input.prompt.skills", index)
        self.assertIn('input.tool === "skill"', index)
        self.assertIn("recordSkills", index)

    def test_frame_is_validated_capped_and_cleared(self):
        frame = (PLUGIN / "frame.ts").read_text(encoding="utf-8")
        self.assertIn("MAX_AGE_MS", frame)
        self.assertIn("void clearFrame(ctx, sessionID)", frame)
        self.assertIn("MAX_BOUNDARY", frame)
        self.assertIn("clearSkills(sessionID)", frame)
        commands = (PLUGIN / "commands.ts").read_text(encoding="utf-8")
        self.assertNotIn('argument || "unbounded"', commands)
        self.assertIn("if (argument) await writeFrame", commands)
        self.assertIn("isReadOnly", commands)
        self.assertIn("...invocation.prompt", commands)
        self.assertIn("delivery: invocation.delivery", commands)

    def test_phase_commands_drop_frame_and_prompts_carry_new_rules(self):
        index = (PLUGIN / "index.ts").read_text(encoding="utf-8")
        context = index.split('hook("context"', 1)[1].split('hook("compaction"', 1)[0]
        self.assertRegex(
            context,
            r'if \(input\.agent === "build"\) \{\s*const frame = await readFrame\(ctx, input\.sessionID\)\s*'
            r'if \(frame\) input\.system\.push\(\{ type: "text", text: frameText\(frame\) \}\)\s*\}',
        )

        frame = (PLUGIN / "frame.ts").read_text(encoding="utf-8")
        drop = frame.split("export async function dropFrame", 1)[1].split("export async function clearFrame", 1)[0]
        self.assertIn("ctx.storage.remove", drop)
        self.assertNotIn("clearSkills", drop)
        self.assertIn("await dropFrame(ctx, sessionID)", frame.split("export async function clearFrame", 1)[1])

        commands = (PLUGIN / "commands.ts").read_text(encoding="utf-8")
        self.assertIn('import { clearFrame, dropFrame, writeFrame } from "./frame.ts"', commands)
        self.assertIn('const PHASE_COMMANDS = new Set(["x-plan", "x-spec", "x-tasks", "x-review"])', commands)
        self.assertIn('const WRITE_COMMANDS = new Set(["x-spec", "x-tasks"])', commands)
        phase = commands.split('if (PHASE_COMMANDS.has(command.name)) {', 1)[1].split("}", 1)[0]
        self.assertIn("await dropFrame(ctx, invocation.sessionID)", phase)
        self.assertNotIn("clearFrame", phase)
        self.assertIn(
            "WRITE_COMMANDS.has(command.name) && (await isReadOnly(ctx, invocation.sessionID))",
            commands,
        )
        self.assertIn("if (mentions.length === 0) return { text: raw, mentions }", commands)
        self.assertIn('raw.replace(pattern, "").trim()', commands)
        self.assertIn("extractSlashMentions", commands)
        self.assertIn("shortcut:", commands)
        self.assertIn("readOnlyNotice(command.name, raw)", commands)
        self.assertIn("mentionNotice(mentions)", commands)
        for block, neighbour in (("x-spec", "x-tasks"), ("x-tasks", "x-execute")):
            prompt = commands.split(f'name: "{block}"', 1)[1].split(f'name: "{neighbour}"', 1)[0]
            self.assertIn("Do not save", prompt)
            self.assertIn("openchamber_knowledge", prompt)
            self.assertIn("unless", prompt)
        review = commands.split('name: "x-review"', 1)[1]
        self.assertIn("Product and code", review)
        self.assertIn("Paperwork and harness", review)
        plan = commands.split('name: "x-plan"', 1)[1].split('name: "x-spec"', 1)[0]
        self.assertIn("`build`", plan)
        self.assertIn("`/x-spec`", plan)

    def test_ask_rules_cover_destructive_git(self):
        agents = (PLUGIN / "agents.ts").read_text(encoding="utf-8")
        for resource in ("git push*", "git reset --hard*", "git clean -*f*"):
            self.assertIn(resource, agents)
        self.assertEqual(agents.count('effect: "ask"'), 3)
        for agent in ("build", "plan", "explore", "general"):
            self.assertIn(f"{agent}:", agents)
        self.assertNotIn("keep both in sync", agents)
        self.assertIn("info.instructions` is not set here", agents)


if __name__ == "__main__":
    unittest.main()
