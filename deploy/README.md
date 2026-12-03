# Running mcroute on a lab PC (as mcroute.exe)

```
DEV PC  --build mcroute.exe-->  \\1212RD13\mcroute  (C:\mcroute\incoming)
                                       |  every 2 min, when idle
                                 C:\mcroute\app\mcroute.exe  -> http://1212RD13:5050
```

The lab PC needs **no Python, no git, no internet**. `mcroute.exe` holds the GUI,
its page, `boxes.csv` and `links.csv`. Run history (`runs\`) lives next to the exe
and is never touched by updates.

Dev PC needs PyInstaller once: `py -m pip install pyinstaller`.

## Once: build the kit (dev PC)

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy\make_kit.ps1
```

Copy `Desktop\mcroute_kit` (mcroute.exe, version.txt, labpc_setup.ps1,
labpc_update.ps1) to the lab PC.

## Once: set up the lab PC (Administrator PowerShell, in the kit folder)

```powershell
powershell -ExecutionPolicy Bypass -File .\labpc_setup.ps1 -PushUser "EVERTZ\pranjalc" -AllowFrom "10.40.4.12"
```

Prints `OK: http://1212RD13:5050`. Only `-AllowFrom` may open port 5050.

## Every update (dev PC)

```powershell
git commit -am "..."
powershell -ExecutionPolicy Bypass -File .\deploy\deploy.ps1          # add -Push to also push GitHub
```

Builds the exe and copies it to `\\1212RD13\mcroute`. The lab PC swaps it in
within ~2 min, never during a run.

## On the lab PC

| What | Where |
|---|---|
| running version | `C:\mcroute\app\version.txt` |
| update log | `C:\mcroute\update.log` |
| run history (History page) | `C:\mcroute\app\runs\` -- copy the dev PC's `runs\` here to keep old history |
| roll back | stop task `mcroute app`, copy `mcroute.prev.exe` over `mcroute.exe`, start it (and delete `incoming\mcroute.exe`, or it is swapped back in) |
| start / stop | Task Scheduler > `mcroute app` |
| pause updates | Task Scheduler > disable `mcroute update` |

If antivirus quarantines `mcroute.exe` (PyInstaller exes are sometimes flagged),
add an exclusion for `C:\mcroute`.

**No login yet:** anyone who can open the page can route on the shared routers.
Keep `-AllowFrom` narrow until the app has one.
