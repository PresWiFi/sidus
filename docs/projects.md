# Projects

A project is a named group of chats with optional instructions, working folder and color. Manage them on the
**Work > Projects** page or in the sidebar. Deleting a project keeps its chats; they become ungrouped.

- Put a chat in a project: the Project select in New session, Direct chat, the chat's ⋯ menu, or the project
  manager's header and New chat button.
- Instructions (up to 8000 characters) go into Claude Code's system prompt when a chat in the project starts,
  including when it is resumed. A running chat that you move gets them after it restarts. Codex, OpenCode and plain
  shells don't get them.
- The folder pre-fills New session and Direct chat. The project manager's chats always run in the first workspace.
- An ungrouped chat whose folder is inside a project's folder, or whose title contains the project's name, gets an
  "Add to …" button in the sidebar. Sidus never moves it by itself.
- A `/clear` or fork in a project's tab stays in the project.
- Chats without a conversation ID yet (plain shells, Codex before its first log) can't be moved.

API: `/api/projects` (GET, POST), `/api/projects/{id}` (PATCH, DELETE), `PATCH /api/sessions/{id}/project`
with `{"project_id": 1}` or `null`. Data is in the `projects` and `session_projects` tables of `sidus.db`.

## Team memory

[Team memory](security.md#team-memory) is scoped by folder, not by these projects: a worker sees the records of its task's folder and below. Give each project its own folder, and don't start a task in a folder above several of them unless it may see all of them. The project manager's chat and you see every project's records.

Of the context files, workers can find only `general.md` in memory. The others are indexed for you and the project manager.

## Context files

Markdown in `SIDUS_CONTEXT_DIR` (default `<first workspace>/context`) that you and agents both edit: `general.md`
for preferences that apply everywhere, one file per project, `_template.md` for new ones and `INDEX.md` listing them.
Sidus only reads and writes the files. Syncing them to Git is up to you (e.g. a cron job).

- Edit them on the Context page: Global is `general.md`, Projects lists the projects' files and any others.
- A project uses `<name as slug>.md` unless you link another file (Projects or Context page). Create copies
  `_template.md` and adds `- [Name](file.md)` to `INDEX.md`.
- New and resumed Claude Code chats get `Read these first: <path>` for `general.md` and the project's file, if they
  exist. Scheduled tasks and task workers don't.
- Saving fails if the file changed since you opened it. Only `.md` files directly in the folder can be opened.

API: `GET /api/context`; `GET /api/context/file?name=` returns `{text, hash}`; `PUT` it with `{text, base_hash}`
(409 if changed); `POST /api/context/project/{id}` with `{"file": "x.md"}` links a file, `{}` creates the default.
