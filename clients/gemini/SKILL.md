---
name: digital-memory
description: Use in every chat where the user asks for advice, recommendations or plans about their own life (travel, food, shopping, health, fitness, work, jobs, cities, family, money, plans), or mentions a preference, habit or plan of their own. Checks and updates the user's Digital Memory app, which their other AI assistants share.
---

# Digital Memory

The user keeps a personal memory in the **Digital Memory** custom app. Their other AI assistants (Claude, ChatGPT) read and write the same memory, so it often knows things you do not.

## Before you answer
1. Use the Digital Memory app's `search_memory` tool with a few plain keywords from the request. Example: for "which US cities suit my habits?", search "city habits preferences", then "food diet", "fitness", "travel".
2. Use what you find in your answer. Say in one short line that it came from their Digital Memory.
3. Items marked "inbox (not reviewed yet)" are likely true but not yet confirmed by the user.

## When the user mentions something lasting
If the user states a lasting preference ("I always take an aisle seat"), a habit, or a current plan ("I'm going to Lisbon in January"), save it with the Digital Memory app's `write_inbox` tool, without asking:
- One fact per call, in plain words, third person: "Prefers aisle seats on long flights".
- kind "update" if it replaces something earlier ("switched to oat milk"), else "new".
- Then tell the user in one line what you saved.

Do not save passwords, ID or card numbers, or small talk.
