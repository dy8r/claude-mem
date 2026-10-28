---
name: mem-tidy
description: Judge pairs of memory notes that may repeat or contradict each other, so search returns one current answer. Run when the memory block mentions notes to tidy, or when the user asks to clean up memory.
disable-model-invocation: true
---

# Tidy memory

The nightly pass already merged exact repeats; these pairs need judgement.

1. Call `mcp__mem__tidy` with `action: "list"`. If empty, say "Nothing to tidy." and stop.
2. For each pair, compare the older and newer note (open the sources with `mcp__mem__get` if they are unclear) and decide:
   - **same**: both state the same fact; the newer folds into the older, which keeps its id and gains confidence.
   - **newer**: the newer note replaces the older, because the fact changed or the older was wrong (for preferences and project facts this only proposes it, for the `mem-review` skill).
   - **different**: they are about different things; keep both.
3. Show the user one short table of your verdicts (pair, verdict, one-line reason) and ask once whether to apply them. Apply what they confirm with `mcp__mem__tidy` (`action: "decide"`, `id`, `verdict`).

When unsure, say different: keeping two notes is cheaper than losing a true one.
