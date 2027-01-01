"""Display-only projection for the vendor's explicitly marked generated appendix."""

MARKER = "已保存的身体信号与位置（独立于录音中的发言）。"
GENERATED_KINDS = {"summary", "reflection", "highlight"}


def without_machine_appendix(value, kind):
    if kind not in GENERATED_KINDS or not isinstance(value, str):
        return value
    # Full exact marker line only. No timestamp/health/location word filtering.
    pos = 0
    for line in value.splitlines(keepends=True):
        if line.strip() == MARKER:
            return value[:pos].rstrip("\r\n")
        pos += len(line)
    return value
