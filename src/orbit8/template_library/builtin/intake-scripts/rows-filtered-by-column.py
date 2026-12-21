# Only some rows are translatable: keep rows where a column has a given
# value (e.g. Type = "NPC" or 是否翻译 = "是"); the speaker/type becomes context.
import sys
from orbit8_read import rows, find_header, emit

table = rows(sys.argv[1])
header, cols = find_header(table, "Text", "Line", "台词", "原文", "Type", "类型", "Speaker")
names = [c.strip().lower() for c in table[header]]
src = names.index("text") if "text" in names else names.index("line")   # adjust
kind = names.index("type") if "type" in names else None
KEEP = {"npc", "dialogue", "对话"}                                    # adjust

records = []
for r, row in enumerate(table[header + 1:], start=header + 2):
    if kind is not None and row[kind].strip().lower() not in KEEP:
        continue
    if row[src].strip():
        records.append({"key": f"ROW_{r:05d}", "text": row[src],
                        "context": row[kind] if kind is not None else ""})
emit(records)
