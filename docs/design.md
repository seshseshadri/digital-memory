# Digital Memory: design note (draft 2)

## Goal
One store of my preferences and current activities, shared by all my AI agents. Many agents read it and write to it through one MCP server. I stay in control of what enters the main memory.

## 0. The first risk: will agents use it?
The memory is only useful if agents (a) write useful facts to it and (b) read it before they act. This is the biggest risk, bigger than file format or consolidation. So we test it first, with the smallest server that works, before we invest in the format.

How we get agents to use it, from weakest to strongest:
1. **Tool descriptions.** They tell the agent when to call each tool, for example "call this before giving advice about travel, food or shopping".
2. **Server instructions.** MCP lets a server send a short instructions text when an agent connects.
3. **My own instructions in each client**, for example Claude Desktop project instructions or ChatGPT custom instructions.

Clients may follow (1) and (2) to different degrees. We measure this and record the results in the README.

## 1. Store
- A folder of markdown files with YAML frontmatter, at `~/digital-memory-data`. It is separate from the code repo, so personal facts never go to GitHub. It becomes its own local git repo in step 3, when consolidation starts committing changes.
- Start with one file per fact. A fact is one preference ("prefers aisle seats") or one activity ("planning a trip to Portugal in April"). This is a starting point, not a decision: a file may later hold more context (for example one file per topic). All file reading and writing sits in one small module, so the format can change without touching the server or consolidation.
- Frontmatter fields: `id`, `type` (preference | activity), `topic` (e.g. travel/seat), `status` (active | archived), `created`, `updated` (dates), `sources` (the inbox entries it came from, each with its own date).
- Layout:
  - `memory/preferences/*.md`, `memory/activities/*.md`: the main memory.
  - `inbox/<agent>/*.md`: one file per agent write, with a timestamp. Never edited after it is written.
  - `proposals/*.yaml`: output of consolidation, waiting for my review; `proposals/done/` once every item is decided.
  - `consolidation/ledger.jsonl`: one line per handled inbox entry (applied, ignored or rejected). Handled entries drop out of search.
- Search covers the main memory and the inbox. Inbox results are marked "not reviewed yet", and main memory ranks first. Without this, nothing an agent writes would be readable before consolidation.
- Search: plain text search over the files first. Later, a SQLite FTS index built from the files. The files stay the source of truth; the index can always be rebuilt.

## 2. Inbox (agent writes)
- An agent writes free text plus optional hints: `kind` (new | update), `topic`. Agents do not need to know the file schema.
- The server adds the agent name and a timestamp.
- The server decides which inbox an agent writes to. Local: a command-line flag per client. Remote: a separate token per agent. An agent cannot pick another agent's inbox.

## 3. Consolidation (the core)
The thinking runs inside a Claude session, not through the Claude API. No API key. Plain code in the MCP server does all reading and writing.

How it is triggered:
- A **scheduled task in the Claude desktop app** (for example every night). It runs a fixed prompt in a new session. It runs only while the app is open and the Mac is awake; if the app was closed, it runs at the next launch.
- Or by hand: in any Claude chat, "consolidate my Digital Memory inbox".
- Fallback, if a scheduled task cannot reach our MCP server: the `claude` command-line tool, run by a macOS timer.

Steps:
1. **Collect (code).** Tool `get_consolidation_batch()` returns the new inbox entries and, for each, the existing facts on the same topic or with similar text.
2. **Extract and classify (Claude).** Turn each entry into candidate facts (topic + statement) and label each one against its matches:
   - `new`: no match. Propose to add.
   - `duplicate`: same meaning as an existing fact. Propose to add the source only.
   - `update`: newer statement replaces an older one, and the entry says so (for example "I switched to…" or kind=update). Propose to replace, keep the old text in git history.
   - `conflict`: two statements disagree and nothing says which is newer or right. Never resolve automatically. Show both and ask me.
3. **Propose (code).** Tool `submit_proposals(items)` takes Claude's operations as JSON, checks them against the schema, and writes one proposal file. Invalid items are rejected. Each item has: the operation, the exact new file text, the reason, and links to the inbox entries.
4. **Review (code + me).** `dm review` (in a terminal) shows each item. I approve, reject, or edit. Approved items are applied and committed to git with a clear message. Rejected items are recorded, so the same entry is not proposed again.

Rules: the LLM only proposes. Plain code applies the changes. Every fact keeps its sources. Nothing is deleted without my approval.

Trade-off: we cannot fix the model version or its settings, so two runs on the same inbox may give slightly different proposals. Acceptable for a personal tool.

## 3b. Consolidation without approval (built 2026-12-05; replaces the review step above)
Why: the first real run (2026-12-05) worked, but approving every fact will not last. I will not accept every tidbit by hand, and I do not yet know what I want in memory. What I need is to know who added each fact, when and why, and to be able to fix it afterward.

The change:
- **Consolidation applies its proposals directly.** No `dm review` step. Code still checks every item before applying it (the entries exist, each is used once, the target fact exists). Claude still only proposes; code still does the writing.
- **Every fact carries its provenance.** Its sources (which agent, when, the original text) are already in the fact. Add Claude's reason for each change, and which run made it.
- **Every change is a git commit** in the data folder, as now. Any change can be undone.
- **A short summary after each run**: what was added, merged, replaced, and what is disputed. I read it when I want to; nothing waits for me.
- **I can edit or undo** any fact at any time: `dm status`, `dm log`, `dm undo <commit>`, or edit the file by hand. `dm review` is gone.
- Built as: tool `apply_consolidation` (was `submit_proposals`); run records in `consolidation/runs/`; `changes` and `disputed` fields in each fact. Undo restores only files under `memory/`, and refuses if a fact was changed again later.

