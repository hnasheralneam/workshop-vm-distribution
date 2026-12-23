#!/usr/bin/env bash
# Provision guacamole 1.6.0 through Docker, sets up its json extension, then sets up and starts workshop-vm as a systemd service.
# Run with sudo
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ---------------------------------------------------------------------------
# Configuration
#
# Resolution order for every setting: exported environment -> the previous
# run's .env (ENV_FILE) -> the default / generation below. Re-running this
# script therefore keeps existing credentials and settings instead of
# replacing them, and write_env preserves keys it does not manage.
# ---------------------------------------------------------------------------
APP_DIR="${APP_DIR:-/opt/workshop-vm}"
GUAC_STACK_DIR="${GUAC_STACK_DIR:-${APP_DIR}/guacamole_stack}"
REPO_CLONE_URL="${REPO_CLONE_URL:-https://github.com/hnasheralneam/workshop-vm-distribution.git}"
ENV_FILE="$APP_DIR/workshop-vm-distribution/.env"

# Version tag for the Guacamole stack
GUAC_IMAGE_TAG="${GUAC_IMAGE_TAG:-guacamole/guacamole:1.6.0}"
GUAC_GUACD_TAG="${GUAC_GUACD_TAG:-guacamole/guacd:1.6.0}"

# default_var NAME DEFAULT [ENV_KEY]
# Fill NAME from the previous run's .env (key ENV_KEY, default NAME) when it
# is not exported, then fall back to DEFAULT. Exported values always win.
default_var() {
  local varname="$1" default="$2" envkey="${3:-$1}" raw="" value=""
  if [[ -z "${!varname:-}" && -f "$ENV_FILE" ]]; then
    raw="$(sed -n "s/^${envkey}=//p" "$ENV_FILE" | head -n1)"
  fi
  if [[ -n "$raw" ]]; then
    if [[ "$raw" == \'*\' ]]; then
      # Single-quoted (the optional settings): strip the quotes and undo the
      # escaping write_env applied (\' -> ' first, then \\ -> \).
      value="${raw:1:${#raw}-2}"
      value="${value//\\\'/\'}"
      value="${value//\\\\/\\}"
    elif [[ "$raw" == \"*\" ]]; then
      value="${raw:1:${#raw}-2}"
    else
      value="$raw"
    fi
  fi
  if [[ -n "$value" ]]; then
    printf -v "$varname" '%s' "$value"
  else
    printf -v "$varname" '%s' "${!varname:-$default}"
  fi
}

# Proxmox + token target
default_var PROXMOX_URL "10.0.0.150"
default_var PROXMOX_USER "root@pam"
default_var PROXMOX_SOURCE_NODE "proxmox" PROXMOX_NODE
default_var PROXMOX_TOKEN_NAME ""
default_var PROXMOX_TOKEN_SECRET ""

# Proxmox API TLS verification. Defaults to false (the lab host presents a
# self-signed cert); an operator whose Proxmox has a proper CA exports
# VERIFY_SSL=true (or 1/yes), or VERIFY_SSL=/path/to/ca-bundle.pem to verify
# against a custom CA file, and default_var honors it instead of overwriting
# the operator's choice with a hardcoded false.
default_var VERIFY_SSL "false"

# Guacamole url is used to mint tokens, the public url is for students
default_var INTERNAL_GUAC_URL "http://127.0.0.1:8080/guacamole" GUACAMOLE_INTERNAL_URL
default_var PUBLIC_GUAC_URL "http://127.0.0.1:8080/guacamole" GUACAMOLE_URL

# Secrets: reuse the previous run's values; only generate when there are none.
default_var GUAC_JSON_KEY "" GUACAMOLE_KEY
GUAC_JSON_KEY_GENERATED=""
if [[ -z "$GUAC_JSON_KEY" ]]; then
  GUAC_JSON_KEY="$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n' | cut -c1-32)"
  GUAC_JSON_KEY_GENERATED=1
fi

default_var ADMIN_PASSWORD ""
ADMIN_PASSWORD_GENERATED=""
if [[ -z "$ADMIN_PASSWORD" ]]; then
  ADMIN_PASSWORD="$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | cut -c1-20)"
  ADMIN_PASSWORD_GENERATED=1
fi

default_var PORT "5000"

# Optional settings, reused from the previous .env when not exported.
for name in WORKSHOP_POOL PUBLIC_URL PORTAL_API_SECRET PREBIND_COMMAND PREBIND_COMMAND_WINDOWS; do
  default_var "$name" ""
done

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
mkdir -p "$APP_DIR" "$GUAC_STACK_DIR"

log() { echo "==> $*"; }

ask_var() {
  local name="$1" label="$2" secret="${3:-}" input=""
  local prompt="$label"
  [[ -t 0 ]] || return 0
  if [[ -n "$secret" ]]; then
    read -rs -p "$prompt: " input; echo
  else
    [[ -n "${!name:-}" ]] && prompt="$label [${!name}]"
    read -r -p "$prompt: " input
  fi
  if [[ -n "$input" ]]; then printf -v "$name" '%s' "$input"; fi
}

# ---------------------------------------------------------------------------
# 01 · system packages: docker + compose + auth-json zip + python venv
# ---------------------------------------------------------------------------
module_system_pkgs() {
  DEBIAN_FRONTEND=noninteractive apt-get update -y
  DEBIAN_FRONTEND=noninteractive apt-get install -y curl ca-certificates python3-venv python3-pip git \
                   apt-transport-https ca-certificates curl gnupg lsb-release
  if ! command -v docker >/dev/null 2>&1; then
    curl -fsSL https://get.docker.com | sh || {
      DEBIAN_FRONTEND=noninteractive apt-get install -y docker.io docker-compose-v2; }
  fi
  command -v docker >/dev/null || { echo "docker missing" >&2; return 1; }
}

# ---------------------------------------------------------------------------
# 02 · Guacamole compose stack (guacd + guacamole) + JSON auth
# ---------------------------------------------------------------------------
module_guac_compose() {
  mkdir -p "$GUAC_STACK_DIR/guacamole_home/extensions"
  chmod 755 "$GUAC_STACK_DIR/guacamole_home" "$GUAC_STACK_DIR/guacamole_home/extensions"

  # The stock guacamole:1.6.0 image auto-links guacamole-auth-json.jar into
  # the runtime home when JSON_SECRET_KEY is set. compose.yaml embeds that
  # key, so create it 0600 from the start (umask) and keep it 0600.
  ( umask 077; sed -e "s|__GUAC_JSON_KEY__|${GUAC_JSON_KEY}|g" \
      "$SCRIPT_DIR/../guacamole-docker-compose.yaml" > "$GUAC_STACK_DIR/compose.yaml" )
  chmod 600 "$GUAC_STACK_DIR/compose.yaml"
}

module_guac_up() {
  cd "$GUAC_STACK_DIR"
  docker compose up -d --remove-orphans
  local i ok=""
  for i in $(seq 1 30); do
    if docker compose ps 2>/dev/null | grep guacamole >/dev/null && \
       docker logs guacamole 2>/dev/null | grep "Encrypted JSON Authentication" >/dev/null; then
      ok=1; break
    fi
    sleep 3
  done
  [[ -n "$ok" ]] || { echo "guac did not come up / JSON auth not loaded" >&2; return 1; }
  log "Guacamole up on :8080, JSON auth loaded."
}

# ---------------------------------------------------------------------------
# 03 · workshop-vm-distribution app (clone, venv, dependencies)
# ---------------------------------------------------------------------------
module_app_clone() {
  local checkout="$APP_DIR/workshop-vm-distribution" origin=""
  if [[ -d "$checkout/.git" ]]; then
    # A checkout already exists: verify it is actually ours before reusing
    # it, so a re-run never silently keeps a different repository.
    # Read the file: the checkout belongs to the service user, and git refuses
    # to open another user's repository when this script re-runs as root.
    if ! origin="$(git config --file "$checkout/.git/config" remote.origin.url 2>/dev/null)"; then
      echo "error: $checkout is a git checkout but has no readable origin remote; expected '$REPO_CLONE_URL'" >&2
      exit 1
    fi
    if [[ "$origin" != "$REPO_CLONE_URL" ]]; then
      echo "error: $checkout has origin '$origin', which does not match REPO_CLONE_URL '$REPO_CLONE_URL'; refusing to continue" >&2
      exit 1
    fi
    return 0
  fi
  git clone --depth 1 "$REPO_CLONE_URL" "$checkout"
}

module_app_venv() {
  cd "$APP_DIR/workshop-vm-distribution"
  if [[ ! -d venv ]]; then python3 -m venv venv; fi
  ./venv/bin/pip install --upgrade pip >/dev/null
  ./venv/bin/pip install -r requirements.txt
}

# ---------------------------------------------------------------------------
# 04 · .env: proxmox + guacamole defaults the code reads via load_dotenv().
# ---------------------------------------------------------------------------
write_env() {
  local path="$1" name value line key known_key
  # Keys this script manages; anything else in an existing .env is preserved
  # verbatim so re-running setup.sh never drops operator settings.
  local -a known=(PROXMOX_URL PROXMOX_USER PROXMOX_TOKEN_NAME PROXMOX_TOKEN_SECRET PROXMOX_NODE VERIFY_SSL GUACAMOLE_URL GUACAMOLE_INTERNAL_URL GUACAMOLE_KEY PORT LOG_FILE ADMIN_PASSWORD WORKSHOP_POOL PUBLIC_URL PORTAL_API_SECRET PREBIND_COMMAND PREBIND_COMMAND_WINDOWS)
  local -a preserved=()
  if [[ -f "$path" ]]; then
    while IFS= read -r line; do
      [[ "$line" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]] || continue
      key="${line%%=*}"
      known_key=""
      for name in "${known[@]}"; do
        if [[ "$name" == "$key" ]]; then known_key=1; break; fi
      done
      if [[ -z "$known_key" ]]; then
        preserved+=("$line")
      fi
    done < "$path"
  fi
  ( umask 077; {
    echo "PROXMOX_URL=\"$PROXMOX_URL\""
    echo "PROXMOX_USER=\"$PROXMOX_USER\""
    if [[ -n "${PROXMOX_TOKEN_NAME:-}" ]]; then echo "PROXMOX_TOKEN_NAME=\"$PROXMOX_TOKEN_NAME\""; fi
    if [[ -n "${PROXMOX_TOKEN_SECRET:-}" ]]; then echo "PROXMOX_TOKEN_SECRET=\"$PROXMOX_TOKEN_SECRET\""; fi
    echo "PROXMOX_NODE=\"$PROXMOX_SOURCE_NODE\""
    echo "VERIFY_SSL=\"$VERIFY_SSL\""
    echo
    echo "# guacamole"
    echo "GUACAMOLE_URL=\"$PUBLIC_GUAC_URL\""
    echo "GUACAMOLE_INTERNAL_URL=\"$INTERNAL_GUAC_URL\""
    echo "GUACAMOLE_KEY=\"$GUAC_JSON_KEY\""
    echo
    echo "PORT=$PORT"
    echo "LOG_FILE=\"server.log\""
    if [[ -n "$ADMIN_PASSWORD" ]]; then echo "ADMIN_PASSWORD=\"$ADMIN_PASSWORD\""; fi
    # Optional settings, written only when set. Single-quoted because
    # double quotes would turn the \a in a Windows path into a control character.
    for name in WORKSHOP_POOL PUBLIC_URL PORTAL_API_SECRET PREBIND_COMMAND PREBIND_COMMAND_WINDOWS; do
      value="${!name:-}"
      [[ -n "$value" ]] || continue
      printf '%s\n' "$value" | sed -e 's/\\/\\\\/g' -e "s/'/\\\\'/g" -e "s/^/$name='/" -e "s/\$/'/"
    done
    if [[ "${#preserved[@]}" -gt 0 ]]; then
      echo
      echo "# Kept from the previous .env (not managed by setup.sh):"
      printf '%s\n' "${preserved[@]}"
    fi
  } > "$path" )
  chmod 600 "$path"
}

module_env() {
  write_env "$ENV_FILE"
}

# ---------------------------------------------------------------------------
# 05 · systemd unit: render the checked-in template, enable + start.
# ---------------------------------------------------------------------------
module_systemd() {
  local app_root="$APP_DIR/workshop-vm-distribution"
  id -u workshop-vm >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin workshop-vm
  chown -R workshop-vm:workshop-vm "$app_root"
  chmod 755 "$APP_DIR"
  sed -e "s|__APP_ROOT__|$app_root|g" -e "s|__PORT__|$PORT|g" \
    "$SCRIPT_DIR/workshop-vm.service" > /etc/systemd/system/workshop-vm.service
  chmod 644 /etc/systemd/system/workshop-vm.service
  systemctl daemon-reload
  systemctl enable workshop-vm
  systemctl restart workshop-vm
  sleep 5
  systemctl is-active --quiet workshop-vm || { journalctl -u workshop-vm -n 20 --no-pager >&2; echo "workshop-vm failed to start" >&2; return 1; }
  log "portal: http://$HOSTNAME:$PORT  admin: /admin"
}

# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
ask_var PROXMOX_URL "Proxmox host"
ask_var PROXMOX_USER "Proxmox user"
ask_var PROXMOX_TOKEN_NAME "Proxmox API token name (part after ! in the token ID)"
ask_var PROXMOX_TOKEN_SECRET "Proxmox API token secret" secret
ask_var PROXMOX_SOURCE_NODE "Proxmox node"
ask_var PUBLIC_GUAC_URL "Public Guacamole base URL for students"
ask_var INTERNAL_GUAC_URL "Internal Guacamole base URL for token minting (same-box default ok)"

if [[ -z "$PROXMOX_TOKEN_NAME" || -z "$PROXMOX_TOKEN_SECRET" ]]; then
  echo "PROXMOX_TOKEN_NAME and PROXMOX_TOKEN_SECRET are required (export them or run interactively)" >&2
  exit 1
fi

module_system_pkgs
module_guac_compose
module_guac_up
module_app_clone
module_app_venv
module_env
module_systemd

log "Deployment complete."
log "  Portal on :${PORT:-5000} (students) + :8080 guacamole (JSON auth only, no login accounts)"
log "  Secrets live in $ENV_FILE and $GUAC_STACK_DIR/compose.yaml (both mode 0600); nothing is printed to the terminal."
if [[ -n "${ADMIN_PASSWORD_GENERATED:-}" ]]; then
  log "  A random admin password was generated and stored in $ENV_FILE."
  log "  To output it: sudo grep '^ADMIN_PASSWORD=' '$ENV_FILE'"
elif [[ -n "${ADMIN_PASSWORD:-}" ]]; then
  log "  Admin password: reused from $ENV_FILE (unchanged)."
fi
if [[ -n "${GUAC_JSON_KEY_GENERATED:-}" ]]; then
  log "  A random Guacamole JSON key was generated; it is stored as GUACAMOLE_KEY in $ENV_FILE and inside compose.yaml."
else
  log "  Guacamole JSON key: reused from the previous run (unchanged)."
fi
