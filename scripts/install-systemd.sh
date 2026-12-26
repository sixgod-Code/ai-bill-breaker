#!/usr/bin/env bash
set -euo pipefail

# Production systemd installer for ai-bill-breaker v2.
# Defaults to SAFE alert-only mode unless --arm is explicitly provided.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

PRESET="default"
CONFIG_DIR="/etc/ai-bill-breaker"
INSTALL_DIR="/usr/local/lib/ai-bill-breaker"
STATE_DIR="/var/lib/ai-bill-breaker"
BIN_LINK="/usr/local/bin/ai-bill-breaker"
SYSTEMD_DIR="/etc/systemd/system"
INTERVAL="5min"
ARM_BREAKER=0
UNINSTALL=0
FORCE_CONFIG=0

usage() {
  cat <<'EOF'
Usage: install-systemd.sh [OPTIONS]

Install or uninstall ai-bill-breaker as a hardened systemd timer + oneshot service.

Options:
  --preset <name>        Config preset: default, gcp-free-195g, vultr-1tb,
                         ai-api-guard, full-stack (default: default)
  --config-dir <path>    Config directory (default: /etc/ai-bill-breaker)
  --install-dir <path>   Installation directory (default: /usr/local/lib/ai-bill-breaker)
  --interval <timespan>  systemd timer interval (default: 5min)
  --arm                  Arm circuit-breaker actions in the systemd unit
                         (DEFAULT: safe alert-only mode without --arm-breaker)
  --force                Overwrite existing config.json (after creating a .bak backup)
  --uninstall            Stop/disable timer and remove installed unit & binaries
  -h, --help             Show this help message
EOF
}

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

