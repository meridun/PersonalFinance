# Work-loop profile: <PROJECT>

The blank template. Fill a copy **outside** `workloop/` — a section of the repository's agent
instructions is enough — so a re-sync of `workloop/` never overwrites the answers. Keep each
answer to a line or two; point at a file where more is needed.

- **Tracker:** where items live (a tracker, or a tool's own queue) and how the next one is chosen.
  Optionally the goal, and a roadmap that orders the items.
- **Instructions:** project rules, plus per-target playbooks where targets differ.
- **Tools:** what the agent may use to act. Where a deterministic tool exists, it is the only way
  to change state.
- **Boundary:** what the agent must never do or touch, and where data may and may not go, the
  tracker and the record included.
- **Gate rule:** every kind of effect is gated unless listed here.
  - Owner-only (the agent never acts):
  - Ungated (only if reversible, inside the boundary, and checked deterministically):
- **Check:** what counts as verified, per kind of effect.
- **Sinks:** where output, knowledge and settled decisions are written.
