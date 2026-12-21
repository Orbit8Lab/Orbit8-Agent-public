# Roles and workflow — <Game Title>

**Project:** P00N-<slug> · <Client>
**Doc:** roles and workflow · v1 · draft
**Date:** YYYY-MM-DD (updated: YYYY-MM-DD)
**Owner:** <name> · **Audience:** all project parties

---

## Project roles

| Role | Name | Responsibilities | Contact |
|------|------|------------------|---------|
| Project lead / localization side | | Coordinates the project, delivers translation and LQA, talks to the dev team | |
| Project support | | | |
| Dev team | | Marks up source text, exports from the engine, integrates translations back | |
| Publisher | | Confirms target markets, compliance requirements and brand voice | |

<!-- Mark any role or responsibility not yet confirmed with ⚠️ and add it to
     the to-do list below. -->

## Delivery workflow

<!-- Three-lane swimlane (dev team / Orbit8Lab / publisher):
     export → format review → style analysis → glossary → AI translation +
     LQA → defect report → delivered translations + asset → imported back
     into the build → UI testing → release → incremental update loop.
     Map it to the stages and gates (G0–G5): note which party signs each
     human checkpoint. -->

```
Dev team                  Orbit8Lab                    Publisher
────────                  ─────────                    ─────────
   │── export strings ─────→│                           │
   │                        ├── …                       │
```

## Communication documents

| Document | Purpose |
|----------|---------|
| Issues to raise with the dev team | Export format alignment, problem list, recommendations for the build side |
| Resources needed from the dev team | Checklist of what the dev team prepares |
| Orbit8Lab localization primer (PDF) | Introduction to localization for teams new to it |

## Next steps

- [ ] <item to confirm, owner>
