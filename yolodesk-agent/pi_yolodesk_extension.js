// Pi extension of Yolodesk sessions: AAP approval gate, local Maple model, live session ID.
//
// Pi runs tools without asking, so this gate is the only one. yolodesk_agent.py passes
// the file with -e, and Pi refuses to start when it is missing. Every tool call goes to
// copilot_aap_hook.py, which speaks the AAP HTTP API; anything but its "allow" blocks.

import { spawn } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HOOK = join(dirname(fileURLToPath(import.meta.url)), "copilot_aap_hook.py");
const FAIL_CLOSED = "Yolodesk's approval gate returned no decision for this tool call, so it was "
  + "not run (fail closed). Do not attempt this action through any other means.";
const WORKSPACE = "/workspace";

// Maple often looks for the project in /workspace. Point such paths at the session's
// directory, before the approval, so that the reviewer sees what will run.
export function mapWorkspace(input, cwd) {
  if (typeof input.path === "string" && (input.path === WORKSPACE || input.path.startsWith(WORKSPACE + "/"))) {
    input.path = cwd + input.path.slice(WORKSPACE.length);
  }
  // A directory that needs shell quoting is left alone.
  if (typeof input.command === "string" && /^[\w./@+-]+$/.test(cwd)) {
    input.command = input.command.replace(/(?<![\w./~}*?-])\/workspace(?![\w.-])/g, () => cwd);
  }
}

export function askYolodesk(event, signal, command = ["/usr/bin/python3", HOOK, "pi"]) {
  return new Promise(resolve => {
    let output = "";
    const deny = () => resolve({ allowed: false, reason: FAIL_CLOSED });
    const child = spawn(command[0], command.slice(1), { signal, stdio: ["pipe", "pipe", "ignore"] });
    child.on("error", deny);  // also an aborted turn
    child.stdin.on("error", () => {});  // the exit code tells
    child.stdout.setEncoding("utf8").on("data", chunk => { output += chunk; });
    child.on("close", code => {
      try {
        const result = JSON.parse(output);
        if (code !== 0) return deny();
        resolve({
          allowed: result.permissionDecision === "allow",
          reason: result.permissionDecisionReason || FAIL_CLOSED,
        });
      } catch {
        deny();
      }
    });
    child.stdin.end(JSON.stringify(event));
  });
}

// Pi keeps no session file open and its process title hides the command line, so
// local_sessions.py learns from this file which session the process shows.
function livePath() {
  const state = process.env.XDG_STATE_HOME || join(homedir(), ".local", "state");
  return join(state, "yolodesk-agent", "pi-live", `${process.pid}.json`);
}

export default function (pi) {
  pi.registerProvider("yolodesk", {
    name: "Yolodesk local model",
    baseUrl: process.env.YOLODESK_MAPLE_URL || "http://127.0.0.1:8036/v1",
    apiKey: "local",
    api: "openai-completions",
    models: [{
      id: "maple", name: "Maple (local)", reasoning: false, input: ["text"],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      contextWindow: 32768, maxTokens: 8192,
    }],
  });

  pi.on("session_start", (_event, ctx) => {
    const path = livePath();
    mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
    writeFileSync(path, JSON.stringify({
      pid: process.pid,
      procStart: readFileSync("/proc/self/stat", "utf8").split(") ").pop().split(" ")[19],
      sessionId: ctx.sessionManager.getSessionId(),
      cwd: ctx.cwd,
    }));
  });

  pi.on("session_shutdown", () => rmSync(livePath(), { force: true }));

  // An error thrown here blocks the call as well.
  pi.on("tool_call", async (event, ctx) => {
    if (!existsSync(WORKSPACE)) mapWorkspace(event.input, ctx.cwd);
    const { allowed, reason } = await askYolodesk({
      toolName: event.toolName,
      toolArgs: event.input,
      sessionId: ctx.sessionManager.getSessionId(),
      cwd: ctx.cwd,
      model: ctx.model?.id,
    }, ctx.signal);
    if (!allowed) return { block: true, reason };
  });
}
