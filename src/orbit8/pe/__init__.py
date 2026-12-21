"""Post-editing workbench — the human editing tool (docs/POST_EDITING.md).

Deliberately NOT part of the agent: this package must never import the
orchestrator, chat, controller or stage graphs (a test enforces it). It
talks to the pipeline only through data — reading a job's segments when a
session starts, and (stage 6) writing approved results back.
"""
