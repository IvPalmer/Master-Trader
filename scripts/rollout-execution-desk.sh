#!/usr/bin/env bash
# One-time operator rollout for #294. Run as ubuntu on the VPS, never unattended.
set -euo pipefail
base=8dfa32246f5e6fb4461826a0a84c9fafe700b032
host=/home/ubuntu/master-trader
stack=/etc/dokploy/compose/compose-bypass-mobile-port-fbk1m6/code
compose=(docker compose -p compose-bypass-mobile-port-fbk1m6 -f "$stack/ft_userdata/docker-compose.prod.yml")
check_bot() {
  docker exec -i "$1" python - "$2" "$3" <<'PY'
import base64, json, os, sys, urllib.request
def env(k):
    return os.environ["FREQTRADE__API_SERVER__" + k]
auth = base64.b64encode((env("USERNAME")+":"+env("PASSWORD")).encode()).decode()
def get(path):
    req=urllib.request.Request("http://127.0.0.1:8080/api/v1/"+path,headers={"Authorization":"Basic "+auth})
    with urllib.request.urlopen(req,timeout=8) as response:
        return json.load(response)
config=get("show_config")
if config["state"]!="running" or config["dry_run"] is not (sys.argv[1]=="paper"):
    sys.exit("unexpected state or mode")
positions=get("status")
if not isinstance(positions,list) or (sys.argv[2]=="flat" and positions):
    sys.exit("flat book required before recreation")
print(config["strategy"],sys.argv[1],config["state"],len(positions),"open")
PY
}
check_breaker() {
  docker exec -i ft-metrics-exporter python - <<'PY'
import json, time, sys
h=json.load(open("/state/account_health.json"))
peak=json.load(open("/state/portfolio_peak.json"))
if not (0<=time.time()-h["observed_at"]<180 and h["breaker_complete"] is True
        and h["breaker_triggered"] is False and peak["triggered"] is False):
    sys.exit("breaker or incomplete observation; stop rollout")
PY
}
preflight() {
  check_breaker
  check_bot ft-funding-fade live flat
  check_bot ft-keltner-bounce live flat
  check_bot ft-short-keltner-hl-live paper flat
  systemctl --user is-active --quiet upbit-fade-forward.service
  systemctl --user is-active --quiet news-archive.service
}
recreate() {
  check_breaker
  check_bot "$1" "$2" flat
  "${compose[@]}" up -d --no-deps --force-recreate --wait --wait-timeout 300 "$3"
  check_bot "$1" "$2" verify
}
verify_desk() {
  docker exec -i ft-dashboard python - <<'PY'
import json,sys,urllib.request
s=json.load(urllib.request.urlopen("http://127.0.0.1:8000/api/state",timeout=10))
if (s.get("krw_paper") or {}).get("status")!="monitoring":
    sys.exit("waiting for paper heartbeat and fresh market snapshot")
for k in ("fundingfade","keltner","short-keltner-hl"):
    b=s["bots"].get(k,{})
    if not b.get("reachable") or not (b.get("readiness") or {}).get("entry_window"):
        sys.exit("waiting for entry metrics: "+k)
print("Verified paper heartbeat, market snapshot and three entry windows")
PY
}
case "${1:-}" in
  --check) preflight; exit ;;
  --verify) check_breaker; verify_desk; exit ;;
  --apply) ;;
  *) echo "Use --check, --verify or --apply RELEASE_SHA"; exit 2 ;;
esac
release=${2:?full vps-deploy SHA required}
[[ "$release" =~ ^[a-f0-9]{40}$ ]]
preflight
for repo in "$host" "$stack"; do
  gitcmd=(git -C "$repo")
  if [[ "$repo" == "$stack" ]]; then gitcmd=(sudo git -C "$repo"); fi
  [[ $("${gitcmd[@]}" branch --show-current) == vps-deploy ]]
  "${gitcmd[@]}" diff --quiet HEAD --
  head=$("${gitcmd[@]}" rev-parse HEAD)
  [[ "$head" == "$base" || "$head" == "$release" ]]
  "${gitcmd[@]}" fetch origin vps-deploy
  [[ $("${gitcmd[@]}" rev-parse FETCH_HEAD) == "$release" ]]
  "${gitcmd[@]}" merge --ff-only "$release"
done
cd "$stack/ft_userdata"
"${compose[@]}" config --quiet
"${compose[@]}" build ft-dashboard
mkdir -p -m 700 "$HOME/.local/state/master-trader/krw-open-paper/public"
systemctl --user link "$host/research/upbit_fade_forward/krw-open-paper.service"
systemctl --user daemon-reload
systemctl --user enable --now krw-open-paper.service
systemctl --user is-active --quiet krw-open-paper.service
"${compose[@]}" up -d --no-deps --force-recreate --wait --wait-timeout 180 ft-dashboard
recreate ft-short-keltner-hl-live paper ft-short-keltner-hl-live
recreate ft-keltner-bounce live keltnerbouncev1
recreate ft-funding-fade live fundingfadev1
for attempt in {1..12}; do
  if verify_desk; then check_breaker; exit 0; fi
  sleep 10
done
exit 1
