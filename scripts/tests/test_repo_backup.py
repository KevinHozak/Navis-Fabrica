import contextlib, importlib.util, io, json, os, sqlite3, subprocess, tempfile, threading, time, unittest, uuid, zipfile
from unittest.mock import patch
from pathlib import Path
SCRIPT=Path(__file__).parents[1]/"repo_backup.py"
spec=importlib.util.spec_from_file_location("repo_backup",SCRIPT); rb=importlib.util.module_from_spec(spec); spec.loader.exec_module(rb)

class RepoBackupTests(unittest.TestCase):
 def test_backup_restores_dirty_untracked_and_git_history(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); src=base/"repo"; dest=base/"backups"; src.mkdir(); dest.mkdir()
   subprocess.run(["git","init","-q",str(src)],check=True)
   (src/"tracked.txt").write_text("first\n",encoding="utf8")
   subprocess.run(["git","-C",str(src),"-c","user.name=Test","-c","user.email=test@example.invalid","add","tracked.txt"],check=True)
   subprocess.run(["git","-C",str(src),"-c","user.name=Test","-c","user.email=test@example.invalid","commit","-qm","seed"],check=True)
   (src/"tracked.txt").write_text("dirty\n",encoding="utf8"); (src/"untracked.txt").write_text("new\n",encoding="utf8")
   (src/"node_modules").mkdir(); (src/"node_modules"/"omit").write_text("cache")
   rb.archive_one("sample",src,dest,set(rb.DEFAULT_EXCLUDES),"backup")
   zpath=next(dest.glob("*.zip"))
   with zipfile.ZipFile(zpath) as z:
    self.assertEqual(z.testzip(),None); m=json.loads(z.read("sample/BACKUP-MANIFEST.json"))
    self.assertIn("sample/tracked.txt",z.namelist()); self.assertIn("sample/untracked.txt",z.namelist()); self.assertTrue(any(x["path"]==".git/config" for x in m["files"]))
    self.assertNotIn("sample/node_modules/omit",z.namelist()); self.assertTrue(any(x["path"]=="node_modules" for x in m["skipped"]))
    restored=base/"restored"; z.extractall(restored)
   self.assertEqual((restored/"sample"/"tracked.txt").read_text(),"dirty\n")
   self.assertEqual(subprocess.check_output(["git","-C",str(restored/"sample"),"log","-1","--format=%s"],text=True).strip(),"seed")
   with self.assertRaisesRegex(RuntimeError,"refusing to overwrite"):
    rb.archive_one("sample",src,dest,set(rb.DEFAULT_EXCLUDES),"backup")
 def test_discovery_is_immediate_and_github_check_is_local(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td); (root/"top").mkdir(); (root/"nested").mkdir(); (root/"top"/".git").mkdir(); (root/"nested"/".git").mkdir()
   self.assertEqual([n for n,_ in rb.discover(root,set())],["nested","top"])
   subprocess.run(["git","-C",str(root/"top"),"init","-q"],check=True)
   subprocess.run(["git","-C",str(root/"top"),"remote","add","origin","https://github.com/example/private.git"],check=True)
   self.assertTrue(rb.github_remote_present(root/"top"))
   subprocess.run(["git","-C",str(root/"nested"),"init","-q"],check=True)
   self.assertFalse(rb.github_remote_present(root/"nested"))
 def test_configured_repository_exclusion_precedes_repo_selection(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); repo=base/"GP-Krita"; repo.mkdir(); dest=base/"backups"; dest.mkdir()
   cfg=base/"config.json"; cfg.write_text(json.dumps({"schema_version":1,"destination":str(dest),"repositories":[{"name":"GP-Krita","path":str(repo)}],"exclude_repositories":["gp-krita"]}))
   output=io.StringIO()
   with patch.object(rb,"github_remote_present",side_effect=AssertionError("excluded repo must not be inspected")),contextlib.redirect_stdout(output):
    self.assertEqual(rb.main(["--config",str(cfg),"--repo","GP-Krita","plan"]),0)
   self.assertIn("SKIP GP-Krita: excluded by configuration",output.getvalue())
 def test_nested_github_repo_is_skipped_and_local_repo_is_kept(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td)/"parent"; root.mkdir()
   local=root/"local"; github=root/"github"
   for child in (local,github):
    child.mkdir(); subprocess.run(["git","init","-q",str(child)],check=True); (child/"file.txt").write_text(child.name)
   subprocess.run(["git","-C",str(github),"remote","add","origin","git@github.com:example/remote.git"],check=True)
   files,skipped=rb.inventory(root,set())
   paths={x[0] for x in files}
   self.assertIn("local/file.txt",paths)
   self.assertIn("local/.git/config",paths)
   self.assertNotIn("github/file.txt",paths)
   self.assertTrue(any(x["path"]=="github" and "GitHub-backed" in x["reason"] for x in skipped))
 def test_rejects_actual_linked_worktree(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); repo=base/"repo"; repo.mkdir(); dest=base/"backups"; dest.mkdir()
   subprocess.run(["git","init","-q",str(repo)],check=True)
   (repo/"seed").write_text("x")
   subprocess.run(["git","-C",str(repo),"-c","user.name=Test","-c","user.email=test@example.invalid","add","seed"],check=True)
   subprocess.run(["git","-C",str(repo),"-c","user.name=Test","-c","user.email=test@example.invalid","commit","-qm","seed"],check=True)
   linked=base/"linked"; subprocess.run(["git","-C",str(repo),"worktree","add","--detach",str(linked),"HEAD"],check=True,capture_output=True)
   cfg=base/"c.json"; cfg.write_text(json.dumps({"schema_version":1,"destination":str(dest),"repositories":[{"name":"linked","path":str(linked)}]}))
   with self.assertRaisesRegex(ValueError,"linked Git worktree/shared Git directory"):
    rb.config_data(cfg)
 def test_links_are_manifested_and_never_traversed_when_supported(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td)/"repo"; root.mkdir(); target=Path(td)/"outside"; target.mkdir(); (target/"secret.txt").write_text("outside")
   junction=root/"link"
   try: os.symlink(target,junction,target_is_directory=True)
   except NotImplementedError:
    self.skipTest("directory link creation is unavailable")
   except OSError as exc:
    if os.name!="nt":
     self.skipTest(f"directory link creation is unavailable: {exc}")
    if exc.winerror!=1314:
     raise
    # Windows can create directory junctions without the symbolic-link privilege.
    import _winapi
    _winapi.CreateJunction(str(target),str(junction))
    self.assertTrue(os.path.isjunction(junction))
   self.assertTrue(junction.samefile(target))
   files,skipped=rb.inventory(root,set())
   self.assertFalse(files); self.assertTrue(any(x["path"]=="link" for x in skipped))
 def test_filesystem_inspection_error_fails_closed(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td)/"repo"; root.mkdir(); (root/"x").write_text("x")
   with patch.object(rb,"is_link",side_effect=RuntimeError("cannot inspect filesystem entry")):
    with self.assertRaisesRegex(RuntimeError,"cannot inspect filesystem entry"): rb.inventory(root,set())
 def test_live_json_and_sqlite_snapshots_archive_consistently(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); src=base/"repo"; dest=base/"out"; src.mkdir(); dest.mkdir()
   json_file=src/"private"/"usage"/"latest.json"; json_file.parent.mkdir(parents=True); json_file.write_text('{"sequence":0}')
   db_file=json_file.parent/"usage.sqlite3"
   db=sqlite3.connect(db_file)
   try:
    db.execute("PRAGMA journal_mode=WAL"); db.execute("CREATE TABLE events (n INTEGER PRIMARY KEY)"); db.execute("INSERT INTO events VALUES (0)")
   finally: db.close()
   stable_tmp=json_file.parent/f"latest.{uuid.uuid4()}.tmp"; stable_tmp.write_text("temporary replacement")
   stop=threading.Event(); ready=threading.Event()
   def writers():
    conn=sqlite3.connect(db_file,timeout=5)
    conn.execute("INSERT INTO events VALUES (999)"); conn.commit(); ready.set()
    n=1
    try:
     while not stop.is_set() and n<120:
      conn.execute("INSERT INTO events VALUES (?)",(n,)); conn.commit()
      tmp=json_file.parent/f"latest.{uuid.uuid4()}.tmp"; tmp.write_text(json.dumps({"sequence":n}))
      try: os.replace(tmp,json_file)
      except PermissionError:
       try: tmp.unlink()
       except OSError: pass
      n+=1; time.sleep(.002)
    finally: conn.close()
   thread=threading.Thread(target=writers); thread.start(); self.assertTrue(ready.wait(5))
   try: rb.archive_one("sample",src,dest,set(),"backup",["private/usage/latest.json","private/usage/usage.sqlite3"],working_copy=True)
   finally: stop.set(); thread.join(timeout=10)
   self.assertFalse(thread.is_alive())
   zpath=next(dest.glob("*.zip"))
   with zipfile.ZipFile(zpath) as z:
    m=json.loads(z.read("sample/BACKUP-MANIFEST.json")); snapshots={x["path"]:x for x in m["snapshots"]}
    self.assertEqual(snapshots["private/usage/latest.json"]["method"],"stable-json-copy")
    self.assertEqual(snapshots["private/usage/usage.sqlite3"]["method"],"sqlite-online-backup")
    parsed=json.loads(z.read("sample/private/usage/latest.json")); self.assertIsInstance(parsed["sequence"],int)
    staged=base/"snapshot.sqlite3"; staged.write_bytes(z.read("sample/private/usage/usage.sqlite3"))
    db=sqlite3.connect(staged)
    try:
     self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0],"ok")
     self.assertGreaterEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0],1)
    finally: db.close()
    self.assertTrue(any("transient atomic JSON" in x["reason"] for x in m["skipped"]))
    self.assertTrue(any("SQLite online snapshot" in x["reason"] for x in m["skipped"]))
   self.assertTrue(json.loads(json_file.read_text())["sequence"]>=0)
   stable_tmp.unlink(missing_ok=True)
   db=sqlite3.connect(db_file)
   try: self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0],"ok")
   finally: db.close()
 def test_weekly_json_directory_tracks_new_versions_and_keeps_other_files(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); repo=base/"Agents"; dest=base/"out"; dest.mkdir()
   folder=repo/"private/fabrica/versions"; (folder/"nested").mkdir(parents=True)
   (folder/"a.json").write_text('{"v":1}')
   (folder/"a.lock").write_text("lock")
   (folder/"nested/other.json").write_text("{}")
   config=base/"config.json"
   config.write_text(json.dumps(dict(schema_version=1,destination=str(dest),
    repositories=[dict(name="Agents",path=str(repo))],
    snapshot_paths={"Agents":["private/fabrica/versions/*.json","private/fabrica/versions/a.json"]})))
   _,_,ex,conf,_=rb.config_data(config)
   (folder/"new.json").write_text('{"v":2}')
   original=rb.snapshot_file
   def update_after_snapshot(source,target,rel):
    record=original(source,target,rel)
    source.write_text('{"v":300}')
    return record
   with patch.object(rb,"snapshot_file",update_after_snapshot):
    rb.archive_one("Agents",repo,dest,ex,"backup",conf["Agents"],working_copy=True)
   with zipfile.ZipFile(next(dest.glob("*.zip"))) as z:
    records=json.loads(z.read("Agents/BACKUP-MANIFEST.json"))["snapshots"]
    self.assertEqual(sorted(x["path"] for x in records),["private/fabrica/versions/a.json","private/fabrica/versions/new.json"])
    self.assertTrue(all(x["method"]=="stable-json-copy" for x in records))
    self.assertEqual(json.loads(z.read("Agents/private/fabrica/versions/new.json")),{"v":2})
    self.assertIn("Agents/private/fabrica/versions/a.lock",z.namelist())
    self.assertIn("Agents/private/fabrica/versions/nested/other.json",z.namelist())
 def test_vera_deduplicates_only_exact_working_matches_and_records_restore_paths(self):
  with tempfile.TemporaryDirectory() as td:
   src=Path(td)/"src"; dest=Path(td)/"out"; dest.mkdir()
   data={"Working/old/copy.mp4":b"take","Selects/final.mp4":b"take",
         "Working/final.mp4":b"edit","Wardrobe/A.png":b"look","Working/look.png":b"look",
         "Working/one.png":b"only","Working/two.png":b"only","Working/kit.jpg":b"face",
         "References/source.jpg":b"face","Portal State/data":b"only"}
   for rel,b in data.items():
    f=src/rel; f.parent.mkdir(parents=True,exist_ok=True); f.write_bytes(b)
   for name,weekly in [("Other",True),("Vera",False),("Vera",True)]:
    folder=dest/(name+str(weekly)); folder.mkdir()
    archive=rb.archive_one(name,src,folder,set(),"backup",working_copy=weekly)
    with zipfile.ZipFile(archive) as z:
     manifest=json.loads(z.read(name+"/BACKUP-MANIFEST.json"))
     restored={r["path"]:z.read(name+"/"+r["path"]) for r in manifest["files"]}
     omitted={r["path"]:r["restore_from"] for r in manifest["skipped"]}
     expected={"Working/old/copy.mp4":"Selects/final.mp4","Working/look.png":"Wardrobe/A.png",
               "Working/kit.jpg":"References/source.jpg"} if name=="Vera" and weekly else {}
     self.assertEqual(omitted,expected)
     for rel,target in omitted.items():
      self.assertNotIn(name+"/"+rel,z.namelist())
      restored[rel]=restored[target]
     self.assertEqual(restored,data)
   self.assertEqual({k:(src/k).read_bytes() for k in data},data)
 def test_gp_dev_weekly_mysql_distribution(self):
  with tempfile.TemporaryDirectory() as td:
   src=Path(td)/"GP-Dev"; out=Path(td)/"out"; out.mkdir()
   base="v1/local/mysql84/"
   server="server/mysql-8.4.13-winx64/"
   omit=[base+"downloads/mysql-8.4.13-winx64.zip"]+[base+server+p for p in
         ("bin/mysqld.exe","bin/mysql.pdb","lib/plugin/test.dll","lib/mysql.lib")]
   keep=[base+p for p in ("runtime/data/db/table.ibd","runtime/admin.cnf","my.ini",
         "install-mysql.ps1","downloads/dump.zip",server+"bin/my.ini",server+"data/ibdata1")]
   keep.append("other/mysql-8.4.13-winx64/bin/mysql.exe")
   for rel in omit+keep:
    f=src/rel; f.parent.mkdir(parents=True,exist_ok=True); f.write_text("fixture")
   for name,weekly in [("Other",True),("GP-Dev",False)]:
    rows,_=rb.backup_inventory(name,src,set(),[],weekly)
    self.assertEqual({r[0] for r in rows},set(omit+keep))
   rb.archive_one("GP-Dev",src,out,set(),"backup",working_copy=True)
   with zipfile.ZipFile(next(out.glob("*.zip"))) as z:
    manifest=json.loads(z.read("GP-Dev/BACKUP-MANIFEST.json"))
    self.assertEqual({r["path"] for r in manifest["skipped"]},set(omit))
    self.assertEqual(set(z.namelist()),{"GP-Dev/"+p for p in keep+["BACKUP-MANIFEST.json"]})

 def test_cloudflare_working_copy_omits_only_kyvern_staging(self):
  with tempfile.TemporaryDirectory() as td:
   src=Path(td)/"Cloudflare"; out=Path(td)/"out"; out.mkdir()
   stage="Kyvern-Realm/.wrangler/public-test/index.html"
   kept=["Kyvern-Realm/public/index.html","Kyvern-Realm/private/source.md",
         "Kyvern-Realm/tools/build-public.py","Kyvern-Realm/public-manifest.json",
         "another/.wrangler/state.json","Kyvern-Realm/.wrangler.toml"]
   for rel in [stage]+kept:
    f=src/rel; f.parent.mkdir(parents=True,exist_ok=True); f.write_text("fixture")
   for name,weekly in [("Other",True),("Cloudflare",False)]:
    rows,_=rb.backup_inventory(name,src,set(),[],weekly)
    self.assertIn(stage,[r[0] for r in rows])
   rb.archive_one("Cloudflare",src,out,set(),"backup",working_copy=True)
   with zipfile.ZipFile(next(out.glob("*.zip"))) as z:
    manifest=json.loads(z.read("Cloudflare/BACKUP-MANIFEST.json"))
    self.assertEqual({item["path"] for item in manifest["files"]},set(kept))
    self.assertEqual([item["path"] for item in manifest["skipped"]],["Kyvern-Realm/.wrangler"])
    self.assertNotIn("Cloudflare/"+stage,z.namelist())
   self.assertTrue((src/stage).exists())
 def test_pbf_asset_exclusions_are_scoped_to_gp_vault_weekly(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td); src=root/"GP-Vault"; dest=root/"out"; dest.mkdir()
   game=src/"PBF"/"Game"; game.mkdir(parents=True)
   kept=["index.html","rules.js","data.json","cards.csv","notes.txt","style.css","map.svg",
         "save.bson","save.tts","scene.unity","edit.patch","future.xyz"]
   assets=["card.PNG","sheet.pdf","music.mp3","sound.wav","art.jpg","piece.obj",
           "image.jpeg","icon.webp","bundle.unity3d","effect.ogg"]
   for file in kept+assets: (game/file).write_text(file)
   (src/"outside.png").write_text("outside")
   for name,weekly in [("GP-Vault",False),("Other",True)]:
    rows,_=rb.backup_inventory(name,src,set(),[],weekly)
    self.assertEqual(len(rows),len(kept+assets)+1)
   rb.archive_one("GP-Vault",src,dest,set(),"backup",working_copy=True)
   with zipfile.ZipFile(next(dest.glob("*.zip"))) as z:
    self.assertEqual(z.testzip(),None)
    self.assertIn("GP-Vault/outside.png",z.namelist())
    for file in kept: self.assertEqual(z.read("GP-Vault/PBF/Game/"+file),file.encode())
    for file in assets: self.assertNotIn("GP-Vault/PBF/Game/"+file,z.namelist())
    manifest=json.loads(z.read("GP-Vault/BACKUP-MANIFEST.json"))
    self.assertEqual({x["path"] for x in manifest["skipped"]},{"PBF/Game/"+f for f in assets})
   self.assertEqual(len(list(game.iterdir())),len(assets+kept))
 def test_weekly_insufficient_space_fails_before_copy(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td); src=root/"repo"; dest=root/"out"; src.mkdir(); dest.mkdir()
   (src/"file").write_text("content")
   with patch.object(rb.shutil,"disk_usage") as usage:
    usage.return_value.free=100
    with self.assertRaisesRegex(RuntimeError,"insufficient local staging space"):
     rb.archive_one("r",src,dest,set(),"backup",working_copy=True)
   self.assertFalse(list(dest.iterdir()))
 def test_weekly_freezes_files_and_skips_all_git_metadata(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td); src=root/"repo"; dest=root/"out"; dest.mkdir()
   for repo in [src,src/"nested"]:
    subprocess.run(["git","init","-q",str(repo)],check=True)
    (repo/"notes").write_text("before")
   (src/".gitignore").write_text("ignored")
   original=rb.digest
   def mutate(stream):
    (src/"notes").write_text("later edit")
    return original(stream)
   with patch.object(rb,"digest",mutate):
    rb.archive_one("r",src,dest,set(),"backup",working_copy=True)
   with zipfile.ZipFile(next(dest.glob("*.zip"))) as z:
    self.assertEqual(z.read("r/notes"),b"before")
    self.assertEqual(z.read("r/nested/notes"),b"before")
    self.assertIn("r/.gitignore",z.namelist())
    self.assertFalse(any(".git" in Path(k).parts for k in z.namelist()))
    self.assertFalse(json.loads(z.read("r/BACKUP-MANIFEST.json"))["git_history"])
   self.assertEqual((src/"notes").read_text(),"later edit")
   self.assertTrue((src/".git/config").exists())
 def test_weekly_rejects_mutation_during_staging_and_corrupt_transfer(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td); src=root/"repo"; src.mkdir(); dest=root/"out"; dest.mkdir()
   f=src/"notes"; f.write_text("before")
   copy=rb.shutil.copyfile
   def mutate(a,b):
    copy(a,b); f.write_text("new version")
   with patch.object(rb.shutil,"copyfile",mutate):
    with self.assertRaisesRegex(RuntimeError,"changed during copy"):
     rb.archive_one("r",src,dest,set(),"backup",working_copy=True)
   self.assertFalse(list(dest.iterdir()))
   with patch.object(rb.shutil,"copyfileobj",lambda a,b,*args:b.write(b"corrupt")):
    with self.assertRaisesRegex(RuntimeError,"transfer hash"):
     rb.archive_one("r",src,dest,set(),"backup",working_copy=True)
   self.assertFalse(list(dest.glob("*.zip")))
 def test_source_mutation_does_not_publish_success_archive(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td); src=root/"repo"; dest=root/"out"; src.mkdir(); dest.mkdir(); f=src/"f"; f.write_text("before")
   original=rb.digest
   def mutate(stream):
    result=original(stream); f.write_text("changed-content-longer"); return result
   rb.digest=mutate
   try:
    with self.assertRaisesRegex(RuntimeError,"source changed while reading|inventory changed"): rb.archive_one("r",src,dest,set(),"backup")
   finally: rb.digest=original
   self.assertFalse(list(dest.glob("*.zip"))); self.assertTrue(list(dest.glob("*.partial")))
