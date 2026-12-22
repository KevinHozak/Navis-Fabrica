from __future__ import annotations
import argparse, hashlib, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, time, zipfile
from datetime import date, datetime, timezone
from pathlib import Path

DEFAULT_EXCLUDES={"node_modules",".venv","venv","__pycache__","target","dist","build",".pytest_cache",".mypy_cache",".ruff_cache",".worktrees"}

def inside(child,parent):
 try: child.relative_to(parent); return True
 except ValueError: return False

def is_link(p):
 try: return p.is_symlink() or (hasattr(p,"is_junction") and p.is_junction()) or bool(getattr(p.stat(follow_symlinks=False),"st_file_attributes",0)&getattr(__import__("stat"),"FILE_ATTRIBUTE_REPARSE_POINT",0x400))
 except OSError as e: raise RuntimeError(f"cannot inspect filesystem entry {p}: {e}") from e

def github_remote_present(repo):
 env=os.environ.copy(); env["GIT_OPTIONAL_LOCKS"]="0"
 try:
  r=subprocess.run(["git","-c",f"safe.directory={repo}","-C",str(repo),"remote","-v"],capture_output=True,text=True,timeout=10,env=env)
 except (OSError,subprocess.TimeoutExpired) as e: raise RuntimeError(f"cannot inspect Git remotes for {repo.name}: {e}")
 if r.returncode: raise RuntimeError(f"cannot inspect Git remotes for {repo.name}")
 # Inspect values in memory; never print credentials or remote URLs.
 return any(re.search(r"(?:^|[@/:])github\.com(?:[:/]|$)",line.split("\t")[-1].lower()) for line in r.stdout.splitlines() if "\t" in line)

def discover(root,excludes):
 root=root.resolve(strict=True)
 if not root.is_dir(): raise ValueError("source_root must be a directory")
 found=[]
 try: entries=sorted(root.iterdir(),key=lambda p:p.name.casefold())
 except OSError as e: raise RuntimeError(f"cannot inspect source_root: {e}")
 for p in entries:
  if is_link(p) or not p.is_dir() or p.name.casefold() in excludes: continue
  if (p/".git").exists(): found.append((p.name,p))
 return found

def config_data(path):
 d=json.loads(Path(path).read_text(encoding="utf-8-sig"))
 if d.get("schema_version")!=1: raise ValueError("config requires schema_version 1")
 dest=Path(d.get("destination","")).expanduser()
 if not dest.is_absolute() or not dest.is_dir(): raise ValueError("destination must be an existing absolute directory")
 ex={str(x).casefold() for x in d.get("exclude_dirs",[])}|DEFAULT_EXCLUDES
 if d.get("source_root"):
  if d.get("selection") != "no-github-remote": raise ValueError("selection must be no-github-remote")
  root=Path(d["source_root"]).expanduser().resolve(strict=True)
  rows=discover(root,ex)
 else:
  rows=[]
  for r in d.get("repositories",[]):
   if not r.get("name") or not r.get("path"): raise ValueError("each repository requires name and path")
   rows.append((r["name"],Path(r["path"]).resolve(strict=True)))
 if not rows: raise ValueError("no Git repositories discovered/configured")
 seen=set()
 for n,p in rows:
  if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,79}",n) or n in (".",".."): raise ValueError(f"unsafe repository name: {n}")
  if n.casefold()=="backup-manifest.json": raise ValueError("repository name conflicts with reserved manifest")
  if n.casefold() in seen: raise ValueError(f"duplicate repository folder name: {n}")
  seen.add(n.casefold())
  if not p.is_dir(): raise ValueError(f"repository path is not a directory: {n}")
  if inside(dest.resolve(),p): raise ValueError(f"destination is inside source: {n}")
  gitdir=p/".git"
  if gitdir.is_file() or (gitdir/"commondir").exists(): raise ValueError(f"linked Git worktree/shared Git directory not supported: {n}")
  alternates=gitdir/"objects"/"info"/"alternates"
  if alternates.exists() and alternates.read_text(encoding="utf-8",errors="replace").strip(): raise ValueError(f"external Git object alternates are not self-contained: {n}")
 raw_excluded=d.get("exclude_repositories",[])
 if not isinstance(raw_excluded,list) or any(not isinstance(x,str) or not x.strip() for x in raw_excluded): raise ValueError("exclude_repositories must be an array of repository names")
 excluded={x.casefold() for x in raw_excluded}
 unknown=excluded-{n.casefold() for n,_ in rows}
 if unknown: raise ValueError("exclude_repositories names unknown repository: " + ", ".join(sorted(unknown)))
 raw_snapshots=d.get("snapshot_paths",{})
 if not isinstance(raw_snapshots,dict): raise ValueError("snapshot_paths must map repository names to path arrays")
 snapshots={}
 repo_names={n.casefold():n for n,_ in rows}
 for name,paths in raw_snapshots.items():
  if name.casefold() not in repo_names: raise ValueError(f"snapshot_paths names unknown repository: {name}")
  if not isinstance(paths,list): raise ValueError(f"snapshot_paths[{name}] must be an array")
  normalized=[]
  for rel in paths:
   q=Path(str(rel))
   if q.is_absolute() or ".." in q.parts or not q.parts: raise ValueError(f"snapshot path must be repository-relative: {rel}")
   norm=q.as_posix()
   if Path(norm).suffix.casefold() not in (".json",".sqlite3",".db"): raise ValueError(f"unsupported snapshot file type: {rel}")
   if norm.casefold()=="backup-manifest.json": raise ValueError("snapshot path conflicts with reserved manifest")
   normalized.append(norm)
  snapshots[repo_names[name.casefold()]]=normalized
 return dest.resolve(),rows,ex,snapshots,excluded

