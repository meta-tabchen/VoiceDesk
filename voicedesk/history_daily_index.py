"""Incremental read projection for immutable committed history chunks.

Production writes chunks with INSERT/INSERT OR REPLACE (new rowid), never in-place
editing. Unknown same-row changes without a structural delta trigger a full refresh.
A projection is never shared across DB paths or manual identity/decision revisions.
"""
from collections import defaultdict
from datetime import date,timedelta
import json
from identity_workflow import source_timeline_map,merged_intervals
from voice_workflow import valid_span,segment_fingerprint

DAY=86400*1000000
OFFSET=8*3600*1000000
EPOCH=date(1970,1,1)

class DailyEvidenceIndex:
    def __init__(self):
        self.path=None
        self.raw_stamp=None
        self.rows={}
        self.timelines={}
        self.source_metadata=()
        self.sources={}
        self.refresh_count=0
        self.rebuilt_sources=0

    def read(self,c,path,raw_stamp,identity,models,decisions):
        if self.path!=path:self.__init__();self.path=path
        timelines=defaultdict(list)
        source_metadata=[]
        for r in c.execute("SELECT sha,asset,revision,timeline,state,duration FROM sources ORDER BY asset,revision"):
            timelines[r["sha"]].append(r["timeline"])
            source_metadata.append((r["sha"],r["asset"],r["revision"],r["state"],r["duration"]))
        source_metadata=tuple(source_metadata)
        timelines={k:tuple(sorted(x or "" for x in v)) for k,v in timelines.items()}
        rows=defaultdict(list)
        # Metadata-only query; never transfer raw transcript strings for unchanged sources.
        for r in c.execute("SELECT rowid,sha,model,idx,start,duration FROM chunks ORDER BY sha,model,idx"):
            rows[r["sha"]].append((r["rowid"],r["model"],r["idx"],r["start"],r["duration"]))
        rows={k:tuple(v) for k,v in rows.items()}
        changed={k for k in rows.keys()|self.rows.keys() if rows.get(k)!=self.rows.get(k)}
        timeline_changed={k for k in timelines.keys()|self.timelines.keys() if timelines.get(k)!=self.timelines.get(k)}
        # Direct existing-row updates are not part of production history's append
        # contract; ordinary standalone edits remain visible when no rows changed.
        if self.raw_stamp is not None and raw_stamp!=self.raw_stamp and not changed and source_metadata==self.source_metadata and not timeline_changed:
            changed=set(rows)
        by_decisions=defaultdict(dict)
        for k,v in decisions.items():by_decisions[k[0]][k]=v
        live=set()
        for sha,descriptors in rows.items():
            if not timelines.get(sha) or not models.get(sha):continue
            live.add(sha)
            ds=by_decisions.get(sha,{})
            old=self.sources.get(sha)
            # Identity canonicalization may change on an explicit merge/undo;
            # keep raw intervals, and apply identity mapping only when aggregating.
            key=(models[sha],tuple(v["id"] for _,v in sorted(ds.items())))
            if sha in changed or sha in timeline_changed or old is None or old[0]!=key:
                self.sources[sha]=(key,self.build_source(c,sha,models[sha],timelines[sha],ds))
                self.rebuilt_sources+=1
        self.sources={sha:v for sha,v in self.sources.items() if sha in live}
        self.rows=rows;self.timelines=timelines;self.source_metadata=source_metadata;self.raw_stamp=raw_stamp;self.refresh_count+=1
        intervals=defaultdict(lambda:defaultdict(list))
        days={}
        for _,parts in self.sources.values():
            for (raw,day),spans in parts.items():
                sid=identity.canonical(raw)
                if sid not in identity.groups:continue
                if day not in days:days[day]=(EPOCH+timedelta(days=day)).isoformat()
                intervals[sid][days[day]].extend(spans)
        return {sid:{day:sum(b-a for a,b in merged_intervals(spans))/1000000 for day,spans in ds.items()}
                for sid,ds in intervals.items()}

    @staticmethod
    def build_source(c,sha,model,raw_timelines,decisions):
        timelines=[]
        for raw in raw_timelines:
            try:data=json.loads(raw or "[]")
            except (ValueError,TypeError):continue
            if isinstance(data,list):timelines.append(data)
        mapping=source_timeline_map(timelines)
        intervals=defaultdict(list)
        if not mapping:return intervals
        for r in c.execute("SELECT sha,model,idx,start,duration,result FROM chunks WHERE sha=? AND model=?",(sha,model)):
            for i,seg in enumerate(json.loads(r["result"]).get("segments",[])):
                sid=seg.get("global_id")
                event=decisions.get((sha,model,r["idx"],i))
                if event and event["operation"]!="reset" and event["fingerprint"]==segment_fingerprint(seg):
                    sid=event["speaker_id"] if event["operation"]=="assign" else None
                if sid is None:continue
                span=valid_span(seg.get("start"),seg.get("end"),r["start"],r["start"]+r["duration"])
                if not span:continue
                lo,hi=(round(v*1000000) for v in span)
                for a,b,origin in mapping:
                    x,y=max(a,lo),min(b,hi)
                    if x>=y:continue
                    x+=origin;y+=origin
                    while x<y:
                        day=(x+OFFSET)//DAY
                        z=min(y,(day+1)*DAY-OFFSET)
                        intervals[(sid,day)].append((x,z));x=z
        # Coalesce per source to keep memory bounded and global union cheap.
        return {k:merged_intervals(v) for k,v in intervals.items()}
