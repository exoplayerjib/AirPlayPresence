---
name: Commit Message
description: Enforce this repository's commit message format — short title, short explanation, and a "Model: <model name>" footer — when creating or amending commits
---

# Commit Message Format

Every commit in this repo must follow this exact structure:

```
<Short imperative title>

<Short explanation: 1-3 sentences describing what changed and why>

Model: <model name>
```

## Rules

1. **Title** — one line, imperative mood, ≤ 50 chars, no trailing period.
   Examples: `Add seek debounce to worker`, `Fix tunnel restart backoff`.
2. **Blank line** between title and body, and between body and footer.
3. **Explanation** — 1–3 short sentences covering *what* changed and *why*.
   Wrap lines at ~72 chars. Do not narrate the process ("I will now...").
4. **Footer** — the last line must be exactly `Model: <model name>`.
   - `<model name>` is the model identifier currently driving the work
     (e.g. `z-ai/glm-5.3-flash`). Use the provider/model ID when known,
     otherwise the plain model name.
   - If the commit is created by a human without model assistance, use
     `Model: human`. Never omit the footer.

## Workflow

1. Stage the changes with `git add` (ask the user first if unsure what to stage).
2. Run `git diff --cached` to understand what is being committed.
3. Compose the message following the rules above.
4. Commit using a heredoc so the multi-line message and footer survive intact:

   ```sh
   git commit -m "$(cat <<'EOF'
   Short imperative title

   Short explanation of what changed and why.

   Model: z-ai/glm-5.3-flash
   EOF
   )"
   ```

5. Before finishing, verify with `git log -1 --pretty=%B` that:
   - the title is short and imperative,
   - an explanation body exists,
   - the last line starts with `Model: `.

If the user asks to amend or reword an existing commit, apply the same format to
the rewritten message.