class RetentionTests(unittest.TestCase):
 def test_rotation_uses_distinct_periods_and_permanent_pin(self):
  with tempfile.TemporaryDirectory() as td:
   dest=Path(td)
   keep=["2029-06-25","2029-06-19","2029-06-11","2029-06-04","2029-05-22",
         "2029-04-19","2029-03-01","2028-12-01","2026-12-22"]
   expire=["2029-06-18","2029-05-01","2029-02-20","2028-01-03","2027-12-01"]
   for stamp in keep+expire+["2030-01-01","2029-02-31"]:
    (dest/f"Navis-Vault_{stamp}.zip").touch()
   for other in ["Other_2020-01-01.zip","Navis-Vault_2020-01-01.zip.partial"]:
    (dest/other).touch()
   with patch.object(rb,"managed_archive",return_value=True):
    plan=rb.retention_plan(dest,"Navis-Vault",rb.date(2029,6,25))
   self.assertEqual([day.isoformat() for day,_ in plan],expire)
 def test_preview_and_failure_preserve_files_then_verified_run_rotates(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td); dest=root/"dest"; dest.mkdir(); repo=root/"repo"; repo.mkdir()
   (repo/"work").write_text("content")
   today=rb.date.today()
   from datetime import timedelta
   def make(days):
    path=dest/f"repo_{today-timedelta(days=days)}.zip"
    with zipfile.ZipFile(path,"w") as z:
     z.writestr("repo/work","text")
     z.writestr("repo/BACKUP-MANIFEST.json",json.dumps(dict(schema_version=1,repository="repo",files=[{"path":"work"}])))
    return path
   for days in [7,14,21,45,80,115,450]:make(days)
   expired=make(1500); foreign=dest/"repo_2000-01-01.zip";foreign.write_text("unmanaged")
   cfg=root/"cfg.json"; cfg.write_text(json.dumps(dict(schema_version=1,destination=str(dest),repositories=[dict(name="repo",path=str(repo))])))
   args=["--config",str(cfg),"--working-copy","--retention"]
   with patch.object(rb,"github_remote_present",return_value=False):
    self.assertEqual(rb.main(args+["plan"]),0)
    self.assertTrue(expired.exists())
    with patch.object(rb,"archive_one",side_effect=RuntimeError("verification failed")):
     self.assertEqual(rb.main(args+["backup"]),1)
    self.assertTrue(expired.exists())
    self.assertEqual(rb.main(args+["backup"]),0)
    self.assertFalse(expired.exists())
    self.assertEqual(foreign.read_text(),"unmanaged")

if __name__=="__main__": unittest.main()
