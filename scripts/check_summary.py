"""Check structured hourly and daily summaries with synthetic speech only.

Set OPENAI_BASE_URL, OPENAI_MODEL and OPENAI_API_KEY before running this file.
The provider receives two independent, billable chat completion requests.
"""
import argparse
import http.client
import ipaddress
import json
import os
import sys
from urllib.parse import urlsplit


class SummaryCheckError(RuntimeError):
    """Safe for command-line display. Contains no request or response content."""


# Key sentences double as direct quotations. The owner is checked separately.
# Expected answers never enter the request. The caller cannot supply a transcript.
_SPEECH = (
    ("A", "09:05", "早上好。纸鸢展改到周六上午。负责人还没定。"),
    ("B", "09:24", "A quick update. Nora will print twelve blue tickets. Thanks."),
    ("C", "09:45", "刚才麦克风有杂音，现在好多了。"),
    ("D", "15:10", "下午好。小岚负责清点八盏纸灯。辛苦大家。"),
    ("E", "15:38", "One last thing. The south gate will close at six. No owner was assigned."),
    ("F", "15:49", "Thank you, everyone. Goodbye."),
)
_EXPECTED = {
    "A": ("纸鸢展改到周六上午", None),
    "B": ("Nora will print twelve blue tickets", "Nora"),
    "D": ("小岚负责清点八盏纸灯", "小岚"),
    "E": ("The south gate will close at six", None),
}
_INSTRUCTION = """你是会议记录员。对输入时段内的虚构中英文转录做摘录式总结。
仅输出一个 JSON 对象，包含 period（原样复制输入值）和 points（数组）。
每项只含 source_id、quote、owner 三个字段。每条安排、决定或任务提取一个要点。
quote 必须是表达这条要点的一句完整原文，保留原语言、人名、数量、时间，不改写，
不附加寒暄或其他句子。source_id 必须是该句所在输入的 id。忽略问候、告别及设备闲聊。
owner 仅在该条明确指定负责人时填写其原名，其余用 JSON null，不得推断或沿用其他人的姓名。
不要添加标题、解释、代码围栏或其他字段。"""
_LIMIT = 1024 * 1024


def _endpoint(value):
    try:
        if not value or any(c.isspace() or ord(c) < 32 for c in value):
            raise ValueError
        url = urlsplit(value)
        if (not url.hostname or url.username is not None or url.password is not None
                or any(c in value for c in ("?", "#", "\\"))
                or url.port == 0 or "%" in url.hostname):
            raise ValueError
        host = url.hostname
        if url.scheme == "http":
            if host == "localhost":
                host = "127.0.0.1"
            if not ipaddress.ip_address(host).is_loopback:
                raise ValueError
        elif url.scheme != "https":
            raise ValueError
        path = url.path.rstrip("/")
        if not path.endswith("/v1/chat/completions"):
            if not path.endswith("/v1"):
                path += "/v1"
            path += "/chat/completions"
        return url.scheme, host, url.port, path
    except (ValueError, TypeError, UnicodeError):
        raise SummaryCheckError("Use an HTTPS base URL without credentials or query strings. HTTP is local only.") from None


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _complete(endpoint, model, key, period, transcript):
    scheme, host, port, path = endpoint
    # http.client connects directly, without environment proxies or redirect handling.
    transport = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    message = {"period": period, "transcript": transcript}
    body = json.dumps({"model": model, "messages": [
        {"role": "system", "content": _INSTRUCTION},
        {"role": "user", "content": json.dumps(message, ensure_ascii=False)},
    ], "stream": False}, ensure_ascii=False).encode("utf-8")
    try:
        connection = transport(host, port, timeout=90)
        try:
            connection.set_debuglevel(0)
            connection.request("POST", path, body, {
                "Authorization": "Bearer " + key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            })
            response = connection.getresponse()
            if response.status != 200:
                raise SummaryCheckError(f"{period}: HTTP {int(response.status)}. No redirect followed.")
            raw = response.read(_LIMIT + 1)
        finally:
            connection.close()
    except SummaryCheckError:
        raise
    except Exception:
        raise SummaryCheckError(f"{period}: connection failed.") from None
    if len(raw) > _LIMIT:
        raise SummaryCheckError(f"{period}: response too large.")
    try:
        envelope = json.loads(raw, object_pairs_hook=_unique)
        content = envelope["choices"][0]["message"]["content"]
        return json.loads(content, object_pairs_hook=_unique)
    except (KeyError, IndexError, ValueError, TypeError, RecursionError):
        raise SummaryCheckError(f"{period}: invalid completion JSON.") from None


def _validate(result, period, transcript):
    if (not isinstance(result, dict) or set(result) != {"period", "points"}
            or result["period"] != period or not isinstance(result["points"], list)):
        raise SummaryCheckError(f"{period}: invalid summary schema.")
    sources = {row["id"]: row["text"] for row in transcript}
    missing = set(sources).intersection(_EXPECTED)
    for item in result["points"]:
        if not isinstance(item, dict) or set(item) != {"source_id", "quote", "owner"}:
            raise SummaryCheckError(f"{period}: invalid point schema.")
        ref = item["source_id"]
        quote = item["quote"]
        if not isinstance(ref, str) or ref not in missing:
            raise SummaryCheckError(f"{period}: invalid, duplicate or irrelevant reference.")
        expected, owner = _EXPECTED[ref]
        if (not isinstance(quote, str) or quote not in sources[ref]
                or quote.rstrip("。.") != expected):
            raise SummaryCheckError(f"{period}: unsupported quotation or missing key fact.")
        if item["owner"] != owner:
            raise SummaryCheckError(f"{period}: unsupported or missing owner.")
        missing.remove(ref)
    if missing:
        raise SummaryCheckError(f"{period}: incomplete summary.")


def check(base_url, model):
    """Validate two synthetic summaries, returning flags only. No local app data is read."""
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key or not isinstance(model, str) or not model.strip():
        raise SummaryCheckError("Set OPENAI_API_KEY and OPENAI_MODEL.")
    endpoint = _endpoint(base_url)
    for period in ("hourly", "daily"):
        transcript = [{"id": ref, "time": time, "text": text}
                      for ref, time, text in _SPEECH if period == "daily" or time.startswith("09:")]
        result = _complete(endpoint, model.strip(), key, period, transcript)
        _validate(result, period, transcript)
    return {"ok": True, "hourly": True, "daily": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.getenv("OPENAI_BASE_URL", ""))
    parser.add_argument("--model", default=os.getenv("OPENAI_MODEL", ""))
    args = parser.parse_args()
    try:
        print(json.dumps(check(args.base_url, args.model)))
    except SummaryCheckError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
