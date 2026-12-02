"""Compact daily token mix for the three model labels on the status book."""
from collections import Counter
import json
import re
import struct
import zlib


def model_code(model):
    if not model or not model.isascii():
        return "Other"
    model = model.lower()
    gemini = re.fullmatch(r"gemini-\d+(?:\.\d+)?-(carbon|argon|neon|hydrogen)(?:-[a-z0-9-]+)?", model)
    if gemini:
        return {"carbon": "C", "argon": "Ar", "neon": "Ne", "hydrogen": "H"}[gemini[1]]
    gpt = re.fullmatch(r"gpt-(\d+(?:\.\d+)?)-(sol|astra|terra|luna)", model)
    if gpt:
        code = gpt[2][0].upper() + gpt[1]
    elif match := re.fullmatch(r"claude-(opus|sonnet|haiku)-(\d+)(?:-(\d{1,2}))?(?:-[a-z0-9-]+)?", model):
        code = match[1][0].upper() + match[2] + ("." + match[3] if match[3] else "")
    elif match := re.fullmatch(r"gemini-(\d+(?:\.\d+)?)-flash(?:-tiered)?", model):
        code = "F" + match[1]
    else:
        return "Other"
    return code if len(code) <= 7 else "Other"


class DailyModelMix:
    def __init__(self):
        self.tokens = Counter()
        self.complete = True

    def step(self, model, inputs, output):
        if output is None:
            return
        if inputs is None:
            self.complete = False
        elif inputs + output:
            self.tokens[model_code(model)] += inputs + output

    def finalize(self):
        ranked = sorted(self.tokens.items(), key=lambda item: (-item[1], item[0]))
        if not self.complete or not ranked or set(self.tokens) == {"Other"}:
            return "[]"
        if len(ranked) > 3:
            named = [(name, count) for name, count in ranked if name != "Other"][:2]
            ranked = named + [("Other", sum(self.tokens.values()) - sum(count for _, count in named))]
        total = sum(count for _, count in ranked)
        parts = [divmod(100 * count, total) for _, count in ranked]
        # Distribute the residual percentage points by largest remainder.
        rounded = [whole for whole, _ in parts]
        for i in sorted(range(len(parts)), key=lambda i: -parts[i][1])[:100 - sum(rounded)]:
            rounded[i] += 1
        return json.dumps([(name, pct) for (name, _), pct in zip(ranked, rounded)])


def model_crc(days, capacity):
    packed = bytearray()
    for shares in days.values():
        row = b"".join(struct.pack("8sB", code.encode("ascii"), percent) for code, percent in shares)
        packed.extend(row.ljust(27, b"\0"))
    return f"{zlib.crc32(packed.ljust(capacity * 27, bytes(1))):08x}"
