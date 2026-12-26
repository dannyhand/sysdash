#!/usr/bin/env bash
# Installs sysdash on a Debian/Ubuntu server running apache2.
# Usage:  sudo ./install.sh            (asks for a dashboard username/password the first time)
# Re-run any time to upgrade; it keeps your password, history, options and Apache changes.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then echo "Run with sudo: sudo ./install.sh"; exit 1; fi
cd "$(dirname "$0")"

command -v python3 >/dev/null || { echo "python3 is required (apt install python3)"; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' || { echo "Python 3.8+ is required (found $(python3 -V))"; exit 1; }
if ! command -v a2enmod >/dev/null || [[ ! -d /etc/apache2/conf-available ]]; then
    echo "This expects Debian/Ubuntu's apache2 package (a2enmod, /etc/apache2)."
    [[ -d /opt/bitnami ]] && echo "This looks like a Bitnami image - its Apache lives in /opt/bitnami/apache and needs different steps."
    exit 1
fi
command -v systemctl >/dev/null || { echo "systemd is required"; exit 1; }
if ! command -v htpasswd >/dev/null; then
    echo "Installing apache2-utils (for htpasswd)..."
    apt-get update -q && apt-get install -y apache2-utils
fi

echo "==> Copying files to /opt/sysdash"
install -d /opt/sysdash/www
install -m 755 sysdash.py /opt/sysdash/sysdash.py
install -m 644 www/index.html /opt/sysdash/www/index.html

echo "==> Creating service user 'sysdash'"
id sysdash >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin sysdash

echo "==> Installing systemd service"
UNIT=/etc/systemd/system/sysdash.service
OPTIONS=/etc/default/sysdash
if [[ ! -f $OPTIONS ]]; then
    install -m 644 sysdash.default $OPTIONS
    # version 1.0 kept its options in the unit file: carry over any that were changed
    OLD_OPTS=$(sed -n 's|^ExecStart=.*/sysdash\.py *||p' $UNIT 2>/dev/null || true)
    if [[ -n $OLD_OPTS && $OLD_OPTS != "--host 127.0.0.1 --port 8765 --root /" ]]; then
        sed -i '/^SYSDASH_OPTS=/d' $OPTIONS
        printf 'SYSDASH_OPTS="%s"\n' "$OLD_OPTS" >> $OPTIONS
        echo "    Moved your options to $OPTIONS: $OLD_OPTS"
    fi
fi
install -m 644 sysdash.service $UNIT
systemctl daemon-reload
systemctl enable sysdash >/dev/null
systemctl restart sysdash

echo "==> Configuring Apache"
a2enmod -q proxy proxy_http auth_basic authn_file headers
CONF=/etc/apache2/conf-available/sysdash.conf
if [[ ! -f $CONF ]]; then
    install -m 644 apache-sysdash.conf $CONF
    a2enconf -q sysdash
elif ! cmp -s apache-sysdash.conf $CONF; then
    echo "    Keeping your edited $CONF"
fi

# (re)create the login if the file is missing or has no user in it
if ! grep -q ':' /etc/apache2/sysdash.htpasswd 2>/dev/null; then
    read -rp "Dashboard username: " DASH_USER
    until htpasswd -c -B /etc/apache2/sysdash.htpasswd "$DASH_USER"; do
        echo "Passwords didn't match - try again."
    done
fi
chown root:www-data /etc/apache2/sysdash.htpasswd
chmod 640 /etc/apache2/sysdash.htpasswd

apache2ctl configtest
systemctl reload apache2

# wait up to 15 s for the backend to answer on the port it was given
PORT=$(sed -n 's/^SYSDASH_OPTS=.*--port[ =]*\([0-9]\+\).*/\1/p' $OPTIONS | tail -1)
for _ in {1..15}; do
    if curl -fs "http://127.0.0.1:${PORT:-8765}/api/live" >/dev/null; then
        echo
        echo "Done. Open https://<your-domain>/dashboard/"
        echo "On a new install, the disk map appears when the first scan finishes."
        exit 0
    fi
    sleep 1
done
echo "Backend didn't answer - check: journalctl -u sysdash -n 50"
exit 1
