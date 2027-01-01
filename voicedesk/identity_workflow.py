"""Append-only human-reviewed identity presentation. Never changes biometric evidence.

Each raw speaker remains an independent model cluster. Merge edges only resolve
display/search attribution, alias and names are explicit human decisions, and
undo removes an edge from the current view without erasing the historical event.
"""
import json
import math
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from voice_workflow import correction_path, speaker_state, valid_span, segment_fingerprint,decision_schema,insert_decision


class IdentityConflict(ValueError):
    pass


class IdentitySnapshot:
    def __init__(self, rows, events=()):
        self.rows={r["id"]:dict(r) for r in rows}
        self.events=[dict(e) for e in events]
        self.revision=self.events[-1]["id"] if self.events else 0
        undone={e["undo_id"] for e in self.events if e["operation"]=="undo"}
        self.edges={}
        self.names={k:r["name"] for k,r in self.rows.items()}
        self.aliases={k:set() for k in self.rows}
        for e in self.events:
            op=e["operation"];sid=e["source_id"]
            if op=="merge" and e["id"] not in undone and sid in self.rows and e["target_id"] in self.rows:
                self.edges[sid]=e["target_id"]
            elif op=="name" and sid in self.rows:
                self.names[sid]=e["value"]
            elif op=="alias_add" and sid in self.rows:
                self.aliases[sid].add(e["value"])
            elif op=="alias_remove" and sid in self.rows:
                self.aliases[sid].discard(e["value"])
        self.groups={}
        for sid in self.rows:self.groups.setdefault(self.canonical(sid),[]).append(sid)
        self.undone=undone
        self.daily={}  # derived read-only evidence; never updates model templates or lifetime counts

    def canonical(self,sid):
        if sid is None:return None
        # Validated merge operations always link distinct roots. Protect a
        # legacy/corrupt external sidecar from making playback unbounded.
        visited=set()
        while sid in self.edges:
            if sid in visited:raise IdentityConflict("identity merge cycle")
            visited.add(sid);sid=self.edges[sid]
        return sid

    def members(self,sid):
        canonical=self.canonical(sid)
        return sorted(self.groups.get(canonical,[]),key=lambda k:(k!=canonical,k))

    def profile(self,sid,evidence_sources=None):
        canonical=self.canonical(sid)
        if canonical not in self.rows:return None
        members=self.members(canonical)
        name=self.names.get(canonical)
        seconds=round(sum(self.rows[k]["seconds"] for k in members),3)
        samples=sum(self.rows[k]["samples"] for k in members)
        days=self.daily.get(canonical,{})
        peak_day=max(days,key=lambda day:(days[day],day)) if days else None
        peak_seconds=days[peak_day] if peak_day else 0.0
        aliases=sorted({x for k in members for x in self.aliases[k]},key=str.casefold)
        prior=sorted({self.names[k] for k in members if self.names[k] and self.names[k]!=name})
        voice={}
        if hasattr(self,"voice_turns"):
            evidence_sources=self.voice_origins
            voice=dict(speaker_number=self.speaker_numbers.get(canonical),voice_turns=self.voice_turns.get(canonical,0),
                       voice_days=len(days),voice_last_day=max(days,default=None),voice_seconds=round(sum(days.values()),3))
            if canonical.startswith("vdw-"):
                seconds=voice["voice_seconds"]
                samples=voice["voice_turns"]
        return {"id":canonical,"canonical_id":canonical,"member_ids":members,"merged_count":len(members)-1,
                **voice,
                "name":name,"seconds":seconds,"model_evidence_seconds":seconds,"samples":samples,
                "name_only":all(self.rows[k].get("manual_identity",False) for k in members),
                "voiceprint_enrolled":False,
                "state":speaker_state(name,peak_seconds),"peak_day":peak_day,"peak_day_seconds":peak_seconds,
                "threshold_timezone":"Asia/Shanghai","aliases":aliases,"previous_names":prior,
                "alias_entries":[{"speaker_id":k,"alias":x} for k in members for x in sorted(self.aliases[k])],
                "identity_revision":self.revision,
                "recording_count":len({sha for k in members for sha in (evidence_sources or {}).get(k,())})}

    def event_view(self):
        return [{"id":e["id"],"operation":e["operation"],"source_id":e["source_id"],
                 "target_id":e["target_id"],"alias":e["value"] if e["operation"].startswith("alias_") else None,
                 "name":e["value"] if e["operation"]=="name" else None,"undo_id":e["undo_id"],
                 "created":e["created"],"active":e["id"] not in self.undone} for e in self.events]


