#!/bin/sh
# Resolver de nginx (07/12): el mismo DNS del contenedor (/etc/resolv.conf). En Railway es el de la red privada, que
# resuelve api.railway.internal (IPv6 en entornos viejos, IPv4 e IPv6 en los nuevos) y tambien los nombres publicos.
# nginx.conf usa API_UPSTREAM por variable en proxy_pass: el nombre se busca en cada pedido (cache de 10 s), nunca al
# arrancar. Sin resolver nginx igual arranca, pero /api/ daria 502 ("no resolver defined"): por eso siempre se escribe.
# La red privada solo existe en tiempo de ejecucion (no en el build): este archivo se arma al arrancar, no al construir.
out=/etc/nginx/conf.d/00-crimson-resolver.conf
ns=$(awk '$1 == "nameserver" { sub(/%.*/, "", $2); if ($2 ~ /:/) printf "[%s] ", $2; else printf "%s ", $2 }' /etc/resolv.conf 2>/dev/null)
if [ -z "$ns" ]; then
  ns="127.0.0.11"
  echo "AVISO crimson: /etc/resolv.conf sin nameserver; resolver de nginx = $ns" >&2
fi
printf 'resolver %s valid=10s;\nresolver_timeout 3s;\n' "$ns" > "$out"
echo "crimson: resolver de nginx = $ns"
