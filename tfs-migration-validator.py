"""
╔══════════════════════════════════════════════════════════════════════════╗
║   TFS Migration Readiness Validator                                      ║
║   Connects to a live TFS server via REST API and audits:                 ║
║                                                                          ║
║   1. Connection & Authentication                                         ║
║   2. Projects & Team Collections                                         ║
║   3. Repository Structure (branches, paths, depths)                     ║
║   4. Changeset History (count, age, authors, velocity)                   ║
║   5. Branch Analysis (case collisions, special chars, naming)            ║
║   6. File & Size Analysis (binary files, large files, LFS candidates)   ║
║   7. Work Item Links (TFS-linked changesets)                             ║
║   8. Permissions & Security Groups                                       ║
║   9. Migration Risk Score & Recommendations                              ║
║                                                                          ║
║   Output: colour terminal + HTML report                                  ║
║                                                                          ║
║   Usage:                                                                 ║
║     python tfs_migration_validator.py                                    ║
║     python tfs_migration_validator.py --url http://srv:8080/tfs/MyProj  ║
║     python tfs_migration_validator.py --url ... --token YOUR_PAT         ║
║     python tfs_migration_validator.py --url ... --user u --password p    ║
╚══════════════════════════════════════════════════════════════════════════╝

Prerequisites:
    pip install requests                  (only external dependency)

Authentication options (in order of preference):
    1. Personal Access Token (PAT)  →  --token YOUR_PAT
    2. Basic auth                   →  --user DOMAIN\\user --password pass
    3. Windows NTLM (auto)          →  pip install requests_ntlm
                                       (used automatically if no creds given)
    4. No auth (anonymous TFS)      →  works if your server allows it
"""

import sys
import os
import re
import json
import argparse
import getpass
import time
import base64
from datetime import datetime, timezone
from collections import defaultdict
from urllib.parse import urlparse, urljoin

# ─── graceful optional imports ────────────────────────────────────────────────
try:
    import requests
    from requests.auth import HTTPBasicAuth
except ImportError:
    print("\n  ✖  'requests' is not installed.")
    print("     Run:  pip install requests\n")
    sys.exit(1)

try:
    from requests_ntlm import HttpNtlmAuth
    NTLM_AVAILABLE = True
except ImportError:
    NTLM_AVAILABLE = False

# ─── terminal colours ─────────────────────────────────────────────────────────
RESET = "\033[0m"; BOLD = "\033[1m"; DIM = "\033[2m"
C_BLUE = "\033[94m"; C_CYAN = "\033[96m"; C_GREEN = "\033[92m"
C_YELLOW = "\033[93m"; C_RED = "\033[91m"; C_GRAY = "\033[90m"
C_WHITE = "\033[97m"; BG_BLUE = "\033[44m"; BG_DARK = "\033[40m"

def b(s):    return f"{BOLD}{s}{RESET}"
def g(s):    return f"{C_GREEN}{s}{RESET}"
def y(s):    return f"{C_YELLOW}{s}{RESET}"
def r(s):    return f"{C_RED}{s}{RESET}"
def c(s):    return f"{C_CYAN}{s}{RESET}"
def dim(s):  return f"{DIM}{C_GRAY}{s}{RESET}"

def ok(msg):      print(f"  {g('✔')}  {msg}")
def warn(msg):    print(f"  {y('⚠')}  {msg}")
def fail(msg):    print(f"  {r('✖')}  {msg}")
def info(msg):    print(f"  {c('ℹ')}  {msg}")
def detail(msg):  print(f"       {dim(msg)}")
def blank():      print()
def section(n, title):
    blank()
    print(f"  {BG_BLUE}{BOLD}  CHECK {n}  {RESET}  {BOLD}{C_WHITE}{title}{RESET}")
    print(f"  {C_BLUE}{'─' * 64}{RESET}")

def progress(msg):
    print(f"  {C_CYAN}◌{RESET}  {msg}", end="\r", flush=True)
def progress_done():
    print(" " * 70, end="\r")

# ─── global findings collector ────────────────────────────────────────────────
findings = []          # (severity, category, message, detail)
report_data = {}       # structured data for HTML report

def add_finding(severity, category, message, detail_str=""):
    findings.append({
        "severity": severity,
        "category": category,
        "message":  message,
        "detail":   detail_str,
    })

# ═══════════════════════════════════════════════════════════════════════════════
# TFS REST API CLIENT
# ═══════════════════════════════════════════════════════════════════════════════

class TFSClient:
    """
    Thin wrapper around TFS / Azure DevOps Server REST API.
    Supports TFS 2015+ (API version 1.0) through TFS 2019 / Azure DevOps Server.
    """

    # API version strings for different endpoint families
    API_VERSIONS = {
        "default":    "1.0",
        "git":        "1.0",
        "tfvc":       "1.0",
        "wit":        "1.0",
        "build":      "2.0",
        "security":   "1.0",
        "graph":      "4.1-preview",
    }

    def __init__(self, collection_url, auth=None, timeout=30):
        # Normalise URL:  http://server:8080/tfs/Collection
        self.base_url    = collection_url.rstrip("/")
        self.auth        = auth
        self.timeout     = timeout
        self.session     = requests.Session()
        if auth:
            self.session.auth = auth
        self.session.headers.update({
            "Accept":       "application/json",
            "Content-Type": "application/json",
        })
        self._api_ver_cache = {}

    # ── low-level helpers ──────────────────────────────────────────────────────

    def _url(self, path, api_family="default"):
        ver = self.API_VERSIONS.get(api_family, "1.0")
        sep = "&" if "?" in path else "?"
        return f"{self.base_url}/{path.lstrip('/')}{sep}api-version={ver}"

    def get(self, path, api_family="default", params=None, silent=False):
        url = self._url(path, api_family)
        try:
            resp = self.session.get(url, params=params, timeout=self.timeout)
            resp.raise_for_status()
            return resp.json()
        except requests.exceptions.HTTPError as e:
            if not silent:
                code = e.response.status_code if e.response else "?"
                detail(f"HTTP {code} — {url}")
            return None
        except requests.exceptions.ConnectionError as e:
            if not silent:
                detail(f"Connection error: {e}")
            return None
        except requests.exceptions.Timeout:
            if not silent:
                detail(f"Timeout: {url}")
            return None
        except Exception as e:
            if not silent:
                detail(f"Error: {e}")
            return None

    def get_paged(self, path, api_family="default", page_size=200, max_items=5000):
        """Auto-paginate TFS endpoints that support $top / $skip."""
        results = []
        skip = 0
        while True:
            data = self.get(
                path, api_family,
                params={"$top": page_size, "$skip": skip}
            )
            if not data:
                break
            items = data.get("value", [])
            results.extend(items)
            if len(items) < page_size or len(results) >= max_items:
                break
            skip += page_size
        return results

# ═══════════════════════════════════════════════════════════════════════════════
# CHECK FUNCTIONS
# ═══════════════════════════════════════════════════════════════════════════════

