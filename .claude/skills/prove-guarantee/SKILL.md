---
name: prove-guarantee
description: Checks whether something that must always hold in datacrystal really does, by searching for a counterexample on the real code, and records it as a guarantee. Use when the user asks to prove, verify or guarantee a property, asks "can this ever happen?", wants an invariant or an ADR ruling checked, or when a change touches code that GUARANTEES.md names under "Enforced in". Not for ordinary tests of a feature.
---

# Prove a guarantee

Read `docs/design/PROVING.md` and follow its steps in order; it is the one description of the method.
Read the entry in `docs/design/GUARANTEES.md` first if the guarantee is already listed.

- Work on a branch in a worktree of its own: step 2 breaks the code on purpose.
- Without a named guarantee, propose the one whose failure would be silent and expensive, and say why.
- A counterexample that is a security defect goes to the owner in the conversation, not into anything public.
- Only the owner changes or removes a guarantee.

Report four things: the guarantee in one sentence, what was tried, the counterexample or the scope in which there is none, and what the check cannot see.
