#!/usr/bin/env node
// agenttrail v0 — codebase-grounded daemon.
// Spine: fs watcher on the repo + PLAN.md convention. No hooks required
// (hooks become an optional fidelity adapter later).
import http from 'node:http'
import fs from 'node:fs'
import path from 'node:path'

// ---------- CLI ----------
// AgentWatch fork: only `<repo> [--port n] [--open|--no-open]`. The setup commands of upstream (init, hook, up,
// autostart) wrote into the repo or the user profile and are refused.
const argv = process.argv.slice(2)
let cmd = null
let repo = process.cwd()
let port = 5330
let openBrowser = process.stdout.isTTY ? true : false
let noOpen = false
for (let i = 0; i < argv.length; i++) {
  const a = argv[i]
  if (['init', 'hook', 'up', 'autostart'].includes(a)) cmd = a
  else if (a === '--port') port = parseInt(argv[++i], 10)
  else if (a === '--open') openBrowser = true
  else if (a === '--no-open') { noOpen = true; openBrowser = false }
  else if (!a.startsWith('-')) repo = path.resolve(a)
}
if (cmd) {
  console.error(`agenttrail (AgentWatch) : commande "${cmd}" desactivee ; la carte n'ecrit rien dans les projets.`)
  process.exit(2)
}
const planPath = path.join(repo, 'PLAN.md')
// AgentWatch: the watched project is read-only. State lives only in the console's own folder, never in the repo.
const mapStateDir = process.env.AGENTWATCH_MAP_STATE_DIR ? path.resolve(process.env.AGENTWATCH_MAP_STATE_DIR) : null
const stateRel = mapStateDir ? path.relative(repo, mapStateDir) : ''
if (!mapStateDir || !stateRel || (!stateRel.startsWith('..') && !path.isAbsolute(stateRel))) {
  console.error('agenttrail (AgentWatch) : AGENTWATCH_MAP_STATE_DIR doit designer un dossier hors du projet observe.')
  process.exit(2)
}

// ---------- PLAN.md parser (convention v2: components, owner-first names) ----------
// `## Plain-language name {#id}` = a component of the system, not a phase.
// `tech:` under a component or task carries the engineer phrasing.
// `needs: [id]` = directed sequencing edge; `links: [id]` = undirected coupling.
const NODE_RE = /^##\s+(.+?)\s*\{#([a-z0-9][a-z0-9-]*)\}\s*$/i
const TASK_RE = /^\s*[-*]\s+\[( |x|~|!)\]\s+(.+?)\s*\{#([a-z0-9][a-z0-9-]*)\}\s*$/i
const NEEDS_RE = /^needs:\s*\[([^\]]*)\]\s*$/i
const LINKS_RE = /^links:\s*\[([^\]]*)\]\s*$/i
const FILES_RE = /^files:\s*\[([^\]]*)\]\s*$/i
const TECH_RE = /^\s*tech:\s*(.+?)\s*$/i
const BY_RE = /^\s*by:\s*(.+?)\s*$/i
const FROM_RE = /^\s*(?:from|horizon):\s*(agent|roadmap|now|backlog)\s*$/i
const KIND_RE = /^\s*kind:\s*([a-z][a-z-]*)\s*$/i
const URL_RE = /^\s*url:\s*(\S+)\s*$/i
const DECISIONS_RE = /^##\s+decisions\s*$/i
const idList = s => s.split(',').map(x => x.trim()).filter(Boolean)

