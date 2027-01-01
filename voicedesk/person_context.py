"""Local contact annotations. Separate from names, biometric labels and corrections."""
from pathlib import Path
from threading import RLock
from functools import lru_cache
import json
from fastapi import HTTPException
from pydantic import BaseModel, Field
from voice_release_build import export_file

lock=RLock()
def path(db):
    return Path(db).with_name("person-context.json")

def read(db):
    p=path(db)
    return json.loads(p.read_text("utf8")) if p.is_file() else {}

class Card(BaseModel):
    revision:int=Field(ge=0)
    nickname:str=Field(default="",max_length=40)
    relation:str=Field(default="",max_length=20)
    tags:list[str]=Field(default_factory=list,max_length=10)
    note:str=Field(default="",max_length=300)
    use:bool=True
    media:bool=False

def update(db,sid,card,names,suggest=False):
    with lock:
        cards=read(db)
        old=cards.get(sid,{})
        if card.revision!=old.get("revision",0):
            raise HTTPException(409,"档案已在其他窗口修改，请刷新后再试")
        v=card.model_dump()
        for k in ("nickname","relation","note"):
            v[k]=v[k].strip()
        v["tags"]=list(dict.fromkeys(t.strip() for t in v["tags"] if t.strip()))
        if any(len(t)>20 for t in v["tags"]):
            raise HTTPException(422,"每个标签最多 20 个字")
        reserved=[n for k,n in names.items() if k!=sid and n]
        reserved.extend(x["nickname"] for k,x in cards.items() if k!=sid)
        if v["nickname"] and v["nickname"].casefold() in {n.strip().casefold() for n in reserved}:
            raise HTTPException(409,"这个称呼已有档案，请换一个")
        v.update(revision=card.revision+1,suggested=suggest)
        cards[sid]=v
        export_file(path(db),cards)
        return v

@lru_cache(2)
def _stories(p,stamp):
    return json.loads(p.read_text('utf8'))

def story(db,sid):
    p=Path(db).with_name("person-stories.json")
    if not p.exists():return {}
    result=_stories(p,p.stat().st_mtime_ns).get(sid)
    if not result:return {}
    from voice_release import current,ro
    from contextlib import closing
    from voice_workflow import latest_corrections
    release=current(db)
    if not release:return {}
    clips=[]
    decisions=latest_corrections(db)
    with closing(ro(release.file)) as pub,closing(ro(Path(db))) as src:
        for item in result['clips']:
            row=pub.execute("select sha,model,chunk_idx,segment_idx,revision,target_id from turns where uid=?",(item['uid'],)).fetchone()
            if not row:continue
            key=row[:4]
            event=decisions.get(key)
            target=row[5]
            if event and event['fingerprint']==row[4] and event['operation']!='reset':target=event['speaker_id']
            if target!=sid:continue
            raw=src.execute("select result from chunks where sha=? and model=? and idx=?",key[:3]).fetchone()
            if not raw:continue
            seg=json.loads(raw[0])["segments"][key[3]]
            from voice_workflow import segment_fingerprint
            if segment_fingerprint(seg)!=row[4]:continue
            clips.append(dict(clock=item['clock'],sha=key[0],start=seg["start"],end=seg["end"],text=seg["text"][:90]))
    if result['clips'] and not clips:return {}
    return dict(result,clips=clips)

def background(card):
    if not card:return None
    if not card["use"]:return {"media":True} if card["media"] else None
    return {k:v for k,v in card.items() if k not in ("revision","use") and v}
