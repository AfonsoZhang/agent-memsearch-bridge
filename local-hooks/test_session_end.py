import importlib.util, json, os, pathlib, subprocess, sys, tempfile, time
hook=pathlib.Path(__file__).with_name('session-end.py')
spec=importlib.util.spec_from_file_location('local_hook',hook)
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
with tempfile.TemporaryDirectory(prefix='local-memsearch-exit-test-') as tmp:
 root=pathlib.Path(tmp);memory=root/'.memsearch/memory';memory.mkdir(parents=True)
 script=root/'memsearch';script.write_text('import time\ntime.sleep(60)\n')
 env={**os.environ,'MEMSEARCH_DIR':str(memory.parent)}
 env.pop('MEMSEARCH_NO_WATCH',None);env.pop('MEMSEARCH_DISABLE',None)
 def run(**extra):
  start=time.monotonic()
  r=subprocess.run([sys.executable,str(hook)],input=json.dumps({'hook_event_name':'SessionEnd','cwd':str(root)}),text=True,capture_output=True,env={**env,**extra},timeout=3)
  assert r.returncode==0,(r.stdout,r.stderr)
  assert json.loads(r.stdout)=={}
  return time.monotonic()-start
 times=[]
 for operation in ['watch','index']:
  p=subprocess.Popen([sys.executable,str(script),operation,str(memory)])
  marker=memory.parent/f'.{operation}.pid';marker.write_text(str(p.pid))
  try:
   times.append(run());p.wait(timeout=2)
   assert p.returncode==-15 and not marker.exists()
  finally:
   if p.poll() is None:p.terminate();p.wait()
 # Never kill an unrelated PID, or a matching command for another project.
 for argv in [[sys.executable,'-c','import time;time.sleep(60)'],[sys.executable,str(script),'watch',str(root/'another/memory')]]:
  p=subprocess.Popen(argv);marker=memory.parent/'.watch.pid';marker.write_text(str(p.pid))
  try:
   times.append(run());assert p.poll() is None and marker.exists()
  finally:p.terminate();p.wait();marker.unlink()
 # Disabled hooks leave even an eligible process alone.
 for flag in ['MEMSEARCH_NO_WATCH','MEMSEARCH_DISABLE']:
  p=subprocess.Popen([sys.executable,str(script),'watch',str(memory)])
  marker=memory.parent/'.watch.pid';marker.write_text(str(p.pid))
  try:
   times.append(run(**{flag:'1'}));assert p.poll() is None
  finally:p.terminate();p.wait();marker.unlink()
 p=subprocess.Popen(['true']);p.wait();marker=memory.parent/'.index.pid';marker.write_text(str(p.pid))
 times.append(run());assert not marker.exists()
 marker.write_text('not-a-pid');times.append(run());assert marker.read_text()=='not-a-pid'
 # Project-root resolution uses the hook event, even if the process cwd differs.
 project=root/'repo';project.mkdir();subprocess.run(['git','init','-q',str(project)],check=True)
 nested=project/'subdir';nested.mkdir()
 original=os.environ.pop('MEMSEARCH_DIR',None)
 try:assert module.memory_dir({'cwd':str(nested)})==project/'.memsearch/memory'
 finally:
  if original is not None:os.environ['MEMSEARCH_DIR']=original
 print(json.dumps({'checks':9,'result':'passed','max_exit_seconds':round(max(times),3)}))