function parsePlan(text) {
  const nodes = [] // ordered
  const decisions = []
  let title = ''
  let curComponent = null
  let lastNode = null // tech: lines attach to the most recent component or task
  let inDecisions = false
  for (const raw of text.split('\n')) {
    const line = raw.trimEnd()
    if (!title && /^#\s+/.test(line)) { title = line.replace(/^#\s+/, ''); continue }
    if (DECISIONS_RE.test(line)) { inDecisions = true; curComponent = null; lastNode = null; continue }
    let m
    if ((m = line.match(NODE_RE))) {
      inDecisions = false
      curComponent = { id: m[2], title: m[1], level: 'component', parent: null, needs: [], links: [], files: [], tech: '', by: '', kind: '', url: '', status: 'pending' }
      lastNode = curComponent
      nodes.push(curComponent)
      continue
    }
    if (inDecisions) {
      if (/^\s*[-*]\s+/.test(line)) decisions.push(line.replace(/^\s*[-*]\s+/, ''))
      continue
    }
    if ((m = line.match(TASK_RE))) {
      const status = m[1] === 'x' ? 'done' : m[1] === '~' ? 'active' : m[1] === '!' ? 'blocked' : 'pending'
      lastNode = { id: m[3], title: m[2], level: 'task', parent: curComponent ? curComponent.id : null, needs: [], links: [], tech: '', by: '', src: '', status }
      nodes.push(lastNode)
      continue
    }
    if ((m = line.match(TECH_RE))) { if (lastNode) lastNode.tech = m[1]; continue }
    if ((m = line.match(KIND_RE))) { if (curComponent) curComponent.kind = m[1].toLowerCase(); continue }
    if ((m = line.match(URL_RE))) { if (curComponent) curComponent.url = m[1]; continue }
    if ((m = line.match(BY_RE))) { if (lastNode) lastNode.by = m[1]; continue }
    if ((m = line.match(FROM_RE))) { if (lastNode) { const v = m[1].toLowerCase(); lastNode.src = v === 'now' ? 'agent' : v === 'backlog' ? 'roadmap' : v } continue }
    if ((m = line.match(NEEDS_RE))) { if (curComponent) curComponent.needs = idList(m[1]); continue }
    if ((m = line.match(LINKS_RE))) { if (curComponent) curComponent.links = idList(m[1]); continue }
    if ((m = line.match(FILES_RE))) { if (curComponent) curComponent.files = idList(m[1]); continue }
  }
  // derive component status from its tasks — blocked wins (it demands attention)
  for (const c of nodes.filter(n => n.level === 'component')) {
    const kids = nodes.filter(n => n.parent === c.id)
    if (kids.some(k => k.status === 'blocked')) c.status = 'blocked'
    else if (kids.some(k => k.status === 'active')) c.status = 'active'
    else if (kids.length && kids.every(k => k.status === 'done')) c.status = 'done'
  }
  return { nodes, decisions, title }
}

// ---------- live state ----------
const session = { id: Math.random().toString(36).slice(2, 10), project: path.basename(repo), startedAt: new Date().toISOString() }
let planText = safeRead(planPath)
let parsed = parsePlan(planText)
let activity = null // { file, at } — most recent non-plan repo write
let recentActivity = [] // last N writes, newest first — feeds the live-view drill-down
let planMtime = statMtime(planPath)
const clients = new Set()

// ---------- observed activity per component (files: globs) ----------
// Declared status ([~]/[x]) says what the agent claims; this says what the
// filesystem shows. A component whose files are being written is live no
// matter what its checkbox says — that is how "revising done work" stays visible.
const compTouched = {} // component id -> last matching write ts
const compRecent = {} // component id -> [{file, at}] newest first — feeds capsule work lines
const fileHeat = {} // file -> last touch ts, capped
function heatFile(file, at) {
  fileHeat[file] = at
  const keys = Object.keys(fileHeat)
  if (keys.length > 600) { keys.sort((a, b) => fileHeat[a] - fileHeat[b]); for (const k of keys.slice(0, 100)) delete fileHeat[k] }
}
function globToRe(g) {
  if (!/[*?]/.test(g)) return new RegExp('^' + g.replace(/[.+^${}()|[\]\\]/g, '\\$&') + '(/|$)')
  const esc = g.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*\*/g, '\u0000').replace(/\*/g, '[^/]*').replace(/\u0000/g, '.*')
  return new RegExp('^' + esc + '$')
}
let compMatchers = []
function rebuildMatchers() {
  compMatchers = parsed.nodes.filter(n => n.level === 'component' && n.files.length)
    .map(c => ({ id: c.id, res: c.files.map(globToRe) }))
}
function touchComponents(file, at) {
  for (const m of compMatchers) if (m.res.some(re => re.test(file))) {
    compTouched[m.id] = at
    const arr = compRecent[m.id] || (compRecent[m.id] = [])
    if (arr[0] && arr[0].file === file) arr[0] = { file, at, n: (arr[0].n || 1) + 1 }
    else arr.unshift({ file, at, n: 1 })
    if (arr.length > 6) arr.length = 6
  }
}

