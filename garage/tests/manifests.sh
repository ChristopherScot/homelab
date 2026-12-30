#!/usr/bin/env bash
# The invariants that make three Garage nodes survive one k8s node going
# away, checked against the committed manifests. Each is something a
# reasonable edit could undo without any error at apply time: a replica
# count, a storage class, a probe path, a name that two files must agree
# on. Argo would apply the result happily and the loss would show up as
# an outage months later.
#
# Needs yq (mikefarah v4), jq and Python 3. Run: garage/tests/manifests.sh
set -uo pipefail

here=$(cd "$(dirname "$0")" && pwd)
dir="$here/.."
fails=0

fail() { echo "FAIL: $*"; fails=$((fails + 1)); }
expect() { # <description> <actual> <expected>
  if [ "$2" = "$3" ]; then echo "ok   $1"; else fail "$1: got '$2', want '$3'"; fi
}
# yq over a multi-document file, selecting one kind (and optionally name).
# No `//` defaults in an expression: on some yq versions the literal is
# emitted once per document the select dropped. A missing field reads
# as "null"; compare with that, or with has().
q() { # <file> <kind> <expr> [name]
  local f="$dir/$1" kind="$2" expr="$3" name="${4:-}"
  if [ -n "$name" ]; then
    yq -r "select(.kind == \"$kind\" and .metadata.name == \"$name\") | $expr" "$f"
  else
    yq -r "select(.kind == \"$kind\") | $expr" "$f"
  fi
}

# Locally a missing yq is a skip that says so. In CI it is a failure: this
# is the only one of the garage tests CI can run, and a green run that
# checked nothing is worse than a red one.
command -v yq >/dev/null 2>&1 || {
  echo "SKIP: yq not installed - manifests were NOT checked"
  [ -z "${CI:-}" ] || { echo "FAIL: CI must have yq"; exit 1; }
  exit 0
}

sts=statefulset.yaml
cm=configmap.yaml
toml="$(q $cm ConfigMap '.data["garage.toml"]')"
tomlval() { # <key> -> value, quotes stripped
  printf '%s\n' "$toml" | sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*\"\{0,1\}\([^\"]*\)\"\{0,1\}.*/\1/p" | head -1
}

# --- redundancy ---------------------------------------------------------
expect "three garage nodes" "$(q $sts StatefulSet .spec.replicas)" 3
expect "garage replicates three times" "$(tomlval replication_factor)" 3
expect "consistent mode (no stale reads below quorum)" "$(tomlval consistency_mode)" consistent
expect "pods start in parallel (Ready needs quorum, so ordered would deadlock)" \
  "$(q $sts StatefulSet .spec.podManagementPolicy)" Parallel
expect "one pod per k8s node, as a hard rule" \
  "$(q $sts StatefulSet '.spec.template.spec.affinity.podAntiAffinity.requiredDuringSchedulingIgnoredDuringExecution[0].topologyKey')" \
  kubernetes.io/hostname
expect "anti-affinity selects the garage pods themselves" \
  "$(q $sts StatefulSet '.spec.template.spec.affinity.podAntiAffinity.requiredDuringSchedulingIgnoredDuringExecution[0].labelSelector.matchLabels.app')" \
  "$(q $sts StatefulSet '.spec.template.metadata.labels.app')"
expect "a drain may take at most one node" "$(q $sts PodDisruptionBudget .spec.maxUnavailable)" 1
expect "PDB covers the garage pods" \
  "$(q $sts PodDisruptionBudget .spec.selector.matchLabels.app)" \
  "$(q $sts StatefulSet '.spec.template.metadata.labels.app')"
expect "fsync metadata (nodes share one mains supply)" "$(tomlval metadata_fsync)" true
expect "fsync data" "$(tomlval data_fsync)" true

# --- where the redundancy lives: Garage, not Longhorn ---------------------
sc="$(q storageclass.yaml StorageClass .metadata.name)"
expect "storage class: one Longhorn replica" "$(q storageclass.yaml StorageClass '.parameters.numberOfReplicas')" 1
expect "storage class: replica pinned to the pod's node" "$(q storageclass.yaml StorageClass '.parameters.dataLocality')" strict-local
expect "storage class: bind after scheduling (strict-local needs the node first)" \
  "$(q storageclass.yaml StorageClass .volumeBindingMode)" WaitForFirstConsumer