# The owner is in China; calendar day is explicitly UTC+08:00, independent of
# the Windows timezone and of the timezone used to serialize a recording.
DAY_ZONE=timezone(timedelta(hours=8))

def merged_intervals(spans):
    result=[]
    for a,b in sorted(spans):
        if result and a<=result[-1][1]:result[-1][1]=max(result[-1][1],b)
        else:result.append([a,b])
    return result

def source_timeline_map(timelines):
    """File offsets -> wall clock unambiguous intervals; conflicting duplicate
    metadata must not double-count the same physical audio on two days."""
    spans=[]
    for pieces in timelines:
        for t in pieces:
            try:
                a,b=float(t['fileStart']),float(t['fileEnd'])
                dt=datetime.fromisoformat(t['recordedStart'].replace('Z','+00:00'))
                if not (math.isfinite(a) and math.isfinite(b) and 0<=a<b and dt.tzinfo is not None):continue
                # Microseconds preserve strict threshold without binary float day-boundary error.
                ia,ib=round(a*1_000_000),round(b*1_000_000)
                if ia>=ib:continue
                spans.append((ia,ib,round(dt.timestamp()*1_000_000)-ia))
            except (KeyError,TypeError,ValueError,AttributeError,OverflowError):continue
    boundaries=sorted({x for a,b,_ in spans for x in (a,b)})
    out=[]
    for a,b in zip(boundaries,boundaries[1:]):
        origins={o for x,y,o in spans if x<b and y>a}
        if len(origins)==1:
            o=next(iter(origins))
            if out and out[-1][1]==a and out[-1][2]==o:out[-1]=(out[-1][0],b,o)
            else:out.append((a,b,o))
    return out

def daily_speaker_evidence(c,identity,models,decisions):
    """Map only effective timed segments, one primary version per SHA. Human
    overrides and reviewed merge/undo take precedence; no guessed date."""
    timelines={}
    for r in c.execute('SELECT sha,timeline FROM sources'):
        try:data=json.loads(r['timeline'] or '[]')
        except (ValueError,TypeError):continue
        if isinstance(data,list):timelines.setdefault(r['sha'],[]).append(data)
    mapping={sha:source_timeline_map(items) for sha,items in timelines.items()}
    intervals={}
    for r in c.execute('SELECT sha,model,idx,start,duration,result FROM chunks'):
        if models.get(r['sha'])!=r['model'] or not mapping.get(r['sha']):continue
        for i,seg in enumerate(json.loads(r['result']).get('segments',[])):
            sid=seg.get('global_id');event=decisions.get((r['sha'],r['model'],r['idx'],i))
            if event and event['operation']!='reset' and event['fingerprint']==segment_fingerprint(seg):
                sid=event['speaker_id'] if event['operation']=='assign' else None
            sid=identity.canonical(sid)
            if sid not in identity.groups:continue
            span=valid_span(seg.get('start'),seg.get('end'),r['start'],r['start']+r['duration'])
            if not span:continue
            lo,hi=(round(v*1_000_000) for v in span)
            for a,b,origin in mapping[r['sha']]:
                x,y=max(a,lo),min(b,hi)
                if x>=y:continue
                x+=origin;y+=origin
                # Midnight in UTC+8; split a real interval instead of assigning
                # the entire recording to the day it started.
                while x<y:
                    day=datetime.fromtimestamp(x/1_000_000,DAY_ZONE).date()
                    end=round(datetime.combine(day+timedelta(days=1),datetime.min.time(),DAY_ZONE).timestamp()*1_000_000)
                    z=min(y,end)
                    intervals.setdefault(sid,{}).setdefault(day.isoformat(),[]).append((x,z));x=z
    return {sid:{day:sum(b-a for a,b in merged_intervals(spans))/1_000_000 for day,spans in days.items()} for sid,days in intervals.items()}


