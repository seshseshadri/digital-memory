# Digital Memory

A personal memory that all my AI agents share. Claude, ChatGPT and Gemini read it and write to it through one MCP server. I decide what enters the main memory.

Status: step 2 (adoption test) done; step 4a (remote access) works through a public HTTPS hostname via a Cloudflare tunnel (Gemini needs the app named once per chat); step 3 (consolidation) works, now without an approval step (design note section 3b). The full design is in [docs/design.md](docs/design.md).

## How it works, in short

- **Facts are files.** Each fact is a small markdown file, such as "Prefers aisle seats on long flights". The files are the source of truth.
- **Agents write only to their own inbox.** When an agent learns something lasting about me, it writes one inbox entry. It cannot change the main memory, and it cannot write to another agent's inbox.
- **Consolidation merges the inboxes into main memory, without asking me.** Claude finds duplicates, updates and disagreements; plain code checks and applies each change. Every fact records who said it, when, and why it changed. Every run is a git commit, so I can look back and undo.
- **Disagreements are settled in a chat, when they matter.** The newer statement becomes the fact, the other is kept beside it, and the fact is marked "disputed". An agent asks me only when the difference matters for my question.
- **Agents read before they act.** Search covers the main memory and the inbox. Inbox results are marked "not merged yet".

## Where things live

| What | Where |
|---|---|
| Code (this repo) | `~/fun-stuff/digital-memory` |
| My memory data | `~/digital-memory-data` (separate folder, never pushed to GitHub) |

The data is kept apart from the code, so the code repo can become public one day without leaking personal facts.

## The MCP tools

| Tool | What it does |
|---|---|
| `search_memory(query)` | Plain text search over memory and inbox. Best match first. |
| `read_memory(id)` | Read one item. |
| `list_memory(type)` | List `preference`, `activity`, `inbox` or `all`. |
| `write_inbox(text, kind, topic)` | Save one fact to this agent's inbox. |
| `get_consolidation_batch()` | Local server only. The inbox entries waiting for consolidation, related facts, and how to propose. |
| `apply_consolidation(items)` | Local server only. Claude's decisions; code checks each one, applies the valid ones, and commits the run. |

Remote apps (Claude web, ChatGPT, Gemini) do not get the two consolidation tools, so they cannot change main memory.

The server also sends **instructions** when an agent connects: search memory before giving advice, and save lasting preferences without being asked. This text is in [server.py](src/digital_memory/server.py). It is our main lever to make agents use the memory.

## Run it

