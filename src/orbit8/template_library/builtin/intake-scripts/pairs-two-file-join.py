# Translation pairs from TWO files: a source export (argv[1]) and a
# per-locale export (argv[2]), joined on the id column, never row order.
import sys
from orbit8_read import sheets, find_header, emit

KEY = ("ID", "Key", "String ID", "文本ID")          # adjust to the files
SOURCE = ("Source", "中文", "简体中文", "English")
TARGET = ("Translation", "Target", "日本語", "Japanese", "French")


def column(path, names):
    """{key: text} from every sheet that has the key and the named column."""
    out = {}
    for table in sheets(path).values():
        header, keys = find_header(table, *KEY)
        if header is None:
            continue
        _, cols = find_header(table[header:header + 1], *names, within=1)
        if not cols:
            continue
        k, c = next(iter(keys.values())), next(iter(cols.values()))
        for row in table[header + 1:]:
            if k < len(row) and row[k].strip():
                out[row[k].strip()] = row[c] if c < len(row) else ""
    return out


source = column(sys.argv[1], SOURCE)
target = column(sys.argv[2], TARGET)
emit([{"key": key, "source": text, "target": target.get(key, "")}
      for key, text in source.items() if text.strip()])
