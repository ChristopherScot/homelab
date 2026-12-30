# Garage

In-cluster S3. Three nodes, one per k8s node, every object on all three.
In-cluster clients talk to `http://garage.garage.svc.cluster.local:3900`
with the region `garage`. [Kaneo uploads](#kaneo-uploads) use the LAN
ingress so browsers can reach the bucket. See
[PERMISSIONS.md](PERMISSIONS.md) for how a consumer gets a key.

## Web UI

The [Garage console](https://garage.home.chrisscotmartin.com) manages
buckets, keys, grants, layout and objects. Keep every Ingress path behind
Authelia's admins-only two-factor rule. The UI forwards unhandled `/api`
requests with its admin token, and its object browser can use the seed
key to change or delete the workers' reference material.

### Idle shutdown

[KEDA](../garage-webui/scale-to-zero.yaml) runs zero or one UI pod.
After the last request leaves the one-minute rate window and transfers
finish, a 15-minute cooldown starts. Garage's three storage nodes stay
up. The next authenticated visit or API call waits up to 90 seconds for
the pod to become ready, then continues with the original request.

The LAN Ingress checks Authelia before waking the UI. The shared KEDA
interceptor also accepts requests from other pods, so the UI pod checks
the session again against the Garage hostname. A direct interceptor call
can wake the pod but still needs admin 2FA. The NetworkPolicy permits
only the LAN controller and the interceptor to reach the auth proxy.
The UI listens on loopback so even a process on the same node cannot
use the pod IP to reach the raw admin listener.

Check `kubectl -n garage get deploy,scaledobject,interceptorroute garage-webui`.
When idle, expect a 0/0 Deployment and a ready, inactive ScaledObject.
Open the console with an admin session to wake it. Health probes bypass
the interceptor so they cannot keep it awake.

To roll back idle shutdown, check that the KEDA operator is running so
it can finalize the ScaledObject. Reverting the change can briefly
interrupt the console as Argo removes the route and restores the pod.
Verify that one UI replica is ready and the Ingress points directly
to `garage-webui:80`. Storage stays online throughout.

### Approve the credential before the first merge

Use a reviewed checkout, the homelab kubectl context, Python 3 and a
current Vault CLI login. Garage must already be bootstrapped with the
`vault-garage` SecretStore. Preview the permission request offline with
`./bootstrap/provision.py garage-webui`. To approve and provision it, run

```sh
./bootstrap/provision.py garage-webui --apply
```

The command opens loopback port forwards to Vault and Garage in the
current context. It checks the existing Vault role, applies only the
[Garage read policy](../bootstrap/garage-vault-policy.hcl), and stores
the scoped token in `kv/garage/webui-admin-token` without displaying it.
It verifies the stored token against Garage. Reruns reuse the token and
repair scope drift. Use `--check` for read-only verification. CI never
needs operator credentials. Vault replaces an ACL policy as a whole,
so keep other Garage policy edits, including `vault-policies.sh`, out
of the approval window.

After merge the [UI application](../app-of-apps/apps/garage-webui.yaml)
shares Garage's namespace and follows [four sync waves](../garage-webui/webui.yaml).
The NetworkPolicy, auth proxy configuration and ExternalSecret come first.
External Secrets must project a nonempty token before the Services and
Deployment are applied. The KEDA route and scaler follow, then the
Ingress switches to the interceptor. A failed projection blocks only
the UI and retries automatically. The ExternalSecret warning can fire
after 15 minutes. Use `--check` to test authentication after a rebuild,
since a stale token can still be projected.

### Recover an interrupted approval or a rebuilt Garage

Garage returns the secret only at creation and cannot import it. The
command reserves a Vault KV version with a `pending` marker before minting
so two approvals cannot both issue a token. It uses compare-and-set again
for the final write.

1. Wait for any active run to finish, then run
   `./bootstrap/provision.py garage-webui --check`. If it passes, the
   write succeeded. If Vault or Garage is unavailable, restore access first.
2. If the check reports a token without a stored secret, compare its ID
   with `kubectl -n garage exec garage-node-0 -- /garage admin-token list`.
   Investigate duplicates or mismatches. Revoke only a confirmed orphan
   by its full ID with `kubectl -n garage exec -it garage-node-0 -- /garage admin-token delete ID`.
3. With no matching Garage token, repeat `--check` for the current Vault
   version. For a new path (version 0), run the normal approval. For a
   confirmed stale or pending version N, run
   `./bootstrap/provision.py garage-webui --apply --recover-version N`.
   A changed version or a matching Garage token stops recovery.

### Retire the console

Revoke the console token in Garage by verified ID first to stop further
admin API calls. The [object browser caches S3 credentials for an hour](https://github.com/khairul169/garage-webui/blob/1.1.0/backend/router/browse.go#L287-L325),
so shut down the UI pods promptly to end their access to bucket objects.

The root application leaves removed children running.
Remove `app-of-apps/apps/garage-webui.yaml`
and its checks in `garage/tests/manifests.sh` together. Once the root
syncs, run `kubectl -n argocd delete application garage-webui --wait=false`.
If a sync is still retrying, stop it with `argocd app terminate-op garage-webui`.
Wait for the finalizer to remove the UI resources. Verify the Ingress,
Deployment and projected Secret are gone and that
`kubectl -n garage get pods -l app=garage-webui` returns no pods.
Keep the `garage` application, namespace and SecretStore.

Delete the Vault value with `vault kv delete kv/garage/webui-admin-token`.
Remove the UI grants from `bootstrap/garage-vault-policy.hcl`, retain both
RPC grants and run `vault policy write garage bootstrap/garage-vault-policy.hcl`
in the logged-in Vault session. Retire the UI source, remaining UI tests
and the Garage hostname in Authelia together. Keep Authelia's rolling
strategy and mounted ConfigMap name together.

## Where the redundancy lives

Garage replicates; Longhorn does not. Each pod's two volumes are on
`longhorn-garage` - one replica, pinned to the pod's node - and the three
pods are forced onto three different nodes, each its own zone in the
layout. storageclass.yaml has the argument for why the replication is
Garage's and not Longhorn's. What it buys, by event:

| Event | What happens | Reads | Writes |
|---|---|---|---|
| One node (or its pod) down | Other two have quorum; the pod waits for its node | yes | yes |
| Two nodes down | Survivor has no quorum; `/health` fails, it leaves the Service | no | no |
| Whole-house power cut | All three restart, rediscover each other and resync | after rejoin | after rejoin |
| One node's disk lost | Node comes back as a stranger; re-admit it (below), Garage re-replicates | yes | yes |
| A fourth k8s node added | Existing volumes retain their host affinity; Garage remains on its original three nodes | yes | yes |

The first readiness probe waits 70 seconds for [peer discovery and
status exchange](https://github.com/deuxfleurs-org/garage/blob/v2.5.0/src/rpc/system.rs#L39-L40).
This delay worked in the rollout test. Slow discovery can take longer.
After a whole-house restart the pods start in parallel, so the delay applies once.

Both `metadata_fsync` and `data_fsync` are on, because the nodes share
one mains supply and "a node lost power" is usually all of them.

## Longhorn's own policies, and what they mean here

The volumes are in Longhorn's `default` recurring-job group: a daily
snapshot (keep 3) and a weekly backup to the NFS target on node2 (keep
4). That was left as is. For a replicated store the backup is a safety net
against the thing replication does not cover - an operator or a bug
deleting objects - not against hardware. Be clear about what a restore
is: three volumes restored from the same week's backups give Garage a
cluster whose tables merge (they are CRDTs) and whose blocks it
re-checks, which is recoverable but not a point-in-time. A bucket whose
contents cannot be re-created deserves an S3-level copy (rclone from the
bucket to the Synology, one copy, not three). Kaneo attachments currently
rely on weekly Longhorn backups. There is no separate S3 backup.

Single-replica strict-local volumes never rebuild, so the snapshot-chain
cost that longhorn-settings/config.yaml describes does not apply to them.

## Kaneo uploads

Kaneo works without storage. After the Garage rollout, wait for the
`garage-s3-tls` certificate in `garage` and the `garage-s3-kaneo-uploads`
ExternalSecret in `kaneo` to be Ready. Check that Reloader is running.
Run this from a trusted checkout with the homelab kubectl context and
a Vault login.

```sh
./bootstrap/provision.py kaneo-uploads --apply
```

This creates a private bucket and a read/write key for that bucket alone.
It uses the existing Kaneo policy and stores the pair at
`kv/kaneo/s3-uploads`. The key stays pending until Garage confirms the
grant. Repeat the command after an interruption to reuse the saved key.
Use `--check` to verify the key and its grant without making changes.

[External Secrets](../kaneo/externalsecret.yaml) checks Vault every
minute. Reloader rolls Kaneo when the Secret changes. Check
`/api/config` for `hasImageUploads: true` after the rollout.
Upload an image to a test ticket and open it again to confirm access.
To disable uploads, remove the optional `envFrom` from
[`kaneo/deployment.yaml`](../kaneo/deployment.yaml). Existing attachments will be
unavailable until storage is reconnected. Keep the bucket and key.

Kaneo signs a PUT URL for the browser. The [LAN ingress](s3-ingress.yaml)
sets CORS for Kaneo and routes the `/kaneo-uploads/` prefix.
Garage checks the signature and bucket grant on each request. Treat the
prefix as routing only.
[CoreDNS](../coredns-custom/configmap.yaml) sends Kaneo's own requests for
the same HTTPS host to the in-cluster controller.

Garage includes the signed URL even in HTTP error logs. We suppress
those logs across all buckets and disable ingress access logs. Treat
ingress error logs as sensitive. The [PodMonitor](podmonitor.yaml)
keeps the request counts, the error counts and the request durations.
In Grafana, check
`sum by (status_code) (increase(api_s3_error_counter[5m]))` for errors and
`histogram_quantile(0.99, sum by (le) (rate(api_s3_request_duration_bucket[5m])))`
for slow requests.

### After a rebuild or restore

- **Garage** — Restore the data before running `--apply`. On a fresh
  cluster the command can recreate the bucket and import the saved key.
  It cannot recover files. Postgres can contain newer attachment rows
  than the weekly Garage backup. Open recent attachments to check for
  missing files and recover those from their originals.
- **Kaneo namespace** — Reloader can miss the initial creation of a
  populated Secret. If the Secret has seven fields but uploads stay off,
  run `kubectl -n kaneo rollout restart deployment/kaneo` and check
  `/api/config` again.
- **Deleted Garage key** — Garage remembers deleted IDs and can refuse
  `ImportKey`. First confirm the deletion was accidental. Create a new
  `kaneo` key with only Read and Write on `kaneo-uploads`. Store its
  `access-key-id` and `pending-secret` together in a new version of
  `kv/kaneo/s3-uploads`. Run `--apply` to verify the grant before publishing
  the replacement. Preserve Vault history.

## Capacity

30Gi per node, which at `replication_factor 3` is 30Gi usable. Sized to
node2, which had 47Gi of Longhorn headroom when this was written. The
init script reads each node's capacity from its data PVC, so there is one
place it is declared. To grow a running cluster:

1. Expand all three `data-garage-node-N` PVCs (the class allows it).
2. For each node, `garage layout assign -c <new size> <node id>`, then
   the `garage layout apply --version N` that `garage layout show` prints.

Change the size in statefulset.yaml too, for the next fresh cluster: a
volumeClaimTemplate is only read when a PVC is created.

## Bringing it up (and the one-time move from the single node)

For [Kaneo uploads](#kaneo-uploads), run the separate provisioning
command after the layout is healthy. `garage-init.sh` leaves uploads optional.

Argo replaces the single-node StatefulSet and switches the `garage`
Service to the new pods when this PR merges. Perform this cutover while
an operator is available; clients cannot use the bucket until bootstrap
and restore finish.

1. Pause bucket writers. Preserve **all** objects from the existing
   `claude-reference` bucket outside the cluster and outside Git. Record
   the object keys, sizes and SHA-256 hashes of the downloaded contents.
   Confirm the download matches the live inventory before merging.
2. Confirm Vault's three ExternalSecrets are Ready and each node has
   room for 33Gi of new volumes. Retain `data-garage-0` and
   `meta-garage-0` throughout the migration.
3. Merge and wait for all three `garage-node` pods to run. They remain
   unready until `./bootstrap/garage-init.sh` assigns the layout. This
   script imports the existing consumer credentials from Vault-backed
   Kubernetes Secrets, so clients keep their current credentials.
4. Upload the preserved objects using the seed credential. Download the
   new bucket again and compare every key and SHA-256 hash with the
   pre-cutover snapshot. Job completion or an object count alone is not
   sufficient verification.
5. Verify the worker credential can read the reference material and
   cannot write; verify the seed credential can write and delete a test
   object. Confirm all three pods are Ready and Argo is Healthy/Synced,
   then resume writers.

Keep the original PVCs and the snapshot until a separate cleanup. If
cutover fails, revert the manifest change through Git, restore the
single-node StatefulSet against its retained PVCs, and confirm its
bucket before resuming consumers.

For a fresh installation with no existing bucket, initialize the layout
and use `claude-pods/worker/seed-reference-job.yaml` to populate it from
`home-claude-session-0`. Follow the [seeding procedure](../claude-pods/worker/README.md#seeding-the-bucket).
Stop interactive workspace 0 and check for other mounts first. Verify
all four source directories before mirroring. The seed Job uses `--delete`
and skips missing directories.

## Re-admitting a node after its disk was lost

A node's identity is a key pair on its `meta` volume. A fresh volume is a
new node with a new id, and the old id is still in the layout. From any
pod:

```sh
garage status                        # new id appears with NO ROLE ASSIGNED,
                                     # old id under FAILED NODES
garage layout assign -z <k8s node> -c <size of its data PVC> --replace <old id> <new id>
garage layout show                   # prints the apply command
garage layout apply --version N
```

Garage then copies that node's share from the other two. Nothing else
changes: the bucket, keys and grants live in the replicated tables.

## Tests

- `tests/manifests.sh` - the invariants above, against the committed
  files. Runs in CI.
- `tests/cluster-smoke.sh` - the same manifests rendered into a scratch
  namespace with small volumes: three nodes on three k8s nodes, replicas
  on the right nodes, `garage-init.sh` lays it out, an S3 round trip
  with the RO/RW split, then each peer is removed in turn and every
  surviving pair reads existing objects and accepts new writes. Finally
  all pods restart on their original hosts. Set `GARAGE_SMOKE_RUN=1` to
  run; SKIPs in CI. These are Garage peer failures, not host shutdowns.
- `tests/bootstrap.sh` exercises cluster bootstrap and UI provisioning
  with stateful substitutes, including interrupted writes, conflicting
  approvals, failed lookups, credential mismatches and reruns. Runs in CI.