// ---------- live runs (claude code hooks adapter) ----------
// The run is the foreground: what the agent is doing right now — current
// todo, streaming tool line, recent calls — pinned to a component on the map.
const runs = {} // session id -> run
const handoffs = [] // {c, from, to, at} — one session picks up where another stopped
let cycles = [] // saved history: [{start,end,sessions:[{agent,componentId,tools}]}]
function archiveRun(r) {
  const start = r.startedAt, end = r.lastEventAt
  let c = cycles.find(c => start <= c.end + 30 * 60e3 && end >= c.start - 30 * 60e3)
  if (!c) { c = { start, end, sessions: [] }; cycles.push(c) }
  c.start = Math.min(c.start, start); c.end = Math.max(c.end, end)
  c.sessions.push({ agent: r.agent, componentId: r.componentId, tools: (r.recentTools || []).length, todosDone: (r.todos || []).filter(t => t.status === 'completed').length })
  cycles.sort((a, b) => b.start - a.start)
  if (cycles.length > 30) cycles.length = 30
  stateDirty = true
}
function liveRuns() {
  const now = Date.now()
  for (const [id, r] of Object.entries(runs)) {
    if (!r.ended && now - r.lastEventAt > 15 * 60e3) { r.ended = true; r.currentTool = null } // missed Stop
    if (now - r.lastEventAt > 2 * 3600e3) { archiveRun(r); delete runs[id] } // 2h trail → saved cycle record
  }
  return Object.values(runs).sort((a, b) => a.startedAt - b.startedAt)
}

// ---------- observed-state persistence (survives daemon restarts) ----------
// Lives under ~/.agenttrail keyed by repo path — never touches the repo itself.
// AgentWatch fork: state lives in the console's own folder (AGENTWATCH_MAP_STATE_DIR, required), never in the repo.
const stateFile = path.join(mapStateDir, 'map-state.json')
let stateDirty = false
function loadState() {
  try {
    const st = JSON.parse(fs.readFileSync(stateFile, 'utf8'))
    activity = st.activity || null
    recentActivity = st.recentActivity || []
    Object.assign(runs, st.runs || {})
    cycles = st.cycles || []
    Object.assign(compTouched, st.compTouched || {})
    Object.assign(compRecent, st.compRecent || {})
    Object.assign(fileHeat, st.fileHeat || {})
  } catch {}
}
function saveState() {
  if (!stateDirty) return
  stateDirty = false
  try {
    fs.mkdirSync(path.dirname(stateFile), { recursive: true })
    fs.writeFileSync(stateFile, JSON.stringify({ repoPath: repo, port, activity, recentActivity, compTouched, compRecent, runs, fileHeat, cycles }))
  } catch {}
}
loadState()
stateDirty = true // boot save: first map state written to the console state dir (AGENTWATCH_MAP_STATE_DIR)
setInterval(saveState, 15000).unref()
for (const sig of ['SIGINT', 'SIGTERM']) process.on(sig, () => { stateDirty = true; saveState(); process.exit(0) })

