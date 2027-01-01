"""Opt-in reference registry and reversible identity read overlay; no history writes."""
from pathlib import Path
from contextlib import closing
from hashlib import sha256
import json,math,sqlite3,time,uuid
import numpy as np
from known_gallery_experiment import vector
ENCODER="ReDimNet2plus+CAMPPlus-v1"
def overlay_path(history_db):return Path(history_db).with_name("identity-enrollment.sqlite")
THRESHOLD=.60
MARGIN=.08

def canonical(x):return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(",",":"))
def digest(x):return sha256(canonical(x).encode()).hexdigest()
def file_digest(p):
    h=sha256()
    with Path(p).open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
    return h.hexdigest()
def cpu_authority_signature(history_db):
    """Invalidate derived caches when CPU model authority is revoked or changes."""
    from voice_release import dbsig
    auto=Path(history_db).with_name('auto-matches.sqlite')
    generation=dbsig(auto) if auto.is_file() else None
    marker=Path(history_db).with_name('b6-cpu-validation.json')
    if not marker.is_file():return generation
    try:
        m=json.loads(marker.read_text('utf8'));e=Path(m['evidence_path'])
        return (file_digest(marker),file_digest(e) if e.is_file() else None,generation)
    except (OSError,KeyError,ValueError):return ('invalid_cpu_authority',generation)


def gallery_matches(state,templates):
    from b6_overlay import MODEL
    return all(state.canonical(t['speaker_id'])==t['speaker_id'] and state.names.get(t['speaker_id'])==json.loads(t['review_provenance']).get('speaker_name') for t in templates if t['encoder']==MODEL)


def read_db(path):
    c=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5);c.row_factory=sqlite3.Row;return c

