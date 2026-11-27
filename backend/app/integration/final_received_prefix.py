"""Version 13B.2T prefix reader for explicit coverage fields; never repairs JSON."""

import json


def complete_prefix_records(text, *, scalar_keys=()):
    decoder = json.JSONDecoder()
    records = {}
    position = 0

    def whitespace(p):
        while p < len(text) and text[p].isspace():
            p += 1
        return p

    position = whitespace(position)
    if position >= len(text) or text[position] != "{":
        raise ValueError("Captured answer must start with a JSON object")
    position += 1
    while True:
        position = whitespace(position)
        try:
            key, position = decoder.raw_decode(text, position)
        except json.JSONDecodeError:
            return records, False
        if (
            key
            not in {
                "assessments",
                "findings",
                "limitations",
                "reviewed_section_ids",
                "clarification_questions",
                *scalar_keys,
            }
            or key in records
        ):
            raise ValueError("Unexpected or duplicate root key")
        position = whitespace(position)
        if position >= len(text) or text[position] != ":":
            return records, False
        position = whitespace(position + 1)
        if key in scalar_keys:
            try:
                value, position = decoder.raw_decode(text, position)
            except json.JSONDecodeError:
                return records, False
            records[key] = {"value": value}
            position = whitespace(position)
            if position >= len(text):
                return records, False
            if text[position] == "}":
                return records, whitespace(position + 1) == len(text)
            if text[position] != ",":
                return records, False
            position += 1
            continue
        if position >= len(text) or text[position] != "[":
            raise ValueError("Expected a root array")
        position += 1
        records[key] = {"records": [], "array_closed": False}
        first = True
        while True:
            position = whitespace(position)
            if position >= len(text):
                return records, False
            if text[position] == "]":
                records[key]["array_closed"] = True
                position += 1
                break
            if not first:
                if text[position] != ",":
                    return records, False
                position = whitespace(position + 1)
                if position >= len(text) or text[position] == "]":
                    return records, False
            start = position
            try:
                item, position = decoder.raw_decode(text, position)
            except json.JSONDecodeError:
                return records, False
            # The exact slice must itself be complete, independently parseable JSON.
            assert json.loads(text[start:position]) == item
            records[key]["records"].append({"record": item, "start": start, "end": position})
            first = False
        position = whitespace(position)
        if position >= len(text):
            return records, False
        if text[position] == "}":
            return records, whitespace(position + 1) == len(text)
        if text[position] != ",":
            return records, False
        position += 1
