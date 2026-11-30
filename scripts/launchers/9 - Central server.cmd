@echo off
rem The central server (the VM): every world with access = "acl" on a named pipe, \\<machine>\pipe\dmx-docs-<world>, signed in with Windows file sharing (each person with their own account). Runs until it is stopped; no prompt, no lock. Needs a local copy of each world (launcher 5 or an index run first).
rem This is what the VM's "at startup" scheduled task runs (see the README for the task). Options go through, e.g. --worlds projects.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0app\scripts\dmx.ps1" serve-all %*
exit /b %errorlevel%
