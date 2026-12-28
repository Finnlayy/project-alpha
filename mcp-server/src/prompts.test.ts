import test from "node:test";
import assert from "node:assert/strict";
import { createAlphaServer } from "./server.js";

test("MCP server initializes and exposes aspect-of-twilight + v1.2.0 tools", async () => {
  const server = createAlphaServer() as any;
  assert.ok(server, "createAlphaServer must return an McpServer instance");

  const registeredPrompts = server._registeredPrompts ?? {};
  assert.ok(
    "aspect-of-twilight" in registeredPrompts,
    "aspect-of-twilight prompt must be registered"
  );

  const zoePrompt = registeredPrompts["aspect-of-twilight"];
  const rendered = await zoePrompt.handler({
    task: "Check leaderboard and M8 EOD status",
    persona: "kronos",
  });
  const text: string = rendered.messages?.[0]?.content?.text ?? "";
  assert.match(text, /\[ACTIVE PERSONA: <name>\]/);
  assert.match(text, /Zero-Dummy Guarantee/);
  assert.match(text, /Never invent market data/);
  assert.match(text, /Never execute trades by narration/);
  assert.match(text, /educational simulation/);
  assert.match(text, /Start as persona: kronos/);

  const registeredTools = server._registeredTools ?? {};
  for (const requiredTool of [
    "alpha_quant_m8_judge",
    "alpha_quant_m8_eod_status",
    "alpha_vault_ledger",
    "alpha_leaderboard_history",
    "alpha_genetic_counterfactual_replay",
  ]) {
    assert.ok(requiredTool in registeredTools, `Missing MCP tool: ${requiredTool}`);
  }
});