for vol in meta data; do
  expect "$vol volume uses $sc" \
    "$(q $sts StatefulSet ".spec.volumeClaimTemplates[] | select(.metadata.name == \"$vol\") | .spec.storageClassName")" "$sc"
done

# --- the init script names what the manifests name -----------------------
init="$dir/../bootstrap/garage-init.sh"
expect "init script default StatefulSet name" \
  "$(sed -n 's/^STS="\${GARAGE_STS:-\(.*\)}"$/\1/p' "$init")" "$(q $sts StatefulSet .metadata.name)"
expect "init script reads each node's capacity from a PVC (the one declaration)" \
  "$(grep -c '{.status.capacity.storage}' "$init")" 1
expect "an exported empty GARAGE_KEY_*_SECRET disables import on every key (cluster-smoke.sh relies on it)" \
  "$(grep -c '^KEY_[A-Z]*_SECRET="\${GARAGE_KEY_[A-Z]*_SECRET-' "$init")" \
  "$(grep -c '^KEY_[A-Z]*_SECRET=' "$init")"

# --- readiness is garage's own health, and the S3 Service follows it -----
expect "recheck the signed URL log filter and discovery delay on Garage upgrades" \
  "$(q $sts StatefulSet '.spec.template.spec.containers[0].image')" dxflrs/garage:v2.5.0
expect "allow one discovery cycle and status exchange before the next replacement" \
  "$(q $sts StatefulSet '.spec.template.spec.containers[0].readinessProbe.initialDelaySeconds >= 70')" true
expect "readiness probes /health" \
  "$(q $sts StatefulSet '.spec.template.spec.containers[0].readinessProbe.httpGet.path')" /health
expect "readiness probes the admin port" \
  "$(q $sts StatefulSet '.spec.template.spec.containers[0].readinessProbe.httpGet.port')" admin
expect "liveness does NOT use /health (quorum loss is not fixed by a restart)" \
  "$(q $sts StatefulSet '.spec.template.spec.containers[0].livenessProbe | has("httpGet")')" false
expect "S3 Service selects the garage pods" \
  "$(q $cm Service .spec.selector.app garage)" "$(q $sts StatefulSet '.spec.template.metadata.labels.app')"
expect "the S3 Service is still called garage" "$(q $cm Service .metadata.name garage)" garage
expect "secrets.yaml projects the endpoint URL into both S3 Secrets" \
  "$(grep -c AWS_ENDPOINT_URL "$dir/secrets.yaml")" 2
expect "no endpoint URL in secrets.yaml names anything else" \
  "$(grep AWS_ENDPOINT_URL "$dir/secrets.yaml" | grep -vc 'http://garage.garage.svc.cluster.local:3900')" 0
expect "headless Service is the StatefulSet's serviceName" \
  "$(q $cm Service .metadata.name garage-node)" "$(q $sts StatefulSet .spec.serviceName)"
expect "headless Service is headless" "$(q $cm Service .spec.clusterIP garage-node)" None

# --- peer discovery: config, RBAC and CRD name the same things -----------
expect "discovery namespace is the garage namespace" "$(tomlval namespace)" "$(q $sts StatefulSet .metadata.namespace)"
expect "discovery service_name is the headless Service" "$(tomlval service_name)" "$(q $cm Service .metadata.name garage-node)"
expect "garage does not create the CRD itself" "$(tomlval skip_crd)" true
expect "the CRD is committed instead" "$(q crd.yaml CustomResourceDefinition .metadata.name)" garagenodes.deuxfleurs.fr
expect "Role grants the GarageNode resource" "$(q rbac.yaml Role '.rules[0].resources[0]')" "$(q crd.yaml CustomResourceDefinition .spec.names.plural)"
expect "Role grants the CRD's group" "$(q rbac.yaml Role '.rules[0].apiGroups[0]')" "$(q crd.yaml CustomResourceDefinition .spec.group)"
expect "pods run as the bound ServiceAccount" \
  "$(q $sts StatefulSet .spec.template.spec.serviceAccountName)" "$(q rbac.yaml RoleBinding '.subjects[0].name')"
expect "no static rpc_public_addr (three pods share one file)" "$(tomlval rpc_public_addr)" ""

# --- the web UI: everything behind Authelia, a token that cannot widen itself
ui=../garage-webui/webui.yaml
scale=../garage-webui/scale-to-zero.yaml
ui_app=../app-of-apps/apps/garage-webui.yaml
expect "UI sync failures stay separate from storage" "$(q "$ui_app" Application .spec.source.path)" garage-webui
expect "UI reuses the storage namespace" "$(q "$ui_app" Application .spec.destination.namespace)" garage
expect "failed syncs retry when provisioning catches up" "$(q "$ui_app" Application .spec.syncPolicy.retry.limit)" -1
for resource in NetworkPolicy:0 ExternalSecret:0 Deployment:1 Service:1 Ingress:3; do
  expect "sync order for ${resource%:*}" \
    "$(q "$ui" "${resource%:*}" '.metadata.annotations["argocd.argoproj.io/sync-wave"]')" "${resource#*:}"
done
for resource in ConfigMap:0 Service:1 InterceptorRoute:2 ScaledObject:2; do
  expect "scale-to-zero sync order for ${resource%:*}" \
    "$(q "$scale" "${resource%:*}" '.metadata.annotations["argocd.argoproj.io/sync-wave"]')" "${resource#*:}"
done
expect "the network policy covers only the console pods" \
  "$(q "$ui" NetworkPolicy .spec.podSelector.matchLabels.app)" "$(q "$ui" Deployment .spec.template.metadata.labels.app)"
expect "only the LAN controller and KEDA interceptor can reach the auth proxy" \
  "$(yq -o=json 'select(.kind == "NetworkPolicy") | .spec.ingress' "$dir/$ui" | jq -r '
    def peer($ns; $instance; $component; $port):
      (.from | length == 1) and
      .from[0].namespaceSelector.matchLabels["kubernetes.io/metadata.name"] == $ns and
      .from[0].podSelector.matchLabels["app.kubernetes.io/instance"] == $instance and
      .from[0].podSelector.matchLabels["app.kubernetes.io/component"] == $component and
      .ports == [{"protocol":"TCP","port":$port}];
    length == 2 and any(.[]; peer("ingress-nginx"; "ingress-nginx"; "controller"; "http"))
      and any(.[]; peer("keda"; "keda-add-ons-http"; "interceptor"; 8080))')" true
webui_env() { # <name> <expr> -> the Deployment's env var, as yq
  q $ui Deployment ".spec.template.spec.containers[0].env[] | select(.name == \"$1\") | $2"
}
expect "exactly one Ingress for the UI (no ungated /api next to the gated one)" \
  "$(q $ui Ingress .metadata.name | wc -l | tr -d ' ')" 1
expect "the Ingress covers every path" "$(q $ui Ingress '.spec.rules[0].http.paths | map(.path + " " + .pathType) | join(",")')" "/ Prefix"
expect "the Ingress asks Authelia first" \
  "$(q $ui Ingress '.metadata.annotations["nginx.ingress.kubernetes.io/auth-url"]')" \
  http://authelia.authelia.svc.cluster.local/api/verify
expect "the Ingress sends the browser to Authelia's login" \
  "$(q $ui Ingress '.metadata.annotations["nginx.ingress.kubernetes.io/auth-signin"] | sub("\\?.*"; "")')" \
  https://auth.home.chrisscotmartin.com/
expect "uploads are not capped at ingress-nginx's 1m default" \
  "$(q $ui Ingress '.metadata.annotations["nginx.ingress.kubernetes.io/proxy-body-size"]' | grep -cvE '^(null|1m)?$')" 1
host="$(q $ui Ingress '.spec.rules[0].host')"
expect "the Ingress sends authenticated requests through the wake service" \
  "$(q $ui Ingress '.spec.rules[0].http.paths[0].backend.service | .name + ":" + (.port.number | tostring)')" \
  "$(q $scale Service .metadata.name):8080"
expect "the wake service points at the shared interceptor" \
  "$(q $scale Service .spec.externalName)" keda-add-ons-http-interceptor-proxy.keda.svc.cluster.local
expect "one route covers the entire host, including cold API writes" \
  "$(q $scale InterceptorRoute '.spec.rules[] | .hosts[] + " " + .paths[].value')" "$host /"
expect "cold requests wait in a bounded queue without an HTML placeholder" \
  "$(q $scale InterceptorRoute '.spec.coldStart' | yq '.maxPendingRequests > 0 and (has("placeholder") | not)')" true
readiness="$(q $scale InterceptorRoute .spec.timeouts.readiness)"
expect "both upload and response timeouts cover the cold start" \
  "$(yq -o=json 'select(.kind == "Ingress") | .metadata.annotations' "$dir/$ui" | jq -r --arg wait "${readiness%s}" '
    all([.["nginx.ingress.kubernetes.io/proxy-send-timeout"], .["nginx.ingress.kubernetes.io/proxy-read-timeout"]][];
        tonumber > ($wait | tonumber))')" true
expect "the interceptor targets the UI Service" \
  "$(q $scale InterceptorRoute '.spec.target | .service + ":" + (.port | tostring)')" \
  "$(q $ui Service .metadata.name):$(q $ui Service '.spec.ports[0].port')"
expect "the Service exposes only the auth proxy" "$(q $ui Service '.spec.ports[].targetPort')" http
expect "the allowed port belongs to the auth proxy, never the raw admin listener" \
  "$(q $ui Deployment '.spec.template.spec.containers[] | select(.name == "auth-proxy") | .ports[] | .name + ":" + (.containerPort | tostring)')" http:8080
expect "the raw admin listener is unreachable on the pod IP" "$(webui_env HOST .value)" 127.0.0.1
expect "both UI probes use loopback inside the container" \
  "$(q $ui Deployment '.spec.template.spec.containers[0] | (.livenessProbe, .readinessProbe) | .exec.command[-1]' | grep -Fxc 'http://127.0.0.1:3909/')" 2
proxy="$(q $scale ConfigMap '.data["nginx.conf"]')"
expect "the proxy requires Authelia even on direct KEDA calls" \
  "$(grep -Fc 'auth_request /_authelia;' <<<"$proxy")" 1
expect "the auth check pins the Garage host and drops caller-supplied headers" \
  "$(grep -Fc -e "proxy_set_header X-Original-URL https://$host\$request_uri;" -e 'proxy_pass_request_headers off;' <<<"$proxy")" 2
expect "Argo leaves the replica count to KEDA" "$(q $ui Deployment '.spec | has("replicas")')" false
expect "KEDA scales only the UI, with Seerr's idle period" \
  "$(q $scale ScaledObject '.spec' | yq '[.scaleTargetRef.kind, .scaleTargetRef.name, .minReplicaCount, .maxReplicaCount, .initialCooldownPeriod, .cooldownPeriod] | join(" ")')" \
  "Deployment $(q $ui Deployment .metadata.name) 0 1 900 900"
expect "the scaler watches the route that serves the UI" \
  "$(q $scale ScaledObject '.spec.triggers[].metadata.interceptorRoute')" "$(q $scale InterceptorRoute .metadata.name)"
expect "Authelia mounts the ConfigMap with the Garage rule" \
  "$(q ../authelia/deployment.yaml Deployment '.spec.template.spec.volumes[] | select(.name == "config") | .configMap.name' authelia)" \
  "$(q ../authelia/configmap.yaml ConfigMap .metadata.name)"
expect "Authelia has a rule for the host (default policy is deny)" \
  "$(grep -c -- "- $host\$" "$dir/../authelia/configmap.yaml")" 1
expect "the admin API URL is the garage Service's admin port" \
  "$(webui_env API_BASE_URL .value)" "http://garage.garage.svc.cluster.local:$(q $cm Service '.spec.ports[] | select(.name == "admin") | .port' garage)"
expect "the S3 URL is the garage Service's S3 port" \
  "$(webui_env S3_ENDPOINT_URL .value)" "http://garage.garage.svc.cluster.local:$(q $cm Service '.spec.ports[] | select(.name == "s3") | .port' garage)"
expect "the S3 region is garage.toml's" "$(webui_env S3_REGION .value)" "$(tomlval s3_region)"
expect "the token env reads the Secret the ExternalSecret projects" \
  "$(webui_env API_ADMIN_KEY .valueFrom.secretKeyRef.name)" "$(q $ui ExternalSecret .spec.target.name)"
expect "UI uses the Garage SecretStore" "$(q $ui ExternalSecret .spec.secretStoreRef.name)" \
  "$(q secrets.yaml SecretStore .metadata.name)"
expect "the ExternalSecret rejects a blank API_ADMIN_KEY" \
  "$(q $ui ExternalSecret ".spec.target.template.data[\"$(webui_env API_ADMIN_KEY .valueFrom.secretKeyRef.key)\"]" | grep -c 'fail ')" 1
plan="$(python3 "$dir/../bootstrap/provision.py" garage-webui)" || exit 1
vault_path="$(q $ui ExternalSecret '.spec.data[0].remoteRef.key')"
expect "the operator provisions the path and field the UI consumes" \
  "$(jq -r '.vault_path + " " + .field' <<<"$plan")" "$vault_path $(q $ui ExternalSecret '.spec.data[0].remoteRef.property')"
expect "the policy belongs to the role the store uses" "$(jq -r .policy <<<"$plan")" \
  "$(q secrets.yaml SecretStore .spec.provider.vault.auth.kubernetes.role)"
expect "the Garage policy grants read access to that path" \
  "$(jq -r '.grants[]' <<<"$plan" | grep -Fc "path \"kv/data/$vault_path\"")" 1
