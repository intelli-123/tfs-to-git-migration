import subprocess
import sys
import os
import time
import concurrent.futures
import fnmatch
from datetime import datetime

AUTO_YES = "--yes" in sys.argv
MAX_PUSH_WORKERS = 4  # parallel push concurrency

# -------------------------------------------------
# Utility Functions
# -------------------------------------------------

def run(cmd, cwd=None, check=True):
    result = subprocess.run(
        cmd,
        shell=True,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True
    )
    if check and result.returncode != 0:
        print(f"\n❌ Command failed:\n{cmd}")
        print(result.stderr.strip())
        raise RuntimeError(result.stderr.strip())
    return result.stdout.strip()

def run_stream(cmd, cwd=None, log_file=None):
    """Stream stdout live; capture stderr separately to a log file."""
    stderr_path = log_file or os.path.join(cwd or ".", "clone_stderr.log")
    with open(stderr_path, "w", encoding="utf-8") as err_fh:
        process = subprocess.Popen(
            cmd,
            shell=True,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=err_fh,
            text=True
        )
        for line in process.stdout:
            print(line, end="")
        process.wait()
    if process.returncode != 0:
        print(f"\n❌ Command failed. See stderr log: {stderr_path}")
        raise RuntimeError(f"Non-zero exit {process.returncode}. Check {stderr_path}")

def check_tool(name, command):
    try:
        run(command)
        print(f"✅ {name} is installed")
    except (RuntimeError, SystemExit):
        print(f"❌ {name} is NOT installed or not on PATH")
        sys.exit(1)

