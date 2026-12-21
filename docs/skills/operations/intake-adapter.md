---
name: intake-adapter
tools: [status, inspect_file, list_files]
summary: read a source file nobody has a reader for, by writing a small script
triggers: [intake script, adapter, unknown format, unknown layout, cannot read the file, 读不了, 格式]
---

# Writing an intake script

A source file's layout is not one the built-in readers know, or they are unsure of it. Write a short Python script that extracts **every source-language string** once, with a stable key.

## How to read the file
- **Start from the structural profile:** sheets, sizes, rows from the top, middle and bottom, merged cells, the XML tag tree, and line patterns. It shows where the header is and which column holds which language. Do not guess from the first rows alone.
- **The built-in reader's proposal** (header row, key and source columns, with its confidence and reasons) is a good first guess. Use it unless the profile shows it is wrong.
- **Start from the closest template** and adjust it. Do not rewrite helpers that `orbit8_read` already has (`sheets`, `rows`, `find_header`, `lines`, `text`, `emit`).

## What a correct extraction is
- **Only source-language text.** In a bilingual sheet, the other columns are translations: leave them.
- **No header labels, banners, notes or blank cells.**
- **Every row of the source column,** on every sheet that has that layout. Sheets of notes or instructions are skipped.
- **Keys** come from the file's own id column. Otherwise use the sheet and row number. Keys never depend on iteration order.
- **Text verbatim:** placeholders (`{0}`, `%s`), tags and line breaks unchanged.
- **Comments and notes columns** go to `context`; length limits go to `max_len`.

## When a check fails
The retry message lists each failed check with the rows involved ("rows 3–22 of sheet 'UI' column C are Japanese"). Fix exactly that, and keep what was right.