Conflicts are settled in a normal chat, when they matter:
- When two statements disagree, the newest one becomes the fact. The older one is kept with it, and the fact is marked `disputed`. Nothing waits for me.
- An agent that finds a disputed fact in a search sees both versions, with who said each and when.
- If the difference matters for what I asked, the agent asks me in that chat ("ChatGPT noted you are pescatarian, Gemini that you are exploring plant-based. Which is right now?"). My answer goes to the inbox as an update, and the next consolidation clears the dispute.
- If it does not matter for the question, the agent uses the newer statement.

What stays the same: agents write only to their own inbox. Remote apps cannot consolidate. Nothing is deleted from history.

Risk: whatever agents save goes straight into memory, so the rules for what is worth saving matter more. We decide those by using it, not up front.

Test: plant a disputed fact (two agents, two different statements). Check that consolidation marks it disputed, and that Claude, ChatGPT and Gemini each ask me when the question depends on it, and do not ask when it does not.

Open: should rejected entries from the first run stay hidden? (They were test inputs, so yes for now.)

## 4. MCP server
- Python, with the official MCP SDK.
- Tools for all agents: `search_memory(query)`, `read_memory(id)`, `list_memory(type)`, `write_inbox(text, kind?, topic?)`.
- Tools for consolidation: `get_consolidation_batch()`, `apply_consolidation(items)`. Local server only: remote apps never see them.
- Operations Claude may propose: add, merge (same as an existing fact: add a source), replace, conflict (the user types the answer), ignore.
- Local: stdio transport, for Claude Desktop and Claude Code.
- Remote (step 4): Streamable HTTP on `/mcp`, behind an HTTPS tunnel. ChatGPT accepts OAuth or no auth. A public URL with no auth is not acceptable for personal data, so step 4 needs an auth design.

## Steps and tests
1. Design note. Done.
2. **Adoption test.** Smallest server: plain files, plain text search, the four agent tools. Tests:
   - Write: in a new Claude Desktop chat, mention a preference in passing. Does the agent save it without being told?
   - Read: in another new chat, ask something where memory matters ("book me a flight"). Does the agent read memory first?
   - Share: save a fact from Claude Desktop, read it from Claude Code (two different agents, both local).
3. Consolidation on two agents' inboxes with one overlapping fact and one conflicting fact. Test: it proposes the right merge and flags the conflict. Also test that a scheduled task can reach the MCP server.
4. Remote access via a tunnel (done before step 3, see section 5). Test: Claude web, ChatGPT and Gemini each read one fact and write one inbox entry.
5. Use it for a week, then review what broke.

## Decisions
- Language: Python.
- Consolidation LLM: a Claude session in the Claude app (scheduled task or by hand), not the API.
- Forget / deletion: out of scope for now.

## Open questions
- One file per fact, or more context per file? We will try and see.
- Conflict between two agents: proposed in 3b: the newest wins, the fact is marked disputed, and an agent asks me in a chat when it matters.
- What belongs in memory at all? Decide by using it.

## 5. Remote access (step 4a, draft for review)
Goal: Claude web, ChatGPT and Gemini each read and write the same memory.

**What each client needs** (from their docs, 2026-12-04):
| | Claude web | ChatGPT | Gemini app |
|---|---|---|---|
| Where to add | Customize → Connectors → Add custom connector | chatgpt.com/plugins → + → Add custom MCP server | gemini.google.com → Settings → Connected Apps → Add a custom app (web only) |
| Auth | OAuth (DCR or CIMD), or fixed request headers, or none | OAuth (DCR, CIMD or fixed client), or none. No headers. | OAuth with DCR; manual client id/secret as fallback. No headers mentioned. |
| Writes | allowed | allowed; asks me to confirm each write unless the tool is marked read-only | allowed; asks me to confirm each write |
| Limits | | | 18+, US, personal Google account, History on, English only |

All three connect from their own cloud, not from my Mac. So the server needs a public HTTPS URL.

**Design:**
- **Transport.** The same server and tools, over Streamable HTTP at `/mcp`. It listens only on `127.0.0.1`; a tunnel forwards public HTTPS traffic to it. The local stdio server for Claude Desktop stays as it is.
- **Auth: our own small OAuth server, built into the MCP server.** OAuth with dynamic client registration (DCR) is the one method all three support. The MCP SDK has the pieces.
  - **Which apps may register.** Only redirect URLs on known hosts: claude.ai / claude.com → agent `claude-web`, chatgpt.com → `chatgpt`, Google/Gemini → `gemini`. Anything else is refused and logged. The agent name comes from this, never from the model.
  - **How I approve.** When I add the connector, the app opens our login page in my browser. It asks for a passphrase that only I know. I set it once in the terminal; only a hash is stored. Wrong passphrases are rate-limited.
  - **Tokens.** Access tokens expire; refresh tokens keep the app connected. Stored hashed in the data folder, so a restart does not disconnect the apps. Deleting the token file disconnects everyone.
- **Read-only hints.** The read tools are marked read-only, so ChatGPT and Gemini do not ask me to confirm every search. Writes still ask; that is fine.
- **Tunnel.** First test: Cloudflare quick tunnel (URL changes on every restart). Now: a Cloudflare named tunnel on my own domain, `memory.<my domain>`, so the URL never changes. Server and tunnel run as macOS launchd agents: they start at login and restart if they crash.
- **Stateless HTTP.** The server keeps no per-connection sessions, so a restart does not break the apps' connections.

**What protects my data:** HTTPS, the passphrase, the redirect-host allowlist, and short-lived tokens. Anyone who finds the URL sees only the login page.

**Test:** in each of Claude web, ChatGPT and Gemini: search finds a fact saved by another agent, and one new fact lands in that agent's own inbox.
