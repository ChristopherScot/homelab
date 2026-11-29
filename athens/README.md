# athens

A read-through Go module proxy for the cluster, at
`http://athens.athens.svc.cluster.local:3000`. Point a client at it with
`GOPROXY=http://athens.athens.svc.cluster.local:3000`. It fetches from
proxy.golang.org on a miss and keeps every module version in the Garage
bucket `go-modules`, so each version crosses the uplink once for every pod.
Module versions never change, so there is nothing to expire.

It also proxies the checksum database (`/sumdb/sum.golang.org/...`), so a
client verifying `go.sum` with the default `GOSUMDB` does not leave the
cluster either. Private modules are not its business: set `GOPRIVATE` for
those, and the client fetches them directly with its own credentials.

## Configuration

The public `gomods/athens` image, configured by env. Athens's S3 backend reads
`AWS_REGION` and `AWS_ENDPOINT`, not the `AWS_DEFAULT_REGION` and
`AWS_ENDPOINT_URL` the shared Garage secret carries, so those two are set on
the Deployment along with `AWS_FORCE_PATH_STYLE`. The Service is named
`athens`, so service links are off: they would inject
`ATHENS_PORT=tcp://...`, which Athens reads as its listen port (the same
collision that crashed Verdaccio).

## Credentials

Key `athens`, RW on `go-modules`, held at `kv/garage/s3-go-modules` and
projected as `garage-s3-go-modules`. See `garage/PERMISSIONS.md`; the bucket,
key and grant are declared in `bootstrap/garage-init.sh` and the Vault role in
`bootstrap/vault-policies.sh`.

## First deploy

1. Merge. Argo creates the namespace; the pod waits on its ExternalSecret.
2. `GARAGE_KEY_GO_SECRET= ./bootstrap/garage-init.sh` mints the key (the others
   are imported as usual); put the printed values in
   `vault kv put kv/garage/s3-go-modules access-key-id=GK... secret-access-key=...`.
3. Re-run `./bootstrap/vault-policies.sh --garage-only` for the role.
4. Check the ExternalSecret is `SecretSynced`, the pod is Ready (`/readyz`
   lists the bucket), and a `go mod download` through it leaves objects in
   the bucket.
