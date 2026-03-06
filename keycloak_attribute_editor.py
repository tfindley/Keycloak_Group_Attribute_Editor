#!/usr/bin/env python3
"""
keycloak_attribute_editor.py — Read / diff / write Keycloak group and user attributes.

Modes (auto-detected from arguments):
  Read    : no --in          → print current group/user JSON, optionally save to file
  Dry-run : --in + --dry-run → show diff between current and file, no writes
  Write   : --in             → show diff, confirm, backup original, apply changes
"""

import argparse
import difflib
import datetime
import json
import os
import re
import sys
from typing import Callable, NoReturn

try:
    import requests
    import urllib3
except ImportError:
    sys.exit("requests is required:  pip install requests")


# ---------------------------------------------------------------------------
# Colour support
# ---------------------------------------------------------------------------

RESET  = "\033[0m"
BOLD   = "\033[1m"
RED    = "\033[31m"
GREEN  = "\033[32m"
YELLOW = "\033[33m"
CYAN   = "\033[36m"
DIM    = "\033[2m"

_USE_COLOR = False


def init_color(mode: str) -> None:
    global _USE_COLOR
    if mode == "always":
        _USE_COLOR = True
    elif mode == "never":
        _USE_COLOR = False
    else:  # auto
        _USE_COLOR = sys.stdout.isatty()


def c(text: str, *codes: str) -> str:
    """Wrap text in ANSI codes if colour is enabled."""
    if not _USE_COLOR or not codes:
        return text
    return "".join(codes) + text + RESET


# Simple regex-based JSON colorizer (keys cyan, string values green,
# numbers/booleans/null yellow).
_KEY_RE    = re.compile(r'("(?:[^"\\]|\\.)*")(\s*:)')
_STR_RE    = re.compile(r'(:\s*)("(?:[^"\\]|\\.)*")')
_SCALAR_RE = re.compile(r'(:\s*)(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null)\b')


def _colorize_json_line(line: str) -> str:
    line = _KEY_RE.sub(lambda m: c(m.group(1), CYAN) + m.group(2), line)
    line = _STR_RE.sub(lambda m: m.group(1) + c(m.group(2), GREEN), line)
    line = _SCALAR_RE.sub(lambda m: m.group(1) + c(m.group(2), YELLOW), line)
    return line


def print_json(data: object) -> None:
    text = json.dumps(data, indent=2, ensure_ascii=False)
    if _USE_COLOR:
        for line in text.splitlines():
            print(_colorize_json_line(line))
    else:
        print(text)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def str2bool(v: str) -> bool:
    if isinstance(v, bool):
        return v
    if v.lower() in ("yes", "true", "t", "1"):
        return True
    if v.lower() in ("no", "false", "f", "0"):
        return False
    raise argparse.ArgumentTypeError(f"Boolean value expected, got: {v!r}")


def ts() -> str:
    """Return a YYYYMMDDHHMM timestamp string."""
    return datetime.datetime.now().strftime("%Y%m%d%H%M")


def die(msg: str) -> NoReturn:
    print(c(f"ERROR: {msg}", RED, BOLD), file=sys.stderr)
    sys.exit(1)


def header(text: str) -> None:
    print(c(f"{'='*3} {text} {'='*3}", BOLD))


_GROUP_TRANSIENT_KEYS = {"access", "subGroups"}
_USER_TRANSIENT_KEYS = {"access", "userProfileMetadata", "credentials"}


def strip_transient(data: dict, transient_keys: set = _GROUP_TRANSIENT_KEYS) -> dict:
    """Return a copy of the dict without transient/non-editable keys.

    Group transient keys:
      - ``access``              — reflects the calling account's permissions
      - ``subGroups``           — child groups cannot be edited via the parent's PUT

    User transient keys:
      - ``access``              — reflects the calling account's permissions
      - ``userProfileMetadata`` — read-only schema metadata from the server
      - ``credentials``         — credential hashes must not be saved to disk
    """
    return {k: v for k, v in data.items() if k not in transient_keys}


def print_access(data: dict) -> None:
    """Print the 'access' block from a group or user response, if present."""
    access = data.get("access")
    if access is None:
        print(c("  (no access block in response)", DIM))
        return
    header("Current user permissions (access)")
    print_json(access)
    print()


