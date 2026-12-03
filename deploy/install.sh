#!/bin/sh
# Run as root on the VPS from the repo folder:  sudo sh deploy/install.sh
set -e
id riskguard >/dev/null 2>&1 || useradd --system --home /opt/risk-guard riskguard
mkdir -p /opt/risk-guard/state
cp *.py /opt/risk-guard/
[ -f /opt/risk-guard/config.json ] || cp config.example.json /opt/risk-guard/config.json
chown -R riskguard /opt/risk-guard/state /opt/risk-guard/config.json     # guard + web page may write config/state; code stays root-owned
[ -f /etc/risk-guard.env ] || { cp deploy/risk-guard.env.example /etc/risk-guard.env; chmod 600 /etc/risk-guard.env; echo ">> edit /etc/risk-guard.env now"; }
cp deploy/risk-guard.service deploy/risk-ui.service /etc/systemd/system/
systemctl daemon-reload
echo "Next: edit /etc/risk-guard.env, then:  systemctl enable --now risk-guard risk-ui   (dry-run first: remove --live from the unit)"
