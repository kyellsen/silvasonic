---
description: Auto-generate the release sequence and update version files
---

1. Read the instructions in `docs/development/release_checklist.md`. It is the source; this workflow only orders its steps.
2. Ask the user for:
   - The target version number (e.g., `0.9.0`)
   - The Milestone Name (e.g., `Worker Orchestration & Models`) 
   - Verify if this is a Feature Release or a Patch Release.
3. Automatically update the version variables in the following files:
   - `packages/core/src/silvasonic/core/__init__.py`
   - `pyproject.toml`
   - `README.md`
   - `ROADMAP.md` (Update the roadmap status to `✅ Current` for the new version and `✅ Done` for the previous version)
4. Autonomously prepare the *next* milestone in the `ROADMAP.md` as well (set it to `🔨 In Progress`; exactly one milestone is in progress), and bring the released milestone's document to the release: its status, the tasks moved to later milestones by name, its release notes.
// turbo-all
5. Run the command `uv lock` in the terminal to sync the lockfile.
6. Generate a final Markdown code block containing the exact commands the user needs to execute for the final release (Release Checklist §3 and §4). Emphasize that the user must run `just ci` themselves before executing the git commands, and that the final tag waits for the station run. Run the commands yourself only if the user has delegated the release to this session in chat. The output should look like this

```bash
# 1. Run all checks locally
just ci

# 2. Stage the release files by path on a release branch (e.g. release/v<Version>)
git status
git add -- packages/core/src/silvasonic/core/__init__.py pyproject.toml uv.lock ROADMAP.md README.md docs/development/milestones/ tests/system/test_database_migration_image.py
git diff --cached --stat

# 3. Commit
git commit -m "release: v<Version> — <Milestone-Name>"

# 4. Open PR against main with GitHub auto-merge enabled
just pr

# 5. Once merged into main and green, fetch main and create the candidate tag
git fetch origin main
git tag -a v<Version>-rc.1 -m "v<Version>-rc.1 — <Milestone-Name>, release candidate" origin/main
git push origin v<Version>-rc.1

# 6. After the station run (Release Checklist §4): final tag on the same commit
git tag -a v<Version> -m "v<Version> — <Milestone-Name>" v<Version>-rc.1^{}
git push origin v<Version>
```
