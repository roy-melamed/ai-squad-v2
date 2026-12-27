# Working on this code

Read [docs/design.md](docs/design.md) first. It says why things are the way they are.

- Keep it small. Standard library only, and no new package without a good reason.
- These rules hold for every change:
  - Not knowing is different from knowing that something failed. A failed read never changes a ticket.
  - Record an outside write before making it, and look for its result before repeating it.
  - An agent never gets a Jira or GitHub key, and its code never runs outside a container.
  - Publishing and reviewing never share a bot, and a person merges to `main`. Into `stage` the squad merges only the exact commit that it tested and that the reviewing agent approved, or, in a project without one, that a person approved in Jira. Only a person approves work that can be seen, and it comes to them with pictures. Work in a project with a demo that can't be seen finishes by itself.
- For a new failure, first write the test that causes it on purpose.
- Run `tests/run.sh` before a pull request.
- Never commit a key, a real settings file or a server's details.