def snapshot_sidecar_reason(rel,snapshot_paths):
 path=Path(rel)
 if not rel.casefold().endswith(("-wal","-shm","-journal",".tmp")): return None
 for configured in snapshot_paths:
  snap=Path(configured)
  if snap.suffix.casefold() in (".sqlite3",".db") and rel in {configured+"-wal",configured+"-shm",configured+"-journal"}:
   return "SQLite online snapshot includes transaction state; transient sidecar omitted"
  if snap.name.casefold()=="latest.json" and path.parent==snap.parent and re.fullmatch(re.escape(snap.stem)+r"\.[0-9a-fA-F-]{32,36}\.tmp",path.name):
   return "transient atomic JSON replacement file for configured snapshot omitted"
 return None

def inventory(root,excludes,snapshot_paths=(),*,skip_kyvern_staging=False):
 files=[]; skipped=[]
 def walk(d):
  try: entries=sorted(d.iterdir(),key=lambda p:p.name.casefold())
  except OSError as e: raise RuntimeError(f"cannot read {d}: {e}")
  for p in entries:
   rel=p.relative_to(root).as_posix()
   if ".git" in excludes and p.name.casefold()==".git":
    skipped.append({"path":rel,"reason":"Git metadata excluded"}); continue
   if skip_kyvern_staging and rel.casefold()=="kyvern-realm/.wrangler" and p.is_dir():
    skipped.append({"path":rel,"reason":"Kyvern Realm deployment staging excluded from weekly backup"}); continue
   sidecar=snapshot_sidecar_reason(rel,snapshot_paths)
   if sidecar: skipped.append({"path":rel,"reason":sidecar}); continue
   if is_link(p): skipped.append({"path":rel,"reason":"symlink/junction/reparse point not traversed"}); continue
   if p.is_dir():
    if p.name.casefold() in excludes: skipped.append({"path":rel,"reason":"configured generated/cache directory exclusion"}); continue
    if p != root and (p/".git").exists():
     if (p/".git").is_file() or (p/".git"/"commondir").exists():
      skipped.append({"path":rel,"reason":"nested linked/shared Git metadata is external"}); continue
     alternates=p/".git"/"objects"/"info"/"alternates"
     if alternates.exists() and alternates.read_text(encoding="utf-8",errors="replace").strip():
      skipped.append({"path":rel,"reason":"nested repository uses external Git object alternates"}); continue
     if github_remote_present(p):
      skipped.append({"path":rel,"reason":"nested GitHub-backed repository excluded"}); continue
    walk(p)
   elif p.is_file():
    if rel.casefold()=="backup-manifest.json": raise RuntimeError("source contains reserved root file BACKUP-MANIFEST.json")
    st=p.stat(); files.append((rel,p,st.st_size,st.st_mtime_ns))
   else: skipped.append({"path":rel,"reason":"unsupported filesystem entry"})
 walk(root); return files,skipped

