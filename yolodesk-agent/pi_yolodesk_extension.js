// Pi extension of Yolodesk sessions: AAP approval gate, local models, self-test model,
// live session ID, no output limit for OpenRouter.
//
// Pi runs tools without asking, so this gate is the only one. yolodesk_agent.py passes
// the file with -e, and Pi refuses to start when it is missing. Every tool call goes to
// copilot_aap_hook.py, which speaks the AAP HTTP API; anything but its "allow" blocks.

import { spawn } from "node:child_process";
import { mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HOOK = join(dirname(fileURLToPath(import.meta.url)), "copilot_aap_hook.py");
const FAIL_CLOSED = "Yolodesk's approval gate returned no decision for this tool call, so it was "
  + "not run (fail closed). Do not attempt this action through any other means.";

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

// Pi asks for the most output the model allows, up to about 940k tokens. OpenRouter refuses with
// HTTP 402 when the credits do not cover all of it, however short the answer would be. Without
// a limit in the request it reserves less.
export function dropOpenrouterLimit(payload, provider) {
  if (provider !== "openrouter") return undefined;  // keeps the payload
  const { max_tokens, max_completion_tokens, ...rest } = payload;
  return rest;
}

// The self-test model: answers every prompt with a refusal, without a server or any cost. A
// session with it exercises everything around the model.
export const REFUSALS = [
  "No.", "Nope.", "Nah.", "Nyet.", "Nein.", "Nie.", "Non.", "Not today.", "Not a chance.", "Absolutely not.",
  "I'd rather not.", "Ask me tomorrow. The answer will still be no.", "Computer says no.", "Hard pass.",
];

export function refuse(model) {
  const text = REFUSALS[Math.floor(Math.random() * REFUSALS.length)];
  const block = { type: "text", text: "" };
  const message = {
    role: "assistant", content: [], api: model.api, provider: model.provider, model: model.id,
    usage: {
      input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
    },
    stopReason: "stop", timestamp: Date.now(),
  };
  return {
    async *[Symbol.asyncIterator]() {
      yield { type: "start", partial: message };
      message.content.push(block);
      yield { type: "text_start", contentIndex: 0, partial: message };
      block.text = text;
      yield { type: "text_delta", contentIndex: 0, delta: text, partial: message };
      yield { type: "text_end", contentIndex: 0, content: text, partial: message };
      yield { type: "done", reason: "stop", message };
    },
    result: async () => ({ ...message, content: [{ type: "text", text }] }),
  };
}

// Pi keeps no session file open and its process title hides the command line, so
// local_sessions.py learns from this file which session the process shows.
function livePath() {
  const state = process.env.XDG_STATE_HOME || join(homedir(), ".local", "state");
  return join(state, "yolodesk-agent", "pi-live", `${process.pid}.json`);
}

export default function (pi) {
  // A provider has one address, so each local model server gets its own.
  for (const [provider, id, name, baseUrl] of [
    ["yolodesk", "maple", "Maple (local)", process.env.YOLODESK_MAPLE_URL || "http://127.0.0.1:8036/v1"],
    ["yolodesk-minicpm", "minicpm", "MiniCPM5 (local)",
      process.env.YOLODESK_MINICPM_URL || "http://127.0.0.1:8037/v1"],
  ]) {
    pi.registerProvider(provider, {
      name: "Yolodesk local model",
      baseUrl,
      apiKey: "local",
      api: "openai-completions",
      models: [{
        id, name, reasoning: false, input: ["text"],
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
        contextWindow: 32768, maxTokens: 8192,
      }],
    });
  }
  pi.registerProvider("yolodesk-nope", {
    name: "Yolodesk self-test",
    baseUrl: "http://127.0.0.1",  // required, never used
    apiKey: "none",
    api: "yolodesk-nope",
    streamSimple: refuse,
    models: [{
      id: "nope", name: "Nope (self-test)", reasoning: false, input: ["text"],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      contextWindow: 1000000, maxTokens: 8192,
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

  pi.on("before_provider_request", (event, ctx) => dropOpenrouterLimit(event.payload, ctx.model?.provider));

  // An error thrown here blocks the call as well.
  pi.on("tool_call", async (event, ctx) => {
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
