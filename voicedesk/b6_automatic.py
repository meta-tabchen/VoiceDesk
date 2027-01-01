"""Inherited authorization for strictly equivalent, independently validated B6 increment.

A manually activated, explicitly authorized policy is the sole source of trust.
New sources may add high-confidence names or abstain; a policy/gallery change
or conflict never silently promotes a preview.
"""
from contextlib import closing
import json,time
from identity_overlay import canonical,digest,read_db,write_db,overlay_path,revision
from b6_overlay import MODEL_SHA,STRICT_POLICY,JOINED_POLICY

GROUP_SCHEMA="source-connected-dsu-v1"
FAMILY_KEYS=("model","model_sha","threshold","margin","vote_share","min_votes","gallery_sha","gallery_embedding_sha")

def family(config):
    extra={k:config[k] for k in ('match_policy','high_threshold','high_margin') if k in config}
    return digest({**extra,**{k:config[k] for k in FAMILY_KEYS},"decision_policy":config.get("joined_policy",STRICT_POLICY),"source_group_schema":GROUP_SCHEMA})

def schema(c):
    c.executescript("""CREATE TABLE IF NOT EXISTS b6_auto_grants(root_run TEXT PRIMARY KEY,policy_family TEXT NOT NULL,proof_digest TEXT NOT NULL,proof TEXT NOT NULL,created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS b6_auto_activations(run_id TEXT PRIMARY KEY,base_run TEXT NOT NULL,root_run TEXT NOT NULL,policy_family TEXT NOT NULL,created REAL NOT NULL);""")

def row_for(c,run):
    return c.execute("SELECT r.*,m.policy,m.audit FROM overlay_runs r JOIN overlay_run_metadata m ON m.run_id=r.id WHERE r.id=?",(run,)).fetchone()

def active_run(c):
    r=c.execute("SELECT run_id FROM overlay_events ORDER BY id DESC LIMIT 1").fetchone()
    return r[0] if r else None

def grant(db,run,marker):
    """Explicit authorizing marker shared by independently validated UI release.
    Call only after validation and manual activation, never from feedback."""
    if marker.get("automatic_incremental_confirmed") is not True:return False
    from identity_overlay_routes import validation_ready
    if not validation_ready(db,run):return False
    with closing(write_db(overlay_path(db))) as c,c:
        schema(c);c.execute("BEGIN IMMEDIATE")
        r=row_for(c,run)
        if not r or active_run(c)!=run:return False
        cfg=json.loads(r["policy"]);audit=json.loads(r["audit"]);pf=family(cfg)
        if (marker.get("model_sha")!=MODEL_SHA or marker.get("source_group_schema")!=GROUP_SCHEMA or marker.get("policy_family_digest")!=pf
            or audit.get("source_group_schema")!=GROUP_SCHEMA or marker.get("policy_digest")!=digest(cfg)):return False
        c.execute("INSERT OR IGNORE INTO b6_auto_grants VALUES(?,?,?,?,?)",(run,pf,digest(marker),canonical(marker),time.time()))
        return True

def try_activate_incremental(db,run,base_run):
    """Check frozen family, latest source/identity/enrollment, carry integrity
    and conflicting/failed group evidence in the same transaction as activation."""
    if not base_run:return dict(activated=False,reason="initial_or_full_replay_requires_review")
    from identity_overlay_routes import frozen_signature,state_for
    current=frozen_signature(db);state=state_for(db);path=overlay_path(db)
    with closing(write_db(path)) as c,c:
        schema(c);c.execute("BEGIN IMMEDIATE")
        if active_run(c)!=base_run:return dict(activated=False,reason="base_not_current")
        base=row_for(c,base_run);new=row_for(c,run)
        if not base or not new:return dict(activated=False,reason="missing_b6_run")
        chain=c.execute("SELECT root_run FROM b6_auto_activations WHERE run_id=?",(base_run,)).fetchone()
        root=chain[0] if chain else base_run
        auth=c.execute("SELECT * FROM b6_auto_grants WHERE root_run=?",(root,)).fetchone()
        if not auth:return dict(activated=False,reason="no_validated_auto_policy")
        bcfg,ncfg=json.loads(base["policy"]),json.loads(new["policy"]);pf=family(ncfg);ba,na=json.loads(base["audit"]),json.loads(new["audit"])
        if pf!=auth["policy_family"] or family(bcfg)!=pf or na.get("source_group_schema")!=GROUP_SCHEMA or ba.get("source_group_schema")!=GROUP_SCHEMA:
            return dict(activated=False,reason="policy_or_gallery_changed")
        if new["source_signature"]!=canonical(current) or new["identity_revision"]!=state.revision or new["enrollment_revision"]!=revision(c) or base["enrollment_revision"]!=new["enrollment_revision"]:
            return dict(activated=False,reason="stale_source_or_registry")
        if na.get("base_run")!=base_run or na.get("gallery_groups")!=ba.get("gallery_groups"):return dict(activated=False,reason="base_carry_or_group_changed")
        base_groups={r["group_id"]:json.loads(r["details"]) for r in c.execute("SELECT group_id,details FROM b6_group_audit WHERE run_id=?",(base_run,))}
        new_groups={r["group_id"]:json.loads(r["details"]) for r in c.execute("SELECT group_id,details FROM b6_group_audit WHERE run_id=?",(run,))}
        for gid,g in new_groups.items():
            if g.get("carried_from"):
                old=base_groups.get(gid)
                if not old or g["carried_from"]!=base_run or g.get("decision")!=old.get("decision"):return dict(activated=False,reason="historical_group_changed")
            else:
                if g.get("manual_conflict") or g.get("reason")=="conflict" or int(g.get("window_errors",0))>0:return dict(activated=False,reason="new_group_conflict_or_failed_window")
                if g.get("decision_policy") not in (STRICT_POLICY,ncfg.get("joined_policy",STRICT_POLICY)):return dict(activated=False,reason="unvalidated_group_policy")
        # Existing non-rescored groups must all be represented.
        new_shas=set(na.get("new_source_shas",[]))
        if any(gid not in new_groups and old["source_sha"] not in new_shas for gid,old in base_groups.items()):return dict(activated=False,reason="historical_group_missing")
        if frozen_signature(db)!=current:return dict(activated=False,reason="source_changed_before_activation")
        c.execute("INSERT INTO overlay_events(run_id,created) VALUES(?,?)",(run,time.time()))
        c.execute("INSERT INTO b6_auto_activations VALUES(?,?,?,?,?)",(run,base_run,root,pf,time.time()))
        return dict(activated=True,reason="validated_equivalent_b6_increment",run_id=run)