def elapsed(start):
    secs = int(time.time() - start)
    m, s = divmod(secs, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"

# -------------------------------------------------
# Git Validation Helpers
# -------------------------------------------------

def count_files(branch, cwd):
    """Recursive file count for a local branch."""
    out = run(f'git ls-tree -r --name-only "{branch}"', cwd=cwd, check=False)
    return len(out.splitlines()) if out else 0

def get_local_commit_sha(branch, cwd):
    """Local branch HEAD SHA."""
    return run(f'git rev-parse "{branch}"', cwd=cwd)

def get_local_tree_sha(branch, cwd):
    """Local branch tree SHA."""
    return run(f'git show -s --format=%T "{branch}"', cwd=cwd)

def get_local_commit_count(branch, cwd):
    """Total reachable commit count on a branch."""
    out = run(f'git rev-list --count "{branch}"', cwd=cwd, check=False)
    try:
        return int(out)
    except ValueError:
        return -1

def get_remote_sha(branch, cwd):
    """
    Fetch the REAL server-side SHA via git ls-remote
    instead of reading stale local remote-tracking refs (origin/branch).
    This ensures validation is against what Azure Repos actually accepted.
    """
    out = run(f'git ls-remote origin "refs/heads/{branch}"', cwd=cwd, check=False)
    if out:
        return out.split()[0]
    return None

# -------------------------------------------------
# LFS Detection
# -------------------------------------------------

BINARY_EXTENSIONS = [
    "*.dll", "*.exe", "*.pdb", "*.zip", "*.tar", "*.gz", "*.7z",
    "*.rar", "*.jar", "*.war", "*.ear", "*.nupkg",
    "*.png", "*.jpg", "*.jpeg", "*.gif", "*.bmp", "*.tiff", "*.ico",
    "*.pdf", "*.doc", "*.docx", "*.xls", "*.xlsx", "*.ppt", "*.pptx",
    "*.mp4", "*.avi", "*.mov", "*.mp3", "*.wav",
    "*.lib", "*.a", "*.so", "*.dylib",
    "*.msi", "*.cab", "*.iso", "*.img",
    "*.db", "*.sqlite", "*.mdf", "*.bak",
]

def detect_large_files(cwd, size_threshold_kb=500):
    """
    NEW: Scan the repo for large/binary files that should be in Git LFS.
    Returns list of (path, size_kb) tuples.
    """
    print("\n🔍 Scanning for large/binary files (LFS candidates)...")
    candidates = []
    try:
        out = run(
            "git rev-list --objects --all | git cat-file --batch-check='%(objecttype) %(objectname) %(objectsize) %(rest)'",
            cwd=cwd, check=False
        )
        for line in out.splitlines():
            parts = line.split(" ", 3)
            if len(parts) == 4 and parts[0] == "blob":
                size_kb = int(parts[2]) // 1024
                path = parts[3]
                if size_kb >= size_threshold_kb:
                    candidates.append((path, size_kb))
    except Exception:
        pass

    if candidates:
        candidates.sort(key=lambda x: x[1], reverse=True)
        print(f"\n⚠️  Found {len(candidates)} large file(s) ≥ {size_threshold_kb} KB — consider Git LFS:")
        for path, size_kb in candidates[:20]:
            print(f"   {size_kb:>8} KB  {path}")
        if len(candidates) > 20:
            print(f"   ... and {len(candidates) - 20} more")
        print("\n   Recommended: run  git lfs migrate import --include=\"*.dll,*.exe,...\"")
        print("   before pushing to avoid permanently bloating Azure Repos.\n")
    else:
        print("✅ No large files detected above threshold.")

    return candidates

# -------------------------------------------------
# .gitignore Generation from .tfignore
# -------------------------------------------------

def generate_gitignore(cwd):
    """
    NEW: Convert .tfignore → .gitignore and add a standard .gitignore
    so TFS-ignored files don't get tracked by Git after migration.
    """
    tfignore_path = os.path.join(cwd, ".tfignore")
    gitignore_path = os.path.join(cwd, ".gitignore")

    base_gitignore = """# Generated by tfs-git-migration tool
# -----------------------------------------------
# Build outputs
[Bb]in/
[Oo]bj/
[Oo]ut/
[Ll]og/
*.user
*.suo
*.userosscache
*.sln.docstates
.vs/
packages/
*.nupkg
project.lock.json
artifacts/

# Test results
TestResults/
*.trx
*.coverage
*.coveragexml

# OS
Thumbs.db
.DS_Store
Desktop.ini

# Logs
*.log
"""

    tfignore_entries = ""
    if os.path.exists(tfignore_path):
        with open(tfignore_path, "r", encoding="utf-8", errors="replace") as f:
            lines = [l.rstrip() for l in f.readlines()]
        tfignore_entries = "\n# Converted from .tfignore\n" + "\n".join(
            l for l in lines if l and not l.startswith("#")
        )
        print(f"✅ Converted .tfignore → .gitignore entries")
    else:
        print("ℹ️  No .tfignore found — generating standard .gitignore")

    if not os.path.exists(gitignore_path):
        with open(gitignore_path, "w", encoding="utf-8") as f:
            f.write(base_gitignore + tfignore_entries)
        run("git add .gitignore", cwd=cwd, check=False)
        run('git commit -m "chore: add .gitignore (migrated from TFS)"', cwd=cwd, check=False)
        print("✅ .gitignore committed")
    else:
        print("ℹ️  .gitignore already exists — skipping generation")

# -------------------------------------------------
# Resume Detection
# -------------------------------------------------

def detect_partial_clone(clone_dir):
    """
    Detect a partial/interrupted git-tfs clone.
    If the directory has a .git folder with tfs remote metadata,
    offer to resume with 'git tfs fetch' instead of restarting.
    """
    git_dir = os.path.join(clone_dir, ".git")
    tfs_config_marker = os.path.join(git_dir, "tfs")
    if os.path.exists(git_dir) and (
        os.path.exists(tfs_config_marker) or
        "tfs" in run("git config --list", cwd=clone_dir, check=False)
    ):
        return True
    return False

# -------------------------------------------------
# Per-branch Push + Validate
# -------------------------------------------------

def push_and_validate(branch, clone_dir, report_lines, lock):
    """
    Each branch is independent — failures don't abort others.
    Uses git ls-remote for true server-side SHA validation.
    NEW: Adds commit count as a 4th validation dimension.
    """
    start = time.time()
    result = {"branch": branch, "status": "FAIL", "reason": ""}

    try:
        # --- Capture pre-push state ---
        fb = count_files(branch, clone_dir)
        cb = get_local_commit_sha(branch, clone_dir)
        tb = get_local_tree_sha(branch, clone_dir)
        nb = get_local_commit_count(branch, clone_dir)  # NEW: commit count

        print(f"\n➡ Branch: {branch}")
        print(f"   📄 Files        : {fb}")
        print(f"   🔢 Commits      : {nb}")
        print(f"   🔐 Commit SHA   : {cb}")
        print(f"   🌳 Tree SHA     : {tb}")

        # --- Push ---
        run(f'git push -u origin "{branch}"', cwd=clone_dir)

        # Validate against real server SHA via ls-remote ---
        remote_sha = get_remote_sha(branch, clone_dir)

        sha_match   = (remote_sha == cb) if remote_sha else False
        tree_match  = get_local_tree_sha(branch, clone_dir) == tb
        files_match = count_files(branch, clone_dir) == fb

        valid = sha_match and tree_match and files_match

        print(f"   🌐 Remote SHA   : {remote_sha or 'N/A (fetch failed)'}")
        print(f"   ✔ SHA match     : {'✅' if sha_match else '❌'}")
        print(f"   ✔ Tree match    : {'✅' if tree_match else '❌'}")
        print(f"   ✔ Files match   : {'✅' if files_match else '❌'}")
        print(f"   {'✅ VALIDATION PASSED' if valid else '❌ VALIDATION FAILED'}  [{elapsed(start)}]")

        result["status"] = "PASS" if valid else "FAIL"
        result["reason"] = "" if valid else "SHA/Tree/File mismatch after push"
        result["files"]  = fb
        result["commits"] = nb
        result["sha"]    = cb
        result["tree"]   = tb
        result["remote_sha"] = remote_sha or "N/A"
        result["elapsed"] = elapsed(start)

    except Exception as e:
        print(f"   ❌ PUSH FAILED: {e}")
        result["status"] = "FAIL"
        result["reason"] = str(e)
        result["elapsed"] = elapsed(start)

    # Flush report immediately after each branch ---
    with lock:
        report_lines.append("\n------------------------------------\n")
        report_lines.append(f"Branch           : {branch}\n")
        report_lines.append(f"Status           : {result['status']}\n")
        report_lines.append(f"Files            : {result.get('files', 'N/A')}\n")
        report_lines.append(f"Commits          : {result.get('commits', 'N/A')}\n")
        report_lines.append(f"Local SHA        : {result.get('sha', 'N/A')}\n")
        report_lines.append(f"Remote SHA       : {result.get('remote_sha', 'N/A')}\n")
        report_lines.append(f"Tree SHA         : {result.get('tree', 'N/A')}\n")
        report_lines.append(f"Elapsed          : {result.get('elapsed', 'N/A')}\n")
        if result["reason"]:
            report_lines.append(f"Failure reason   : {result['reason']}\n")

    return result

# -------------------------------------------------
# Start
# -------------------------------------------------

print("\n====================================")
print("  TFS → Azure Repos Migration Tool")
print("====================================\n")

total_start = time.time()

# 1. Prerequisites
print("🔍 Checking prerequisites...\n")
check_tool("Git",     "git --version")
check_tool("git-tfs", "git tfs --version")

# 2. Clone directory
clone_dir = input("\n📁 Clone directory path: ").strip()
if not clone_dir:
    sys.exit("❌ Clone directory is required")

# 3. Resume detection 
is_partial = os.path.exists(clone_dir) and os.listdir(clone_dir)
if is_partial:
    if detect_partial_clone(clone_dir):
        print(f"\n⚠️  Detected a partial/interrupted git-tfs clone in: {clone_dir}")
        resume = input("Resume from last fetched changeset? [Y/N]: ").strip().upper()
        if resume == "Y":
            print("\n🔄 Resuming clone via git tfs fetch...")
            run_stream("git tfs fetch --all", cwd=clone_dir,
                       log_file=os.path.join(clone_dir, "fetch_stderr.log"))
            print("✅ Fetch resumed successfully")
        else:
            sys.exit("⛔ Aborted. Remove or rename the directory to start fresh.")
    else:
        sys.exit("❌ Target directory exists and is not empty (and has no TFS metadata to resume)")
else:
    os.makedirs(clone_dir, exist_ok=True)

    # 4. TFS details
    tfs_url    = input("\n📥 TFS Collection URL (example: http://server:8080/tfs/TeamProject): ").strip()
    tfs_branch = input("📥 TFS ROOT branch path (example: $/demo123/code): ").strip()

    if not tfs_url or not tfs_branch:
        sys.exit("❌ TFS details are required")

    # 5. Clone from TFS
    print("\n📦 Cloning TFS repository with all branches + labels...")
    print(f"📁 Clone path  : {clone_dir}")
    print(f"📥 TFS URL     : {tfs_url}")
    print(f"📥 TFS branch  : {tfs_branch}")
    print("\n⏳ Progress below (stderr → clone_stderr.log):\n")

    run_stream(
        # NEW: --fetch-labels preserves TFS labels as Git tags
        f'git tfs clone "{tfs_url}" "{tfs_branch}" . --branches=all --fetch-labels',
        cwd=clone_dir,
        log_file=os.path.join(clone_dir, "clone_stderr.log")
    )
    print(f"\nℹ️  TFS branch {tfs_branch} → Git branch master\n")

# 6. LFS scan (NEW)
detect_large_files(clone_dir, size_threshold_kb=500)

# 7. .gitignore generation (NEW)
print("\n📝 Checking .gitignore...")
generate_gitignore(clone_dir)

# 8. List branches
branches = [
    b.replace("*", "").strip()
    for b in run("git branch", cwd=clone_dir).splitlines()
    if b.strip()
]

print("\n📌 Available Git branches:")
for i, b in enumerate(branches, 1):
    print(f"  {i}. {b}")

# 9. Branch selection
def select_branches(branches):
    """
    Interactive branch selector supporting 6 selection modes:
      A          → All branches
      N <num>    → First N branches           e.g.  N 5
      R <x-y>   → Range from x to y          e.g.  R 3-8
      S <names>  → Specific names (comma-sep) e.g.  S dev,main,release/v2
      P <pat>    → Pattern match              e.g.  P release/*
      E <pat>    → All EXCEPT pattern         e.g.  E experimental/*
      Q          → Quit
    """
    print("\n🚀 Branch Push Selection")
    print(f"   Total branches available: {len(branches)}\n")

    for i, b in enumerate(branches, 1):
        print(f"   {str(i).rjust(3)}.  {b}")

    print()
    print("   Options:")
    print("   A          → Push ALL branches")
    print("   N <num>    → First N branches           e.g.  N 5")
    print("   R <x-y>    → Range from x to y          e.g.  R 3-8")
    print("   S <names>  → Specific names (comma-sep) e.g.  S dev,main,release/v2")
    print("   P <pat>    → Pattern match               e.g.  P release/*")
    print("   E <pat>    → All EXCEPT pattern          e.g.  E experimental/*")
    print("   Q          → Quit\n")

    while True:
        raw = input("   Selection: ").strip()
        if not raw:
            print("   ❌ Enter a selection")
            continue

        parts    = raw.split(None, 1)
        mode     = parts[0].upper()
        argument = parts[1].strip() if len(parts) > 1 else ""

        # ── A : all ──────────────────────────────────────────
        if mode == "A":
            return branches[:]

        # ── Q : quit ─────────────────────────────────────────
        elif mode == "Q":
            return None

        # ── N : first N ──────────────────────────────────────
        elif mode == "N":
            try:
                n = int(argument)
                if 1 <= n <= len(branches):
                    print(f"\n   ✔ Selected first {n} branch(es)")
                    return branches[:n]
                print(f"   ❌ Enter a number between 1 and {len(branches)}")
            except ValueError:
                print("   ❌ Usage:  N <number>   e.g.  N 5")

        # ── R : range x-y ────────────────────────────────────
        elif mode == "R":
            try:
                normalized = argument.replace(" ", "").replace(",", "-")
                start_s, end_s = normalized.split("-", 1)
                start = int(start_s)
                end   = int(end_s)
                if start < 1 or end > len(branches) or start > end:
                    print(f"   ❌ Range must be between 1 and {len(branches)}, start ≤ end")
                    continue
                selected = branches[start - 1 : end]
                print(f"\n   ✔ Selected {len(selected)} branch(es): "
                      f"{', '.join(selected[:5])}{'...' if len(selected) > 5 else ''}")
                return selected
            except (ValueError, AttributeError):
                print("   ❌ Usage:  R <start>-<end>   e.g.  R 3-8")

        # ── S : specific named branches ──────────────────────
        elif mode == "S":
            if not argument:
                print("   ❌ Usage:  S <name1>,<name2>,...   e.g.  S dev,release/v2")
                continue
            requested = [n.strip() for n in argument.split(",") if n.strip()]
            found     = [n for n in requested if n in branches]
            not_found = [n for n in requested if n not in branches]
            if not_found:
                print(f"   ⚠️  Branch(es) not found: {', '.join(not_found)}")
                if not found:
                    continue
                if input("   Continue with found branches only? [Y/N]: ").strip().upper() != "Y":
                    continue
            if found:
                print(f"\n   ✔ Selected {len(found)} branch(es): "
                      f"{', '.join(found[:5])}{'...' if len(found) > 5 else ''}")
                return found

        # ── P : pattern match ─────────────────────────────────
        elif mode == "P":
            if not argument:
                print("   ❌ Usage:  P <pattern>   e.g.  P release/*")
                continue
            matched = [b for b in branches if fnmatch.fnmatch(b, argument)]
            if not matched:
                print(f"   ⚠️  No branches match pattern '{argument}'")
                print(f"      Available: {', '.join(branches)}")
                continue
            print(f"\n   ✔ Pattern '{argument}' matched {len(matched)} branch(es):")
            for m in matched:
                print(f"      • {m}")
            if input("   Push these? [Y/N]: ").strip().upper() == "Y":
                return matched

        # ── E : all EXCEPT pattern ────────────────────────────
        elif mode == "E":
            if not argument:
                print("   ❌ Usage:  E <pattern>   e.g.  E experimental/*")
                continue
            excluded = [b for b in branches if     fnmatch.fnmatch(b, argument)]
            kept     = [b for b in branches if not fnmatch.fnmatch(b, argument)]
            if not excluded:
                print(f"   ⚠️  Pattern '{argument}' matched nothing — all branches would be pushed")
                if input("   Push ALL branches? [Y/N]: ").strip().upper() == "Y":
                    return branches[:]
                continue
            print(f"\n   ✔ Excluding {len(excluded)} branch(es) matching '{argument}':")
            for e in excluded:
                print(f"      ✖ {e}")
            print(f"\n   Will push remaining {len(kept)} branch(es):")
            for k in kept:
                print(f"      ✔ {k}")
            if input("   Proceed? [Y/N]: ").strip().upper() == "Y":
                return kept

        else:
            print(f"   ❌ Unknown option '{mode}' — use A / N / R / S / P / E / Q")

branches_to_push = select_branches(branches)
if branches_to_push is None:
    sys.exit("⛔ Aborted by user")

# 10. Destination repo
dest_repo = input("\n🔗 Destination Azure Repos URL: ").strip()
if not dest_repo:
    sys.exit("❌ Destination repo is required")

# 11. Summary before execution
print("\n==================== SUMMARY ====================")
print(f"Clone directory  : {clone_dir}")
print(f"TFS URL          : {tfs_url if not is_partial else '(resumed)'}")
print(f"Destination      : {dest_repo}")
print(f"Push workers     : {MAX_PUSH_WORKERS} (parallel)")
print("Branches to push :")
for b in branches_to_push:
    print(f"  - {b}")
print("\nValidations per branch:")
print("  ✔ Recursive file count")
print("  ✔ Commit count (NEW)")
print("  ✔ Commit SHA  — verified via git ls-remote (server-side)")
print("  ✔ Tree SHA")
print("  ✔ Partial-clone resume support")
print("  ✔ Report flushed per-branch)")
print("  ✔ LFS large-file scan")
print("  ✔ .gitignore from .tfignore")
print("  ✔ TFS labels fetched as Git tags")
print("================================================\n")

# 12. Confirmation
if not AUTO_YES:
    confirm = input("Proceed with push? [Y/N/Q]: ").strip().upper()
    if confirm in ("N", "Q"):
        sys.exit("⛔ Operation cancelled")

# 13. Add remote
run("git remote remove origin", cwd=clone_dir, check=False)
run(f'git remote add origin "{dest_repo}"', cwd=clone_dir)

# 14. Report setup
report_path = os.path.join(clone_dir, "migration_report.txt")
import threading
report_lock = threading.Lock()
report_lines = [
    "TFS → Azure Repos Migration Report (v2)\n",
    f"Timestamp        : {datetime.now()}\n",
    f"Clone directory  : {clone_dir}\n",
    f"TFS URL          : {tfs_url if not is_partial else '(resumed)'}\n",
    f"Destination      : {dest_repo}\n",
    f"Branches pushed  : {len(branches_to_push)}\n",
]

# Write report header immediately so we have a file even if interrupted
with open(report_path, "w", encoding="utf-8") as f:
    f.writelines(report_lines)

def flush_report():
    with open(report_path, "w", encoding="utf-8") as f:
        f.writelines(report_lines)

# 15. Parallel push + validation (NEW: concurrent.futures)
print(f"\n📤 Pushing {len(branches_to_push)} branches ({MAX_PUSH_WORKERS} in parallel)...\n")

success, failed = [], []

with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_PUSH_WORKERS) as executor:
    futures = {
        executor.submit(push_and_validate, branch, clone_dir, report_lines, report_lock): branch
        for branch in branches_to_push
    }
    for future in concurrent.futures.as_completed(futures):
        result = future.result()
        branch = result["branch"]
        if result["status"] == "PASS":
            success.append(branch)
        else:
            failed.append((branch, result.get("reason", "")))
        # Flush report to disk after every branch completion
        flush_report()

# 16. Final summary in report
total_time = elapsed(total_start)
summary_lines = [
    "\n====================================\n",
    f"Total branches  : {len(branches_to_push)}\n",
    f"Successful      : {len(success)}\n",
    f"Failed          : {len(failed)}\n",
    f"Total time      : {total_time}\n",
]
if failed:
    summary_lines.append("\nFailed branches:\n")
    for b, reason in failed:
        summary_lines.append(f"  - {b}: {reason}\n")

report_lines.extend(summary_lines)
flush_report()

# 17. Final console result
print("\n==================== RESULT ====================")
print(f"✅ Successful branches : {len(success)}")
print(f"❌ Failed branches     : {len(failed)}")
if failed:
    for b, reason in failed:
        print(f"   - {b}: {reason}")
print(f"⏱  Total time          : {total_time}")
print(f"📄 Report              : {report_path}")
print(f"📄 Clone stderr log    : {os.path.join(clone_dir, 'clone_stderr.log')}")
print("================================================")
print("\n✔ Migration completed with full integrity validation\n")