def digest(f):
 h=hashlib.sha256()
 for b in iter(lambda:f.read(1024*1024),b""): h.update(b)
 return h.hexdigest()

def file_identity(path):
 st=path.stat(); return (st.st_size,st.st_mtime_ns,getattr(st,"st_ino",None))

def snapshot_file(source,target,relative):
 suffix=source.suffix.casefold()
 if suffix==".json":
  last_error=None
  for _ in range(8):
   try:
    before=file_identity(source); payload=source.read_bytes(); after=file_identity(source)
    if before!=after: raise RuntimeError("JSON changed while being read")
    json.loads(payload)
    target.write_bytes(payload)
    return {"path":relative,"method":"stable-json-copy","size":len(payload),"sha256":hashlib.sha256(payload).hexdigest()}
   except (OSError,ValueError,RuntimeError) as e:
    last_error=e; time.sleep(.05)
  raise RuntimeError(f"could not capture stable valid JSON {relative}: {last_error}")
 if suffix in (".sqlite3",".db"):
  source_uri=source.resolve().as_uri()+"?mode=ro"
  src=dst=None
  try:
   src=sqlite3.connect(source_uri,uri=True,timeout=10); dst=sqlite3.connect(str(target),timeout=10)
   src.backup(dst,pages=256,sleep=.05)
   result=dst.execute("PRAGMA quick_check").fetchone()
   if not result or result[0]!="ok": raise RuntimeError(f"SQLite snapshot check failed: {relative}")
  except sqlite3.Error as e: raise RuntimeError(f"could not capture SQLite snapshot {relative}: {e}") from e
  finally:
   if dst is not None: dst.close()
   if src is not None: src.close()
  h=hashlib.sha256()
  with target.open("rb") as f:
   for block in iter(lambda:f.read(1024*1024),b""): h.update(block)
  return {"path":relative,"method":"sqlite-online-backup","size":target.stat().st_size,"sha256":h.hexdigest()}
 raise RuntimeError(f"unsupported snapshot file type: {relative}")

# Only the GP-Vault weekly working copy omits replaceable board-game media.
# Keep scripts, .bson, .tts, .unity scenes, editable SVGs and unknown formats.
PBF_ASSETS=frozenset(".png .jpeg .jpg .webp .pdf .mp3 .ogg .wav .obj .unity3d".split())

# Match only the distribution layout used by GP-Dev's install-mysql.ps1.
MYSQL84_PACKAGE=re.compile(
 r"v1/local/mysql84/(?:downloads/mysql-8\.4\.\d+-winx64\.zip|"
 r"server/mysql-8\.4\.\d+-winx64/(?:bin|lib)/.+\.(?:exe|dll|lib|pdb))",re.I)

def backup_inventory(name,root,excludes,snapshot_paths,working_copy):
 files,skipped=inventory(root,excludes,snapshot_paths,
                         skip_kyvern_staging=working_copy and name.casefold()=="cloudflare")
 if working_copy and name.casefold()=="gp-dev":
  kept=[]
  for row in files:
   rel=row[0]
   if MYSQL84_PACKAGE.fullmatch(rel):
    skipped.append({"path":rel,"reason":"MySQL distribution installer or binary excluded from weekly backup"})
   else:
    kept.append(row)
  files=kept
 if working_copy and name.casefold()=="gp-vault":
  kept=[]
  for row in files:
   rel,p,_,_=row
   if rel.casefold().startswith("pbf/") and p.suffix.casefold() in PBF_ASSETS:
    skipped.append({"path":rel,"reason":"PBF asset excluded from weekly backup"})
   else:
    kept.append(row)
  files=kept
 return files,skipped

