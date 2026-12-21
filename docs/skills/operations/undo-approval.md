---
name: undo-approval
tools: [status, undo_approval]
summary: undo the most recent sign-off
action: undo_approval
triggers: [sign-off, approval]
---

# Undoing a sign-off

Only the **most recent** approval can be undone; repeat to go further back. Undo restores the job to the snapshot taken when that gate was approved:
- work produced since is **archived**, not deleted;
- post-editing written back since is **applied again**, so no human work is lost.

Approvals made before snapshots existed can be undone only in best-effort mode (`best_effort: true`), which leaves the databases as they are.

Call `undo_approval` with the gate (default: the latest) and a **reason**. If the operator gave none, ask for the reason in one short question. The confirmation shows what will be archived and re-applied.