# ── 1. Connection & Auth ───────────────────────────────────────────────────────

def check_connection(client):
    section(1, "Connection & Authentication")
    progress("Connecting to TFS server...")

    data = client.get("_apis/projects")
    progress_done()

    if data is None:
        fail("Cannot connect to TFS server")
        detail("Check: URL is correct, server is reachable, credentials are valid")
        add_finding("FAIL", "Connection", "Cannot connect to TFS server",
                    client.base_url)
        return False

    ok(f"Connected to: {b(client.base_url)}")
    report_data["server_url"] = client.base_url

    # Server version
    conn = client.get("_apis/connectionData", silent=True)
    if conn:
        auth_user = conn.get("authenticatedUser", {})
        display    = auth_user.get("providerDisplayName", "")
        unique     = auth_user.get("subjectDescriptor", "")
        if display:
            ok(f"Authenticated as: {b(display)}")
            report_data["auth_user"] = display
        srv_info = conn.get("deploymentType", "")
        if srv_info:
            detail(f"Deployment type: {srv_info}")
        location_svc = conn.get("locationServiceData", {})
        add_finding("PASS", "Connection", f"Authenticated as {display}", client.base_url)
    else:
        ok("Connected (authentication details not available)")
        add_finding("PASS", "Connection", "Connected successfully", client.base_url)

    return True


# ── 2. Projects & Collections ─────────────────────────────────────────────────

def check_projects(client):
    section(2, "Projects & Team Collections")
    progress("Fetching projects...")

    data = client.get("_apis/projects")
    progress_done()

    if not data:
        warn("Could not retrieve project list")
        add_finding("WARN", "Projects", "Could not retrieve project list", "")
        return []

    projects = data.get("value", [])
    info(f"Found {b(str(len(projects)))} project(s) in this collection")

    project_list = []
    for p in projects:
        name        = p.get("name", "?")
        state       = p.get("state", "?")
        visibility  = p.get("visibility", "?")
        desc        = p.get("description", "")[:60]
        last_update = p.get("lastUpdateTime", "")[:10]
        status_tag  = g("active") if state.lower() == "wellformed" else y(state)
        print(f"    {b(name):<30} {status_tag}  {dim(last_update)}")
        if desc: detail(desc)
        project_list.append({"name": name, "state": state, "visibility": visibility})
        add_finding("INFO", "Projects", f"Project: {name}", f"state={state}")

    report_data["projects"] = project_list
    return projects


# ── 3. TFVC Repository Structure ──────────────────────────────────────────────

