import { spawnSync } from "node:child_process"
import { definePluginEntry } from "openclaw/plugin-sdk/plugin-entry"

const COMMAND = "__LEDGERMIND_COMMAND__"
const CONFIG = "__LEDGERMIND_CONFIG__"

function bridge(event, payload) {
  const result = spawnSync(COMMAND, ["integration-hook", "--config", CONFIG, "--event", event], {
    input: JSON.stringify(payload ?? {}), encoding: "utf8", timeout: 10000, stdio: ["pipe", "pipe", "ignore"],
  })
  if (result.status !== 0 || !result.stdout) return {}
  try { return JSON.parse(result.stdout) } catch { return {} }
}

// Whether the person wrote the turn's input. Older hosts only name what started the run.
function byPerson(ctx) {
  const origin = ctx.inputProvenance?.kind
  if (origin) return origin === "external_user"
  return !["heartbeat", "cron", "exec", "memory", "overflow"].includes(ctx.trigger)
}

function messageText(message) {
  const content = message?.content ?? message
  if (!Array.isArray(content)) return typeof content === "string" ? content : ""
  return content.filter((part) => part?.type === "text").map((part) => part.text).join("\n")
}

export default definePluginEntry({
  id: "ledgermind-memory",
  name: "LedgerMind Memory",
  description: "Local durable memory for OpenClaw agents",
  register(api) {
    api.on("before_prompt_build", async (event, ctx) => {
      const response = bridge("UserPromptSubmit", {
        session_id: ctx.sessionKey ?? ctx.sessionId ?? ctx.runId,
        // The prepared prompt may hold earlier messages as well.
        prompt: event.currentUserMessage ?? event.prompt,
        ...(byPerson(ctx) ? {} : { prompt_origin: "agent" }),
      })
      const context = response?.hookSpecificOutput?.additionalContext ?? response?.additional_context
      return context ? { prependContext: context } : undefined
    }, { timeoutMs: 10000 })
    api.on("after_compaction", async (event, ctx) => {
      if (event.compactedCount > 0) {
        bridge("PostCompact", { session_id: ctx.sessionKey ?? ctx.sessionId ?? ctx.runId })
      }
    })
    api.on("before_reset", async (_event, ctx) => {
      bridge("SessionReset", { session_id: ctx.sessionKey ?? ctx.sessionId ?? ctx.runId })
    })
    api.on("before_tool_call", async (event, ctx) => {
      bridge("PreToolUse", {
        session_id: ctx.sessionKey ?? ctx.sessionId ?? ctx.runId,
        tool_name: event.toolName, tool_use_id: event.toolCallId, tool_input: event.params,
      })
    })
    api.on("after_tool_call", async (event, ctx) => {
      bridge("PostToolUse", {
        session_id: ctx.sessionKey ?? ctx.sessionId ?? ctx.runId,
        tool_name: event.toolName, tool_use_id: event.toolCallId,
        tool_response: event.result, error: event.error,
      })
    })
    api.on("llm_output", async (event, ctx) => {
      const response = (event.assistantTexts ?? []).join("\n\n") || messageText(event.lastAssistant)
      if (response) {
        bridge("assistant", { session_id: ctx.sessionKey ?? ctx.sessionId ?? ctx.runId, response })
      }
    })
    api.on("agent_end", async (event, ctx) => {
      bridge("agent_end", {
        session_id: ctx.sessionKey ?? ctx.sessionId ?? ctx.runId,
        success: event.success,
      })
    }, { timeoutMs: 10000 })
  },
})
