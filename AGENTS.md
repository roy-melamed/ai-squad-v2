# Working on this code

Read [docs/design.md](docs/design.md) first. It says why things are the way they are. New projects and larger pieces of work begin as [docs/new-project.md](docs/new-project.md) says, with an interview and not with a document to approve.

Doubt what you are asked for as well as your own first idea. If something is wrong or unneeded, say so with the reason before you build it. The person decides.

- Keep it small. Standard library only, and no new package without a good reason.
- These rules hold for every change:
  - Not knowing is different from knowing that something failed. A failed read never changes a ticket.
  - Record an outside write before making it, and look for its result before repeating it.
  - An agent never gets a Jira or GitHub key, and its code never runs outside a container.
  - Publishing and reviewing never share a bot. Into `main` the squad merges only the exact commit that was tried and that a person approved in Jira, or that needed no approval, and never work that still waits for one. Into `stage` the squad merges only the exact commit that it tested and that the reviewing agent approved, or, in a project without one, that a person approved in Jira. Only a person approves an epic that has something to show, or a ticket labelled `squad-ask`, and it comes to them with pictures, or with API calls and their answers. Any other single ticket finishes by itself, after it was tried and found right. The service takes the pictures and makes the calls, never an agent. Work in a project with a demo that has neither to show finishes by itself.
- For a new failure, first write the test that causes it on purpose.
- Run `tests/run.sh` before a pull request.
- Never commit a key, a real settings file or a server's details.
