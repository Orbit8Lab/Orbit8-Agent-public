# Workbook whose header is below banner/notes rows, possibly on several
# sheets with the same layout. Keys from an id column, else sheet+row.
import sys
from orbit8_read import sheets, find_header, emit

SOURCE = ("中文", "简体中文", "Chinese", "zh", "Source", "原文")   # adjust to the file
KEY = ("ID", "Key", "String ID", "文本ID")
NOTE = ("备注", "Note", "Comment", "Context")

records = []
for name, table in sheets(sys.argv[1]).items():
    header, cols = find_header(table, *SOURCE)
    if header is None:
        continue                      # notes / cover sheets have no source column
    _, keys = find_header(table[header:header + 1], *KEY, within=1)
    _, notes = find_header(table[header:header + 1], *NOTE, within=1)
    src = next(iter(cols.values()))
    key_col = next(iter(keys.values()), None)
    note_col = next(iter(notes.values()), None)
    for r, row in enumerate(table[header + 1:], start=header + 2):
        if src >= len(row) or not row[src].strip():
            continue
        key = row[key_col] if key_col is not None and row[key_col].strip() else f"{name}:{r}"
        records.append({"key": key, "text": row[src],
                        "context": row[note_col] if note_col is not None and note_col < len(row) else ""})
emit(records)
