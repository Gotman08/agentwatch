# AgentTrail Map

Source: https://github.com/sodiumsun/agenttrail
Revision: e4ba2daa270abd7ecb51565bbfb12386f47ea418
License: MIT, Copyright (c) 2026 Kelly Sun (see LICENSE).

Forked for the AgentWatch project console. The map renderer and filesystem watcher
are retained. The watched project is read-only:

- The setup commands (init, hook, up, autostart) and their code are removed; the CLI
  refuses them. Hook relay, sibling discovery, fleet/world views, spawn and setup APIs
  are removed. The internal HTTP server answers only GET /model, /tree and /whoami,
  and only with the console's token.
- State and the file-change journal are stored in the folder named by
  AGENTWATCH_MAP_STATE_DIR (the console's own state). The renderer refuses to start
  without it, or when it points inside the watched project.
- Watcher mode/errors are exposed to the parent. Historical hook sessions are not
  replayed into the map.

AgentWatch supplies correlated sessions, tools, MCP names and measured durations
in its surrounding UI. The console owns project selection, history, analysis,
timeline and chat.