def vera_working_duplicates(files,staged,snapshot_paths):
 # In backup mode compare the frozen bytes, never a possibly stale live match.
 candidates={}
 working=[]
 for rel,path,size,_ in files:
  if rel in snapshot_paths: continue
  folder=rel.partition("/")[0].casefold()
  if folder=="working": working.append((rel,size))
  elif folder in {"selects","wardrobe","references"}:
   candidates.setdefault(size,[]).append(rel)
 paths={rel:staged[rel] if staged is not None else path for rel,path,_,_ in files if rel not in snapshot_paths}
 hashes={}
 def fingerprint(rel):
  if rel not in hashes:
   with paths[rel].open("rb") as stream: hashes[rel]=digest(stream)
  return hashes[rel]
 duplicates=[]
 for rel,size in working:
  for retained in candidates.get(size,()):
   if fingerprint(rel)!=fingerprint(retained): continue
   with paths[rel].open("rb") as a,paths[retained].open("rb") as b:
    if any(x!=y for x,y in zip(iter(lambda:a.read(1048576),b""),iter(lambda:b.read(1048576),b""),strict=True)):
     continue
   duplicates.append({"path":rel,"reason":"Identical Vera working copy","restore_from":retained,
                      "size":size,"sha256":fingerprint(rel)})
   break
 if duplicates:
  saved=sum(d["size"] for d in duplicates)
  print(f"  Vera: {len(duplicates)} duplicate paths, {saved:,} bytes omitted, {len(files)-len(duplicates)} files retained",flush=True)
 return duplicates

