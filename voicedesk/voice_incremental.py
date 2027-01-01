"""Apply the pinned FP32 scorer after local ASR completes. A release is immutable.

History is never updated. Only the pointer is changed after an exact re-check.
A later arrival recomputes its affected day with that day's other new sources.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import hashlib
import json
import math
import os
import shutil
import sqlite3
import subprocess
import time
from voice_release import MARK, activate, current, dbsig, is_speech
from voice_release_build import (CODE, LIMIT, PRIVATE, RESEARCH, ROOT, RUN, STORE, canonical,
                                 checksum, digest, export_file, gallery, ro)

ZONE = timezone(timedelta(hours=8))
STATE = PRIVATE / 'logs/voice-incremental.json'


def wsl(path):
    p = path.resolve()
    return '/mnt/' + p.drive[0].lower() + p.as_posix()[2:]


def held(folder):
    return any((folder/k).exists() for k in ('history-pause.flag','gpu-benchmark.flag','history-benchmark-hold.flag',
                                            'voice-release.pause')) or any(
        (RESEARCH/'jobs'/k).exists() for k in ('gpu-worker.pause','all.pause'))


def record(state, **kwargs):
    info = dict(state=state, checked=datetime.now(ZONE).isoformat(), **kwargs)
    export_file(STATE,info)
    return info


def changed(release):
    with closing(ro(release.file)) as pub, closing(ro(release.history)) as src:
        recorded = set(pub.execute('select sha,model,idx from chunks'))
        observed = set(src.execute('select sha,model,idx from chunks'))
    if recorded - observed:
        raise ValueError('stored history revision missing')
    return {k[0] for k in observed-recorded}


def sources_for(release, new):
    with closing(ro(STORE/(RUN+'.sqlite'))) as base:
        frozen = {r[0] for r in base.execute('select distinct sha from chunks')}
    if new & frozen:
        raise ValueError('frozen source was re-transcribed')
    with closing(ro(release.history)) as db:
        db.execute('begin')
        sources = {}
        for sha,p,timeline,state in db.execute("select sha,path,timeline,state from sources order by asset"):
            if sha in frozen:
                continue
            if state!='complete':
                raise ValueError('unfinished ASR')
            spans=json.loads(timeline)
            if len(spans)!=1 or spans[0]['fileStart']!=0:
                raise ValueError('ambiguous timeline')
            start=datetime.fromisoformat(spans[0]['recordedStart'].replace('Z','+00:00'))
            if start.tzinfo is None:
                raise ValueError('unknown local time')
            start=start.astimezone(ZONE)
            path=Path(p).resolve()
            if not path.is_relative_to((release.folder/'auday').resolve()) or not path.is_file():
                raise ValueError('audio outside verified archive')
            if sha in sources and sources[sha]['recorded']!=start.isoformat():
                raise ValueError('conflicting source dates')
            last=start+timedelta(seconds=spans[0]['fileEnd'])
            sources[sha]=dict(sha=sha, path=str(path),recorded=start.isoformat(),chunks=[],
                              days={start.date(),last.date()})
        days=set().union(*(sources[sha]['days'] for sha in new))
        selected=[]
        hashes={}
        for sha,src in sources.items():
            if not days.intersection(src.pop('days')):
                continue
            if checksum(Path(src['path']))!=sha:
                raise ValueError('changed audio')
            for model,i,start,length,result in db.execute(
                    'select model,idx,start,duration,result from chunks where sha=? order by idx',(sha,)):
                if model!='itazap/MOSS-Transcribe-Diarize-HF' or model!=src.setdefault('model',model):
                    raise ValueError('multiple ASR versions')
                src['chunks'].append(dict(idx=i,start=start,duration=length,result=json.loads(result)))
                hashes[sha,model,i]=hashlib.sha256(result.encode()).hexdigest()
            if src['chunks']:
                selected.append(src)
        if not new.issubset({s['sha'] for s in selected}):
            raise ValueError('missing new source')
        return selected,hashes


def invoke(sources,work):
    if not (ROOT/"voicedesk"/'voice_infer.py').is_file():raise RuntimeError('Optional speaker inference is not installed')
    f=work/'input.json'
    dest=work/'predictions.json'
    export_file(f,dict(sources=sources))
    command=['wsl.exe','-d',os.getenv('VOICEDESK_OSS_SPEAKER_WSL','VoiceDesk-OSS-Speaker'),'--cd',wsl(PRIVATE),'-e','/opt/speaker/venv/bin/python','-B','-u',
             wsl(ROOT/"voicedesk"/'voice_infer.py'),wsl(f),wsl(dest)]
    with (work/'run.log').open('ab') as log:
        subprocess.run(command,cwd=ROOT,stdin=subprocess.DEVNULL,stdout=log,stderr=log,
                       creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),check=True)
    return json.loads(dest.read_text('utf8'))


def validate(sources,output):
    if output['recipe']!=CODE:
        raise ValueError('wrong scoring recipe')
    expected={}
    events=0
    for s in sources:
        for ch in s['chunks']:
            for pos,segment in enumerate(ch['result'].get('segments',[])):
                if not is_speech(segment.get('text')):
                    events+=1
                    continue
                key=s['sha'],s['model'],ch['idx'],pos
                if key in expected:
                    raise ValueError('duplicate input')
                expected[key]=segment,datetime.fromisoformat(s['recorded'])
    verified=[]
    for pred in output['predictions']:
        key=tuple(pred[k] for k in ('sha','model','idx','pos'))
        if key not in expected:
            raise ValueError('unknown or duplicate prediction')
        segment,stamp=expected.pop(key)
        group=digest([*key[:3],str(segment.get('speaker') or '')])
        if pred['revision']!=digest(segment) or pred['gid']!=group:
            raise ValueError('fingerprint mismatch')
        raw,top,pick,gap=(pred[k] for k in ('score','top','chosen','gap'))
        if (not math.isfinite(raw) or (gap is not None and not math.isfinite(gap))
                or type(top)!=int or type(pick)!=int or not -1<=top<12
                or (top==-1 and raw!=-2) or pick!=(top if raw>=LIMIT else -1)):
            raise ValueError('invalid threshold decision')
        start=stamp+timedelta(seconds=segment['start'])
        duration=segment['end']-segment['start']
        if duration<=0 or not math.isfinite(duration):
            raise ValueError('bad time')
        verified.append((key,segment.get('global_id'),pred,start,duration))
    if expected:
        raise ValueError('incomplete prediction set')
    return verified,events


def assemble(release,sources,hashes,output,stage,run):
    verified,events=validate(sources,output)
    with closing(ro(release.enrollment)) as refs:
        keys=sorted({r[1] for r in gallery(refs)[0]},key=lambda k:digest(['human_tag',k]))
    if not release.gallery_ok() or len(keys)!=12:
        raise ValueError('gallery changed')
    shutil.copyfile(release.file,stage)
    with closing(sqlite3.connect(stage)) as db:
        db.execute('pragma synchronous=full')
        db.execute('pragma temp_store=memory')
        db.execute('create table if not exists incremental_sources(sha text primary key, events int)')
        db.execute('create table if not exists incremental_groups(gid text primary key, sid text unique)')
        mapping=dict(db.execute('select gid,sid from incremental_groups'))
        last=db.execute('select max(number) from speakers').fetchone()[0]
        for s in sources:
            sha=s['sha']
            db.execute('delete from turns where sha=?',(sha,))
            db.execute('delete from chunks where sha=?',(sha,))
            n=sum(not is_speech(seg.get('text')) for ch in s['chunks'] for seg in ch['result'].get('segments',[]))
            db.execute('insert or replace into incremental_sources values(?,?)',(sha,n))
        db.executemany('insert into chunks values(?,?,?,?)',[(*key,v) for key,v in hashes.items()])
        for key,original,p,stamp,duration in verified:
            gid=p['gid']
            if p['chosen']>=0:
                target=keys[p['chosen']]
            else:
                if gid not in mapping:
                    last+=1
                    mapping[gid]='vdw-'+str(last)
                    db.execute('insert into speakers values(?,?)',(mapping[gid],last))
                    db.execute('insert into incremental_groups values(?,?)',(gid,mapping[gid]))
                target=mapping[gid]
            db.execute('insert into turns values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (*key,p['revision'],original,target,p['score'],p['gap'],stamp.date().isoformat(),
                        stamp.hour,duration,gid,digest([gid,key[3]])[:24]))
        db.execute('delete from activity')
        db.execute('insert into activity select target_id,day,hour,count(*),sum(seconds),count(distinct sha) from turns group by target_id,day,hour')
        db.execute('delete from origins')
        db.execute('insert into origins select distinct target_id,sha from turns')
        total,assigned=db.execute("select count(*),sum(target_id not like 'vdw-%') from turns").fetchone()
        base=json.loads((STORE/(RUN+'.json')).read_text('utf8'))['meta']
        meta=dict(release.meta, version=run,parent=release.meta['version'],created=datetime.now(ZONE).isoformat(),
                  delta=digest(output),total=total,assigned=assigned,
                  events=base['events']+db.execute('select coalesce(sum(events),0) from incremental_sources').fetchone()[0],
                  chunks=db.execute('select count(*) from chunks').fetchone()[0])
        db.execute('update metadata set data=?',(canonical(meta),))
        db.commit()
        if db.execute('pragma quick_check').fetchall()!=[('ok',)]:
            raise ValueError('release integrity')
        if db.execute('select count(*) from turns join speakers on target_id=sid').fetchone()[0]!=total:
            raise ValueError('orphan identity')
    return dict(version=run,sha256=checksum(stage),size=stage.stat().st_size,meta=meta)


def refresh(history):
    from task_control import project_lock
    release=current(history)
    if not release:
        return dict(state='disabled')
    if held(release.folder):
        return record('paused')
    if not release.gallery_ok():
        return record('references_changed')
    with project_lock(PRIVATE/'stage/voice-release.lock'):
        new=changed(release)
        if not new:
            return dict(state='complete',version=release.meta['version'],total=release.meta['total'])
        version='w2v-mhfa-'+str(time.time_ns())
        work=PRIVATE/'stage'/version
        work.mkdir()
        record('scoring',sources=len(new),job=version)
        try:
            sources,hashes=sources_for(release,new)
            prediction=invoke(sources,work)
            stage=work/'staged.sqlite'
            marker=assemble(release,sources,hashes,prediction,stage,version)
            if held(release.folder) or current(history) is not release:
                return record('deferred',job=version)
            dest=STORE/(version+'.sqlite')
            stage.rename(dest)
            export_file(dest.with_suffix('.json'),marker)
            activate(release.folder,version)
            return record('complete',version=version,total=marker['meta']['total'])
        except Exception as exc:
            record('pending',reason=type(exc).__name__,job=version)
            raise