// ---------- repo tree (vs-code-style explorer, folders first) ----------
const IGNORE = /(^|\/)(\.git|node_modules|\.agenttrail|\.agentwatch|dist|build|\.next|__pycache__|\.venv|\.build|\.pytest_cache|\.ruff_cache|\.cache|\.DS_Store)(\/|$)/
// editor/tool atomic-write droppings — not real activity targets
const TMP_FILE = /(\.tmp(\.|$)|~$|\.swp$|\.swx$|(^|\/)\.#|(^|\/)#.+#$|\.DS_Store$)/

function buildTree(rootDir, budgetN = 4000, perDir = 250) {
  treeTruncated = false
  const root = []
  const queue = [{ dir: rootDir, rel: '', depth: 0, out: root }]
  let budget = budgetN
  while (queue.length) {
    const { dir, rel, depth, out } = queue.shift()
    if (depth > 8) continue
    let entries = []
    try { entries = fs.readdirSync(dir, { withFileTypes: true }) } catch { continue }
    let taken = 0
    for (const e of entries) {
      const r = rel ? rel + '/' + e.name : e.name
      if (IGNORE.test(r) || TMP_FILE.test(r)) continue
      if (taken >= perDir || budget <= 0) { treeTruncated = true; break }
      taken++; budget--
      if (e.isDirectory()) {
        const node = { name: e.name, path: r, dir: true, children: [] }
        out.push(node)
        queue.push({ dir: path.join(dir, e.name), rel: r, depth: depth + 1, out: node.children })
      } else if (e.isFile()) out.push({ name: e.name, path: r, dir: false })
    }
    out.sort((a, b) => (b.dir - a.dir) || a.name.localeCompare(b.name))
  }
  return root
}
let treeTruncated = false
let tree = buildTree(repo)
let treeDirty = false
let lastTreeSent = Date.now()
rebuildMatchers()

function safeRead(p) { try { return fs.readFileSync(p, 'utf8') } catch { return '' } }
function statMtime(p) { try { return fs.statSync(p).mtimeMs } catch { return null } }

function compFilesFor(id) {
  const m = compMatchers.find(x => x.id === id)
  if (!m) return []
  const out = []
  const walk = t => { for (const n of t) { if (n.dir) walk(n.children || []); else if (m.res.some(re => re.test(n.path))) out.push(n.path) } }
  walk(tree)
  out.sort((a, b) => (fileHeat[b] || 0) - (fileHeat[a] || 0) || a.length - b.length || a.localeCompare(b))
  return out.slice(0, 24)
}
function hotFiles() {
  const now = Date.now(), out = {}
  for (const [f, at] of Object.entries(fileHeat)) if (now - at < 60000) out[f] = at
  return out
}
function lintPlan() {
  const out = []
  const comps = parsed.nodes.filter(n => n.level === 'component')
  const tasks = parsed.nodes.filter(n => n.level === 'task')
  if (!planText.length || (comps.length === 1 && tasks.length <= 1)) return out
  const ids = new Set()
  for (const n of parsed.nodes) { if (ids.has(n.id)) out.push(`duplicate id {#${n.id}}`); ids.add(n.id) }
  const compIds = new Set(comps.map(c => c.id))
  for (const c of comps) {
    for (const e of [...c.needs, ...c.links]) if (!compIds.has(e)) out.push(`${c.id}: edge to unknown component "${e}"`)
    if (!c.files.length) out.push(`${c.id}: no files: globs — the live layer can't pin work to it`)
  }
  for (const t of tasks) if (t.status === 'done' && !t.tech) out.push(`[x] "${t.title}" cites no evidence (tech: line)`)
  if (comps.length > 9) out.push(`${comps.length} components — over the 5–9 governor, consider merging`)
  return out.slice(0, 12)
}
let hooksInstalledCache = { at: 0, val: false }
function hooksInstalled() {
  if (Date.now() - hooksInstalledCache.at < 30000) return hooksInstalledCache.val
  const val = safeRead(path.join(repo, '.claude', 'settings.local.json')).includes('agenttrail')
  hooksInstalledCache = { at: Date.now(), val }
  return val
}
function planStaleness() {
  // code moving while the plan sits untouched — the drift that makes boards look dead
  if (!activity || !planMtime) return { stale: false }
  const gap = activity.at - planMtime
  const fresh = Date.now() - activity.at < 15 * 60e3
  return gap > 20 * 60e3 && fresh ? { stale: true, minutes: Math.round(gap / 60e3) } : { stale: false }
}
function model() {
  if (treeDirty) { tree = buildTree(repo); treeDirty = false }
  return {
    boards, port,
    runs: liveRuns(),
    session, plan: parsed.nodes.map(n => n.level === 'component' ? { ...n, touchedAt: compTouched[n.id] || null, recent: compRecent[n.id] || [], filesList: compFilesFor(n.id) } : n), tree,
    planTitle: parsed.title,
    hasPlan: planText.length > 0, treeTruncated, watchMode, changeLogError,
    activity, recentActivity, planMtime, handoffs, hotFiles: hotFiles(), cycles,
    planStale: planStaleness(), lints: lintPlan(), hooksInstalled: hooksInstalled(),
    now: Date.now(),
  }
}

function send(obj) {
  const data = `data: ${JSON.stringify(obj)}\n\n`
  for (const res of clients) res.write(data)
}
function broadcast() { send(model()) }
// activity ticks carry only what moved — the 600KB tree stays home
function broadcastTick() {
  send({ partial: true, runs: liveRuns(), activity, recentActivity, touched: { ...compTouched }, compRecent, handoffs, hotFiles: hotFiles(), now: Date.now() })
}

// ---------- watcher ----------
let planDebounce = null
let watchMode = 'recursive'
let changeLogError = null
function recordFileChange(file, kind) {
  try {
    fs.mkdirSync(mapStateDir, { recursive: true })
    fs.appendFileSync(path.join(mapStateDir, 'file-events.jsonl'), JSON.stringify({file, kind, at: Date.now()}) + '\n')
    changeLogError = null
  } catch (e) { changeLogError = e.message }
}
try {
  fs.watch(repo, { recursive: true }, (ev, filename) => {
    if (!filename) return
    const f = filename.toString().split(path.sep).join('/')
    if (IGNORE.test(f) || TMP_FILE.test(f)) return
    recordFileChange(f, ev)
    if (path.resolve(repo, f) === planPath) {
      clearTimeout(planDebounce)
      planDebounce = setTimeout(() => {
        planText = safeRead(planPath)
        parsed = parsePlan(planText)
        rebuildMatchers()
        planMtime = statMtime(planPath)
        broadcast()
      }, 150)
      return
    }
    // plain repo churn → liveness signal
    treeDirty = true
    stateDirty = true
    activity = { file: f, at: Date.now() }
    heatFile(f, activity.at)
    touchComponents(f, activity.at)
    if (!recentActivity.length || recentActivity[0].file !== f) recentActivity.unshift(activity)
    else recentActivity[0] = activity
    recentActivity = recentActivity.slice(0, 12)
    throttleBroadcast()
  })
} catch (e) {
  watchMode = 'plan-only'
  // recursive watch is unsupported on some platforms (older linux) — degrade:
  // PLAN.md and top-level changes still tracked, deep activity limited.
  try {
    fs.watch(repo, (ev, filename) => {
      if (!filename) return
      const f = filename.toString()
      if (path.resolve(repo, f) === planPath) {
        recordFileChange(f, ev)
        clearTimeout(planDebounce)
        planDebounce = setTimeout(() => {
          planText = safeRead(planPath)
          parsed = parsePlan(planText)
          rebuildMatchers()
          planMtime = statMtime(planPath)
          broadcast()
        }, 150)
      }
    })
    console.error('note: recursive file watching unavailable here — plan updates still live, deep file activity limited')
  } catch (e2) {
    watchMode = 'unavailable'
    console.error('watcher failed:', e2.message)
  }
}
let lastActivityPush = 0
function throttleBroadcast() {
  const now = Date.now()
  if (now - lastActivityPush <= 1000) return
  lastActivityPush = now
  if (treeDirty && now - lastTreeSent > 10000) { lastTreeSent = now; broadcast() } // tree refresh, at most every 10s
  else broadcastTick()
}

// ---------- sibling boards (multi-repo: one daemon per repo, boards link to each other) ----------
let boards = [{ port, project: path.basename(repo), self: true }]
// ---------- http ----------
const server = http.createServer((req, res) => {
  const u = new URL(req.url, 'http://x')
  // This internal renderer cannot install hooks, initialize repositories or spawn processes.
  if (req.headers['x-agentwatch-internal'] !== process.env.AGENTWATCH_MAP_TOKEN ||
      req.method !== 'GET' || !['/model', '/tree', '/whoami'].includes(u.pathname)) {
    res.writeHead(403).end(); return
  }
  if (u.pathname === '/whoami') {
    res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify({ project: session.project, port, repoPath: repo }))
  } else if (u.pathname === '/tree') {
    if (treeDirty) { tree = buildTree(repo); treeDirty = false }
    res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify({ tree, treeTruncated }))
  } else if (u.pathname === '/model') {
    res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify(model()))
  } else res.writeHead(404).end()
})
function listenWithFallback(tries = 20) {
  server.once('error', e => {
    if (e.code === 'EADDRINUSE' && tries > 0) { port += 1; listenWithFallback(tries - 1) }
    else { console.error('could not bind a port:', e.message); process.exit(1) }
  })
  server.listen(port, '127.0.0.1', onListen)
}
function onListen() {
  port = server.address().port
  boards = [{port, project: session.project, self: true}]
  console.log(JSON.stringify({agentwatchMap: true, port, pid: process.pid}))
  console.log(`agenttrail · ${session.project} · http://localhost:${port}`)
  if (openBrowser && !noOpen) {
    const opener = process.platform === 'darwin' ? 'open' : process.platform === 'win32' ? 'start' : 'xdg-open'
    import('node:child_process').then(cp => cp.spawn(opener, [`http://localhost:${port}`], { stdio: 'ignore', detached: true }))
  }
  // Initialization remains an explicit AgentWatch action; normal watching never writes setup files.
}
listenWithFallback()
// If the supervising console disappears, pipe EOF stops this child as well.
process.stdin.resume()
process.stdin.on('end', () => process.emit('SIGTERM'))
process.stdin.on('data', b => { if (String(b).trim() === 'stop') process.emit('SIGTERM') })
