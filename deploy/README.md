# Running mcroute on a lab PC with no internet

```
 GitHub  <--push--  DEV PC (internet + lab)  --push over LAN-->  \\LABPC\mcroute  (bare repo)
                                                                       |  every 2 min, when idle
                                                                 C:\mcroute\app  -> http://LABPC:5050
```

The lab PC never talks to GitHub. The dev PC pushes to both; the lab PC's
"mcroute update" task fast-forwards its running copy and restarts the app, but
never while a route run is in progress.

## Once: build the kit (dev PC)

```powershell
cd C:\Users\pranjalc\Desktop\Tests\Experiment_Tools\mcast_router
powershell -ExecutionPolicy Bypass -File .\deploy\make_kit.ps1
```

Copy `Desktop\mcroute_kit` to the lab PC (USB / network share), plus:
- the Python installer, **same minor version** as the dev PC (`py -V`, e.g. 3.14.x)
- Git for Windows installer

## Once: set up the lab PC (Administrator PowerShell)

1. Install Python: tick **Add python.exe to PATH**, choose **Customize > Install
   for all users** (the tasks run as SYSTEM and need it in Program Files).
2. Install Git for Windows (defaults).
3. Open a **new** Administrator PowerShell in the kit folder and run, with the
   account you push from on the dev PC:

```powershell
powershell -ExecutionPolicy Bypass -File .\labpc_setup.ps1 -PushUser "EVERTZ\pranjalc"
```

It prints `OK: http://<LABPC>:5050` and the push target `\\<LABPC>\mcroute`.
Only the local subnet may open port 5050; widen with `-AllowFrom "ip1,ip2"`.

## Once: point the dev PC at it

```powershell
git remote add lab //LABPC/mcroute
git config --global --add safe.directory "%(prefix)///LABPC/mcroute"
git push lab main
```

(`LABPC` = the name the setup printed. If git still reports "dubious
ownership", use `git config --global --add safe.directory "*"`.)

## Every update (dev PC)

```powershell
git commit -am "..."
powershell -ExecutionPolicy Bypass -File .\deploy\deploy.ps1
```

## On the lab PC

| What | Where |
|---|---|
| update log | `C:\mcroute\update.log` |
| run history (History page) | `C:\mcroute\app\runs\` -- copy the dev PC's `runs\` here to keep old history |
| start / stop | Task Scheduler > `mcroute app` |
| pause updates | Task Scheduler > disable `mcroute update` |

A change to `requirements.txt` is not installed automatically (no internet):
rebuild the kit and re-run the `pip install --no-index ...` line from
`labpc_setup.ps1`. The update log says when this is needed.

**No login yet:** anyone who can open the page can route on the shared routers.
Keep `-AllowFrom` narrow until the app has one.
