# shellcheck shell=bash
# agent-dispatch-poll: dispatch unblocked open issues carrying TRIGGER_LABEL
# asynchronously into free orb slots.
#
# Environment (set by the NixOS module):
#   REPOSITORIES, TRIGGER_LABEL, ORB_SLOTS_JSON, DISPATCH_HELPERS,
#   DISPATCH_ONCE_BIN

unit_active() {
  case "$(systemctl is-active "$1" 2>/dev/null || true)" in
  active | activating | deactivating | reloading | refreshing) return 0 ;;
  *) return 1 ;;
  esac
}

read -ra repos <<<"${REPOSITORIES:-}"
if ((${#repos[@]} == 0)); then
  echo "agent-dispatch-poll: no repositories configured"
  exit 0
fi

orbs_json=$(mktemp)
trap 'rm -f "$orbs_json"' EXIT

max_slots=$(jq -r 'keys | map(tonumber) | max' "$ORB_SLOTS_JSON")
orb list --json >"$orbs_json"

free_slot_args=(--max-slots "$max_slots" --orbs-json-file "$orbs_json")
while read -r active_unit _; do
  if [[ -n "$active_unit" && "$(systemctl show -P Transient "$active_unit" 2>/dev/null || true)" == yes ]]; then
    free_slot_args+=(--active-unit "$active_unit")
  fi
done < <(systemctl list-units --plain --no-legend --type=service --state=active,activating,deactivating,reloading 'agent-dispatch-*' || true)

free_slots=$(python3 "$DISPATCH_HELPERS" free-slots "${free_slot_args[@]}")
initial_free_slots=$free_slots
if ((free_slots <= 0)); then
  echo "agent-dispatch-poll: no free orb slot (0/${max_slots}) label=${TRIGGER_LABEL} repos=(${repos[*]}); retrying next tick"
  exit 0
fi

encoded_label=$(python3 "$DISPATCH_HELPERS" urlencode "$TRIGGER_LABEL")
matched=0
dispatched=0

for repo in "${repos[@]}"; do
  ((free_slots > 0)) || break
  GH_TOKEN=$(mint-github-app-token "$repo") || {
    echo "agent-dispatch-poll: cannot mint token for $repo" >&2
    continue
  }
  export GH_TOKEN

  if ! issues_json=$(gh api --paginate "repos/$repo/issues?state=open&labels=${encoded_label}&per_page=100" |
    jq -s 'add // [] | map(select(.pull_request == null)) | sort_by(.number)'); then
    echo "agent-dispatch-poll: failed to list issues for $repo" >&2
    continue
  fi

  mapfile -t issue_lines < <(jq -c '.[]' <<<"$issues_json")
  matched=$((matched + ${#issue_lines[@]}))
  for issue_obj in "${issue_lines[@]}"; do
    ((free_slots > 0)) || break
    issue=$(jq -r '.number' <<<"$issue_obj")
    unit=$(python3 "$DISPATCH_HELPERS" unit-name --repo "$repo" --issue "$issue")

    if unit_active "$unit"; then
      continue
    fi

    native_count=$(python3 "$DISPATCH_HELPERS" native-blockers <<<"$issue_obj")
    if [[ "$native_count" == "unknown" ]]; then
      if native_deps=$(gh api --paginate "repos/$repo/issues/$issue/dependencies/blocked_by" 2>/dev/null); then
        native_count=$(jq -s 'add // [] | map(select(.state == "open")) | length' <<<"$native_deps")
      else
        native_count=0
      fi
    fi
    if ((native_count > 0)); then
      echo "agent-dispatch-poll: skipping $repo#$issue ($native_count open native blocker(s))"
      continue
    fi

    mapfile -t body_blockers < <(jq -r '.body // ""' <<<"$issue_obj" |
      python3 "$DISPATCH_HELPERS" parse-blockers --self-issue "$issue")
    blocked=0
    for blocker in "${body_blockers[@]}"; do
      [[ -n "$blocker" ]] || continue
      blocker_state=$(gh api "repos/$repo/issues/$blocker" --jq '.state' 2>/dev/null || echo "open")
      if [[ "$blocker_state" != "closed" ]]; then
        echo "agent-dispatch-poll: skipping $repo#$issue (blocked by #$blocker, state=$blocker_state)"
        blocked=1
        break
      fi
    done
    ((blocked == 0)) || continue

    systemctl reset-failed "$unit" >/dev/null 2>&1 || true
    systemd-run --unit="$unit" --collect --quiet \
      "$DISPATCH_ONCE_BIN" --repo "$repo" --issue "$issue"
    echo "agent-dispatch-poll: dispatched $repo#$issue as $unit"
    dispatched=$((dispatched + 1))
    free_slots=$((free_slots - 1))
  done
done

echo "agent-dispatch-poll: polled ${#repos[@]} repo(s) (${repos[*]}) label=${TRIGGER_LABEL} free_slots=${initial_free_slots}/${max_slots} matched=${matched} dispatched=${dispatched}"
