"""Public report strings exclude configured credentials and private local paths."""

import re

PERSONAL = re.compile(r"(?i)(?:[A-Z]:[\\/]Users[\\/][^\s<>\"\n]+|/home/[^\s<>\"\n]+)")
AUTH = re.compile(
    r"(?i)(?:authorization\s*:\s*bearer\s+(?![$<{])[^\s\"<>]+|AIza[A-Za-z0-9_-]{20,})"
)


def sanitize(value, secrets=()):
    count = 0

    def visit(item):
        nonlocal count
        if isinstance(item, str):
            for secret in secrets:
                if secret and secret in item:
                    count += item.count(secret)
                    item = item.replace(secret, "[СЕКРЕТ СКРЫТ]")
            item, a = PERSONAL.subn("[ЛОКАЛЬНЫЙ ПУТЬ СКРЫТ]", item)
            item, b = AUTH.subn("[УЧЕТНЫЕ ДАННЫЕ СКРЫТЫ]", item)
            count += a + b
            return item
        if isinstance(item, list):
            return [visit(x) for x in item]
        if isinstance(item, dict):
            return {visit(k): visit(v) for k, v in item.items()}
        return item

    result = visit(value)
    return result, count