def confirmed_name_events(state,sid,name):
    """An explicit name confirmation is the only automatic same-name merge.
    Existing named roots win; no similarity inference, no retroactive sweep."""
    matching=[root for root in state.groups if state.names.get(root) is not None
              and state.names[root].strip()==name]
    if matching:
        # Legacy raw name predates sidecar confirmations; otherwise prefer the
        # earliest currently-effective name event, then stable ID for ties.
        last_name={e['source_id']:e['id'] for e in state.events if e['operation']=='name'}
        target=min(matching,key=lambda root:(last_name.get(root,0),root))
    else:target=sid
    events=[]
    if state.names.get(sid)!=name:events.append(('name',sid,None,name,None))
    if target!=sid and state.names.get(target)!=name:events.append(('name',target,None,name,None))
    merged=sorted((set(matching)|{sid})-{target})
    events.extend(('merge',source,target,None,None) for source in merged)
    return events,target,merged


def raw_profiles(c):
    rows=[dict(r) for r in c.execute("SELECT id,name,seconds,samples FROM speakers")]
    from voice_release import current
    path=c.execute("pragma database_list").fetchone()[2]
    release=current(path) if path else None
    if release:rows.extend(release.virtual.values())
    return rows


def evidence_sources(c):
    by={}
    for r in c.execute("SELECT DISTINCT speaker_id,sha FROM evidence"):
        by.setdefault(r["speaker_id"],set()).add(r["sha"])
    return by


def events_from(con):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='identity_events'").fetchone():return []
    return [dict(r) for r in con.execute("SELECT * FROM identity_events ORDER BY id")]


def manual_profiles(con):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_people'").fetchone():
        return []
    return [dict(id=r[0],name=None,seconds=0.,samples=0,manual_identity=True)
            for r in con.execute("SELECT id FROM manual_people ORDER BY created,id")]


def identity_schema(con):
    con.executescript(
        '''CREATE TABLE IF NOT EXISTS identity_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operation TEXT NOT NULL CHECK(operation IN ('merge','undo','name','alias_add','alias_remove')),
            source_id TEXT NOT NULL,target_id TEXT,value TEXT,undo_id INTEGER,created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS manual_people(
            id TEXT PRIMARY KEY, created REAL NOT NULL);
        ''')


def read_identity(history_db,rows):
    path=correction_path(history_db)
    if not path.exists():return IdentitySnapshot(rows)
    con=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=15)
    con.row_factory=sqlite3.Row
    try:
        con.execute('BEGIN')
        return IdentitySnapshot([*rows,*manual_profiles(con)],events_from(con))
    finally:con.close()


def change_identity(history_db,rows,revision,operation):
    """Serialize identity decisions with one CAS revision; callback validates and returns events."""
    path=correction_path(history_db);path.parent.mkdir(parents=True,exist_ok=True)
    con=sqlite3.connect(path,timeout=30);con.row_factory=sqlite3.Row
    try:
        identity_schema(con)
        con.commit();con.execute("BEGIN IMMEDIATE")
        state=IdentitySnapshot([*rows,*manual_profiles(con)],events_from(con))
        if revision is not None and revision!=state.revision:
            raise IdentityConflict("identity revision changed")
        new=operation(state)
        ids=[]
        for op,src,dst,value,undo in new:
            c=con.execute("""INSERT INTO identity_events(operation,source_id,target_id,value,undo_id,created)
                VALUES(?,?,?,?,?,?)""",(op,src,dst,value,undo,time.time()))
            ids.append(c.lastrowid)
        con.commit()
        return {"ok":True,"revision":ids[-1] if ids else state.revision,
                "event_id":ids[-1] if ids else None,"event_ids":ids}
    finally:
        con.close()