log() {
  printf '[ai-bill-breaker] %s\n' "$*"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --preset)
      [[ $# -ge 2 ]] || die "--preset requires a value"
      PRESET="$2"
      shift 2
      ;;
    --config-dir)
      [[ $# -ge 2 ]] || die "--config-dir requires a value"
      CONFIG_DIR="$2"
      shift 2
      ;;
    --install-dir)
      [[ $# -ge 2 ]] || die "--install-dir requires a value"
      INSTALL_DIR="$2"
      shift 2
      ;;
    --interval)
      [[ $# -ge 2 ]] || die "--interval requires a value"
      INTERVAL="$2"
      shift 2
      ;;
    --arm)
      ARM_BREAKER=1
      shift
      ;;
    --force)
      FORCE_CONFIG=1
      shift
      ;;
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown option: $1 (use --help)"
      ;;
  esac
done

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  die "Please run as root (e.g., sudo $0)"
fi

if ! command -v systemctl >/dev/null 2>&1; then
  die "systemctl not found; this installer requires systemd."
fi

uninstall_service() {
  log "Stopping and disabling ai-bill-breaker.timer..."
  systemctl disable --now ai-bill-breaker.timer 2>/dev/null || true
  systemctl stop ai-bill-breaker.service 2>/dev/null || true

  rm -f "${SYSTEMD_DIR}/ai-bill-breaker.timer"
  rm -f "${SYSTEMD_DIR}/ai-bill-breaker.service"
  systemctl daemon-reload

  rm -f "${BIN_LINK}"
  rm -rf "${INSTALL_DIR}"

  log "Uninstalled ai-bill-breaker binaries and systemd units."
  log "Preserved config (${CONFIG_DIR}) and state (${STATE_DIR}). Remove manually if desired."
}

if [[ "${UNINSTALL}" -eq 1 ]]; then
  uninstall_service
  exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
  die "python3 not found; Python 3.10+ is required."
fi

PYTHON_BIN="$(command -v python3)"
"${PYTHON_BIN}" -c 'import sys; assert sys.version_info >= (3, 10), sys.version' \
  || die "Python 3.10+ is required (found $("${PYTHON_BIN}" --version 2>&1))."

[[ -f "${REPO_ROOT}/bill_breaker.py" ]] || die "Missing ${REPO_ROOT}/bill_breaker.py"
[[ -d "${REPO_ROOT}/bill_breaker_pkg" ]] || die "Missing ${REPO_ROOT}/bill_breaker_pkg"

log "Installing files to ${INSTALL_DIR}..."
install -d -m 0755 "${INSTALL_DIR}" "${INSTALL_DIR}/bill_breaker_pkg"
install -m 0755 "${REPO_ROOT}/bill_breaker.py" "${INSTALL_DIR}/bill_breaker.py"

for pyfile in "${REPO_ROOT}/bill_breaker_pkg/"*.py; do
  [[ -f "${pyfile}" ]] || continue
  install -m 0644 "${pyfile}" "${INSTALL_DIR}/bill_breaker_pkg/$(basename "${pyfile}")"
done

ln -sfn "${INSTALL_DIR}/bill_breaker.py" "${BIN_LINK}"

log "Preparing directories (${CONFIG_DIR}, ${STATE_DIR})..."
install -d -m 0700 "${CONFIG_DIR}"
install -d -m 0700 "${STATE_DIR}"

CONFIG_FILE="${CONFIG_DIR}/config.json"
ENV_FILE="${CONFIG_DIR}/env"

if [[ -f "${CONFIG_FILE}" && "${FORCE_CONFIG}" -eq 1 ]]; then
  BACKUP_FILE="${CONFIG_FILE}.$(date -u +%Y%m%dT%H%M%SZ).bak"
  cp -p "${CONFIG_FILE}" "${BACKUP_FILE}"
  chmod 0600 "${BACKUP_FILE}"
  log "Backed up existing config to ${BACKUP_FILE}"
fi

if [[ ! -f "${CONFIG_FILE}" || "${FORCE_CONFIG}" -eq 1 ]]; then
  log "Generating config from preset '${PRESET}' at ${CONFIG_FILE}..."
  "${PYTHON_BIN}" "${INSTALL_DIR}/bill_breaker.py" \
    --config "${CONFIG_FILE}" \
    --init-config \
    --preset "${PRESET}" \
    --force >/dev/null

  "${PYTHON_BIN}" - "${CONFIG_FILE}" "${STATE_DIR}/state.json" <<'PY'
import json
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
state_path = sys.argv[2]
data = json.loads(cfg_path.read_text(encoding="utf-8"))
data["state_file"] = state_path
cfg_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
PY
fi

chmod 0600 "${CONFIG_FILE}"

if [[ ! -f "${ENV_FILE}" ]]; then
  cat > "${ENV_FILE}" <<'EOF'
# Optional environment variables referenced via ${VAR} or env:VAR in config.json.
# Keep permissions restricted to 0600.
# DISCORD_WEBHOOK_URL=
# SLACK_WEBHOOK_URL=
# TELEGRAM_BOT_TOKEN=
# TELEGRAM_CHAT_ID=
# WEBHOOK_SECRET=
# OPENAI_API_KEY=
# OPENROUTER_API_KEY=
# ANTHROPIC_API_KEY=
EOF
  chmod 0600 "${ENV_FILE}"
  log "Created template secrets file at ${ENV_FILE} (mode 0600)"
fi

ARM_FLAG=""
MODE_LABEL="SAFE ALERT-ONLY (breaker disarmed)"
if [[ "${ARM_BREAKER}" -eq 1 ]]; then
  ARM_FLAG=" --arm-breaker"
  MODE_LABEL="ARMED (breaker actions enabled)"
fi

log "Installing systemd units (${MODE_LABEL}, interval=${INTERVAL})..."
cat > "${SYSTEMD_DIR}/ai-bill-breaker.service" <<EOF
[Unit]
Description=AI & Cloud Bill Circuit Breaker
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
EnvironmentFile=-${ENV_FILE}
ExecStart="${PYTHON_BIN}" "${INSTALL_DIR}/bill_breaker.py" --config "${CONFIG_FILE}" --check-once${ARM_FLAG}
UMask=0077
PrivateTmp=yes
ProtectHome=read-only
ProtectKernelTunables=yes
ProtectKernelModules=yes
LockPersonality=yes
StandardOutput=journal
StandardError=journal
EOF

cat > "${SYSTEMD_DIR}/ai-bill-breaker.timer" <<EOF
[Unit]
Description=Run AI & Cloud Bill Circuit Breaker periodically

[Timer]
OnBootSec=1min
OnUnitActiveSec=${INTERVAL}
RandomizedDelaySec=15s
Persistent=true
Unit=ai-bill-breaker.service

[Install]
WantedBy=timers.target
EOF

chmod 0644 "${SYSTEMD_DIR}/ai-bill-breaker.service" "${SYSTEMD_DIR}/ai-bill-breaker.timer"

log "Validating configuration..."
"${PYTHON_BIN}" "${INSTALL_DIR}/bill_breaker.py" --config "${CONFIG_FILE}" --validate-config

log "Running dry-run smoke test..."
"${PYTHON_BIN}" "${INSTALL_DIR}/bill_breaker.py" --config "${CONFIG_FILE}" --check-once --dry-run

log "Reloading systemd and enabling ai-bill-breaker.timer..."
systemctl daemon-reload
systemctl enable --now ai-bill-breaker.timer

log "Installation complete! Mode: ${MODE_LABEL}"
log "Inspect status : ai-bill-breaker --config ${CONFIG_FILE} --status"
log "Inspect timer  : systemctl status ai-bill-breaker.timer"
log "Inspect logs   : journalctl -u ai-bill-breaker.service -n 50 --no-pager"
