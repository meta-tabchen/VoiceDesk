import json
"""Local setup for optional integrations."""
from importlib.util import find_spec
from pathlib import Path
from threading import Lock
from fastapi import APIRouter, Request, HTTPException
from pydantic import BaseModel, Field, ConfigDict
from local_settings import FILE, read, resolve

router = APIRouter()
lock = Lock()

class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    auto_enroll: bool = False
    models_dir: str = Field(max_length=512)
    auday_cli: str = Field(max_length=512)
    sync_python: str = Field(max_length=512)
    media_tags: list[str] = Field(max_length=10)

def describe(opts):
    models, cli, py = resolve(opts)
    return dict(**opts, ready=dict(
        moss=(models/"moss/model.safetensors").is_file(),
        qwen17=(models/"qwen17/READY.txt").is_file(),
        aligner=(models/"aligner/READY.txt").is_file(),
        speaker=(models/"official/campplus-zh-en-16k-advanced.onnx").is_file(),
        sync=cli.is_file() and py.is_file(),
        torch=find_spec("torch") is not None))

@router.get("/api/setup")
def get_settings():
    return describe(read())

@router.put("/api/setup")
def store(settings: Settings, request: Request):
    if request.headers.get("origin") != "http://" + request.headers["host"]:
        raise HTTPException(403, "仅可从本机设置页保存")
    opts = settings.model_dump()
    for key, expected in (("models_dir", None), ("auday_cli", "auday.py"), ("sync_python", "python.exe")):
        value = opts[key]
        if not value:
            continue
        path = Path(value)
        if (not path.is_absolute() or not path.drive[:1].isalpha() or ".." in path.parts
                or "\x00" in value or (expected and path.name.lower() != expected)):
            raise HTTPException(422, "请填写本机绝对路径，脚本和解释器应为 auday.py 和 python.exe")
        if not (path.is_file() if expected else path.is_dir()):
            raise HTTPException(422, "本机找不到指定文件或目录")
    if any(not t or len(t)>20 for t in settings.media_tags):
        raise HTTPException(422, "每个标签需要 1 到 20 个字")
    opts["media_tags"] = list(dict.fromkeys(settings.media_tags))
    with lock:
        temp = FILE.with_suffix(".tmp")
        temp.write_text(json.dumps(opts, ensure_ascii=False, indent=2), "utf8")
        temp.replace(FILE)
    from voice_refresh import schedule
    schedule()
    return describe(opts)