scope="$(jq -r '.scope[]' <<<"$plan" | sort -u)"
expect "the token's scope cannot mint or widen a token (that would equal *)" \
  "$(printf '%s\n' "$scope" | grep -cE 'AdminToken|^\*$')" 0
expect "the scope list still has the 22 calls counted from the 1.1.0 source (re-check it if this changes)" \
  "$(printf '%s\n' "$scope" | grep -c .)" 22
expect "the image is the version the scope was counted from (bump it: re-check the declared scope, then this)" \
  "$(q $ui Deployment '.spec.template.spec.containers[0].image')" khairul169/garage-webui:1.1.0

# --- browser uploads: Kaneo signs URLs for the S3 Ingress
s3="s3-ingress.yaml"
kdep=../kaneo/deployment.yaml
kes=../kaneo/externalsecret.yaml
upload_secret=garage-s3-kaneo-uploads
plan="$(python3 "$dir/../bootstrap/provision.py" kaneo-uploads)" || exit 1
template="$(q "$kes" ExternalSecret '.spec.target.template.templateFrom[0].literal' "$upload_secret")"
expect "an absent Vault path still creates the Secret for Reloader" \
  "$(q "$kes" ExternalSecret .spec.target.deletionPolicy "$upload_secret")" Merge
expect "the template reads the published Vault pair, never pending-secret" \
  "$(sed -n 's/.*index \. "\([^"]*\)".*/\1/p' <<<"$template" | sort | paste -sd ' ' -)" \
  "$(jq -r '.fields | sort | join(" ")' <<<"$plan")"
# The template only interpolates the credentials. Read its literal settings.
upload_setting() { sed -n "s/^$1: \"\(.*\)\"$/\1/p" <<<"$template"; }
s3_host="$(q $s3 Ingress '.spec.rules[0].host')"
expect "signed URLs stay out of ingress access logs" \
  "$(q $s3 Ingress '.metadata.annotations["nginx.ingress.kubernetes.io/enable-access-log"]')" false
garage_log="$(q $sts StatefulSet '.spec.template.spec.containers[0].env[] | select(.name == "RUST_LOG").value')"
expect "Garage suppresses its full-URI request logger" \
  "$(grep -c 'garage_api_common::generic_server=error' <<<"$garage_log")" 1
expect "Kaneo signs upload URLs for the host the S3 Ingress serves" \
  "$(upload_setting S3_ENDPOINT)" "https://$s3_host"
expect "the S3 Ingress has a certificate for that host" "$(q $s3 Ingress '.spec.tls[0].hosts[0]')" "$s3_host"
expect "the S3 Ingress is on the LAN controller, like the console" \
  "$(q $s3 Ingress .spec.ingressClassName)" "$(q $ui Ingress .spec.ingressClassName)"
expect "the S3 Ingress reaches the garage Service's S3 port" \
  "$(q $s3 Ingress '.spec.rules[0].http.paths[0].backend.service | .name + ":" + .port.name')" \
  "$(q $cm Service .metadata.name garage):s3"
expect "the LAN ingress declares just the path-style uploads prefix" \
  "$(q $s3 Ingress '.spec.rules[0].http.paths | map(.path + " " + .pathType) | join(",")')" \
  "/$(upload_setting S3_BUCKET)/ Prefix"
expect "Kaneo uses path-style URLs, which that path rule assumes" "$(upload_setting S3_FORCE_PATH_STYLE)" true
expect "no Authelia on the S3 Ingress (the signed URL is the credential; a login redirect breaks the PUT)" \
  "$(q $s3 Ingress '.metadata.annotations | has("nginx.ingress.kubernetes.io/auth-url")')" false
expect "CORS is on and admits exactly Kaneo's origin" \
  "$(q $s3 Ingress '.metadata.annotations | .["nginx.ingress.kubernetes.io/enable-cors"] + " " + .["nginx.ingress.kubernetes.io/cors-allow-origin"]')" \
  "true $(q "$kdep" Deployment '.spec.template.spec.containers[0].env[] | select(.name == "KANEO_CLIENT_URL").value')"
expect "CORS admits the PUT the browser makes" \
  "$(q $s3 Ingress '.metadata.annotations["nginx.ingress.kubernetes.io/cors-allow-methods"]' | grep -cw PUT)" 1
body="$(q $s3 Ingress '.metadata.annotations["nginx.ingress.kubernetes.io/proxy-body-size"]')"
expect "the S3 Ingress admits exactly what Kaneo admits (nginx's m is MiB)" \
  "$(( ${body%m} * 1024 * 1024 ))" "$(upload_setting S3_MAX_IMAGE_UPLOAD_BYTES)"
expect "Kaneo names garage.toml's region" "$(upload_setting S3_REGION)" "$(tomlval s3_region)"
# Removing envFrom is the rollback for uploads.
if [ "$(q "$kdep" Deployment '.spec.template.spec.containers[0] | has("envFrom")')" = true ]; then
  expect "an absent S3 secret cannot prevent startup" \
    "$(q "$kdep" Deployment '.spec.template.spec.containers[0].envFrom[].secretRef | select(.optional == true).name')" \
    "$(q "$kes" ExternalSecret .spec.target.name "$upload_secret")"
fi
expect "Kaneo has no unconditional S3 settings" \
  "$(q "$kdep" Deployment '.spec.template.spec.containers[0].env[].name' | grep -c '^S3_')" 0
expect "Kaneo keeps the old pod available through a rollout" \
  "$(q "$kdep" Deployment '.spec.strategy.rollingUpdate.maxUnavailable')" 0
expect "Kaneo runs the reviewed version (the old pod stays in service while the new pod runs migrations: check that the old version works with the new schema, then change this)" \
  "$(q ../kaneo/kustomization.yaml Kustomization '.images[] | select(.name == "ghcr.io/usekaneo/kaneo") | .newTag')" 2.48.0
expect "the operator provisions Kaneo's bucket and Vault path" \
  "$(jq -r '.bucket + " " + .vault_path' <<<"$plan")" \
  "$(upload_setting S3_BUCKET) $(q "$kes" ExternalSecret '.spec.dataFrom[0].extract.key' "$upload_secret")"
dns="$(q ../coredns-custom/configmap.yaml ConfigMap '.data["garage-s3.server"]')"
expect "in-cluster lookups of the S3 host land on the LAN controller (Kaneo's API verifies uploads through it)" \
  "$(grep -c "rewrite name $s3_host ingress-nginx-controller.ingress-nginx.svc.cluster.local" <<<"$dns")" 1
expect "and CoreDNS answers for that host (the zone line, not just the rewrite)" \
  "$(grep -c "^$s3_host:53 {" <<<"$dns")" 1

if [ "$fails" -gt 0 ]; then echo "FAIL: $fails invariant(s) broken"; exit 1; fi
echo "PASS: garage manifests keep their redundancy invariants"
