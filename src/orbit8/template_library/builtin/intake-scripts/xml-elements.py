# XML where each string is an element with an id-like attribute and text
# (e.g. <entry id="UI_START">Start</entry>). Inline tags are kept verbatim.
import sys
from defusedxml import ElementTree as ET

from orbit8_read import emit

ELEMENT = "entry"                       # adjust: the element holding a string
ID_ATTRS = ("id", "name", "key")

def inner(el):
    body = (el.text or "") + "".join(ET.tostring(c, encoding="unicode") for c in el)
    return body

records = []
for i, el in enumerate(ET.parse(sys.argv[1]).getroot().iter(), 1):
    if el.tag.split("}")[-1] != ELEMENT:
        continue
    key = next((el.get(a) for a in ID_ATTRS if el.get(a)), f"{ELEMENT}{i:05d}")
    records.append({"key": key, "text": inner(el), "context": el.get("comment", "")})
emit(records)
