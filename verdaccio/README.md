# verdaccio

A read-through npm cache for the cluster, at
`http://verdaccio.verdaccio.svc.cluster.local:4873`. It proxies
registry.npmjs.org and keeps every tarball and packument it fetches in the
Garage bucket `npm-cache` (prefix `verdaccio/`), so each package crosses the
uplink once for every pod, and a pod restart loses nothing. Publishing is
disabled; it is a cache, not a registry.

Scoped registries a project configures for itself (the app repo's
`@fortawesome` scope) bypass it, because a scope's own `npmRegistryServer`
outranks the default registry.

## Image

`ghcr.io/christopherscot/verdaccio`: the official `verdaccio/verdaccio` image
plus the `verdaccio-aws-s3-storage` plugin, built by
`.github/workflows/verdaccio-image.yml` and digest-pinned by the image
updater. The package must be public: nothing in the namespace holds a ghcr
pull secret, and the image contains only public software.

## Storage

The plugin keeps its registry database (package list, secret) as one object,
`verdaccio/verdaccio-s3-db.json`, when `dynamoTableName: none`. On a fresh
bucket the plugin crashes at startup instead of creating it (an unawaited
HeadObject rethrows the 404), so the `seed-registry-db` init container
creates it when missing, using the AWS SDK the plugin ships with.

## Credentials

Key `verdaccio`, RW on `npm-cache`, held at `kv/garage/s3-npm-cache` and
projected as `garage-s3-npm-cache`. See `garage/PERMISSIONS.md`; the bucket,
key and grant are declared in `bootstrap/garage-init.sh` and the Vault role in
`bootstrap/vault-policies.sh`.

## First deploy

1. Merge. Argo creates the namespace; the pod waits on its ExternalSecret.
2. Make the `verdaccio` ghcr package public once the image workflow has
   pushed it.
3. Mint the key and seed Vault, importing the existing keys as usual:
   `GARAGE_KEY_NPM_SECRET= ./bootstrap/garage-init.sh`, then
   `vault kv put kv/garage/s3-npm-cache access-key-id=GK... secret-access-key=...`
   with the values it prints once.
4. Re-run `./bootstrap/vault-policies.sh --garage-only` for the role.
5. Check: `kubectl -n verdaccio get externalsecret` is `SecretSynced`, the pod
   is Ready, and an install through the registry leaves objects in the bucket.
