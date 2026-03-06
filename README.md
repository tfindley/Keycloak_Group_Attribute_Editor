# keycloak_attribute_editor.py

A command-line tool for safely reading and editing Keycloak group and user attributes when the Web UI is uncooperative. Supports a read → review → write workflow with colourised diffs and automatic backups.

---

## Disclaimer

This tool was written collaboratively with AI: Claude Code - Claude Sonnet 4.6 / Claude Opus 4.6

---

## Requirements

- Python 3.8+
- [`requests`](https://pypi.org/project/requests/)

```bash
pip install requests
```

---

## Keycloak Setup

The script authenticates with the **Client Credentials** grant (service account), so you need a dedicated confidential client in your realm.

### 1. Create the client

1. Open **Clients → Create client**
2. Set **Client ID** (e.g. `keycloak_group_editor`)
3. Set **Client authentication** → ON
4. Disable **Standard flow** and **Direct access grants** — only **Service accounts roles** is needed
5. Save

### 2. Assign roles to the service account

1. Open the client → **Service account roles** tab
2. Click **Assign role**, filter by client `realm-management`
3. Add **`manage-groups`** (and `view-groups` / `query-groups` if they are separate in your version)
4. For user management, also add **`manage-users`** (and `view-users` / `query-users`)

> The minimum for groups is `manage-groups`; for users it is `manage-users`. Both are from the `realm-management` client role set.

---

## Configuration

All connection parameters can be supplied as environment variables **or** CLI flags. CLI flags take precedence.

| Environment variable | CLI flag          | Description                         |
|----------------------|-------------------|-------------------------------------|
| `KC_BASE_URL`        | `--base-url`      | Keycloak base URL (no trailing `/`) |
| `KC_REALM`           | `--realm`         | Realm name                          |
| `KC_CLIENT_ID`       | `--client-id`     | Service account client ID           |
| `KC_CLIENT_SECRET`   | `--client-secret` | Service account client secret       |

Recommended: store these in a `.env` file and `export` them in your shell session rather than passing secrets on the command line.

---

## Usage

### Mode 1 — Read

Fetches the current group or user JSON from Keycloak and prints it. Saves it to a timestamped file by default. Requires exactly one target flag.

#### Groups

```bash
# Top-level group by path — writes mygroup_202402201430.json
keycloak_attribute_editor.py --group-path /mygroup

# Subgroup (any depth)
keycloak_attribute_editor.py --group-path /ParentGroup/ChildGroup
keycloak_attribute_editor.py --group-path /ParentGroup/ChildGroup/GrandChildGroup

# Direct access by UUID (fastest — copy the 'id' field from any exported JSON)
keycloak_attribute_editor.py --group-id 658b8299-8e37-42ee-b736-a7742faf2a34

# Interactive search by partial name
keycloak_attribute_editor.py --group-search bioimaging

# Override output filename
keycloak_attribute_editor.py --group-path /mygroup --out mygroup_current.json

# Print only, no file written
keycloak_attribute_editor.py --group-path /mygroup --no-out

# Also show the current user's permission level for this group
keycloak_attribute_editor.py --group-path /mygroup --show-access
```

#### Users

```bash
# Direct access by UUID
keycloak_attribute_editor.py --user-id 3a7c1e9f-1234-5678-9abc-def012345678

# Interactive search by username, email, first or last name
keycloak_attribute_editor.py --user-search jsmith
```

> **Note on stripped fields:** Certain keys are **always stripped from exported/saved JSON files** and from the PUT payload:
>
> For **groups**:
>
> - **`access`** — reflects the calling account's permissions, not the group definition. Use `--show-access` to view it on screen.
> - **`subGroups`** — child groups cannot be modified via the parent's PUT endpoint. A tree is printed in the terminal instead; edit each child separately with `--group-path` or `--group-id`.
>
> For **users**:
>
> - **`access`** — same as above.
> - **`userProfileMetadata`** — read-only schema metadata returned by the server.
> - **`credentials`** — credential hashes are stripped to avoid saving sensitive data to disk.

### Subgroups

When a group has child groups, the script displays a tree in the terminal:

```plaintext
=== Subgroups of 'ParentGroup' ===
  (subGroups are stripped from exported JSON — edit each child separately)
  ├── ChildGroup1  a1b2c3d4-...
  │   ├── GrandChild1  e5f6g7h8-...
  │   └── GrandChild2  i9j0k1l2-...
  └── ChildGroup2  m3n4o5p6-...
```

To edit a child group, target it directly:

```bash
# By path
keycloak_attribute_editor.py --group-path /ParentGroup/ChildGroup1

# By UUID (copy the id shown in the tree)
keycloak_attribute_editor.py --group-id a1b2c3d4-...
```

### Mode 2 — Dry-run

Reads the current group or user from Keycloak, compares it against a local JSON file, and shows a colourised diff. **No changes are written.**

The target is identified by the **`id` field inside the `--in` file**. The entity type (group vs user) is auto-detected from the file contents — do not pass any target flags alongside `--in`.

```bash
keycloak_attribute_editor.py --in mygroup_edited.json --dry-run
```

The input file is also validated against the minimum required Keycloak structure before any API call is made. If differences are found, the expected final state is saved to `mygroup_dryrun_YYYYMMDDHHMM.json` unless `--no-out` is set.

### Mode 3 — Write

Reads the current group or user, diffs it against the input file, shows the expected result, then **prompts for confirmation** before writing. A timestamped backup of the original is created automatically before any changes are applied.

The target is identified by the **`id` field inside the `--in` file** (entity type auto-detected).

```bash
keycloak_attribute_editor.py --in mygroup_edited.json
```

Output on confirm:

```plaintext
Creating backup: mygroup_backup_202402201431.json
Applying changes to Keycloak …
  Done.
Verifying (re-fetching from Keycloak) …

=== Final group JSON (confirmed from Keycloak) ===
{ ... }

All done.
```

---

## Typical Workflow

1. Read current state to a file
   keycloak_attribute_editor.py --group-path /mygroup
   or find the group interactively:
   keycloak_attribute_editor.py --group-search mygroup

2. Edit the exported JSON file in your editor of choice
   The file contains 'id' and 'path' — these identify the group in
   subsequent dry-run and write commands automatically.

3. (Optional) Preview changes without writing
   keycloak_attribute_editor.py --in mygroup_YYYYMMDDHHMM.json --dry-run

4. Apply changes
   keycloak_attribute_editor.py --in mygroup_YYYYMMDDHHMM.json

5. If something goes wrong, restore from the auto-created backup
   keycloak_attribute_editor.py --in mygroup_backup_YYYYMMDDHHMM.json

---

## Output File Naming

| Situation          | Default filename                          |
|--------------------|-------------------------------------------|
| Read mode export   | `<name>_YYYYMMDDHHMM.json`                |
| Dry-run preview    | `<name>_dryrun_YYYYMMDDHHMM.json`         |
| Write mode backup  | `<name>_backup_YYYYMMDDHHMM.json`         |

Where `<name>` is the group name or username.

Override with `--out <path>`. Suppress file output entirely with `--no-out`.

---

## All CLI Options

```plaintext
target (read mode — exactly one required; must NOT be used with --in):
  --group-path PATH     Group hierarchy path, e.g. /Parent/Child/GrandChild.
                        A single segment targets a top-level group.
  --group-id UUID       Keycloak group UUID for direct access. Fastest and
                        unambiguous. The 'id' field is in every exported JSON.
  --group-search TERM   Partial group name. Presents an interactive numbered
                        list; auto-selects if only one match is found.
                        Note: older Keycloak versions may only return
                        top-level groups in search results.
  --user-id UUID        Keycloak user UUID for direct access.
  --user-search TERM    Partial username, email, first or last name.
                        Presents an interactive numbered list.

connection (required — env var or flag):
  --base-url URL        Keycloak base URL         (env: KC_BASE_URL)
  --realm REALM         Realm name                (env: KC_REALM)
  --client-id ID        Service account client ID (env: KC_CLIENT_ID)
  --client-secret SEC   Client secret             (env: KC_CLIENT_SECRET)

optional:
  --in FILE             Input JSON file. Triggers dry-run/write mode.
                        The target is read from the file's 'id' field and
                        entity type (group/user) is auto-detected —
                        do not combine with a target flag.
  --out FILE            Override output/backup file path
  --no-out              Disable all file output
  --dry-run             Simulate only; no writes to Keycloak
  --show-access         Print the 'access' permissions block above the
                        JSON output. Also shown on write failure as a
                        diagnostic aid.
  --timeout N           HTTP timeout in seconds (default: 30)
  --insecure            Disable TLS certificate verification
  --color auto|always|never
                        Colorise output (default: auto)
```

---

## Security Notes

- **Never commit credentials.** Use environment variables or a secrets manager.
- **`--insecure` disables TLS verification** — only use it in isolated lab environments. This flag suppresses the related `urllib3` warning but the connection is still unprotected against MITM attacks.
- The script only ever issues a single `PUT` per run, and only after explicit user confirmation in write mode.
