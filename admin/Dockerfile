# The admin panel container: serves the web UI and is the ONLY thing published to your machine.
# caddy:2-alpine -> sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0
FROM caddy:2-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0
COPY admin/Caddyfile /etc/caddy/Caddyfile
COPY web /srv
