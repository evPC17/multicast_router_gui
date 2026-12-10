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

# Running the Python copy on a shared PC (e.g. 10.40.2.15)

That PC already has Python + Flask (`%LOCALAPPDATA%\Programs\Python\Python39`, the
interpreter its firewall lets through). The app lives in one folder there, started
by `start_mcroute.cmd` (port 5050, all interfaces).

- **Build the zip (dev PC):** `powershell -ExecutionPolicy Bypass -File .\deploy\make_zip.ps1`
  → `Desktop\mcroute_app.zip` (the .py files, csvs, templates and the three scripts).
- **First time:** unzip it into the app folder, double-click `start_mcroute.cmd`.
- **Every update:** put the new zip in the app folder and double-click
  `update_mcroute.cmd`. It locks the app (no new run, unroute, source remove or
  port change can start; the page shows *Updating*), waits for the run in
  progress to finish, stops only the process on 5050 that is mcroute, keeps the
  old files in `prev\`, unzips, restarts and checks the app answers.
  Ctrl+C or a wait over `-MaxWaitMin` (30) abandons it and unlocks the app.
  The lock (`POST /api/drain`) is accepted only from the PC itself.
- **Roll back:** copy `prev\*` over the folder and run `start_mcroute.cmd`.
- Closing the app window by hand mid-run still stops a route between writes —
  use `update_mcroute.cmd`, not the X button, when someone may be routing.
