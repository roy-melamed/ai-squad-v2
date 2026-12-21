# Reviewed maintenance

An operator can enroll an existing project once for reviewed maintenance. Each
project has its own revocable owner decision. Keep the original handover and
all existing grants for audit. A new project still needs onboarding. Without
an authenticated enrollment, use the original exact-release approval process.

| Change | Required decision |
| --- | --- |
| Another project's repair or new Jira observation | Keep this project's grant unchanged |
| Refreshed observation, reviewed code or adapter at the same path, new frozen base within the same plan | Fresh technical review and machine grant for the affected project |
| Shared dispatcher update | Verify the reviewed release and derive separate machine grants for the enrolled projects it affects |
| Membership, capacity, credentials, access, work scope, protected branch, actor or hold changes | Stop and resolve the change under the appropriate separate authority |
| Spending, acceptance or deployment | Separate decision as before |

## Operator contract

Run [the policy](ops/maintenance.py) outside the candidate package. Pin its
source and the interlock separately. Keep the private operator store outside
worker access. Changing this trust boundary requires an explicit operator
policy decision. Do not import policy code from an unverified checkout.

1. Authenticate the original owner decision for the named project, its prior
   exact grant, and the standing maintenance decision. Anchor the scope digest
   from the enrolled configuration. Recheck revocation on every effect.
2. Verify the protected merge and frozen package. Compare live observations,
   inspect previous reservations, preserve holds and history, verify isolation
   and rehearse rollback. Compute a subject per project using its exact binding,
   prior grant, journal, manifest and evidence. Include capacity and the roster.
3. Have a distinct reviewer verify the exact subject. The trusted host callback
   must authenticate both the enrollment and the independent receipt, including
   provenance, signer identity, check results and current package. A JSON flag,
   ticket comment or a worker's own report is insufficient.
4. Under supervisor and writer locks, check that the predecessor and journal
   are unchanged. Call `issue` with the authenticated inputs. Persist the
   resulting exact grant and its immutable inputs before allowing effects.
   An unchanged project on the same runtime keeps its existing grant. Keep
   the full registry integrity and process checks during each scan.
5. Before each effect recompute the grant against the pinned runtime,
   project record and original handover snapshot. Compare it to the current
   installed grant. Fence stale writers and reconcile uncertain operations
   before doing new work. An altered input requires fresh verification.

The policy is a deterministic decision function. Installing it alone cannot
start a worker, modify permissions or activate a release. The operator supplies
the authenticated records and atomic installation. A review failure or a
missing receipt leaves the current authorization intact.