def write_db(path):
    p=Path(path);p.parent.mkdir(parents=True,exist_ok=True);c=sqlite3.connect(p,timeout=10);c.row_factory=sqlite3.Row
    if {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")} & {"chunks","sources","speakers","records","decisions","identity_events"}:
        c.close();raise ValueError("Use a separate enrollment/overlay sidecar")
    # Separate sidecar, stable active generation remains readable while an
    # inactive generation is replayed in one writer transaction.
    c.execute('PRAGMA journal_mode=WAL')
    c.executescript('''CREATE TABLE IF NOT EXISTS enrollment_templates(id TEXT PRIMARY KEY,speaker_id TEXT NOT NULL,source_sha TEXT NOT NULL,start REAL NOT NULL,end REAL NOT NULL,audio_sha TEXT NOT NULL,encoder TEXT NOT NULL,embedding TEXT NOT NULL,quality TEXT NOT NULL,review_digest TEXT NOT NULL,review_provenance TEXT NOT NULL,created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS enrollment_events(id INTEGER PRIMARY KEY AUTOINCREMENT,template_id TEXT NOT NULL,operation TEXT NOT NULL,created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS overlay_runs(id TEXT PRIMARY KEY,source_signature TEXT NOT NULL,identity_revision INTEGER NOT NULL,enrollment_revision INTEGER NOT NULL,created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS overlay_rows(run_id TEXT NOT NULL,sha TEXT NOT NULL,model TEXT NOT NULL,chunk_idx INTEGER NOT NULL,segment_idx INTEGER NOT NULL,segment_revision TEXT NOT NULL,original_id TEXT,target_id TEXT NOT NULL,target_name TEXT NOT NULL,score REAL NOT NULL,gap REAL,template_ids TEXT NOT NULL,PRIMARY KEY(run_id,sha,model,chunk_idx,segment_idx));
    CREATE TABLE IF NOT EXISTS overlay_events(id INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT,created REAL NOT NULL);''');return c

def revision(c):return c.execute('SELECT COALESCE(MAX(id),0) FROM enrollment_events').fetchone()[0]
def active_rows(c):
    return [dict(r) for r in c.execute('''SELECT t.* FROM enrollment_templates t JOIN enrollment_events e ON e.template_id=t.id WHERE e.id=(SELECT MAX(id) FROM enrollment_events WHERE template_id=t.id) AND e.operation='approve' ORDER BY t.id''')]
def active(path):
    if not Path(path).is_file():return [],0
    with closing(read_db(path)) as c:return active_rows(c),revision(c)

def quality_valid(q):
    fields=['speech','ratio','longest','clipping','duration']
    if not all(isinstance(q.get(k),(int,float)) and math.isfinite(q[k]) for k in fields):return False
    return (q.get('candidate_pass') is True and 5<=q['speech']<=q['duration']<=15 and .8<=q['ratio']<=1 and 4<=q['longest']<=q['speech'] and 0<=q['clipping']<=.005 and (q.get('snr_proxy') is None or q['snr_proxy']>=15))

def approve_review(path,manifest,review,clip_root,state,verify_original,embed_approved,*,confirmed=False):
    """Exact user yes+clean approval, original SHA/span validation, recomputed WAV vector."""
    if not confirmed:raise ValueError('Explicit approval required')
    raw={k:v for k,v in manifest.items() if k!='manifest_sha'}
    if digest(raw)!=manifest.get('manifest_sha') or review.get('manifest_sha')!=manifest.get('manifest_sha') or manifest.get('source_identity_revision')!=state.revision or review.get('source_identity_revision')!=state.revision:raise ValueError('Stale review manifest')
    entries={r['id']:r for r in manifest['templates']};choices=review.get('decisions',[])
    if len({r['id'] for r in choices})!=len(choices) or any(r['id'] not in entries for r in choices):raise ValueError('Unknown/duplicate review anchor')
    checked=[];root=Path(clip_root).resolve()
    for d in choices:
        if d.get('decision')!='yes' or d.get('clean_confirmed') is not True:continue
        r=entries[d['id']];sid=state.canonical(r['speaker'])
        if sid!=r['speaker'] or not state.names.get(sid) or not quality_valid(r['quality']):raise ValueError('Unqualified approved reference')
        f=(root/r['file']).resolve()
        if not f.is_relative_to(root) or not f.is_file() or file_digest(f)!=r['audio_sha'] or not verify_original(r):raise ValueError('Audio anchor changed')
        emb=vector(embed_approved(f,r)).tolist();tid=digest([sid,r['sha'],r['start'],r['end'],r['audio_sha'],ENCODER])
        checked.append((tid,sid,r['sha'],r['start'],r['end'],r['audio_sha'],ENCODER,canonical(emb),canonical(r['quality']),digest(review),canonical({'kind':'explicit_clip_identity_and_clean_approval','speaker_name':state.names[sid],'identity_revision':state.revision}),time.time()))
    if not checked:return {'activated':0,'reason':'no_approved_clean_clips'}
    with closing(write_db(path)) as c,c:
        c.execute('BEGIN IMMEDIATE');added=0
        for row in checked:
            old=c.execute('SELECT operation FROM enrollment_events WHERE template_id=? ORDER BY id DESC LIMIT 1',(row[0],)).fetchone()
            if old:
                if old[0]!='approve':raise ValueError('Revoked reference requires new explicit approval workflow')
                continue
            c.execute('INSERT INTO enrollment_templates VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',row);c.execute("INSERT INTO enrollment_events(template_id,operation,created) VALUES(?,'approve',?)",(row[0],time.time()));added+=1
        return {'activated':added,'revision':revision(c)}
def revoke(path,template_id,*,confirmed=False):
    if not confirmed:raise ValueError('Explicit revocation required')
    with closing(write_db(path)) as c,c:
        if template_id not in {r['id'] for r in active_rows(c)}:raise ValueError('Reference is not active')
        c.execute("INSERT INTO enrollment_events(template_id,operation,created) VALUES(?,'revoke',?)",(template_id,time.time()));return revision(c)

class NamedMatcher:
    """One loaded approved gallery per task/request; no per-query DB access."""
    def __init__(self,path,state):
        rows,self.rev=active(path);self.rows=[r for r in rows if r['encoder']==ENCODER];self.state=state;self.vectors=[vector(json.loads(r["embedding"])) for r in self.rows]
    def match(self,query,source_sha):
        rows,rev,state=self.rows,self.rev,self.state;groups={}
        if query is None:return dict(identity=None,reason='no_vector',template_ids=[],enrollment_revision=rev)
        q=vector(query)
        for r,v in zip(rows,self.vectors):
            if r['source_sha']==source_sha or r['encoder']!=ENCODER:continue
            sid=state.canonical(r['speaker_id'])
            if sid!=r['speaker_id'] or state.names.get(sid)!=json.loads(r['review_provenance']).get('speaker_name'):continue
            per=np.sum(q*v,axis=1)
            if per[0]>=.36 and per[1]>=.40:groups.setdefault(sid,[]).append((float(per.mean()),r))
        ranks=[]
        for person,candidates in groups.items():
            candidates.sort(key=lambda x:-x[0]);seen=set();independent=[]
            for score,r in candidates:
                if r['source_sha'] not in seen:seen.add(r['source_sha']);independent.append((score,r['id']))
            if len(independent)>=2:ranks.append((independent[1][0],person,[r[1] for r in independent[:2]]))
        ranks.sort(reverse=True)
        if not ranks:return dict(identity=None,reason='insufficient_independent_templates' if rows else 'no_reviewed_enrollment',template_ids=[],enrollment_revision=rev)
        score,person,ids=ranks[0];gap=score-ranks[1][0] if len(ranks)>1 else None
        rejected='absolute_reject' if score<THRESHOLD else 'known_ambiguity' if gap is not None and gap<MARGIN else None
        return dict(identity=None if rejected else person,reason=rejected or 'suggest_only',score=score,gap=gap,template_ids=ids,enrollment_revision=rev)

def match(path,query,state,source_sha):return NamedMatcher(path,state).match(query,source_sha)

def create_overlay(path,rows,source_signature,state,enrollment_revision):
    """Persist inactive proposals, anchored to immutable ASR segment fingerprints."""
    run=uuid.uuid4().hex
    with closing(write_db(path)) as c,c:
        c.execute('BEGIN IMMEDIATE')
        if revision(c)!=enrollment_revision:raise ValueError('Stale enrollment revision')
        templates={r['id']:r for r in active_rows(c)}
        c.execute('INSERT INTO overlay_runs VALUES(?,?,?,?,?)',(run,canonical(source_signature),state.revision,enrollment_revision,time.time()))
        for r in rows:
            old=state.canonical(r.get('original_id'));target=r['target_id'];ids=r['template_ids'];gap=r.get('gap')
            if r.get("manual_locked") or state.names.get(old) or not state.names.get(target) or state.canonical(target)!=target or not math.isfinite(r['score']) or not THRESHOLD<=r['score']<=1.000001 or (gap is not None and (not math.isfinite(gap) or gap<MARGIN)):raise ValueError('Unsafe overlay proposal')
            support=[templates.get(i) for i in ids]
            if len(set(ids))<2 or any(t is None or t['speaker_id']!=target or t['source_sha']==r['sha'] for t in support) or len({t['source_sha'] for t in support})<2:raise ValueError('Independent active templates required')
            c.execute('INSERT INTO overlay_rows VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(run,r['sha'],r['model'],r['chunk_idx'],r['segment_idx'],r['segment_revision'],r.get('original_id'),target,state.names[target],r['score'],gap,canonical(ids)))
    return run

def activate_overlay(path,run,source_signature,state,*,confirmed=False):
    if not confirmed:raise ValueError('Explicit overlay activation required')
    with closing(write_db(path)) as c,c:
        r=c.execute('SELECT * FROM overlay_runs WHERE id=?',(run,)).fetchone()
        if not r or r['source_signature']!=canonical(source_signature) or r['identity_revision']!=state.revision or r['enrollment_revision']!=revision(c):raise ValueError('Stale overlay snapshot')
        c.execute('INSERT INTO overlay_events(run_id,created) VALUES(?,?)',(run,time.time()))
def deactivate_overlay(path,*,confirmed=False):
    if not confirmed:raise ValueError('Explicit overlay deactivation required')
    with closing(write_db(path)) as c,c:c.execute('INSERT INTO overlay_events(run_id,created) VALUES(NULL,?)',(time.time(),))

def auto_matches(path, shas):
    """The sidecar owns predictions, never names or raw recordings."""
    db = Path(path).with_name("auto-matches.sqlite")
    if not db.is_file():
        return {}
    try:
        with closing(read_db(db)) as c:
            query = "SELECT sha,model,chunk_idx,segment_idx,revision,sid,score FROM matches"
            args = ()
            if shas is not None:
                query += " WHERE sha IN (SELECT value FROM json_each(?))"
                args = (json.dumps(list(shas)),)
            return {tuple(r[:4]): tuple(r[4:]) for r in c.execute(query, args)
                    if r["sid"] and isinstance(r["score"], (int,float)) and math.isfinite(r["score"])}
    except sqlite3.Error:
        # A first run may not have committed its schema yet.
        return {}


class OverlayView:
    """One immutable read snapshot per request; no per-segment SQLite access."""
    def __init__(self,path,state,shas,*,target_id=None):
        shas = None if shas is None else set(shas)
        self.auto = auto_matches(path, shas)
        self._base(path, state, shas, target_id)
        if not self.auto:
            return
        # Targeted readers iterate rows.keys(). Check existing labels even
        # when the previous label belonged to a different target.
        extra = {key for key, (_, sid, _) in self.auto.items()
                 if key not in self.rows and (target_id is None or state.canonical(sid) == target_id)}
        if target_id is not None and extra and (self.voice or self.b6):
            full = OverlayView.__new__(OverlayView)
            full._base(path, state, {key[0] for key in extra}, None)
            self.rows.update((key,full.rows[key]) for key in extra if key in full.rows)
        for key in extra:
            if key not in self.rows:
                self.rows[key] = dict(sha=key[0], target_id=self.auto[key][1],
                                      revision=None, segment_revision=None, original_id=None)

    def _base(self,path,state,shas,target_id):
        self.state=state;self.run=None;self.rows={};self.active_ids=set();self.b6=False;self.evaluated={};self.joined=set()
        from voice_release import current
        self.voice=current(path)
        if self.voice:
            self.run=self.voice.meta['version']
            self.voice_ready=self.voice.gallery_ok()
            self.rows=self.voice.read(state,shas,target_id)
            return
        if not Path(path).is_file():return
        with closing(read_db(path)) as c:
            c.execute('BEGIN');event=c.execute('SELECT run_id FROM overlay_events ORDER BY id DESC LIMIT 1').fetchone()
            if not event or not event[0]:return
            run=c.execute('SELECT * FROM overlay_runs WHERE id=?',(event[0],)).fetchone()
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='overlay_run_metadata'").fetchone():self.b6=bool(c.execute('SELECT 1 FROM overlay_run_metadata WHERE run_id=?',(event[0],)).fetchone())
            stale=run['identity_revision']!=state.revision or run['enrollment_revision']!=revision(c)
            if stale and not self.b6:return
            self.run=event[0];active_templates=active_rows(c);self.active_ids={t['id'] for t in active_templates}
            # B6 stays a distinct display lane when its gallery changes; until
            # verified re-scoring, missing rows are pending, never legacy names.
            if self.b6:
                from b6_overlay import MODEL
                if run['enrollment_revision']!=revision(c) or not gallery_matches(state,active_templates):return
            if self.b6 and c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='b6_joined_rows'").fetchone():
                self.joined={(r['sha'],r['model'],r['chunk_idx'],r['segment_idx']) for r in c.execute("SELECT sha,model,chunk_idx,segment_idx FROM b6_joined_rows WHERE run_id=?",(self.run,))}
            if target_id is not None:
                # Candidate lookup only. A named B6 person's matching rows can
                # be resolved without loading every other person's evaluations.
                for r in c.execute("SELECT * FROM overlay_rows WHERE run_id=? AND target_id=?",(self.run,target_id)):
                    self.rows[(r["sha"],r["model"],r["chunk_idx"],r["segment_idx"])]=dict(r)
                self._load_local(c,path,shas,target_id);return
            if shas is None:
                for r in c.execute("SELECT * FROM overlay_rows WHERE run_id=?",(self.run,)):
                    self.rows[(r["sha"],r["model"],r["chunk_idx"],r["segment_idx"])]=dict(r)
                if self.b6:
                    for r in c.execute("SELECT * FROM b6_evaluated WHERE run_id=?",(self.run,)):self.evaluated[(r["sha"],r["model"],r["chunk_idx"],r["segment_idx"])]=dict(r)
                self._load_local(c,path,shas,target_id);return
            shas=sorted(set(shas))
            for lo in range(0,len(shas),500):
                q=shas[lo:lo+500];marks=','.join('?' for _ in q)
                for r in c.execute(f'SELECT * FROM overlay_rows WHERE run_id=? AND sha IN ({marks})',(self.run,*q)):
                    self.rows[(r['sha'],r['model'],r['chunk_idx'],r['segment_idx'])]=dict(r)
                if self.b6:
                    for r in c.execute(f'SELECT * FROM b6_evaluated WHERE run_id=? AND sha IN ({marks})',(self.run,*q)):self.evaluated[(r["sha"],r["model"],r["chunk_idx"],r["segment_idx"])]=dict(r)
            self._load_local(c,path,shas,target_id)
    def _load_local(self,c,path,shas,target_id):
        if not self.b6:return
        from b6_source_publish import valid_publications,manual_group_holds
        from voice_workflow import latest_corrections
        history=Path(path).with_name('history.sqlite');decisions=latest_corrections(history)
        global_scope={k[0] for k in self.rows} if target_id is not None else shas
        self._mask_group_holds(c,self.run,manual_group_holds(c,self.state,self.run,decisions,global_scope))
        local_scope=shas
        if target_id is not None:
            if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='b6_source_publications'").fetchone():return
            # Only latest locally published rows for this actual target can add
            # candidates; check their immutable core/gallery before reading.
            local_scope={r[0] for r in c.execute("""SELECT p.sha FROM b6_source_publications p WHERE p.operation='publish'
              AND p.id=(SELECT MAX(id) FROM b6_source_publications WHERE sha=p.sha)
              AND EXISTS(SELECT 1 FROM overlay_rows o WHERE o.run_id=p.run_id AND o.sha=p.sha AND o.target_id=?)""",(target_id,))}
            if shas is not None:local_scope.intersection_update(shas)
            if not local_scope:return
        try:local=valid_publications(c,history,self.state,self.run,local_scope)
        except (sqlite3.Error,ValueError,KeyError):return
        for sha,run in local:
            rows=c.execute('SELECT * FROM overlay_rows WHERE run_id=? AND sha=?'+(' AND target_id=?' if target_id is not None else ''),(run,sha,target_id) if target_id is not None else (run,sha))
            for r in rows:self.rows[(r['sha'],r['model'],r['chunk_idx'],r['segment_idx'])]=dict(r)
            for r in c.execute('SELECT * FROM b6_evaluated WHERE run_id=? AND sha=?',(run,sha)):self.evaluated[(r['sha'],r['model'],r['chunk_idx'],r['segment_idx'])]=dict(r)
            for r in c.execute('SELECT sha,model,chunk_idx,segment_idx FROM b6_joined_rows WHERE run_id=? AND sha=?',(run,sha)):self.joined.add(tuple(r))
            self._mask_group_holds(c,run,manual_group_holds(c,self.state,run,decisions,[sha]))
    def _mask_group_holds(self,c,run,groups):
        for gid in groups:
            for r in c.execute('select * from b6_evaluated where run_id=? and group_id=?',(run,gid)):
                k=(r['sha'],r['model'],r['chunk_idx'],r['segment_idx']);self.rows.pop(k,None);self.joined.discard(k);self.evaluated[k]={**dict(r),'status':'held'}
    def target_shas(self,sid):
        return ({r["sha"] for r in self.rows.values() if self.state.canonical(r["target_id"])==sid}
                | {key[0] for key, (_, target, _) in self.auto.items() if self.state.canonical(target)==sid})
    def resolve(self,ref,original_id,*,manual_locked=False):
        if manual_locked:
            return None
        previous = self._resolve_base(ref, original_id)
        if previous and previous.get("name"):
            return previous
        key = (ref['sha'],ref['model'],ref['chunk_idx'],ref['segment_idx'])
        match = getattr(self, "auto", {}).get(key)
        if not match or not match[0] or match[0] != ref["revision"]:
            return previous
        if self.state.names.get(self.state.canonical(original_id)):
            return None
        _, target, score = match
        sid = self.state.canonical(target)
        name = self.state.names.get(sid)
        if not name:
            return previous
        return dict(identity=sid, name=name, source="approved_reference_overlay",
                    score=score, identity_lane="auto_voice", run_id="auto-voice",
                    model="auto-voice", model_version=None)

    def _resolve_base(self,ref,original_id,*,manual_locked=False):
        if getattr(self,'voice',None):
            return self.voice.resolve(self,ref,original_id,manual_locked)
        if manual_locked or (not self.b6 and self.state.names.get(self.state.canonical(original_id))):return None
        key=(ref['sha'],ref['model'],ref['chunk_idx'],ref['segment_idx']);r=self.rows.get(key)
        if not r or r['segment_revision']!=ref['revision'] or r['original_id']!=original_id or self.state.names.get(r['target_id'])!=r['target_name'] or self.state.canonical(r['target_id'])!=r['target_id'] or not set(json.loads(r['template_ids']))<=self.active_ids:
            # A newly activated B6 run is a separate identity layer. A rejected
            # or not-yet-evaluated old automatic label is not a confirmed name.
            if not self.b6:return None
            from b6_overlay import MODEL,MODEL_SHA
            e=self.evaluated.get(key);reason=('b6_held' if e['status']=='held' else 'b6_abstained') if e and e['segment_revision']==ref['revision'] and e['original_id']==original_id else 'b6_pending'
            return dict(identity=self.state.canonical(original_id) if not self.state.names.get(self.state.canonical(original_id)) else None,name=None,source=reason,score=None,run_id=e["run_id"] if e else self.run,model=MODEL,model_version=MODEL_SHA)
        return dict(identity=r['target_id'],name=r['target_name'],source='approved_reference_overlay',identity_lane='joined_strict' if key in self.joined else 'raw_strict' if self.b6 else 'legacy',score=r['score'],run_id=r["run_id"],model='redimnet2_b6_cn_lm' if self.b6 else ENCODER,model_version='287365f6f485b19e65e5176554f8f7123bfa8d85185f3d2c040eab51acec9868' if self.b6 else None)

def resolve_overlay(path,ref,original_id,state,*,manual_locked=False):
    if manual_locked:return None
    return OverlayView(path,state,[ref['sha']]).resolve(ref,original_id)
