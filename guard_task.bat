@echo off
rem Manual fallback entry only. The scheduled task now launches pythonw.exe
rem directly (AtLogOn, Hidden) so no cmd.exe console is ever created.
rem PATH is also injected by service_guard.py::_ensure_dws_path().
set "PATH=C:\Users\Administrator\.workbuddy\binaries\node\cli-connector-packages;%PATH%"
start "" "C:\Users\Administrator\.workbuddy\binaries\python\versions\3.14.3\pythonw.exe" "D:\bot\dingtalk-bot\service_guard.py" --loop
