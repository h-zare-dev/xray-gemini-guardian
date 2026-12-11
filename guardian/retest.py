"""Resolve only exact, still-active report targets."""
from .profiles import ScopedTarget, active_sources
from .quality import grade,target_identity
from .lifecycle import direct_target

def eligible(row,kind,settings=None):
    if kind=="q":
        return not row.get("reference") and grade(row,settings) in {"🟡","🔴"}
    return row["status"] not in {"WEB_OK","NOT_TESTED","STOPPED"}

def resolve(store,row,kind):
    key=row.get("source_key","")
    names=active_sources(store)
    if key not in names:
        return None
    port=row["port"]
    if key.startswith("v"):
        pid=int(key[1:])
        p=store.profile(pid)
        if kind=="g" and row.get("name","").endswith(" [DIRECT]"):
            if store.quality_reference(pid)!=port:
                return None
            target=direct_target(store,pid)
        else:
            if (port,True) not in store.profile_ports(pid):
                return None
            target=ScopedTarget(p["name"],p["uri"],port,key,p["name"],p["revision"])
        if kind=="g" and row.get("source_revision")!=p["revision"]:
            return None
    else:
        matches=[n for n in store.cached_targets(int(key[1:])) if n.port==port and n.name==row["name"]]
        if len(matches)!=1:
            return None
        n=matches[0]
        target=ScopedTarget(n.name,n.uri,n.port,key,names[key])
    if kind=="q" and target_identity(target)!=row.get("identity"):
        return None
    return target
