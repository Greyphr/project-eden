# The admin panel container: serves the web UI and is the ONLY thing published to your machine.
FROM caddy:2-alpine
COPY admin/Caddyfile /etc/caddy/Caddyfile
COPY web /srv
