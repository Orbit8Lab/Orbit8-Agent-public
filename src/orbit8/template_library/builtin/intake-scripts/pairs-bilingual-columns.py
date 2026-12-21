# Translation pairs from ONE sheet with a source column and a target
# column (other language columns ignored), paired on the same row.
import sys
from orbit8_read import sheets, find_header, emit

KEY = ("ID", "Key", "String ID", "文本ID")          # adjust to the file
SOURCE = ("Source", "English", "中文", "简体中文")
TARGET = ("Translation", "Target", "日本語", "繁體中文")

records = []
for name, table in sheets(sys.argv[1]).items():
    header, src = find_header(table, *SOURCE)
    if header is None:
        continue
    _, tgt = find_header(table[header:header + 1], *TARGET, within=1)
    _, keys = find_header(table[header:header + 1], *KEY, within=1)
    if not tgt:
        continue
    s, t = next(iter(src.values())), next(iter(tgt.values()))
    k = next(iter(keys.values()), None)
    for r, row in enumerate(table[header + 1:], start=header + 2):
        if s >= len(row) or not row[s].strip():
            continue
        # no id column (a term list): the source text is the key
        key = row[k] if k is not None and k < len(row) and row[k].strip() else row[s]
        records.append({"key": key, "source": row[s],
                        "target": row[t] if t < len(row) else ""})
emit(records)
