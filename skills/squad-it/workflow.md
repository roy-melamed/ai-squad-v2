# Planning by conversation and review by epic

Use this policy for every new project and for new work in existing projects.

## Ask once

When planning a feature, design, requirements, specification or change, explicitly invoke `grill-me` and its `grilling` interview. On hosts without skill calls use the same procedure directly. Gather project facts independently. Ask all currently answerable product questions together in the owner's visible chat. Number each question and give one recommended answer. Wait for answers. Ask another round only for unresolved decisions that depend on those answers. Reuse decisions already made. An answer such as “yes to all three” resolves that exact round when the recommendations are unambiguous.

Start work as soon as all material choices are settled. Keep the specification, design, acceptance criteria and tests internally. Never present documents for a vote or request a final summary confirmation. Ask only about changed decisions when a new requirement appears. Preserve existing signed history, refusals, spending limits, deployment and runtime switch controls.

## Work by ticket

Create or find the Jira epic for the user-facing result. Link the implementation tasks before dispatch. Map the actual technical completion status separately from human approval and deployment. Check project, identity, permissions, transitions, category, owner and parent. Keep unresolved technical work with automation. Require independent review, CI, protected integration where applicable and independent checks of the frozen candidate. Failed or incomplete tests stay open. Close a verified child technically without requesting a human response.

## Show the result on the epic

QA keeps the detailed test receipts private. Post one short entry for each demonstrable child on the epic. Use a sanitized method, endpoint, payload, HTTP status and actual result for an API. Attach an actual browser screenshot from Playwright or an equivalent browser for a UI. Label offline or simulated behavior. Never substitute a screenshot for a required live test. Internal work such as infrastructure still needs technical checks and no demonstration. An entirely internal epic completes technically without a human evidence request.

Request one human review of the epic after all children pass. Respect missing proof, pending work and changed parentage. Keep the exact revision set and receipt identities privately. Changed contents invalidate the request. Never infer human acceptance or deployment permission from technical completion or a board move.