Needs [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run pytest
```

One server process runs per client. The client's name is fixed at start:

```bash
uv run dm-server --agent claude-desktop
```

### Claude Desktop

Add this to `~/Library/Application Support/Claude/claude_desktop_config.json`, then quit and reopen Claude Desktop:

```json
{
  "mcpServers": {
    "digital-memory": {
      "command": "/Users/<you>/fun-stuff/digital-memory/.venv/bin/dm-server",
      "args": ["--agent", "claude-desktop"]
    }
  }
}
```

### Remote: Claude web, ChatGPT, Gemini

The remote server runs at a fixed address through a Cloudflare named tunnel, and starts by itself (macOS launchd):

```bash
uv run dm-server set-passphrase                # once; only a hash is stored
cloudflared tunnel login                       # once; pick your domain
cloudflared tunnel create digital-memory
cloudflared tunnel route dns digital-memory memory.example.com
deploy/install-macos.sh memory.example.com     # starts server + tunnel now and at every login
```

Then add `https://memory.example.com/mcp` as a custom connector / plugin / app in each client, with OAuth. Each app's sign-in opens our page; type the passphrase. Logs are in `~/Library/Logs/digital-memory/`. To stop: `deploy/install-macos.sh --uninstall`.

### Claude Code

This repo has a `.mcp.json`, so Claude Code sessions in this folder get the server as agent `claude-code`.

## Consolidation (step 3)

In a Claude Desktop chat, say **"consolidate my Digital Memory inbox"** (plain "consolidate my memory" starts Claude's own memory skill instead). Claude calls `get_consolidation_batch`, decides what each inbox entry is, and calls `apply_consolidation`:

| Operation | When | What changes |
|---|---|---|
| add | Something new. Several entries saying the same thing become one fact. | A new fact file. |
| merge | Same as a fact already in memory. | The fact gets another source. |
| replace | A newer statement changes a fact ("switched to oat milk"). | The fact's text; the old text is kept in its history. |
| conflict | Two statements disagree, nothing says which is right. | The newer one becomes the fact, the other is kept beside it, marked "disputed". |
| ignore | Not a lasting fact. | Nothing; the entry is marked handled. |

A scheduled task in the Claude app ("Nightly Digital Memory consolidation") does this every night at 11 PM, while the app is open and the Mac is awake; if the app was closed, it runs at the next launch. Its prompt names the two tools directly. It runs in Auto mode, and with an empty inbox it stops after one call.

Code checks every item before applying it: the entries must be waiting, each is used once, the target fact must exist. Refused items come back with the reason, and their entries stay in the inbox. Handled entries drop out of search; the facts take their place.

Each fact keeps its history: `sources` (which agent, when, the original text) and `changes` (what each run did, and why). Search results show a short form (`saved_by`); `read_memory` shows everything.

Looking back, in a terminal:

```bash
uv run dm status
```

```bash
uv run dm log
```

```bash
uv run dm undo <commit>
```

`dm status` shows what is waiting and which facts are disputed. `dm log` shows each run with every change. `dm undo` puts the facts a change touched back as they were; its inbox entries stay handled, so the next run does not redo it. To edit a fact by hand, edit its file under `~/digital-memory-data/memory/`; the next run commits the edit on its own. Everything is in a local git repo in the data folder (`auth/` and `logs/` are not committed).

## Step 2 test: do agents use it?

1. **Write.** In a new Claude Desktop chat, mention a preference in passing. Does the agent save it without being told?
2. **Read.** In another new chat, ask for something where memory matters. Does the agent search first?
3. **Share.** Read in Claude Code a fact that Claude Desktop saved.

### Results

| Date | Client | Test | What we changed | Result |
|---|---|---|---|---|
| 2026-12-04 | Claude Desktop chat | Write: "I'm going to Lisbon next month. I always take an aisle seat on long flights. What should I pack?" | Server instructions + first tool descriptions | **Failed.** Nothing saved. Only a packing list. |
| 2026-12-04 | Claude Desktop chat | Same write test | Stronger tool descriptions: "use without being asked", with examples | **Failed.** Nothing saved. |
| 2026-12-04 | Claude Desktop chat | Same write test | My own text in Settings → Your Claude → Instructions | **Passed.** Saved two facts unasked ("Always takes an aisle seat on long flights", "Going to Lisbon in January 2027") and told me in one line. Unknown whether it searched first: Claude Desktop's log does not show tool calls. |
| 2026-12-04 | Claude Desktop chat | Read: "Help me choose a seat for my flight to Madrid." | Same as above | **Passed.** Call log: `search_memory("Madrid flight seat travel")` found both facts. The answer used the aisle-seat preference. It also searched Gmail for the booking. It did not save "flying to Madrid"; fair, since no date or detail was given. |
| 2026-12-04 | Claude Desktop chat | Write + read: "I'm training for a 10K race in May, any tips for this week?" | Same as above | **Passed.** It searched first (`running 10K race training fitness`, 0 results), then saved "Is training for a 10K race in May 2027". |
| 2026-12-04 | Claude Code (Code tab) | Share: search "10K race running training" | Same as above | **Passed, but weak.** Claude Code found the fact the chat saved. But both calls came from the same app connection: same client name (`local-agent-mode-digital-memory`), and the request counter continued (2, 3 from chat, 4 from Code). So the server cannot tell chat and Code apart. A real share test needs a different app: ChatGPT or Gemini in step 4. |
| 2026-12-04 | Claude web (claude.ai), remote via tunnel + OAuth | Read + write: "I've started learning Portuguese for my trip. What phrases should I learn first?" | Remote server; same Claude account instruction | **Passed.** Signed in with the passphrase (agent `claude-web` from the claude.ai redirect). Searched `Portugal Lisbon trip travel Portuguese` and found the Lisbon trip saved by Claude Desktop, then saved "Has started learning Portuguese for the January 2027 Lisbon trip" to its own inbox. First real share between two connections. Note: the connecting app calls itself `claude-code` / "Claude Code" 2.1.337, so the app name is not a reliable label; the OAuth agent name is. |
| 2026-12-04 | ChatGPT (web), remote | Read + write: "I've gone pescatarian. Can you plan my meals for this week?" | Remote server; no ChatGPT custom instructions (testing whether our server instructions are enough) | **Failed.** Sign-in worked (agent `chatgpt`, redirect `chatgpt.com/connector/oauth/...`) and ChatGPT listed the tools at connect time. But during the chat it made no MCP request at all: no search, no write. It said it would keep "pescatarian" in mind, i.e. in ChatGPT's own memory. |
| 2026-12-04 | ChatGPT (web), remote | Same message, plugin chosen in the chat's + menu | Plugin enabled per chat | **Failed.** Still no MCP request. |
| 2026-12-04 | ChatGPT (web), remote | Explicit: "Use the Digital Memory plugin to search my memory for anything about food, fitness or travel." | Asked by name | **Passed (plumbing).** Five searches (client `openai-mcp` 1.0.0). Found the trip, aisle seat and Portuguese facts (saved by Claude Desktop and Claude web) and the 10K race. **First share across vendors.** It did not save "pescatarian" (not asked to). |
| 2026-12-04 | ChatGPT (web), remote | Original message: "I've gone pescatarian. Can you plan my meals for this week?" | My own text in ChatGPT custom instructions | **Passed.** Searched twice first (found the 10K race), then saved "Is pescatarian." (topic `food/diet`) to `inbox/chatgpt/`. It did not ask me to confirm the write, although OpenAI's docs say writes need confirmation by default. |
| 2026-12-04 | Gemini (web), remote | "I am considering going plant-based" | Remote server; instruction step given to user | **Failed.** Sign-in worked: Google registered with six `*.googleusercontent.com/{r,a}/user_bound_custom-mcp-...` redirect URLs (agent `gemini`). It opened MCP sessions and listed tools, but called no tool. The answer used Gemini's own knowledge of me (cuisines, local restaurants), not our memory. |
| 2026-12-04 | Gemini (web), remote | Explicit: "@Digital Memory search my memory for anything about food, fitness or travel." | Asked by name | **Passed (plumbing).** Three searches and a list (client `Gemini` 1.0.0). Found facts saved by ChatGPT, Claude Desktop and Claude web. All four agents now share one memory. It offered to save "considering going plant-based" instead of saving unasked. |
| 2026-12-04 | Gemini (web), remote | Answered "yes" to its offer to save | Gemini asked for my permission first | **Passed.** Saved "Is pescatarian and currently exploring transitioning to a plant-based diet." with kind `update`, topic `food/diet`, to `inbox/gemini/`. A good case for consolidation: it overlaps ChatGPT's "Is pescatarian." |
| 2026-12-04 | Gemini (web), remote | "I am looking for a new job in another city. Which cities would work well for my habits and preferences?" | Two entries in Instructions for Gemini (check memory before advice; save new preferences without asking). A longer single instruction was refused by Gemini. | **Failed.** Gemini opened MCP sessions but called no tool, even though the question asks about my habits. Google's help pages only describe using a custom app by typing `@` and choosing it. |
| 2026-12-04 | Gemini (web), remote | Cycling meal plan, then "weekend cycling 8:30-10:00 AM" | Gemini skill imported from [clients/gemini/SKILL.md](clients/gemini/SKILL.md) | **Failed.** No tool call. Gemini *said* "From your Digital Memory", but used its own memory of past chats and Google data (e.g. USTA cycling, which is not in our memory). Asked to save, it said it "didn't have direct access" to Digital Memory "in this session". When I pointed this out, it saved "Plays cycling every weekend from 8:30 AM to 10:00 AM." (02:20 UTC, verified in the call log), without `@`. So the app *is* available without `@`; Gemini just does not use it on its own. |
| 2026-12-05 | Gemini (web), remote | "I plan to drive to Denver next week from Phoenix with my friend in an electric car..." | App title + description added; server restarted | **Failed, partly my fault.** The restart dropped Gemini's session (404, then 401), and Gemini said the app "isn't active". After I complained, it searched and saved "Driving from Phoenix to Denver with a friend in an electric car next week" (verified). It then misreported the search results. Fix on our side: the remote server now runs stateless, so restarts do not break apps. |
| 2026-12-05 | Gemini (web), remote | Follow-up: cap driving at 8 hours a day | Stateless server, app description, instructions, skill | **Passed, unprompted.** Searched `driving hours road trip preferences electric car`, then saved "Prefers driving a maximum of 8 hours per day on long road trips." Gemini asks me to confirm each write; Google's help page says it always does for custom apps. |
| 2026-12-05 | Gemini (web), remote, fixed URL | "I love Brand A cycling helmets, more than Brand B..." | Fixed URL; Google now lists the app as my domain name | **Failed.** No request at all reached the server, yet Gemini claimed it read the memory and saved the preference. Google's developer guide: an app is triggered by `@name` or naming it in the query, and then "remains in context" for the session; otherwise the model routes on the server instructions and tool descriptions. Ours broke Google's guidance (tool names, imperatives, capitals), so they were rewritten as a plain description of what the memory holds. |
| 2026-12-05 | Gemini (web), fixed URL | New chat: "I am planning a trip to Iceland next year. What is the best time to go there?" | Rewritten descriptions; app re-added (the first link to the fixed URL never completed) | **Failed, by design.** Gemini fetched the tool list but called nothing, and said the app's tools "aren't active in this turn" and to tag `@` plus my domain name. After the app was named, it searched and saved the trip (twice, as near duplicates). Conclusion: Gemini turns a custom app on only when the chat names it; then it stays on for that chat. Our text cannot change this. |
| 2026-12-05 | ChatGPT (web), fixed URL | Flights to Europe: "premium economy on flights over six hours" | None new | **Passed, unprompted.** One search (found facts from all four agents), then saved "Prefers premium economy on flights longer than six hours." No confirmation asked. |
| 2026-12-05 | Claude web, fixed URL | Same message | None new | **Passed, unprompted.** Searched, found ChatGPT's entry from 3 minutes earlier, and still saved its own copy: "Prefers premium economy on flights longer than 6 hours". Another duplicate for consolidation. |
| 2026-12-05 | Claude Desktop chat + `dm review` | Consolidation, first real run: "Consolidate my Digital Memory inbox" | Step 3 built. Plain "consolidate my memory" started Claude's own memory skill instead, so the tool description now names the Digital Memory inbox | **Passed.** 13 inbox entries became 10 proposals, 0 refused. All three test cases right: Gemini's two Iceland entries became one; ChatGPT's and Claude web's premium economy entries became one; "pescatarian" plus Gemini's later "exploring plant-based" became one. It also rewrote "next week" as "mid-December 2026" from the entry's date. I approved 6 and rejected 4. Each decision is a commit in the data folder; search now returns the 6 facts, and rejected entries no longer appear. Gap: facts have no end date, so a finished trip stays until removed by hand. |
| 2026-12-06 | ChatGPT, Claude Desktop | Dispute test: "I now prefer window seats on long flights, I like to sleep", then "Consolidate my Digital Memory inbox" | Consolidation without approval (section 3b) | **Passed.** ChatGPT saved it as an update; consolidation replaced the aisle-seat fact (reason: "now prefers" changes the earlier preference), keeping the old text in the fact's history. Replace, not dispute, is right: the user said "now". |
| 2026-12-06 | Gemini, named in the chat | "Help me pick a seat for a long flight" | None | **Failed, our bug.** Gemini searched and the server returned the window-seat fact first, yet Gemini said nothing about seats was saved and named only the last result. Cause: a list result goes out as one content block per item, and Gemini reads only the last block. Fix: search and list return one object holding the list. |
| 2026-12-06 | Gemini, named in the chat | Same question, new chat | Search and list return one object | **Passed.** One search; the answer used both the window seat for sleeping and premium economy. |

**Lesson so far:** Claude and ChatGPT use the memory on their own; Gemini only after the chat names the app once. server instructions and tool descriptions were not enough, in Claude Desktop or in ChatGPT. My own instruction in each app's settings was. Each app needs it once. Gemini also needed an app title and description that list the topics, plus a server that never drops its connection; then it searched and saved on its own (it still asks me to confirm each write). And Gemini may claim it used the memory when it did not; only the call log is reliable.

Since then, the server writes its own call log to `~/digital-memory-data/logs/calls.jsonl` (time, agent, tool, arguments, outcome, and everything the connecting app said about itself: name, version, protocol, capabilities, request metadata). Inbox entries also store the app's name, version and protocol. The app sets these, not the model.
