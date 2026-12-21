---
name: diagnose-request
tools: [record_unmet, status, list_skills, read_skill]
summary: a request no tool or action clearly covers — decide what it is before doing anything
triggers: [custom format, our format, our layout, export as, word count, can you make, is it possible, 自定义, 统计, 能不能]
---

# Diagnosing a request nothing clearly covers

Before acting on a request that no loaded skill or action obviously covers, decide which of these it is. **Never do something close instead and present it as what was asked.**

1. **An existing action in other words.** Check the action list and the skill index (`list_skills`, then `read_skill`). If one does exactly this, call it with the operator's scope.
2. **An existing action without the option asked for** (`variant`). For example, "run LQA only on dialogue" when LQA has no type filter. Say what the action can do, offer it, and record the gap.
3. **A change to the job that no action makes** (`no_action`). For example, editing a translation in place, or moving strings between files. Code you write must never change a job. Record the gap and say what would be needed.
4. **Something new to produce** (`new_output`): a file in another layout, a report, a custom check. If no tool produces it, record the gap and say so. Sandbox tasks with checks for these are coming (#99).
5. **A judgment call** (`judgment`), e.g. "make this NPC sound more casual". Offer a proposal the operator reviews; nothing is applied without their approval.
6. **Unclear** (`unclear`). Ask ONE question naming the options. Record the request only if it stays unclear after the answer.

## Recording a gap
Call `record_unmet` with:
- `request`: the operator's own words;
- `kind`: one of the above;
- `closest`: the nearest tool or action, if any;
- `needed`: one sentence on what would make it possible.

Then tell the operator plainly:
- what you can't do yet;
- what you can do instead (offer it, don't run it);
- that the request is logged for the team.
