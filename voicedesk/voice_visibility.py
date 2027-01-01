"""Read-only views of speaker registration and pre-release speech counts."""
from contextlib import closing
from datetime import datetime, timedelta
from functools import lru_cache
import copy
import json
import sqlite3

from voice_release_build import gallery, ro
from voice_release import current, dbsig, is_speech, status

def registration(path, sid):
    enrollment = path.with_name("identity-enrollment.sqlite")
    from auto_reference import summary
    local = summary(path).get(sid,{})
    added = local.get('active',0)
    if not enrollment.exists():
        return {"approved":added, "active":bool(added), "auto":local}
    with closing(ro(enrollment)) as db:
        count = sum(row[1] == sid for row in gallery(db)[0])
    release = current(path)
    return {"approved":count+added, "active":bool(added or (count and release and release.gallery_ok())), "auto":local}

@lru_cache(3)
def _unpublished(path, reference, signature):
    # Scope anonymous labels to a recording. Never derive a cross-recording identity here.
    known = set()
    if reference:
        with closing(ro(reference)) as published:
            known.update(published.execute("select sha,model,idx from chunks"))
    counts = {}
    with closing(ro(path)) as db:
        db.execute("begin")
        sources = dict(db.execute("select sha,timeline from sources where state='complete'"))
        for sha,model,idx in db.execute("select sha,model,idx from chunks"):
            if (sha,model,idx) in known or sha not in sources:
                continue
            try:
                spans = json.loads(sources[sha])
                data = db.execute("select result from chunks where sha=? and model=? and idx=?", (sha,model,idx)).fetchone()
                for row in json.loads(data[0]).get("segments",[]):
                    if not is_speech(row.get("text")):
                        continue
                    t = float(row["start"])
                    for span in spans:
                        if span["fileStart"] <= t < span["fileEnd"]:
                            stamp = datetime.fromisoformat(span["recordedStart"]) + timedelta(seconds=t-span["fileStart"])
                            key = (stamp.date().isoformat(), str(stamp.hour))
                            counts[key] = counts.get(key,0) + 1
                            break
            except (TypeError,ValueError,KeyError,OverflowError):
                continue
    return counts

def overview(path):
    data = status(path)
    if data.get("includes_live_history") or not path.is_file() or data.get("outstanding_sources") == 0:
        return data
    release = current(path)
    if release and release.meta["version"] != data.get("version"):
        return status(path)
    try:
        counts = _unpublished(path, release.file if release else None, dbsig(path))
    except sqlite3.Error:
        return data
    if not counts:
        return data
    data = copy.deepcopy(data)
    days = {day["day"]:day for day in data["days"]}
    def blank():
        return dict(total=0, named=0, anonymous=0, confirmed=0, pending=0)
    category = "pending" if release else "local_only"
    for (day,hour),n in counts.items():
        item = days.setdefault(day,dict(day=day,hours={},**blank()))
        slot = item["hours"].setdefault(hour,blank())
        for obj in (data,item,slot):
            obj["total"] = obj.get("total",0)+n
            obj[category] = obj.get(category,0)+n
    data["days"] = [days[d] for d in sorted(days,reverse=True)]
    data["latest_speech_day"] = max(days)
    data["latest_speech_hour"] = max(map(int, days[max(days)]["hours"]))
    return data
