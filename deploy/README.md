# Running mcroute on a lab PC (as mcroute.exe)

```
git push (main)  ->  pre-push hook builds mcroute.exe from the pushed commit
                 ->  copies it to \\1212RD13\mcroute  (C:\mcroute\incoming)
lab PC watcher   ->  sees it within 5 s, waits until no run is going,
                     swaps C:\mcroute\app\mcroute.exe, restarts  -> http://1212RD13:5050
```

The lab PC needs **no Python, no git, no internet**. `mcroute.exe` holds the GUI,
its page, `boxes.csv` and `links.csv`. Run history (`runs\`) lives next to the exe
and is never touched by updates. The exe is always built from the pushed commit,
never from uncommitted edits.

## Once: dev PC

```powershell
py -m pip install pyinstaller
git config core.hooksPath deploy/hooks          # pushing main now deploys
powershell -ExecutionPolicy Bypass -File .\deploy\make_kit.ps1
```

Copy `Desktop\mcroute_kit` (mcroute.exe, version.txt, labpc_setup.ps1,
labpc_update.ps1) to the lab PC.

## Once: lab PC (Administrator PowerShell, in the kit folder)

```powershell
powershell -ExecutionPolicy Bypass -File .\labpc_setup.ps1 -PushUser "EVERTZ\pranjalc" -AllowFrom "10.40.4.12"
```

Prints `OK: http://1212RD13:5050`. Only `-AllowFrom` may open port 5050.

## Every update

```powershell
git commit -am "..."
git push
```

The push prints `mcroute: deploying <sha> to the lab PC...` then `dropped`. A
failed deploy (lab PC off) does not stop the push; rerun
`deploy\deploy.ps1` later. `git push --no-verify` pushes without deploying.

## On the lab PC

| What | Where |
|---|---|
| running version | `C:\mcroute\app\version.txt` (= short sha) |
| update log | `C:\mcroute\update.log` |
| run history (History page) | `C:\mcroute\app\runs\` -- copy the dev PC's `runs\` here to keep old history |
| roll back | on the dev PC: `deploy\deploy.ps1 -Rev <older sha>` |
| start / stop | Task Scheduler > `mcroute app` |
| pause updates | Task Scheduler > end + disable `mcroute update` |

If antivirus quarantines `mcroute.exe` (PyInstaller exes are sometimes flagged),
add an exclusion for `C:\mcroute`.

**No login yet:** anyone who can open the page can route on the shared routers.
Keep `-AllowFrom` narrow until the app has one.
