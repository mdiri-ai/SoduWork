'use strict';

const service = require('../agent-runtime/agent-setup-service.cjs');
const name = 'soduwork_agent_setup';
const owned = Symbol('SoduWork runtime setup'), turns = new WeakMap();

function prepare(session, ordinaryChat) {
  if (!session.getToolDefinition?.(name)?.[owned]) return () => {};
  const active = session.getActiveToolNames();
  if (ordinaryChat !== active.includes(name)) {
    session.setActiveToolsByName(ordinaryChat ? [...active, name] : active.filter(tool => tool !== name));
  }
  if (!ordinaryChat) { turns.delete(session); return () => {}; }
  const turn = Symbol('ordinary chat turn');
  turns.set(session, turn);
  return () => { if (turns.get(session) === turn) turns.delete(session); };
}

function definitions({ identity, policy, invoke }) {
  if (!identity?.hub || !identity.clientId || !policy || policy.mode === 'readonly') return [];
  return [{ [owned]: true, name, label: '管理执行机底座', defaultActive: false,
    description: 'Manage SoduWork agent runtimes on an explicitly chosen Runner when the user asks. Use list to discover Runner IDs, scopes and catalog keys. Inspect the target first. Install only when requested. Use status until the submitted job finishes. Probe runs a real model task and may consume quota. Report installation, account setup and real probe results separately. Guide the user to Agent Management for vendor login or manual setup. Never substitute shell commands for this tool.',
    parameters: { type: 'object', properties: {
      action: { type: 'string', enum: service.actions },
      runnerId: { type: 'string', description: 'Exact Runner ID from the user or inventory. Required except for list.' },
      agentKey: { type: 'string', description: 'Exact runtime catalog key. Required except for list.' },
    }, required: ['action'], additionalProperties: false },
    async execute(_id, args, signal) {
      if (!service.valid(args)) throw Error('底座工具的操作、执行机或底座标识无效。');
      const result = await invoke(args, signal);
      return { content: [{ type: 'text', text: JSON.stringify(result) }], details: result };
    } }];
}

module.exports = { definitions, name, prepare, currentTurn: session => turns.get(session) };