def archive_one(name,root,dest,excludes,mode,snapshot_paths=None,*,working_copy=False):
 if working_copy: excludes=set(excludes)|{".git"}
 snapshot_paths=snapshot_paths or []
 files,skipped=backup_inventory(name,root,excludes,snapshot_paths,working_copy); total=sum(x[2] for x in files)
 by_rel={rel:(path,size,mtime) for rel,path,size,mtime in files}
 # Expand only direct JSON children already admitted by the safe inventory.
 # Never walk a second tree or follow links to discover changing version files.
 json_dirs={Path(item).parent for item in snapshot_paths if Path(item).name=="*.json"}
 if json_dirs:
  explicit=[item for item in snapshot_paths if Path(item).name!="*.json"]
  discovered=[rel for rel in by_rel if Path(rel).parent in json_dirs and Path(rel).suffix.casefold()==".json"]
  snapshot_paths=list(dict.fromkeys(explicit+discovered))
  print(f"  Stable JSON directory snapshots: {len(discovered)}",flush=True)
 for rel in snapshot_paths:
  if rel not in by_rel: raise RuntimeError(f"configured snapshot file not found in source inventory: {rel}")
 stamp=datetime.now().astimezone().strftime("%Y-%m-%d"); final=dest/f"{name}_{stamp}.zip"; partial=dest/(final.name+".partial")
 print(f"{mode.upper()} {name}: {len(files)} files, {total:,} bytes -> {final.name}",flush=True)
 dedup=working_copy and name.casefold()=="vera"
 if mode=="plan":
  if dedup: skipped.extend(vera_working_duplicates(files,None,snapshot_paths))
  if skipped: print(f"  {len(skipped)} excluded or unsupported entries will be listed in the manifest",flush=True)
  return
 if final.exists(): raise RuntimeError(f"refusing to overwrite existing archive: {final.name}")
 if partial.exists(): raise RuntimeError(f"partial archive already exists: {partial.name}")
 manifest={"schema_version":1,"repository":name,"source":str(root),"created_utc":datetime.now(timezone.utc).isoformat(),"files":[],"snapshots":[],"skipped":skipped,"exclusions":sorted(excludes)}
 try:
  with tempfile.TemporaryDirectory(prefix="repo-backup-") as scratch:
   if working_copy:
    # Reserve space for the staged tree, a nearly incompressible ZIP and system headroom.
    needed=2*total+len(files)*8192+1024**3
    available=shutil.disk_usage(scratch).free
    if available<needed:
     raise RuntimeError(f"insufficient local staging space: need {needed:,} bytes, have {available:,}")
   snap_files={}
   for i,rel in enumerate(snapshot_paths):
    snap_path=Path(scratch)/f"snapshot-{i}{Path(rel).suffix}"
    rec=snapshot_file(by_rel[rel][0],snap_path,rel); rec["source_path"]=str(by_rel[rel][0]); snap_files[rel]=(snap_path,rec); manifest["snapshots"].append(rec)
   staged={}
   archive=partial
   if working_copy:
    # Freeze the eligible working files before compression. Never hardlink live files.
    manifest["git_history"]=False
    archive=Path(scratch)/"archive.zip"
    for i,(rel,p,size,mtime) in enumerate(files):
     if rel in snap_files: continue
     before=file_identity(p)
     if before[:2]!=(size,mtime) or is_link(p): raise RuntimeError(f"source changed before copy: {rel}")
     target=Path(scratch)/f"file-{i}"
     shutil.copyfile(p,target)
     if file_identity(p)!=before or target.stat().st_size!=size: raise RuntimeError(f"source changed during copy: {rel}")
     staged[rel]=target
    current,_=backup_inventory(name,root,excludes,snapshot_paths,working_copy)
    def regular(rows):
     return [(a,s,m) for a,_,s,m in rows if a not in snap_files]
    if regular(files)!=regular(current): raise RuntimeError("source file inventory changed during local copy")
    print("  Local working copy captured without Git history",flush=True)
   duplicates=vera_working_duplicates(files,staged,snapshot_paths) if dedup else []
   skipped.extend(duplicates)
   omitted={d["path"] for d in duplicates}
   with zipfile.ZipFile(archive,"x",compression=zipfile.ZIP_DEFLATED,compresslevel=6,allowZip64=True) as z:
    for rel,p,size,mtime in files:
     if rel in omitted: continue
     source=snap_files[rel][0] if rel in snap_files else staged.get(rel,p)
     if not working_copy and rel not in snap_files and file_identity(p)[:2]!=(size,mtime): raise RuntimeError(f"source changed before read: {rel}")
     h=hashlib.sha256(); wrote=0
     with source.open("rb") as src,z.open(f"{name}/{rel}","w",force_zip64=True) as out:
      for block in iter(lambda:src.read(1024*1024),b""): h.update(block); out.write(block); wrote+=len(block)
     if not working_copy and rel not in snap_files and file_identity(p)[:2]!=(size,mtime): raise RuntimeError(f"source changed while reading: {rel}")
     manifest["files"].append({"path":rel,"size":wrote,"sha256":h.hexdigest()})
    if duplicates:
     archived={r["path"]:r["sha256"] for r in manifest["files"]}
     for d in duplicates:
      if archived.get(d["restore_from"])!=d["sha256"]:
       raise RuntimeError(f"Vera duplicate has no matching archived source: {d['path']}")
    z.writestr(f"{name}/BACKUP-MANIFEST.json",json.dumps(manifest,ensure_ascii=False,indent=2).encode("utf-8"))
   with zipfile.ZipFile(archive) as z:
    if z.testzip(): raise RuntimeError("ZIP CRC check failed")
    for rec in manifest["files"]:
     with z.open(f"{name}/{rec['path']}") as f:
      if digest(f)!=rec["sha256"]: raise RuntimeError(f"archive hash mismatch: {rec['path']}")
   if working_copy:
    print("  Local ZIP verified, transferring to destination",flush=True)
    with archive.open("rb") as src,partial.open("xb") as out:
     shutil.copyfileobj(src,out,4*1024*1024)
    with archive.open("rb") as src,partial.open("rb") as copied:
     if digest(src)!=digest(copied): raise RuntimeError("transfer hash mismatch")
   else:
    now,_=inventory(root,excludes,snapshot_paths)
    before=[(a,s,m) for a,_,s,m in files if a not in snap_files]
    after=[(a,s,m) for a,_,s,m in now if a not in snap_files]
    if before!=after: raise RuntimeError("source file inventory changed during backup")
   # Windows rename is atomic and refuses an existing destination on the target platform.
   if os.name == "nt": os.rename(partial,final)
   else: os.link(partial,final); partial.unlink()
   print(f"  VERIFIED {final.name} ({final.stat().st_size:,} bytes)")
   return final
 except Exception: raise

# This archive contains local Git history excluded from future working copies.
PINNED_ARCHIVES=frozenset({"navis-vault_2026-12-22.zip"})

def retention_plan(dest,name,through):
 # Work only with completed, dated files for this exact repository. Each tier
 # starts before the last calendar period covered by the previous tier.
 pattern=re.compile(re.escape(name)+r"_(\d{4}-\d{2}-\d{2})\.zip")
 candidates=[]
 for path in dest.iterdir():
  match=pattern.fullmatch(path.name)
  if not match or path.name.casefold() in PINNED_ARCHIVES: continue
  try: day=date.fromisoformat(match[1])
  except ValueError: continue
  if day>through or is_link(path) or not path.is_file(): continue
  if managed_archive(path,name): candidates.append((day,path))
 candidates.sort(reverse=True)
 keep=set()
 boundary=None
 for count,period in [(4,lambda d:d.isocalendar()[:2]),(3,lambda d:(d.year,d.month)),(1,lambda d:d.year)]:
  used=set()
  for day,path in candidates:
   key=period(day)
   if boundary and key>=period(boundary): continue
   if key in used: continue
   used.add(key)
   keep.add(path)
   last=day
   if len(used)==count: break
  if len(used)<count: break
  boundary=last
 return [(day,path) for day,path in candidates if path not in keep]

