#!/usr/bin/env bash
# Sourced only by package-lifecycle.sh on a disposable VM.
prepare_https() {
    local host=monitor.example.test
    apt_get install -y --no-install-recommends "$proxy" openssl
    echo "127.0.0.1 $host" | sudo tee -a /etc/hosts >/dev/null
    openssl req -x509 -newkey rsa:2048 -nodes -days 7 -subj '/CN=Monitor CI CA' \
        -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign' \
        -keyout "$tmp/ca.key" -out "$tmp/ca.crt" >/dev/null 2>&1
    openssl req -new -newkey rsa:2048 -nodes -subj "/CN=$host" \
        -keyout "$tmp/server.key" -out "$tmp/server.csr" >/dev/null 2>&1
    cat > "$tmp/extensions" <<CERT
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:$host
authorityKeyIdentifier=keyid,issuer
subjectKeyIdentifier=hash
CERT
    openssl x509 -req -in "$tmp/server.csr" -CA "$tmp/ca.crt" -CAkey "$tmp/ca.key" \
        -CAcreateserial -days 7 -extfile "$tmp/extensions" -out "$tmp/server.crt"
    sudo install -m 0644 "$tmp/ca.crt" /usr/local/share/ca-certificates/monitor-ci.crt
    sudo update-ca-certificates
    sudo install -d -m 0755 /etc/ssl/monitor-ci
    sudo install -m 0644 "$tmp/server.crt" /etc/ssl/monitor-ci/server.crt
    sudo install -m 0600 "$tmp/server.key" /etc/ssl/monitor-ci/server.key
    if [[ $proxy == caddy ]]; then
        sudo chgrp caddy /etc/ssl/monitor-ci/server.key
        sudo chmod 0640 /etc/ssl/monitor-ci/server.key
    fi
    sudo systemctl start "$proxy"
}
activate_https() {
    sudo linux-system-monitor-setup request --proxy "$proxy" --tls files \
        --url https://monitor.example.test/monitor/ --networks 127.0.0.1/32 \
        --cert /etc/ssl/monitor-ci/server.crt --key /etc/ssl/monitor-ci/server.key
    sudo linux-system-monitor-setup apply
    sudo linux-system-monitor-setup status | jq -e '.status == "ready"'
}
account_check() {
    local phase=$1 url=https://monitor.example.test/monitor
    local jar="$tmp/monitor-cookies" password='disposable lifecycle account'
    local client=(-H 'Content-Type: application/json' -H 'X-Monitor-Client: web' -H 'Origin: https://monitor.example.test')
    [[ $(curl -sS -o /dev/null -w '%{http_code}' "$url/api/status") == 401 ]]
    if [[ $phase == seed ]]; then
        local code
        code=$(sudo linux-system-monitor-setup setup-code | awk '{print $NF}')
        jq -n --arg code "$code" --arg password "$password" '{code:$code,password:$password}' |
            curl -fsS -c "$jar" "${client[@]}" --data-binary @- "$url/auth/setup" >/dev/null
        curl -fsS -b "$jar" "${client[@]}" -d '{"name":"cutover test"}' "$url/auth/token-create" |
            jq -er .token > "$tmp/reader-token"
    else
        jq -n --arg password "$password" '{password:$password}' |
            curl -fsS -c "$jar" "${client[@]}" --data-binary @- "$url/auth/login" >/dev/null
    fi
    curl -fsS -b "$jar" "$url/api/status" >/dev/null
    curl -fsS -H "Authorization: Bearer $(cat "$tmp/reader-token")" "$url/api/status" >/dev/null
}