def print_subgroup_tree(group: dict) -> None:
    """Print a visual tree of child groups (if any) beneath this group."""
    children = group.get("subGroups", [])
    if not children:
        return
    header(f"Subgroups of {group['name']!r}")
    print(c("  (subGroups are stripped from exported JSON — edit each child separately)", DIM))
    _print_tree(children, prefix="  ")
    print()


def _print_tree(groups: list, prefix: str = "") -> None:
    """Recursively render a list of subgroup dicts as a Unicode tree."""
    for i, g in enumerate(groups):
        is_last = i == len(groups) - 1
        connector = "\u2514\u2500\u2500 " if is_last else "\u251c\u2500\u2500 "
        name = c(g.get("name", "(unnamed)"), CYAN)
        gid  = c(g.get("id", ""), DIM)
        print(f"{prefix}{connector}{name}  {gid}")
        children = g.get("subGroups", [])
        if children:
            extension = "    " if is_last else "\u2502   "
            _print_tree(children, prefix=prefix + extension)


# ---------------------------------------------------------------------------
# Keycloak API
# ---------------------------------------------------------------------------

def get_token(base_url: str, realm: str, client_id: str, client_secret: str,
              timeout: int, verify: bool) -> str:
    url = f"{base_url}/realms/{realm}/protocol/openid-connect/token"
    resp = requests.post(
        url,
        data={
            "grant_type":    "client_credentials",
            "client_id":     client_id,
            "client_secret": client_secret,
        },
        timeout=timeout,
        verify=verify,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def fetch_entity_by_id(base_url: str, realm: str, token: str,
                       entity_id: str, url_segment: str,
                       timeout: int, verify: bool) -> dict:
    """Return the full representation for a Keycloak entity (group or user) by UUID."""
    url = f"{base_url}/admin/realms/{realm}/{url_segment}/{entity_id}"
    headers = {"Authorization": f"Bearer {token}"}
    resp = requests.get(url, headers=headers, timeout=timeout, verify=verify)
    resp.raise_for_status()
    return resp.json()


def fetch_group_by_path(base_url: str, realm: str, token: str, path: str,
                        timeout: int, verify: bool) -> dict:
    """Navigate a group hierarchy by path and return the full leaf group.

    Path format: '/RootName/ChildName/GrandChildName'
    A single-segment path (e.g. '/TopLevel') targets a top-level group.
    """
    segments = [s for s in path.split("/") if s]
    if not segments:
        die("--group-path must not be empty.")

    # Find the root top-level group by exact name search
    base = f"{base_url}/admin/realms/{realm}/groups"
    headers = {"Authorization": f"Bearer {token}"}
    # Keycloak ≥17 supports exact=true; older releases return a substring match
    resp = requests.get(
        base,
        params={"search": segments[0], "exact": "true"},
        headers=headers,
        timeout=timeout,
        verify=verify,
    )
    resp.raise_for_status()
    matches = [g for g in resp.json() if g.get("name") == segments[0]]
    if not matches:
        die(f"Top-level group not found: {segments[0]!r}")
    if len(matches) > 1:
        die(f"Multiple top-level groups named {segments[0]!r} — use --group-id to be unambiguous.")

    # Fetch full representation of the root
    current = fetch_entity_by_id(base_url, realm, token, matches[0]["id"], "groups", timeout, verify)

    # Descend through any remaining path segments
    for segment in segments[1:]:
        # subGroups in a GET /groups/{id} response are brief (attributes empty)
        # — we only need the child's ID to descend, then GET its full representation
        match = next(
            (sg for sg in current.get("subGroups", []) if sg.get("name") == segment),
            None,
        )
        if match is None:
            available = [sg["name"] for sg in current.get("subGroups", [])]
            die(
                f"Subgroup {segment!r} not found under {current['name']!r}.\n"
                f"  Available children: {available or ['(none)']}"
            )
        current = fetch_entity_by_id(base_url, realm, token, match["id"], "groups", timeout, verify)

    return current


def search_entities(base_url: str, realm: str, token: str, term: str,
                    url_segment: str, timeout: int, verify: bool) -> list:
    """Return entities whose name/username contains `term` (Keycloak substring search).

    For groups: older Keycloak versions may only return top-level groups; newer
    versions search recursively. The path field in results shows hierarchy.
    For users: searches username, email, first name, and last name.
    """
    url = f"{base_url}/admin/realms/{realm}/{url_segment}"
    headers = {"Authorization": f"Bearer {token}"}
    resp = requests.get(
        url,
        params={"search": term, "briefRepresentation": "true"},
        headers=headers,
        timeout=timeout,
        verify=verify,
    )
    resp.raise_for_status()
    return resp.json()


def _group_display(g: dict) -> str:
    """Format a group dict for display: 'name  path'."""
    name = g.get("name", "(unnamed)")
    path = g.get("path", "")
    return f"{name}  {path}" if path else name


def _user_display(u: dict) -> str:
    """Format a user dict as 'username  (First Last)  email'."""
    parts = [u.get("username", "(unknown)")]
    first = u.get("firstName", "")
    last = u.get("lastName", "")
    full = f"{first} {last}".strip()
    if full:
        parts.append(f"({full})")
    email = u.get("email", "")
    if email:
        parts.append(email)
    return "  ".join(parts)


def interactive_select(items: list, label: str,
                       display_fn: Callable[[dict], str]) -> dict:
    """Present a numbered list and return the item the user selects."""
    if not items:
        die(f"No {label}s found matching the search term.")
    if len(items) == 1:
        print(c(f"  One match: {display_fn(items[0])}", GREEN))
        return items[0]
    print()
    for i, item in enumerate(items, 1):
        print(f"  [{i}] {c(display_fn(item), CYAN)}")
    print()
    while True:
        try:
            raw = input(f"Select {label} [1-{len(items)}] or 'q' to quit: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            die("Aborted.")
        if raw.lower() == "q":
            die("Aborted.")
        if raw.isdigit() and 1 <= int(raw) <= len(items):
            return items[int(raw) - 1]
        print(c(f"  Invalid — enter a number between 1 and {len(items)}.", YELLOW))


def put_entity(base_url: str, realm: str, token: str,
               entity_id: str, url_segment: str,
               data: dict, timeout: int, verify: bool) -> None:
    url = f"{base_url}/admin/realms/{realm}/{url_segment}/{entity_id}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type":  "application/json",
    }
    resp = requests.put(url, json=data, headers=headers,
                        timeout=timeout, verify=verify)
    resp.raise_for_status()


# ---------------------------------------------------------------------------
# Diff display
# ---------------------------------------------------------------------------

def show_diff(original: dict, updated: dict) -> bool:
    """Print a unified diff.  Returns True when differences exist."""
    a_lines = json.dumps(original, indent=2, ensure_ascii=False).splitlines(keepends=True)
    b_lines = json.dumps(updated,  indent=2, ensure_ascii=False).splitlines(keepends=True)
    diff = list(difflib.unified_diff(
        a_lines, b_lines,
        fromfile="current (keycloak)",
        tofile="incoming (file)",
    ))
    if not diff:
        print(c("  No differences found.", YELLOW))
        return False
    for line in diff:
        line = line.rstrip("\n")
        if line.startswith("---") or line.startswith("+++"):
            print(c(line, BOLD))
        elif line.startswith("-"):
            print(c(line, RED))
        elif line.startswith("+"):
            print(c(line, GREEN))
        elif line.startswith("@@"):
            print(c(line, CYAN))
        else:
            print(c(line, DIM))
    return True


# ---------------------------------------------------------------------------
# File I/O
# ---------------------------------------------------------------------------

def write_json(path: str, data: dict) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    print(c(f"  Wrote: {path}", CYAN))


def read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        die(f"Input file not found: {path}")
    except json.JSONDecodeError as exc:
        die(f"Invalid JSON in {path}: {exc}")


_REQUIRED_GROUP_KEYS: list[tuple[str, type]] = [
    ("id",          str),
    ("name",        str),
    ("attributes",  dict),
    ("realmRoles",  list),
    ("clientRoles", dict),
]

_REQUIRED_USER_KEYS: list[tuple[str, type]] = [
    ("id",       str),
    ("username", str),
]


def validate_entity_json(data: dict, path: str,
                         required_keys: list[tuple[str, type]]) -> None:
    """Verify that data contains the minimum structure for a Keycloak entity."""
    if not isinstance(data, dict):
        die(f"{path}: expected a JSON object at the top level.")
    errors = []
    for key, expected_type in required_keys:
        if key not in data:
            errors.append(f"  missing key: {key!r}")
        elif not isinstance(data[key], expected_type):
            errors.append(
                f"  {key!r}: expected {expected_type.__name__}, "
                f"got {type(data[key]).__name__}"
            )
        elif expected_type is str and not data[key].strip():
            errors.append(f"  {key!r}: must not be empty")
    if errors:
        die(f"Input file {path!r} failed structure validation:\n" + "\n".join(errors))


def detect_entity_type(data: dict) -> str:
    """Detect whether a JSON dict represents a user or a group.

    Users have a ``username`` key; groups do not.
    """
    return "user" if "username" in data else "group"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    env = os.environ
    p = argparse.ArgumentParser(
        description="Read / diff / write Keycloak group and user attributes.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Modes (auto-detected):
  Read    : no --in              Print current group/user JSON; optionally save.
                                 Requires a --group-* or --user-* target flag.
  Dry-run : --in + --dry-run     Diff Keycloak vs file; no writes.
                                 Target is read from the --in file's 'id' field.
                                 Entity type (group/user) is auto-detected.
  Write   : --in (no --dry-run)  Diff, confirm, backup, apply.
                                 Target is read from the --in file's 'id' field.

Group examples:
  %(prog)s --group-path /mygroup
  %(prog)s --group-search bioimaging
  %(prog)s --group-path /ParentGroup/ChildGroup
  %(prog)s --group-id 658b8299-8e37-42ee-b736-a7742faf2a34

User examples:
  %(prog)s --user-search jsmith
  %(prog)s --user-id 3a7c1e9f-...

Dry-run / write (entity type auto-detected from file):
  %(prog)s --in edited.json --dry-run
  %(prog)s --in edited.json
""",
    )

    # Connection / auth
    p.add_argument("--base-url",      default=env.get("KC_BASE_URL"),
                   help="Keycloak base URL  (env: KC_BASE_URL)")
    p.add_argument("--realm",         default=env.get("KC_REALM"),
                   help="Realm name         (env: KC_REALM)")
    p.add_argument("--client-id",     default=env.get("KC_CLIENT_ID"),
                   help="Client ID          (env: KC_CLIENT_ID)")
    p.add_argument("--client-secret", default=env.get("KC_CLIENT_SECRET"),
                   help="Client secret      (env: KC_CLIENT_SECRET)")
    p.add_argument("--timeout", type=int, default=30,
                   help="HTTP timeout in seconds (default: 30)")
    p.add_argument("--insecure", action="store_true",
                   help="Disable TLS certificate verification")

    # Target — exactly one required for read mode; must NOT be set in write/dry-run mode
    target = p.add_mutually_exclusive_group(required=False)
    target.add_argument("--group-path", dest="group_path", default=None,
                        help='Group hierarchy path, e.g. "/Parent/Child". '
                             'Single segment targets a top-level group. Read mode only.')
    target.add_argument("--group-id", dest="group_id", default=None,
                        help="Keycloak group UUID for direct access (fastest, unambiguous). "
                             "The 'id' field is present in every exported JSON. Read mode only.")
    target.add_argument("--group-search", dest="group_search", default=None,
                        help="Partial group name for interactive selection. Read mode only.")
    target.add_argument("--user-id", dest="user_id", default=None,
                        help="Keycloak user UUID for direct access. Read mode only.")
    target.add_argument("--user-search", dest="user_search", default=None,
                        help="Partial username/email/name for interactive selection. Read mode only.")

    # Input / output
    p.add_argument("--in",    dest="infile",  default=None,
                   help="Input JSON file (enables diff/write mode)")
    p.add_argument("--out",   dest="outfile", default=None,
                   help="Override output / backup file path")
    p.add_argument("--no-out", action="store_true",
                   help="Disable all file output")

    # Behaviour
    p.add_argument("--dry-run", type=str2bool, nargs="?", const=True, default=False,
                   help="Simulate only — no writes. Accepts true/false.")
    p.add_argument("--show-access", action="store_true",
                   help="Print the 'access' permissions block above the JSON output")

    # Display
    p.add_argument("--color", choices=["auto", "always", "never"], default="auto",
                   help="Colorize output (default: auto)")

    return p.parse_args()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    args = parse_args()
    init_color(args.color)

    # Validate required connection args
    missing = [
        flag for flag, val in [
            ("--base-url",      args.base_url),
            ("--realm",         args.realm),
            ("--client-id",     args.client_id),
            ("--client-secret", args.client_secret),
        ]
        if not val
    ]
    if missing:
        die("Missing required arguments (or env vars): " + "  ".join(missing))

    args.base_url = args.base_url.rstrip("/")

    if args.insecure:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    verify = not args.insecure

    # ---- Mode and target validation -----------------------------------------
    has_group_target = bool(args.group_path or args.group_id or args.group_search)
    has_user_target  = bool(args.user_id or args.user_search)
    has_target       = has_group_target or has_user_target
    has_input        = bool(args.infile)

    if has_input and has_target:
        die(
            "In dry-run/write mode the target is identified by the 'id' field\n"
            "inside the --in file. Do not pass target flags alongside --in."
        )
    if not has_input and not has_target:
        die("Read mode requires a target flag (--group-* or --user-*).")

    mode = "read" if not has_input else ("dryrun" if args.dry_run else "write")

    # Determine entity type for read mode (for --in mode, detected after file read)
    if has_user_target:
        entity_type = "user"
    elif has_group_target:
        entity_type = "group"
    else:
        entity_type = None  # will be set after reading --in file

    # ---- Authenticate -------------------------------------------------------
    print("Authenticating …")
    try:
        token = get_token(args.base_url, args.realm, args.client_id,
                          args.client_secret, args.timeout, verify)
    except requests.HTTPError as exc:
        die(f"Authentication failed: {exc}")
    except requests.ConnectionError as exc:
        die(f"Connection error: {exc}")
    print(c("  OK", GREEN))

    # ---- Fetch entity (mode-dependent) --------------------------------------
    incoming: dict = {}   # assigned in the else branch; initialised here for the type checker

    if mode == "read":
        # ----- Read mode: GROUP targets -----
        if args.group_id:
            print(f"Fetching group by id {args.group_id!r} …")
            try:
                current = fetch_entity_by_id(args.base_url, args.realm, token,
                                             args.group_id, "groups", args.timeout, verify)
            except requests.HTTPError as exc:
                die(f"Failed to fetch group: {exc}")

        elif args.group_search:
            print(f"Searching for groups matching {args.group_search!r} …")
            try:
                results = search_entities(args.base_url, args.realm, token,
                                          args.group_search, "groups", args.timeout, verify)
            except requests.HTTPError as exc:
                die(f"Search failed: {exc}")
            selected = interactive_select(results, "group", _group_display)
            print(f"Fetching full details for {selected['name']!r} …")
            try:
                current = fetch_entity_by_id(args.base_url, args.realm, token,
                                             selected["id"], "groups", args.timeout, verify)
            except requests.HTTPError as exc:
                die(f"Failed to fetch group: {exc}")

        elif args.group_path:
            print(f"Fetching group {args.group_path!r} …")
            try:
                current = fetch_group_by_path(args.base_url, args.realm, token,
                                              args.group_path, args.timeout, verify)
            except requests.HTTPError as exc:
                die(f"Failed to fetch group: {exc}")

        # ----- Read mode: USER targets -----
        elif args.user_id:
            print(f"Fetching user by id {args.user_id!r} …")
            try:
                current = fetch_entity_by_id(args.base_url, args.realm, token,
                                             args.user_id, "users", args.timeout, verify)
            except requests.HTTPError as exc:
                die(f"Failed to fetch user: {exc}")

        else:  # args.user_search
            print(f"Searching for users matching {args.user_search!r} …")
            try:
                results = search_entities(args.base_url, args.realm, token,
                                          args.user_search, "users", args.timeout, verify)
            except requests.HTTPError as exc:
                die(f"Search failed: {exc}")
            selected = interactive_select(results, "user", _user_display)
            print(f"Fetching full details for {selected.get('username', '')!r} …")
            try:
                current = fetch_entity_by_id(args.base_url, args.realm, token,
                                             selected["id"], "users", args.timeout, verify)
            except requests.HTTPError as exc:
                die(f"Failed to fetch user: {exc}")

    else:
        # Dry-run / write mode: read and validate the --in file first,
        # then fetch current state from Keycloak using the file's 'id' field.
        print(f"Reading input file: {args.infile}")
        incoming = read_json(args.infile)
        entity_type = detect_entity_type(incoming)

        required_keys = _REQUIRED_USER_KEYS if entity_type == "user" else _REQUIRED_GROUP_KEYS
        validate_entity_json(incoming, args.infile, required_keys)
        print(c("  OK", GREEN))

        file_id = incoming["id"]
        url_segment = "users" if entity_type == "user" else "groups"
        print(f"Fetching current {entity_type} from Keycloak (id={file_id!r}) …")
        try:
            current = fetch_entity_by_id(args.base_url, args.realm, token,
                                         file_id, url_segment, args.timeout, verify)
        except requests.HTTPError as exc:
            die(f"Failed to fetch {entity_type}: {exc}")

    # ---- Entity-type-aware labels and keys ----------------------------------
    assert entity_type is not None, "entity_type must be set by this point"
    if entity_type == "user":
        entity_name    = current.get("username", "(unknown)")
        transient_keys = _USER_TRANSIENT_KEYS
    else:
        entity_name    = current["name"]
        transient_keys = _GROUP_TRANSIENT_KEYS

    entity_id = current["id"]
    label     = entity_type.capitalize()   # "Group" or "User"

    print(c(f"  Found: {entity_name!r}  id={entity_id}", GREEN))
    print()
    print(c(f"Mode: {mode.upper()}", BOLD) + "  |  " + c(f"{label}: {entity_name}", BOLD))
    print()

    # Pre-compute stripped versions to avoid redundant recomputation
    current_clean = strip_transient(current, transient_keys)

    # =========================================================================
    # READ mode
    # =========================================================================
    if mode == "read":
        if args.show_access:
            print_access(current)
        if entity_type == "group":
            print_subgroup_tree(current)
        header(f"Current {entity_type} JSON")
        print_json(current_clean)
        print()
        if not args.no_out:
            out = args.outfile or f"{entity_name}_{ts()}.json"
            write_json(out, current_clean)
        return

    # =========================================================================
    # DRYRUN / WRITE  (incoming already loaded and validated above)
    # =========================================================================
    incoming_clean = strip_transient(incoming, transient_keys)
    print()

    if args.show_access:
        print_access(current)

    if entity_type == "group":
        print_subgroup_tree(current)

    header("Diff: current → incoming")
    has_diff = show_diff(current_clean, incoming_clean)
    print()

    header("Expected final JSON")
    print_json(incoming_clean)
    print()

    # ---- DRY-RUN ------------------------------------------------------------
    if mode == "dryrun":
        print(c("Dry-run: no changes written.", YELLOW))
        if not args.no_out and has_diff:
            out = args.outfile or f"{entity_name}_dryrun_{ts()}.json"
            write_json(out, incoming_clean)
        return

    # ---- WRITE --------------------------------------------------------------
    if not has_diff:
        print(c("Nothing to write — no differences found.", YELLOW))
        return

    print(c(f"WARNING: This will overwrite the {entity_type} in Keycloak.", YELLOW + BOLD))
    try:
        answer = input("Apply changes? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        print(c("Aborted.", RED))
        sys.exit(1)

    if answer not in ("y", "yes"):
        print(c("Aborted — no changes made.", RED))
        return

    # Backup original before writing
    if not args.no_out:
        backup = args.outfile or f"{entity_name}_backup_{ts()}.json"
        print(f"Creating backup: {backup}")
        write_json(backup, current_clean)

    # Apply
    url_segment = "users" if entity_type == "user" else "groups"
    print("Applying changes to Keycloak …")
    try:
        put_entity(args.base_url, args.realm, token, entity_id, url_segment,
                   incoming_clean, args.timeout, verify)
    except requests.HTTPError as exc:
        body = exc.response.text if exc.response is not None else "n/a"
        print_access(current)
        die(f"Update failed: {exc}\nResponse body: {body}")
    print(c("  Done.", GREEN))

    # Verify by re-fetching
    print("Verifying (re-fetching from Keycloak) …")
    try:
        verified = fetch_entity_by_id(args.base_url, args.realm, token,
                                      entity_id, url_segment, args.timeout, verify)
    except requests.HTTPError as exc:
        die(f"Verification fetch failed: {exc}")
    print()
    header(f"Final {entity_type} JSON (confirmed from Keycloak)")
    print_json(verified)
    print()
    print(c("All done.", GREEN + BOLD))


if __name__ == "__main__":
    main()