def assign_segment_name(history_db,rows,revision,sha,model,chunk_idx,segment_idx,segment,name,*,feedback=None,correction_revision=None):
    """Atomic name-only person creation (if needed) and a single reviewed turn.
    Never join/rename the anonymous source cluster and never write its vector.
    """
    path=correction_path(history_db)
    path.parent.mkdir(parents=True,exist_ok=True)
    con=sqlite3.connect(path,timeout=30);con.row_factory=sqlite3.Row
    try:
        identity_schema(con);decision_schema(con)
        con.execute("BEGIN IMMEDIATE")
        state=IdentitySnapshot([*rows,*manual_profiles(con)],events_from(con))
        if revision!=state.revision:raise IdentityConflict("identity revision changed")
        matches=[k for k in state.groups if (state.names.get(k) or "").strip()==name]
        if len(matches)>1:raise IdentityConflict("ambiguous existing name, select person")
        created=not matches
        if matches:target=matches[0];new_rev=state.revision
        else:
            target="M-"+uuid.uuid4().hex
            now=time.time()
            con.execute("INSERT INTO manual_people(id,created) VALUES(?,?)",(target,now))
            cur=con.execute("INSERT INTO identity_events(operation,source_id,target_id,value,undo_id,created) VALUES('name',?,NULL,?,NULL,?)",(target,name,now))
            new_rev=cur.lastrowid
        old=con.execute('SELECT COALESCE(MAX(id),0) FROM decisions WHERE sha=? AND model=? AND chunk_idx=? AND segment_idx=?',(sha,model,chunk_idx,segment_idx)).fetchone()[0]
        if correction_revision is not None and old!=correction_revision:raise IdentityConflict('correction changed')
        insert_decision(con,sha,model,chunk_idx,segment_idx,segment,"assign",target,feedback=feedback,target_name=name)
        con.commit()
        return dict(ok=True,canonical_id=target,identity_revision=new_rev,created_identity=created,voiceprint_enrolled=False)
    finally:con.close()


def vector_profiles(c,ids=None):
    # Only explicitly requested local comparison routes invoke this. Vectors
    # are used in memory for scoring and NEVER included in any HTTP response.
    if ids is not None:
        if not ids:return {}
        placeholders=",".join("?" for _ in ids)
        rows=c.execute(f"SELECT id,encoder,vector FROM speakers WHERE id IN ({placeholders})",tuple(ids))
    else:rows=c.execute("SELECT id,encoder,vector FROM speakers")
    out={}
    for r in rows:
        if ids is not None and r["id"] not in ids:continue
        try:
            v=json.loads(r["vector"])
            if not isinstance(v,list) or len(v)!=2:continue
            pair=[]
            for vector in v:
                if not isinstance(vector,list) or len(vector)<1:break
                vals=[float(x) for x in vector]
                if not all(math.isfinite(x) for x in vals):break
                n=math.sqrt(math.fsum(x*x for x in vals))
                if not n:break
                pair.append([x/n for x in vals])
            if len(pair)==2:out[r["id"]]=(r["encoder"],pair)
        except (TypeError,ValueError,OverflowError):
            continue
    return out


def compare_groups(state,left,right,vectors):
    best=None
    for a in state.members(left):
        for b in state.members(right):
            x=vectors.get(a);y=vectors.get(b)
            if not x or not y or x[0]!=y[0] or any(len(v)!=len(w) for v,w in zip(x[1],y[1])):continue
            individual=[max(-1.,min(1.,math.fsum(i*j for i,j in zip(v,w)))) for v,w in zip(x[1],y[1])]
            score=sum(individual)/2
            candidate=(score,individual,a,b)
            if best is None or candidate[0]>best[0]:best=candidate
    if best is None:return {"score":None,"encoder_scores":[],"pair":None,"suggested":False}
    score,individual,a,b=best
    return {"score":round(score,4),"encoder_scores":[round(x,4) for x in individual],
            "pair":{"left_id":a,"right_id":b},"suggested":bool(score>=.48 and individual[0]>=.36 and individual[1]>=.40)}
