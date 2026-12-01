---
name: sprawl-doctor
description: Check that sprawl-guard is installed and running in this folder, and why the end-of-turn file summary is missing if it is.
argument-hint: ""
disable-model-invocation: true
allowed-tools:
  - Bash(python3 "${CLAUDE_PLUGIN_ROOT}/sprawl_guard.py"*)
  - Bash(python "${CLAUDE_PLUGIN_ROOT}/sprawl_guard.py"*)
---
<!-- installed by sprawl-guard -->

# /sprawl-doctor

!`python3 "${CLAUDE_PLUGIN_ROOT}/sprawl_guard.py" doctor $ARGUMENTS || python "${CLAUDE_PLUGIN_ROOT}/sprawl_guard.py" doctor $ARGUMENTS`

Tell the user in two or three lines whether sprawl-guard is installed and running here. If the
turn summary cannot work in this folder, or the hooks did not run, say why and give the one fix
from the report. Do not edit settings or config files.
