# Text file of `key = value` (or key<TAB>value) lines; `#` or `//` lines
# are comments and the comment just above a line becomes its context.
import re
import sys
from orbit8_read import lines, emit

PAIR = re.compile(r'^\s*"?([^"=\t]+?)"?\s*(?:=|\t)\s*"?(.*?)"?\s*;?\s*$')
records, note = [], ""
for n, line in lines(sys.argv[1]):
    stripped = line.strip()
    if not stripped:
        continue
    if stripped.startswith(("#", "//", ";")):
        note = stripped.lstrip("#/; ").strip()
        continue
    m = PAIR.match(line)
    if m:
        records.append({"key": m.group(1).strip(), "text": m.group(2), "context": note})
        note = ""
emit(records)