def managed_archive(path,name):
 # Leave foreign, legacy and unreadable files untouched even on a name match.
 try:
  with zipfile.ZipFile(path) as z:
   info=z.getinfo(name+"/BACKUP-MANIFEST.json")
   if info.file_size>64*1024**2: return False
   m=json.loads(z.read(info))
   return (isinstance(m,dict) and m.get("schema_version")==1 and m.get("repository")==name
           and isinstance(m.get("files"),list) and bool(m["files"])
           and len(m["files"])+1==len(z.infolist()))
 except (KeyError,ValueError,zipfile.BadZipFile,RuntimeError,OSError):
  return False

def rotate(dest,name,verified=None):
 through=date.today()
 if verified is not None:
  if verified!=dest/f"{name}_{through.isoformat()}.zip" or is_link(verified) or not managed_archive(verified,name):
   raise RuntimeError("Retention stopped: missing or unexpected new archive")
  identity=file_identity(verified)
 plan=retention_plan(dest,name,through)
 for day,path in plan:
  if day>=through: continue
  previous=file_identity(path)
  if not managed_archive(path,name):
   print("  PRESERVED unrecognized archive",path.name); continue
  if verified is None:
   print("  WOULD REMOVE after verified backup",path.name); continue
  if (is_link(verified) or file_identity(verified)!=identity or is_link(path)
      or file_identity(path)!=previous or path.name.casefold() in PINNED_ARCHIVES):
   raise RuntimeError("Retention stopped: archive changed")
  path.unlink()
  print("  REMOVED expired archive",path.name,flush=True)

def main(argv=None):
 ap=argparse.ArgumentParser(description="Plan or create verified ZIP snapshots of local Git repositories.")
 ap.add_argument("--retention",action="store_true",help="preview in plan, or rotate 4 weekly, 3 older monthly and 1 older annual ZIPs after verification")
 ap.add_argument("--working-copy",action="store_true",help="stage current files locally, omit Git metadata and verify the transferred ZIP")
 ap.add_argument("--config",required=True,help="external JSON configuration")
 ap.add_argument("--repo",help="limit to one repository by folder/name")
 ap.add_argument("mode",choices=("plan","backup"),help="plan is read-only; backup creates archives")
 a=ap.parse_args(argv)
 try:
  dest,rows,ex,snapshot_config,excluded=config_data(a.config)
  selected=[]; failures=[]
  for n,p in rows:
   if n.casefold() in excluded:
    if not a.repo or a.repo.casefold()==n.casefold(): print(f"SKIP {n}: excluded by configuration",flush=True)
    continue
   if a.repo and n.casefold()!=a.repo.casefold(): continue
   try:
    print(f"CHECK {n}: Git remotes",flush=True)
    if github_remote_present(p): print(f"SKIP {n}: GitHub remote configured")
    else: selected.append((n,p))
   except Exception as e:
    print(f"FAILED {n}: remote inspection: {e}",file=sys.stderr); failures.append(n)
  if a.repo and not any(n.casefold()==a.repo.casefold() for n,_ in rows): raise ValueError(f"repository not found: {a.repo}")
  if not selected: print("No eligible repositories were selected.")
  for n,p in selected:
   try:
    verified=archive_one(n,p,dest,ex,a.mode,snapshot_config.get(n,[]),working_copy=a.working_copy)
    if a.retention and (a.mode=="plan" or verified is not None):
     rotate(dest,n,verified)
   except Exception as e: print(f"FAILED {n}: {e}",file=sys.stderr); failures.append(n)
  if failures: print("Failed repositories: " + ", ".join(failures),file=sys.stderr); return 1
  return 0
 except Exception as e: print(f"ERROR: {e}",file=sys.stderr); return 1
if __name__=="__main__": raise SystemExit(main())