def check_tfvc_structure(client, project_name, root_path):
    section(3, "TFVC Repository Structure")
    report_data["tfvc"] = {}

    # ── 3a. Root path existence ──
    progress(f"Checking root path: {root_path}")
    items_data = client.get(
        f"_apis/tfvc/items",
        api_family="tfvc",
        params={"scopePath": root_path, "recursionLevel": "OneLevel", "$top": 200}
    )
    progress_done()

    if not items_data:
        fail(f"Root path not found or not accessible: {root_path}")
        detail("Verify the path exists and your account has read access.")
        add_finding("FAIL", "Structure", f"Root path not accessible: {root_path}", "")
        return

    items      = items_data.get("value", [])
    folders    = [i for i in items if i.get("isFolder")]
    files      = [i for i in items if not i.get("isFolder")]
    ok(f"Root path: {c(root_path)}")
    info(f"  Top-level folders : {b(str(len(folders)))}")
    info(f"  Top-level files   : {b(str(len(files)))}")

    for f in folders[:15]:
        detail(f.get("path", ""))
    if len(folders) > 15:
        detail(f"... and {len(folders)-15} more folders")

    report_data["tfvc"]["root_path"]    = root_path
    report_data["tfvc"]["top_folders"]  = len(folders)
    report_data["tfvc"]["top_files"]    = len(files)

    # ── 3b. Branch enumeration ──
    blank()
    progress("Enumerating branches...")
    branches_data = client.get(
        "_apis/tfvc/branches",
        api_family="tfvc",
        params={"scopePath": root_path, "includeChildren": "true",
                "includeParent": "true", "includeDeleted": "false"}
    )
    progress_done()

    branches = []
    if branches_data:
        raw = branches_data if isinstance(branches_data, list) else \
              branches_data.get("value", [])
        def flatten(b, depth=0):
            branches.append({"path": b.get("path",""), "depth": depth,
                             "createdDate": b.get("createdDate","")[:10],
                             "description": b.get("description","")})
            for child in b.get("children", []):
                flatten(child, depth+1)
        for br in raw:
            flatten(br)

    info(f"Branches found via API: {b(str(len(branches)))}")
    for br in branches[:20]:
        indent = "  " * br["depth"]
        print(f"    {indent}{c(br['path'])}  {dim(br['createdDate'])}")
    if len(branches) > 20:
        detail(f"... and {len(branches)-20} more")

    report_data["tfvc"]["branches"]      = branches
    report_data["tfvc"]["branch_count"]  = len(branches)

    if branches:
        add_finding("INFO", "Structure",
                    f"{len(branches)} TFVC branch(es) found under {root_path}", "")
    else:
        warn("No branches returned from API — verify scopePath or permissions")
        add_finding("WARN", "Structure",
                    "No branches returned", "Check scopePath and permissions")

    # ── 3c. Recursive item count & depth ──
    blank()
    progress("Counting all items recursively (may take a moment)...")
    all_items_data = client.get(
        "_apis/tfvc/items",
        api_family="tfvc",
        params={"scopePath": root_path, "recursionLevel": "Full",
                "$top": 10000, "includeLinks": "false"}
    )
    progress_done()

    if all_items_data:
        all_items   = all_items_data.get("value", [])
        all_folders = [i for i in all_items if i.get("isFolder")]
        all_files   = [i for i in all_items if not i.get("isFolder")]
        info(f"Total items (up to 10,000 returned):")
        info(f"  Folders : {b(str(len(all_folders)))}")
        info(f"  Files   : {b(str(len(all_files)))}")

        # Path depth distribution
        depths = [i.get("path","").count("/") for i in all_items]
        max_depth = max(depths) if depths else 0
        avg_depth = sum(depths)/len(depths) if depths else 0
        info(f"  Max path depth : {b(str(max_depth))}")
        info(f"  Avg path depth : {avg_depth:.1f}")

        if max_depth > 15:
            warn("Very deep path nesting — may cause issues on Windows (MAX_PATH=260)")
            add_finding("WARN", "Structure",
                        f"Max path depth {max_depth} — risk of Windows MAX_PATH issues",
                        "Consider flattening deep directory structures")

        # File extension breakdown
        ext_counts = defaultdict(int)
        for item in all_files:
            path = item.get("path","")
            ext  = os.path.splitext(path)[1].lower() if "." in os.path.basename(path) else "(no ext)"
            ext_counts[ext] += 1

        top_exts = sorted(ext_counts.items(), key=lambda x: -x[1])[:15]
        blank()
        info("Top file extensions:")
        for ext, cnt in top_exts:
            bar = "█" * min(cnt // max(1, all_files[0] if all_files else 1), 20)
            print(f"    {ext:<18} {b(str(cnt)):>6}  {dim(bar)}")

        report_data["tfvc"]["total_folders"] = len(all_folders)
        report_data["tfvc"]["total_files"]   = len(all_files)
        report_data["tfvc"]["max_depth"]     = max_depth
        report_data["tfvc"]["ext_breakdown"] = dict(top_exts)

        add_finding("INFO", "Structure",
                    f"{len(all_files)} files in {len(all_folders)} folders",
                    f"max depth={max_depth}")


# ── 4. Changeset History ──────────────────────────────────────────────────────

def check_changeset_history(client, root_path):
    section(4, "Changeset History")
    report_data["history"] = {}

    # ── 4a. Total count ──
    progress("Fetching changeset count...")
    cs_data = client.get(
        "_apis/tfvc/changesets",
        api_family="tfvc",
        params={"searchCriteria.itemPath": root_path,
                "$top": 1, "$orderby": "id desc"}
    )
    progress_done()

    if not cs_data:
        warn("Could not retrieve changeset history")
        add_finding("WARN", "History", "Changeset history not accessible", "")
        return

    # Get latest changeset ID — that's effectively the total count scoped to path
    latest_cs = cs_data.get("value", [])
    latest_id = latest_cs[0].get("changesetId", 0) if latest_cs else 0
    info(f"Latest changeset ID : {b(str(latest_id))}")
    report_data["history"]["latest_changeset_id"] = latest_id

    # ── 4b. Sample last 500 changesets for analysis ──
    progress("Sampling recent changesets (up to 500)...")
    sample_data = client.get(
        "_apis/tfvc/changesets",
        api_family="tfvc",
        params={"searchCriteria.itemPath": root_path,
                "$top": 500, "$orderby": "id desc",
                "$select": "changesetId,author,createdDate,comment"}
    )
    progress_done()

    changesets = (sample_data.get("value", []) if sample_data else [])
    if not changesets:
        warn("No changesets returned — path may be empty or access denied")
        add_finding("WARN", "History", "No changesets accessible", root_path)
        return

    info(f"Analysing {b(str(len(changesets)))} changeset(s) sampled...")

    # Dates
    dates = []
    for cs in changesets:
        raw = cs.get("createdDate","")
        try:
            dt = datetime.fromisoformat(raw.replace("Z","+00:00"))
            dates.append(dt)
        except Exception:
            pass

    if dates:
        newest = max(dates)
        oldest = min(dates)
        span   = (newest - oldest).days
        ok(f"Date range: {oldest.strftime('%Y-%m-%d')} → {newest.strftime('%Y-%m-%d')}  ({span} days)")

        # Days since last activity
        now     = datetime.now(timezone.utc)
        dormant = (now - newest).days
        if dormant > 180:
            warn(f"Last changeset was {dormant} days ago — repo may be dormant")
            add_finding("WARN", "History",
                        f"Repo dormant — last activity {dormant} days ago", "")
        else:
            ok(f"Last activity: {dormant} day(s) ago")

        report_data["history"]["oldest_date"]  = oldest.strftime("%Y-%m-%d")
        report_data["history"]["newest_date"]  = newest.strftime("%Y-%m-%d")
        report_data["history"]["dormant_days"] = dormant
        report_data["history"]["date_span_days"] = span

    # Velocity (changesets per month from sample)
    if dates and len(dates) > 1:
        span_months = max(1, (max(dates)-min(dates)).days / 30)
        velocity    = len(changesets) / span_months
        info(f"Velocity (sample): ~{velocity:.0f} changeset(s)/month")
        report_data["history"]["velocity_per_month"] = round(velocity, 1)

    # ── 4c. Top committers ──
    authors = defaultdict(int)
    for cs in changesets:
        author = cs.get("author", {})
        name   = author.get("displayName") or author.get("name") or "unknown"
        authors[name] += 1

    top_authors = sorted(authors.items(), key=lambda x: -x[1])[:10]
    blank()
    info(f"Top committers (from sample of {len(changesets)}):")
    for name, cnt in top_authors[:8]:
        pct = 100 * cnt / len(changesets)
        bar = "█" * int(pct / 5)
        print(f"    {name:<30} {b(str(cnt)):>5}  {dim(f'{pct:.0f}%')}  {dim(bar)}")

    report_data["history"]["top_authors"]    = [{"name":n,"count":c} for n,c in top_authors]
    report_data["history"]["total_authors"]  = len(authors)
    report_data["history"]["sample_size"]    = len(changesets)

    # ── 4d. Migration time estimate ──
    blank()
    if latest_id > 0:
        # git-tfs processes roughly 50-200 changesets/min depending on size
        est_min = latest_id / 200
        est_max = latest_id / 50
        info(f"Estimated migration time (git-tfs clone):")
        detail(f"Best case  (~200 cs/min): {est_min:.0f} min  ({est_min/60:.1f} hrs)")
        detail(f"Worst case (~50  cs/min): {est_max:.0f} min  ({est_max/60:.1f} hrs)")
        report_data["history"]["est_min_hrs"] = round(est_min/60, 1)
        report_data["history"]["est_max_hrs"] = round(est_max/60, 1)
        add_finding("INFO", "History",
                    f"Latest changeset ID: {latest_id} — est. clone time {est_min/60:.1f}–{est_max/60:.1f} hrs",
                    "Based on typical git-tfs throughput")


# ── 5. Branch Analysis ────────────────────────────────────────────────────────

def check_branch_analysis(client, root_path):
    section(5, "Branch Name Analysis — Collisions & Special Characters")

    branches = report_data.get("tfvc", {}).get("branches", [])
    if not branches:
        # Try a simpler branch list
        data = client.get("_apis/tfvc/branches", api_family="tfvc",
                          params={"scopePath": root_path})
        if data:
            raw = data if isinstance(data, list) else data.get("value", [])
            branches = [{"path": b.get("path","")} for b in raw]

    if not branches:
        warn("No branches available for analysis — skipping")
        return

    paths = [b["path"] for b in branches]

    # Extract short names (last segment after root)
    def short_name(path):
        root = root_path.rstrip("/")
        rel  = path[len(root):].lstrip("/")
        return rel if rel else path

    short_names = [short_name(p) for p in paths]

    # ── Case collision check ──
    lower_map = defaultdict(list)
    for sn in short_names:
        lower_map[sn.lower()].append(sn)
    collisions = {k:v for k,v in lower_map.items() if len(v)>1}

    if collisions:
        warn(f"Case collisions detected: {len(collisions)}")
        for key, names in collisions.items():
            detail(f"'{names[0]}'  ↔  '{names[1] if len(names)>1 else '?'}'  (same lowercase: '{key}')")
            add_finding("WARN", "Branch Names",
                        f"Case collision: {' vs '.join(names)}",
                        "Will map to same branch on Windows FS")
    else:
        ok("No case collisions detected")
        add_finding("PASS", "Branch Names", "No case collisions", "")

    # ── Special character check ──
    BLOCKED  = set('~^:?*\\[]@ {}')
    RISKY    = set('#%&\'"<>|')
    char_issues = []
    for sn in short_names:
        blocked = set(sn) & BLOCKED
        risky   = set(sn) & RISKY
        if blocked or risky:
            char_issues.append((sn, blocked, risky))

    if char_issues:
        warn(f"Branch names with problematic characters: {len(char_issues)}")
        for sn, blocked, risky in char_issues[:10]:
            if blocked:
                detail(f"BLOCKED  {sorted(blocked)}  in: '{sn}'")
                add_finding("FAIL", "Branch Names",
                            f"Blocked chars {sorted(blocked)} in '{sn}'",
                            "Azure Repos will reject this name")
            if risky:
                detail(f"RISKY    {sorted(risky)}   in: '{sn}'")
                add_finding("WARN", "Branch Names",
                            f"Risky chars {sorted(risky)} in '{sn}'",
                            "May cause issues in URLs / Windows shell")
    else:
        ok("No special characters in branch names")
        add_finding("PASS", "Branch Names", "No special characters", "")

    # ── Length check ──
    long_names = [(sn, len(sn)) for sn in short_names if len(sn) > 100]
    if long_names:
        warn(f"{len(long_names)} branch name(s) over 100 characters")
        for sn, l in long_names[:5]:
            detail(f"{l} chars: '{sn}'")
            add_finding("WARN", "Branch Names", f"Long name ({l} chars): '{sn}'", "")
    else:
        ok("All branch names within safe length")

    report_data["branch_analysis"] = {
        "total":       len(paths),
        "collisions":  len(collisions),
        "char_issues": len(char_issues),
        "long_names":  len(long_names),
    }


# ── 6. File & Size Analysis ───────────────────────────────────────────────────

BINARY_EXTS = {
    ".dll",".exe",".pdb",".lib",".a",".so",".obj",".class",
    ".zip",".tar",".gz",".7z",".rar",".cab",".iso",".nupkg",
    ".jar",".war",".ear",".msi",
    ".png",".jpg",".jpeg",".gif",".bmp",".tiff",".ico",".psd",
    ".pdf",".doc",".docx",".xls",".xlsx",".ppt",".pptx",
    ".mp4",".avi",".mov",".mp3",".wav",".flac",
    ".db",".sqlite",".mdf",".bak",
    ".ttf",".otf",".woff",".woff2",
}

def check_file_analysis(client, root_path):
    section(6, "File & Size Analysis — LFS Candidates")

    all_files_data = client.get(
        "_apis/tfvc/items",
        api_family="tfvc",
        params={"scopePath": root_path, "recursionLevel": "Full",
                "$top": 10000, "includeLinks": "false"}
    )

    if not all_files_data:
        warn("Could not retrieve file list for analysis")
        return

    all_items  = all_files_data.get("value", [])
    file_items = [i for i in all_items if not i.get("isFolder")]

    # ── Extension buckets ──
    binary_files = []
    large_paths  = []

    for item in file_items:
        path = item.get("path","")
        size = item.get("size", 0) or 0
        ext  = os.path.splitext(path)[1].lower()

        if ext in BINARY_EXTS:
            binary_files.append({"path": path, "size_kb": size//1024, "ext": ext})

    # Sort binary files by size
    binary_files.sort(key=lambda x: -x["size_kb"])
    total_binary_kb = sum(f["size_kb"] for f in binary_files)
    large_binary    = [f for f in binary_files if f["size_kb"] >= 500]

    info(f"Total files scanned  : {b(str(len(file_items)))}")
    info(f"Binary files found   : {b(str(len(binary_files)))}")
    info(f"Binary files ≥ 500 KB: {b(str(len(large_binary)))}")
    info(f"Total binary size    : {b(fmt_size(total_binary_kb))}")

    if large_binary:
        blank()
        warn(f"Top large binary files (LFS candidates):")
        for f in large_binary[:20]:
            print(f"    {y('●')}  {fmt_size(f['size_kb']):>10}   {f['path']}")
        if len(large_binary) > 20:
            detail(f"... and {len(large_binary)-20} more")
        add_finding("WARN", "File Analysis",
                    f"{len(large_binary)} binary file(s) ≥ 500 KB — should use Git LFS",
                    f"Total binary size: {fmt_size(total_binary_kb)}")

        # Suggested LFS extensions
        lfs_exts = sorted({f["ext"] for f in large_binary if f["ext"]})
        blank()
        info("Recommended git lfs migrate command:")
        glob_str = ",".join(f'"*{e}"' for e in lfs_exts[:10])
        detail(f"git lfs migrate import --include={glob_str} --everything")
    else:
        ok("No large binary files found — LFS migration may not be needed")
        add_finding("PASS", "File Analysis",
                    "No large binary files detected", "")

    # ── Files with problematic paths ──
    blank()
    path_issues = []
    for item in file_items:
        path = item.get("path","")
        # Very long paths
        if len(path) > 200:
            path_issues.append(("LONG PATH", path, f"{len(path)} chars"))
        # Spaces in filename (not directory — directories with spaces are common)
        basename = os.path.basename(path)
        if " " in basename:
            path_issues.append(("SPACE IN FILENAME", path, ""))
        # Non-ASCII
        try:
            path.encode("ascii")
        except UnicodeEncodeError:
            path_issues.append(("NON-ASCII", path, ""))

    if path_issues:
        warn(f"{len(path_issues)} file(s) with potentially problematic paths:")
        for issue_type, path, note in path_issues[:15]:
            detail(f"{issue_type:<22} {path}  {dim(note)}")
        if len(path_issues) > 15:
            detail(f"... and {len(path_issues)-15} more")
        add_finding("WARN", "File Analysis",
                    f"{len(path_issues)} file(s) with path issues (long / spaces / non-ASCII)",
                    "May cause problems on Windows or in Git")
    else:
        ok("No path issues detected")

    report_data["file_analysis"] = {
        "total_files":       len(file_items),
        "binary_files":      len(binary_files),
        "large_binary":      len(large_binary),
        "total_binary_kb":   total_binary_kb,
        "path_issues":       len(path_issues),
        "lfs_candidates":    [f["path"] for f in large_binary[:50]],
    }


# ── 7. Work Item Links ────────────────────────────────────────────────────────

def check_work_items(client, project_name):
    section(7, "Work Item Links & TFS Integration")

    # Get a sample of recent changesets with work item associations
    progress("Checking work item associations...")
    cs_data = client.get(
        "_apis/tfvc/changesets",
        api_family="tfvc",
        params={"searchCriteria.projectId": project_name,
                "$top": 200, "$orderby": "id desc",
                "$expand": "workItems"}
    )
    progress_done()

    if not cs_data:
        warn("Could not retrieve changesets for work item analysis")
        add_finding("WARN", "Work Items", "Cannot access changeset work item links", "")
        return

    changesets   = cs_data.get("value", [])
    linked_count = 0
    total_links  = 0

    for cs in changesets:
        wi = cs.get("workItems") or cs.get("_links", {}).get("workItems")
        if wi:
            linked_count += 1
            if isinstance(wi, list):
                total_links += len(wi)
            elif isinstance(wi, dict) and "href" in wi:
                total_links += 1   # can't know exact count without another call

    pct = 100 * linked_count / len(changesets) if changesets else 0
    info(f"Changesets sampled       : {b(str(len(changesets)))}")
    info(f"Changesets with WI links : {b(str(linked_count))}  ({pct:.0f}%)")
    info(f"Total work item refs     : {b(str(total_links))}")

    if linked_count > 0:
        warn("Work item links exist in changeset history")
        detail("These links will NOT automatically carry over to Azure Repos commits.")
        detail("Commit messages will contain the changeset ID (via git-tfs),")
        detail("but Azure Boards links must be manually re-associated post-migration.")
        detail("Tool: az devops service-endpoint / REST API for bulk re-linking.")
        add_finding("WARN", "Work Items",
                    f"{linked_count} changeset(s) have work item links ({pct:.0f}% of sample)",
                    "Work item links need manual re-association after migration")
    else:
        ok("No work item links detected in sampled changesets")
        add_finding("PASS", "Work Items", "No work item links to migrate", "")

    # Work item query — get open items count
    progress("Checking open work items...")
    wiql_data = client.get(
        f"{project_name}/_apis/wit/wiql",
        api_family="wit",
        silent=True
    )
    progress_done()

    report_data["work_items"] = {
        "linked_changesets": linked_count,
        "total_links":       total_links,
        "sample_size":       len(changesets),
        "link_pct":          round(pct, 1),
    }


# ── 8. Permissions & Security ─────────────────────────────────────────────────

def check_permissions(client, project_name):
    section(8, "Permissions & Security Groups")

    # Get groups
    progress("Fetching security groups...")
    groups_data = client.get(
        f"_apis/projects/{project_name}/teams",
        silent=True
    )
    progress_done()

    if groups_data:
        teams = groups_data.get("value", [])
        info(f"Teams found: {b(str(len(teams)))}")
        for t in teams[:10]:
            tname = t.get("name","")
            desc  = t.get("description","")[:50]
            print(f"    {b(tname):<30} {dim(desc)}")
        report_data["security"] = {"teams": [t.get("name","") for t in teams]}
        add_finding("INFO", "Security",
                    f"{len(teams)} team(s) in project",
                    "Re-create these as Azure Repos groups post-migration")
    else:
        info("Teams/groups not accessible (may need elevated permissions)")
        add_finding("INFO", "Security", "Teams not accessible", "Needs higher permissions")

    blank()
    # Check TFVC permissions for current user on root path
    progress("Checking TFVC path permissions...")
    perm_data = client.get(
        "_apis/tfvc/items",
        api_family="tfvc",
        params={"scopePath": report_data.get("tfvc",{}).get("root_path","$/"),
                "$top": 1},
        silent=True
    )
    progress_done()

    if perm_data is not None:
        ok("Current user has READ access to TFVC root path")
        add_finding("PASS", "Security", "Read access to TFVC root path confirmed", "")
    else:
        warn("Cannot verify TFVC read access — check permissions")
        add_finding("WARN", "Security", "Cannot verify TFVC read permissions", "")

    # Build service accounts
    blank()
    info("Important: ensure these accounts have access in Azure Repos post-migration:")
    svc_notes = [
        ("Build service account",  "Must have 'Contribute' on the new Azure Repos"),
        ("Release service account","Must have 'Read' for checkout in pipelines"),
        ("Migration account",      "Must have 'Create branch' + 'Contribute' on destination"),
    ]
    for role, note in svc_notes:
        detail(f"{role:<28} — {note}")


# ── 9. Risk Score & Summary ───────────────────────────────────────────────────

def compute_risk_score():
    section(9, "Migration Risk Assessment & Recommendations")

    fail_count = sum(1 for f in findings if f["severity"] == "FAIL")
    warn_count = sum(1 for f in findings if f["severity"] == "WARN")
    pass_count = sum(1 for f in findings if f["severity"] == "PASS")

    # Risk scoring
    risk_score = fail_count * 20 + warn_count * 5
    risk_score = min(risk_score, 100)

    if risk_score == 0:
        risk_label = g("LOW RISK")
        risk_color = "#15803d"
        risk_bg    = "#dcfce7"
    elif risk_score < 30:
        risk_label = y("MEDIUM RISK")
        risk_color = "#a16207"
        risk_bg    = "#fef9c3"
    else:
        risk_label = r("HIGH RISK")
        risk_color = "#b91c1c"
        risk_bg    = "#fee2e2"

    info(f"Risk score : {b(str(risk_score))}/100  →  {risk_label}")
    info(f"Findings   : {r(str(fail_count))} critical   {y(str(warn_count))} warnings   {g(str(pass_count))} passed")
    blank()

    # Group findings by category
    by_cat = defaultdict(list)
    for f in findings:
        if f["severity"] in ("FAIL","WARN"):
            by_cat[f["category"]].append(f)

    if by_cat:
        print(f"  {BOLD}Issues to resolve before migration:{RESET}")
        for cat, items in by_cat.items():
            print(f"\n  {c(cat)}")
            for item in items:
                icon = r("✖") if item["severity"]=="FAIL" else y("⚠")
                print(f"    {icon}  {item['message']}")
                if item["detail"]:
                    detail(item["detail"])
    else:
        ok("No critical issues or warnings found")

    blank()
    # Estimated migration effort
    history = report_data.get("history", {})
    latest_id = history.get("latest_changeset_id", 0)
    branches  = report_data.get("tfvc",{}).get("branch_count", 0)
    lfs_count = report_data.get("file_analysis",{}).get("large_binary", 0)

    print(f"  {BOLD}Migration effort summary:{RESET}")
    print(f"  {C_BLUE}{'─'*60}{RESET}")
    print(f"  Changesets to migrate : {b(str(latest_id))}")
    print(f"  Branches to migrate   : {b(str(branches))}")
    print(f"  LFS candidates        : {b(str(lfs_count))} file(s)")
    est_min = history.get("est_min_hrs", "?")
    est_max = history.get("est_max_hrs", "?")
    print(f"  Estimated clone time  : {b(f'{est_min}–{est_max} hrs')}")
    blank()

    report_data["risk"] = {
        "score":      risk_score,
        "label":      "LOW" if risk_score==0 else ("MEDIUM" if risk_score<30 else "HIGH"),
        "fail_count": fail_count,
        "warn_count": warn_count,
        "pass_count": pass_count,
    }

    return risk_score


# ═══════════════════════════════════════════════════════════════════════════════
# HTML REPORT
# ═══════════════════════════════════════════════════════════════════════════════

def fmt_size(kb):
    if kb >= 1024*1024: return f"{kb/1024/1024:.1f} GB"
    if kb >= 1024:      return f"{kb/1024:.1f} MB"
    return f"{kb:,} KB"

def generate_html_report(server_url, project_name, root_path):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    risk  = report_data.get("risk", {})
    hist  = report_data.get("history", {})
    tfvc  = report_data.get("tfvc", {})
    files = report_data.get("file_analysis", {})
    ba    = report_data.get("branch_analysis", {})
    wi    = report_data.get("work_items", {})

    risk_score = risk.get("score", 0)
    risk_color = "#15803d" if risk_score==0 else ("#a16207" if risk_score<30 else "#b91c1c")
    risk_bg    = "#dcfce7" if risk_score==0 else ("#fef9c3" if risk_score<30 else "#fee2e2")
    risk_label = risk.get("label","?")

    # ── findings table ──
    finding_rows = ""
    for f in findings:
        col = {"PASS":"#15803d","WARN":"#a16207","FAIL":"#b91c1c","INFO":"#1d4ed8"}.get(f["severity"],"#000")
        bg  = {"PASS":"#dcfce7","WARN":"#fef9c3","FAIL":"#fee2e2","INFO":"#dbeafe"}.get(f["severity"],"#fff")
        finding_rows += f"""<tr>
          <td style="padding:8px 14px">
            <span style="background:{bg};color:{col};padding:2px 9px;border-radius:10px;font-size:11px;font-weight:700">{f['severity']}</span>
          </td>
          <td style="padding:8px 14px;font-size:12px;color:#475569;font-weight:600">{f['category']}</td>
          <td style="padding:8px 14px;font-size:13px">{f['message']}</td>
          <td style="padding:8px 14px;font-size:12px;color:#64748b">{f['detail']}</td>
        </tr>"""

    # ── author rows ──
    author_rows = ""
    for a in hist.get("top_authors", []):
        author_rows += f"<tr><td style='padding:7px 14px;font-size:13px'>{a['name']}</td><td style='padding:7px 14px;font-size:13px;text-align:center;font-weight:600'>{a['count']}</td></tr>"

    # ── ext rows ──
    ext_rows = ""
    for ext, cnt in (tfvc.get("ext_breakdown") or {}).items():
        is_bin = ext in BINARY_EXTS
        tag = "<span style='background:#fee2e2;color:#b91c1c;padding:1px 7px;border-radius:8px;font-size:11px;font-weight:600'>binary</span>" if is_bin else ""
        ext_rows += f"<tr><td style='padding:7px 14px;font-family:monospace;font-size:13px'>{ext}</td><td style='padding:7px 14px;font-size:13px;text-align:center;font-weight:600'>{cnt}</td><td style='padding:7px 14px'>{tag}</td></tr>"

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>TFS Migration Readiness Report — {project_name}</title>
<style>
  @import url('https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;600&family=Sora:wght@400;500;600;700&display=swap');
  *{{box-sizing:border-box;margin:0;padding:0}}
  body{{font-family:'Sora',sans-serif;background:#f0f4f8;color:#1e293b;line-height:1.6}}
  .header{{background:linear-gradient(135deg,#0a2444 0%,#0e3a6e 60%,#1a5fa8 100%);color:white;padding:48px 56px 40px}}
  .header-top{{display:flex;justify-content:space-between;align-items:flex-start;gap:24px;flex-wrap:wrap}}
  .header h1{{font-size:26px;font-weight:700;letter-spacing:-.02em}}
  .header .sub{{color:#93c5fd;font-size:13px;margin-top:6px;font-family:'JetBrains Mono',monospace}}
  .risk-badge{{background:{risk_bg};color:{risk_color};padding:12px 24px;border-radius:12px;font-weight:700;font-size:14px;text-align:center;min-width:140px;border:2px solid {risk_color}44}}
  .risk-badge .score{{font-size:32px;font-weight:700;display:block;line-height:1}}
  .risk-badge .label{{font-size:12px;margin-top:4px;letter-spacing:.05em;text-transform:uppercase}}
  .meta{{display:flex;gap:32px;margin-top:28px;flex-wrap:wrap}}
  .meta-item label{{color:#93c5fd;display:block;font-size:10px;text-transform:uppercase;letter-spacing:.07em;margin-bottom:3px;font-family:'JetBrains Mono',monospace}}
  .meta-item span{{font-size:13px;font-family:'JetBrains Mono',monospace}}
  .stats{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;padding:24px 56px;background:white;border-bottom:1px solid #e2e8f0}}
  .stat{{background:#f8fafc;border-radius:10px;padding:16px 20px;border:1px solid #e2e8f0}}
  .stat .n{{font-size:26px;font-weight:700;font-family:'JetBrains Mono',monospace}}
  .stat .l{{font-size:11px;color:#64748b;margin-top:4px;text-transform:uppercase;letter-spacing:.05em}}
  .body{{padding:32px 56px;max-width:1400px}}
  .section{{margin-bottom:32px}}
  .section h2{{font-size:14px;font-weight:700;color:#0e3a6e;text-transform:uppercase;letter-spacing:.07em;border-bottom:2px solid #dbeafe;padding-bottom:8px;margin-bottom:16px}}
  .grid-2{{display:grid;grid-template-columns:1fr 1fr;gap:20px}}
  table{{width:100%;border-collapse:collapse;background:white;border-radius:10px;overflow:hidden;box-shadow:0 1px 4px rgba(0,0,0,.06)}}
  th{{background:#0e3a6e;color:white;padding:10px 14px;text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.06em;font-family:'JetBrains Mono',monospace}}
  td{{border-bottom:1px solid #f1f5f9;vertical-align:top}}
  tr:last-child td{{border-bottom:none}}
  tr:hover td{{background:#f8fafc}}
  .footer{{text-align:center;padding:24px;color:#94a3b8;font-size:12px;border-top:1px solid #e2e8f0;margin-top:8px;font-family:'JetBrains Mono',monospace}}
  .tag{{display:inline-block;padding:2px 8px;border-radius:8px;font-size:11px;font-weight:600}}
  .cmd{{background:#1e293b;color:#e2e8f0;padding:14px 20px;border-radius:8px;font-family:'JetBrains Mono',monospace;font-size:13px;line-height:1.8;margin-top:10px}}
  .callout{{padding:14px 20px;border-radius:0 8px 8px 0;margin-bottom:16px;font-size:13px;line-height:1.6}}
  .callout-warn{{background:#fef9c3;border-left:4px solid #ca8a04;color:#713f12}}
  .callout-info{{background:#dbeafe;border-left:4px solid #2563eb;color:#1e3a8a}}
  .callout-fail{{background:#fee2e2;border-left:4px solid #dc2626;color:#7f1d1d}}
</style>
</head>
<body>
<div class="header">
  <div class="header-top">
    <div>
      <h1>TFS Migration Readiness Report</h1>
      <div class="sub">Generated {ts} &nbsp;·&nbsp; {server_url}</div>
    </div>
    <div class="risk-badge">
      <span class="score">{risk_score}</span>
      <div class="label">Risk Score — {risk_label}</div>
    </div>
  </div>
  <div class="meta">
    <div class="meta-item"><label>Project</label><span>{project_name}</span></div>
    <div class="meta-item"><label>Root Path</label><span>{root_path}</span></div>
    <div class="meta-item"><label>Auth User</label><span>{report_data.get('auth_user','—')}</span></div>
    <div class="meta-item"><label>Findings</label><span>{risk.get('fail_count',0)} critical · {risk.get('warn_count',0)} warnings · {risk.get('pass_count',0)} passed</span></div>
  </div>
</div>

<div class="stats">
  <div class="stat"><div class="n" style="color:#0e3a6e">{hist.get('latest_changeset_id','—')}</div><div class="l">Total Changesets</div></div>
  <div class="stat"><div class="n" style="color:#0e3a6e">{tfvc.get('branch_count','—')}</div><div class="l">Branches</div></div>
  <div class="stat"><div class="n" style="color:#0e3a6e">{tfvc.get('total_files','—')}</div><div class="l">Total Files</div></div>
  <div class="stat"><div class="n" style="color:{'#dc2626' if files.get('large_binary',0)>0 else '#15803d'}">{files.get('large_binary','—')}</div><div class="l">LFS Candidates</div></div>
  <div class="stat"><div class="n" style="color:#0e3a6e">{hist.get('total_authors','—')}</div><div class="l">Contributors</div></div>
  <div class="stat"><div class="n" style="color:#0e3a6e">{hist.get('velocity_per_month','—')}</div><div class="l">Changesets/Month</div></div>
  <div class="stat"><div class="n" style="color:#0e3a6e">{hist.get('est_min_hrs','?')}–{hist.get('est_max_hrs','?')} h</div><div class="l">Est. Clone Time</div></div>
  <div class="stat"><div class="n" style="color:{'#dc2626' if ba.get('collisions',0)>0 else '#15803d'}">{ba.get('collisions','—')}</div><div class="l">Name Collisions</div></div>
</div>

<div class="body">

  <div class="section">
    <h2>All Findings</h2>
    <table>
      <thead><tr><th>Severity</th><th>Category</th><th>Finding</th><th>Detail</th></tr></thead>
      <tbody>{finding_rows}</tbody>
    </table>
  </div>

  <div class="grid-2">
    <div class="section">
      <h2>Changeset History</h2>
      <table>
        <thead><tr><th>Metric</th><th>Value</th></tr></thead>
        <tbody>
          <tr><td style="padding:8px 14px;font-size:13px">Latest changeset ID</td><td style="padding:8px 14px;font-size:13px;font-weight:600;font-family:monospace">{hist.get('latest_changeset_id','—')}</td></tr>
          <tr><td style="padding:8px 14px;font-size:13px">Date range</td><td style="padding:8px 14px;font-size:13px;font-family:monospace">{hist.get('oldest_date','—')} → {hist.get('newest_date','—')}</td></tr>
          <tr><td style="padding:8px 14px;font-size:13px">Span</td><td style="padding:8px 14px;font-size:13px">{hist.get('date_span_days','—')} days</td></tr>
          <tr><td style="padding:8px 14px;font-size:13px">Dormant for</td><td style="padding:8px 14px;font-size:13px">{hist.get('dormant_days','—')} days</td></tr>
          <tr><td style="padding:8px 14px;font-size:13px">Velocity</td><td style="padding:8px 14px;font-size:13px">{hist.get('velocity_per_month','—')} cs/month</td></tr>
          <tr><td style="padding:8px 14px;font-size:13px">Estimated clone time</td><td style="padding:8px 14px;font-size:13px;font-weight:600">{hist.get('est_min_hrs','?')} – {hist.get('est_max_hrs','?')} hours</td></tr>
          <tr><td style="padding:8px 14px;font-size:13px">Unique contributors</td><td style="padding:8px 14px;font-size:13px">{hist.get('total_authors','—')}</td></tr>
        </tbody>
      </table>
    </div>

    <div class="section">
      <h2>Top Contributors</h2>
      <table>
        <thead><tr><th>Author</th><th>Changesets</th></tr></thead>
        <tbody>{author_rows}</tbody>
      </table>
    </div>
  </div>

  <div class="grid-2">
    <div class="section">
      <h2>File Extension Breakdown</h2>
      <table>
        <thead><tr><th>Extension</th><th>Count</th><th>Type</th></tr></thead>
        <tbody>{ext_rows}</tbody>
      </table>
    </div>

    <div class="section">
      <h2>Branch Analysis</h2>
      <table>
        <thead><tr><th>Check</th><th>Result</th></tr></thead>
        <tbody>
          <tr><td style="padding:8px 14px;font-size:13px">Total branches</td><td style="padding:8px 14px;font-size:13px;font-weight:600">{ba.get('total','—')}</td></tr>
          <tr><td style="padding:8px 14px;font-size:13px">Case collisions</td><td style="padding:8px 14px"><span style="background:{'#fee2e2' if ba.get('collisions',0)>0 else '#dcfce7'};color:{'#b91c1c' if ba.get('collisions',0)>0 else '#15803d'};padding:2px 9px;border-radius:8px;font-size:12px;font-weight:700">{ba.get('collisions',0)}</span></td></tr>
          <tr><td style="padding:8px 14px;font-size:13px">Special char issues</td><td style="padding:8px 14px"><span style="background:{'#fee2e2' if ba.get('char_issues',0)>0 else '#dcfce7'};color:{'#b91c1c' if ba.get('char_issues',0)>0 else '#15803d'};padding:2px 9px;border-radius:8px;font-size:12px;font-weight:700">{ba.get('char_issues',0)}</span></td></tr>
          <tr><td style="padding:8px 14px;font-size:13px">Long names (&gt;100 chars)</td><td style="padding:8px 14px"><span style="background:{'#fef9c3' if ba.get('long_names',0)>0 else '#dcfce7'};color:{'#a16207' if ba.get('long_names',0)>0 else '#15803d'};padding:2px 9px;border-radius:8px;font-size:12px;font-weight:700">{ba.get('long_names',0)}</span></td></tr>
        </tbody>
      </table>
    </div>
  </div>

  <div class="section">
    <h2>Work Item Links</h2>
    {'<div class="callout callout-warn"><strong>Work item links detected.</strong> ' + str(wi.get("linked_changesets","?")) + " changeset(s) (" + str(wi.get("link_pct","?")) + "% of sample) have TFS work item associations. These links will not automatically migrate. Post-migration, use the Azure DevOps REST API or the <code>az boards</code> CLI to re-link commits to work items using the changeset ID preserved in commit messages.</div>" if wi.get("linked_changesets",0)>0 else '<div class="callout callout-info">No work item links detected in sampled changesets.</div>'}
    <table>
      <thead><tr><th>Metric</th><th>Value</th></tr></thead>
      <tbody>
        <tr><td style="padding:8px 14px;font-size:13px">Sample size</td><td style="padding:8px 14px;font-size:13px">{wi.get('sample_size','—')} changesets</td></tr>
        <tr><td style="padding:8px 14px;font-size:13px">Changesets with WI links</td><td style="padding:8px 14px;font-size:13px;font-weight:600">{wi.get('linked_changesets','—')}  ({wi.get('link_pct','—')}%)</td></tr>
        <tr><td style="padding:8px 14px;font-size:13px">Total WI refs found</td><td style="padding:8px 14px;font-size:13px">{wi.get('total_links','—')}</td></tr>
      </tbody>
    </table>
  </div>

  <div class="section">
    <h2>Recommended Migration Command</h2>
    <div class="callout callout-info">Run this after completing all pre-migration checklist steps.</div>
    <div class="cmd">git tfs clone "{server_url}" "{root_path}" . --branches=all --fetch-labels</div>
  </div>

</div>
<div class="footer">TFS Migration Readiness Validator &nbsp;·&nbsp; {ts} &nbsp;·&nbsp; {server_url}</div>
</body>
</html>"""
    return html


# ═══════════════════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(
        description="TFS Migration Readiness Validator — full REST API audit"
    )
    parser.add_argument("--url",      default="", help="TFS Collection URL  e.g. http://server:8080/tfs/DefaultCollection")
    parser.add_argument("--project",  default="", help="Project name (leave blank to list all)")
    parser.add_argument("--path",     default="", help="TFVC root path  e.g. $/MyProject/code")
    parser.add_argument("--token",    default="", help="Personal Access Token (PAT)")
    parser.add_argument("--user",     default="", help="Username  e.g. DOMAIN\\user")
    parser.add_argument("--password", default="", help="Password (will prompt if omitted when --user given)")
    parser.add_argument("--no-report",action="store_true", help="Skip HTML report generation")
    parser.add_argument("--timeout",  default=30, type=int, help="HTTP timeout in seconds")
    args = parser.parse_args()

    # ── Banner ───────────────────────────────────────────────
    print()
    print(f"  {BG_BLUE}{BOLD}{'':─<66}{RESET}")
    print(f"  {BG_BLUE}{BOLD}   TFS Migration Readiness Validator{' ':32}{RESET}")
    print(f"  {BG_BLUE}{BOLD}   Full REST API Audit  ·  9 checks  ·  HTML report{' ':18}{RESET}")
    print(f"  {BG_BLUE}{BOLD}{'':─<66}{RESET}")
    blank()

    # ── Collect inputs ───────────────────────────────────────
    server_url = args.url.strip()
    if not server_url:
        server_url = input(f"  {c('▶')} TFS Collection URL  (e.g. http://server:8080/tfs/DefaultCollection): ").strip()
    if not server_url:
        fail("TFS Collection URL is required")
        sys.exit(1)

    # ── Auth ─────────────────────────────────────────────────
    auth = None
    if args.token:
        # PAT: base64-encode :TOKEN for Basic auth header
        token_b64 = base64.b64encode(f":{args.token}".encode()).decode()
        auth = HTTPBasicAuth("", args.token)
        info("Using Personal Access Token (PAT)")
    elif args.user:
        password = args.password or getpass.getpass(f"  Password for {args.user}: ")
        if NTLM_AVAILABLE:
            auth = HttpNtlmAuth(args.user, password)
            info(f"Using NTLM auth as {args.user}")
        else:
            auth = HTTPBasicAuth(args.user, password)
            info(f"Using Basic auth as {args.user}")
    elif NTLM_AVAILABLE:
        auth = HttpNtlmAuth("", "")
        info("Using NTLM (current Windows user)")
    else:
        info("No credentials provided — attempting anonymous access")
        info("If this fails, use:  --token YOUR_PAT  or  --user DOMAIN\\\\user")

    # ── Build client ─────────────────────────────────────────
    client = TFSClient(server_url, auth=auth, timeout=args.timeout)

    # ── Run checks ───────────────────────────────────────────
    connected = check_connection(client)
    if not connected:
        blank()
        fail("Cannot proceed — fix connection first")
        sys.exit(1)

    projects = check_projects(client)

    # Choose project
    project_name = args.project.strip()
    if not project_name and projects:
        blank()
        if len(projects) == 1:
            project_name = projects[0].get("name","")
            info(f"Auto-selected project: {b(project_name)}")
        else:
            project_name = input(f"  {c('▶')} Enter project name to analyse: ").strip()

    # Choose root TFVC path
    root_path = args.path.strip()
    if not root_path:
        root_path = input(f"  {c('▶')} TFVC root path  (e.g. $/{project_name}/code  or  $/{project_name}): ").strip()
    if not root_path:
        root_path = f"$/{project_name}"
    if not root_path.startswith("$/"):
        warn("Path does not start with $/ — prepending")
        root_path = "$/" + root_path.lstrip("/")

    report_data["project_name"] = project_name
    report_data["root_path"]    = root_path

    # Run remaining checks
    check_tfvc_structure(client, project_name, root_path)
    check_changeset_history(client, root_path)
    check_branch_analysis(client, root_path)
    check_file_analysis(client, root_path)
    check_work_items(client, project_name)
    check_permissions(client, project_name)
    risk_score = compute_risk_score()

    # ── HTML report ──────────────────────────────────────────
    if not args.no_report:
        blank()
        fname = f"tfs_migration_readiness_{project_name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.html"
        html = generate_html_report(server_url, project_name, root_path)
        with open(fname, "w", encoding="utf-8") as f:
            f.write(html)
        ok(f"HTML report saved: {b(fname)}")
        blank()

    # ── Final verdict ─────────────────────────────────────────
    blank()
    print(f"  {C_BLUE}{'═'*64}{RESET}")
    if risk_score == 0:
        print(f"  {g(BOLD + '✔ ALL CHECKS PASSED — low risk, ready to migrate' + RESET)}")
    elif risk_score < 30:
        print(f"  {y(BOLD + f'⚠ MEDIUM RISK (score {risk_score}/100) — review warnings before migrating' + RESET)}")
    else:
        print(f"  {r(BOLD + f'✖ HIGH RISK (score {risk_score}/100) — resolve critical issues first' + RESET)}")
    blank()
    return 0 if risk_score < 30 else 1


if __name__ == "__main__":
    sys.exit(main())
