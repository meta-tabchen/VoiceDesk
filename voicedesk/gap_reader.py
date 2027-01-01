"""Read-only secondary audio checks, attached strictly by hash and file offsets."""
import sqlite3
from contextlib import closing
from pathlib import Path

def gap_readings(history_db, clips):
    db=Path(history_db).with_name("voice-qwen17.sqlite")
    if not clips or not db.exists():
        return []
    result={}
    try:
        with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True,timeout=.4)) as c:
            query="select a/100.0,b/100.0,txt from windows where sha=? and status='text' and trim(txt)<>''"
            for clip in clips:
                sha=clip["sha"]
                for a,b,text in c.execute(query,(sha,)):
                    if not clip["file_start"]<=a<clip["file_end"] or b<=a:
                        continue
                    start=clip["hour_start"]+a-clip["file_start"]
                    if not 0<=start<3600:continue
                    key=(sha,a,b)
                    row=dict(offset=start,end_offset=min(start+b-a,clip["hour_end"]),text=text,
                             play=dict(sha=sha,start=a),source='qwen17',id=f'qwen17:{sha}:{round(a*100)}:{round(b*100)}',kind='transcript',origin='qwen17',audio_status='available')
                    if key in result and result[key]!=row:result[key]=None
                    else:result[key]=row
    except sqlite3.Error:
        return []
    return sorted((x for x in result.values() if x),key=lambda x:x["offset"])
