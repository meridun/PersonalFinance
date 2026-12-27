# Work loop

Work one item per pass. The repository's work-loop profile gives the specifics.

1. **Find.** Release items that are no longer blocked, then take the next ready item, or the one
   the owner names.
2. **Plan.** Name each effect, the check that will prove it, and whether it can be undone. A
   playbook or a dry run can be the plan.
3. **Gate.** Wait for the owner to approve the plan or the dry run, unless the profile marks that
   kind of effect ungated. Never perform an owner-only effect: give the owner the exact action.
4. **Do.** Only what was planned. On a deviation, plan again.
5. **Verify.** Run the planned check. If the effect cannot be undone, check the preview first. On
   failure, stop; never adjust a result to make a check pass.
6. **Record.** Put the evidence on the item. Update knowledge only for a lesson that will recur.
   File follow-up work as a new item.
7. **Close.** Leave the item done, `needs-owner`, `blocked`, or open with what is left stated:
   nothing the next pass must guess.

- Repeat steps 2 to 5 for each effect in the item. A change to a rule or mapping that steers later
  passes is an effect.
- Keep all state on the item. On resuming one, confirm its notes against what actually exists. A
  step that is itself a loop keeps this boundary, gate rule and item.
- Hand the item to the owner (`needs-owner`, with the question) when nothing is left that you can
  do, and always for a judgment call. Record an answer that will apply again as a settled
  decision, and never ask it again.
- A pass that changes nothing needs no gate, record or close.
