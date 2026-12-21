# Stream — <name>

| Field   | Value                                              |
|---------|----------------------------------------------------|
| Stream  | YYYYMMDD-<stream-slug>                             |
| Started | YYYY-MM-DD                                         |
| Status  | in-progress \| done \| delivered                   |
| Goal    | <one line: what this engagement produces>          |

## Inputs

<!-- Exact paths, so months later the lineage is unambiguous.
     Received files: cite the intake drop folder (see ../../INTAKE_LOG.md).
     Prior streams / reference assets: cite their paths too. -->

- `10-received/YYYYMMDD-<label>/<file>`
- `40-reference/<locked asset>` (if building on a prior stream)

## Outputs

<!-- What was produced and where the final artifact went. -->

| Artifact | In this stream | Final destination |
|----------|----------------|-------------------|
| <e.g. bug report xlsx> | `output/...` | `30-deliverables/YYYYMMDD-<label>/` |
| <e.g. locked glossary> | `...` | `40-reference/` |

## Log

<!-- Reverse-chronological notes: decisions, reruns, client feedback. -->

- YYYY-MM-DD — <note>
